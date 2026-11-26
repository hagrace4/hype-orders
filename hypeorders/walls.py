"""Track big resting levels ("walls") on one market at one book zoom.

Pure logic, no I/O. Feed it book snapshots (`on_book`) and trades (`on_trade`); it
returns WallEvents. Timestamps are ms epoch.

Rules (plan Task 3):
- qualify: level USD >= max(mult x median level USD of the snapshot, floor_usd);
  fewer than 3 levels in a snapshot = no information (snapshot ignored).
- identity: same side + same price (the API already buckets coarse zooms).
- "appeared" once, when a candidate has persisted min_age_s.
- gone = absent or below 50% of peak. Traded size at/through the level since the last
  snapshot >= 50% of the drop -> "eaten"; otherwise pending for up to 5 s: a new
  qualifying level on the same side within 10 bps and +-30% size -> "moved" (it
  inherits the wall's age), the level coming back -> silent, else "pulled".
- only walls that reached "active" emit eaten/pulled/moved.
"""
from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass, replace

GONE_FRACTION = 0.5
EATEN_FRACTION = 0.5
PENDING_MS = 5_000
MOVED_BPS = 10.0
MOVED_SIZE_TOL = 0.30
MIN_LEVELS = 3
MAX_TRADES = 10_000   # buffer cap if the book feed stalls


def bucket_width(px: float, n_sig_figs: int | None) -> float | None:
    if n_sig_figs is None:
        return None
    return 10.0 ** (math.floor(math.log10(px)) + 1 - n_sig_figs)


@dataclass
class Wall:
    side: str            # "bid" | "ask"
    px: float
    size: float
    usd: float
    orders: int
    first_seen: int
    last_seen: int
    peak_usd: float
    status: str          # candidate | active | pending_gone | eaten | pulled | moved
    gone_at: int | None = None
    gone_size: float = 0.0


@dataclass
class WallEvent:
    kind: str            # appeared | eaten | pulled | moved
    coin: str
    zoom: str
    wall: Wall
    ts: int
    dist_bps: float


class WallTracker:
    def __init__(self, coin: str, zoom: str, n_sig_figs: int | None, mult: float,
                 floor_usd: float, min_age_s: int):
        self.coin = coin
        self.zoom = zoom
        self.n_sig_figs = n_sig_figs
        self.mult = mult
        self.floor_usd = floor_usd
        self.min_age_ms = min_age_s * 1000
        self.mid: float | None = None
        self._walls: dict[tuple[str, float], Wall] = {}
        self._trades: deque[tuple[float, float, int]] = deque(maxlen=MAX_TRADES)
        self._last_book_ts: int | None = None

    # -- inputs ---------------------------------------------------------------------
    def on_trade(self, px: float, sz: float, ts: int) -> None:
        self._trades.append((px, sz, ts))

    def on_book(self, bids: list[dict], asks: list[dict], ts: int) -> list[WallEvent]:
        levels = [("bid", float(l["px"]), float(l["sz"]), int(l.get("n", 0))) for l in bids] + \
                 [("ask", float(l["px"]), float(l["sz"]), int(l.get("n", 0))) for l in asks]
        if len(levels) < MIN_LEVELS:
            return []  # no information; keep state and pending trades as they are
        best_bid = max((px for s, px, _, _ in levels if s == "bid"), default=None)
        best_ask = min((px for s, px, _, _ in levels if s == "ask"), default=None)
        if best_bid is not None and best_ask is not None:
            self.mid = (best_bid + best_ask) / 2
        else:
            self.mid = best_bid if best_bid is not None else best_ask

        # Only trades since the previous snapshot are evidence that a level was eaten.
        since = self._last_book_ts
        trades = [(px, sz) for px, sz, t in self._trades if since is None or t >= since]
        self._trades.clear()
        self._last_book_ts = ts
        deepest = {"bid": min((px for s, px, _, _ in levels if s == "bid"), default=None),
                   "ask": max((px for s, px, _, _ in levels if s == "ask"), default=None)}

        median_usd = statistics.median(px * sz for _, px, sz, _ in levels)
        threshold = max(self.mult * median_usd, self.floor_usd)
        present = {(s, px): (sz, n) for s, px, sz, n in levels}
        qualifying = {k for k, (sz, _) in present.items() if k[1] * sz >= threshold}
        events: list[WallEvent] = []

        # 1. existing walls: update, detect gone, resolve pending
        for key, w in list(self._walls.items()):
            now_sz, now_n = present.get(key, (0.0, 0))
            now_usd = key[1] * now_sz
            if w.status == "pending_gone":
                if key in qualifying:  # flickered back: silent
                    w.status, w.gone_at = "active", None
                    self._update(w, now_sz, now_n, ts)
                continue
            if now_sz > 0 and now_usd >= GONE_FRACTION * w.peak_usd:
                if w.status == "candidate" and key not in qualifying:
                    del self._walls[key]  # candidate stopped qualifying: silent
                    continue
                self._update(w, now_sz, now_n, ts)
                continue
            # gone
            if w.status == "candidate" or (now_sz == 0 and self._out_of_view(w, deepest)):
                # A level beyond the deepest one shown fell off the visible window as price
                # moved away; it was not pulled. Forget it silently.
                del self._walls[key]
                continue
            drop = w.size - now_sz
            if self._traded_through(w, trades) >= EATEN_FRACTION * drop:
                del self._walls[key]
                w.status = "eaten"
                events.append(self._event("eaten", w, ts))
            else:
                w.status, w.gone_at, w.gone_size = "pending_gone", ts, w.size

        # 2. new candidates
        for key in qualifying:
            if key not in self._walls:
                sz, n = present[key]
                self._walls[key] = Wall(side=key[0], px=key[1], size=sz, usd=key[1] * sz, orders=n,
                                        first_seen=ts, last_seen=ts, peak_usd=key[1] * sz,
                                        status="candidate")

        # 3. pending walls: moved or pulled
        for key, w in list(self._walls.items()):
            if w.status != "pending_gone":
                continue
            repl = self._replacement(w)
            if repl is not None:
                del self._walls[key]
                repl.first_seen, repl.status = w.first_seen, "active"
                w.status = "moved"
                events.append(self._event("moved", w, ts))
            elif ts - (w.gone_at or ts) >= PENDING_MS:
                del self._walls[key]
                w.status = "pulled"
                events.append(self._event("pulled", w, ts))

        # 4. candidates old enough become walls
        for w in self._walls.values():
            if w.status == "candidate" and ts - w.first_seen >= self.min_age_ms:
                w.status = "active"
                events.append(self._event("appeared", w, ts))
        return events

    # -- outputs --------------------------------------------------------------------
    def walls(self) -> list[Wall]:
        return sorted((w for w in self._walls.values() if w.status == "active"), key=lambda w: w.px)

    def dist_bps(self, px: float) -> float:
        return 0.0 if not self.mid else (px - self.mid) / self.mid * 1e4

    # -- helpers --------------------------------------------------------------------
    @staticmethod
    def _update(w: Wall, sz: float, n: int, ts: int) -> None:
        w.size, w.usd, w.orders, w.last_seen = sz, w.px * sz, n, ts
        w.peak_usd = max(w.peak_usd, w.usd)

    @staticmethod
    def _out_of_view(w: Wall, deepest: dict) -> bool:
        d = deepest.get(w.side)
        if d is None:
            return True
        return w.px < d if w.side == "bid" else w.px > d

    def _traded_through(self, w: Wall, trades: list[tuple[float, float]]) -> float:
        width = bucket_width(w.px, self.n_sig_figs) or 0.0
        if w.side == "ask":
            return sum(sz for px, sz in trades if px >= w.px - width)
        return sum(sz for px, sz in trades if px <= w.px + width)

    def _replacement(self, gone: Wall) -> Wall | None:
        for key, w in self._walls.items():
            if (w.status == "candidate" and w.side == gone.side
                    and w.first_seen >= (gone.gone_at or 0)
                    and abs(w.px - gone.px) / gone.px * 1e4 <= MOVED_BPS
                    and abs(w.size - gone.gone_size) <= MOVED_SIZE_TOL * gone.gone_size):
                return w
        return None

    def _event(self, kind: str, w: Wall, ts: int) -> WallEvent:
        return WallEvent(kind=kind, coin=self.coin, zoom=self.zoom, wall=replace(w), ts=ts,
                         dist_bps=self.dist_bps(w.px))
