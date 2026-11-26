"""The collector: Hyperliquid WS + REST in, walls / liquidation map / alerts / raw
records / state.json out. Read-only against Hyperliquid.

    python -m hypeorders.collector --config config.toml [--serve 8095 --static web/html]

With --serve the read-only API and the static page run in the same process on the
same port, so a single container is all you need.

Connections: one WS for trades + activeAssetCtx (all markets), plus one WS per book
zoom carrying the `l2` diff feed. Book messages do not say which significant-
figures setting they were subscribed with, so the connection is what identifies the zoom.
REST books are used only for a slow spot-check and as a fallback for stale books.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from collections import OrderedDict, deque
from dataclasses import asdict

from .alerts import Alert, AlertEngine
from .config import Config, load_config
from .hlapi import WEIGHTS, InfoClient
from .l2feed import L2Book, decode, level_key
from .liqmap import LiqMap, parse_clearinghouse
from .ratelimit import WeightLimiter
from .recorder import DataDirNotMounted, Recorder
from .state import CollectorStats, MarketState, build_state, write_state_atomic
from .version import __version__
from .vestapi import VestTicker, apply_quote
from .walls import WallEvent, WallTracker

RECENT_EVENTS = 20
LIQ_ROWS_MAX_FRAC = 0.5      # liq.json: positions liquidating within +/-50 % of mark
LIQ_EVERY_TICKS = 10         # liq.json every 10 state ticks (~10 s)
LIQMAP_BUCKET_BPS = 25       # liqmap history: 0.25 % buckets
LIQMAP_RANGE_BPS = 2000      # ... over +/-20 %
OI_WINDOW_MS = 15 * 60_000
BOOK_HIST = 240              # rebuilt books kept per market/zoom for spot-checks (~2 min at 0.5 s)


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}", flush=True)


class Collector:
    def __init__(self, cfg: Config, *, ws_connect, info: InfoClient, recorder, sender, wallets,
                 clock=time.time, vest=None):
        self.cfg = cfg
        self.vest = vest          # VestTicker when [vest] is enabled, else None
        self.ws_connect = ws_connect
        self.info = info
        self.recorder = recorder
        self.sender = sender
        self.wallets = wallets
        self.clock = clock
        self.silence_s = 30.0
        self.backoff_base_s = 1.0
        self.ping_s = 20.0
        self.coins = [m.coin for m in cfg.markets]
        self.liq_path = os.path.join(os.path.dirname(cfg.state_path), "liq.json")
        # Wallet polling costs clearinghouseState per dex per wallet: only dexes with a liquidation
        # map. Asset stats (metaAndAssetCtxs fallback) cover every tracked dex.
        self.liq_coins = {m.coin for m in cfg.markets if m.liq}
        self.alert_coins = {m.coin for m in cfg.markets if m.alerts}
        self.dexes = sorted({m.dex for m in cfg.markets if m.liq})
        self.ctx_dexes = sorted({m.dex for m in cfg.markets})
        self.markets = {m.coin: MarketState(coin=m.coin, display={"tiers_usd": {z: list(t) for z, t in m.tier_usd.items()},
                                                                  "liq_show_usd": m.liq_show_usd,
                                                                  "liq_tracked": m.liq})
                        for m in cfg.markets}
        self.trackers = {(m.coin, z): WallTracker(m.coin, z, n, cfg.wall_mult, m.wall_floor_usd, cfg.wall_min_age_s)
                         for m in cfg.markets for z, n in cfg.zooms.items()}
        self.liqmap = LiqMap(cfg.liq_bucket_bps, cfg.liq_range_bps)
        self.engine = AlertEngine(cfg, self.now_ms)
        self.stats = CollectorStats(started_at=self.now_ms(), wallets_known=wallets.count(), zooms=dict(cfg.zooms))
        self._oi: dict[str, deque] = {c: deque() for c in self.coins}
        self._liq_checked: dict[str, int] = {}
        self._liq_prev_mark: dict[str, float] = {}
        # l2 book feed
        self.resnap_s = cfg.book_resnap_s
        self.check_wait_s = 1.5            # let the feed reach the REST snapshot's block before comparing
        self.l2books: dict[tuple[str, str], L2Book] = {}
        self.book_hist: dict[tuple[str, str], OrderedDict] = {}
        self.book_rx: dict[tuple[str, str], int] = {}        # last feed update (local ms), per market/zoom
        self._book_rec_at: dict[tuple[str, str], int] = {}
        self._fallback_at: dict[tuple[str, str], int] = {}
        self.zoom_ws_up = {z: False for z in cfg.zooms}
        self.resnap_due: dict[str, set] = {z: set() for z in cfg.zooms}

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    # -- subscriptions --------------------------------------------------------------
    def main_subscriptions(self) -> list[dict]:
        return ([{"type": "trades", "coin": c} for c in self.coins] +
                [{"type": "activeAssetCtx", "coin": c} for c in self.coins])

    def zoom_subscriptions(self, zoom: str) -> list[dict]:
        n = self.cfg.zooms[zoom]
        return [({"type": "l2", "c": c} if n is None else {"type": "l2", "c": c, "s": n}) for c in self.coins]

    # -- message handling -----------------------------------------------------------
    def handle_message(self, msg: dict, zoom: str | None = None) -> None:
        ch, data = msg.get("channel"), msg.get("data")
        now = self.now_ms()
        if ch in ("trades", "l2", "l2Book", "activeAssetCtx"):
            self.stats.last_ws_msg_ts = now
        if data is None:
            return
        if ch == "trades":
            self.recorder.write("trades", data, now)
            users = []
            for t in data or []:
                if t["coin"] in self.liq_coins:      # book-only markets (BTC) add no wallets to poll
                    users.extend(t.get("users", []))
                px, sz = float(t["px"]), float(t["sz"])
                for z in self.cfg.zooms:
                    tr = self.trackers.get((t["coin"], z))
                    if tr:
                        tr.on_trade(px, sz, int(t.get("time", now)))
            if users:
                self.stats.wallets_known += self.wallets.discover(set(users), now)
        elif ch == "l2" and zoom is not None:
            kind, body = decode(data)
            coin = body["coin"] if kind == "snapshot" else body["c"]
            key = (coin, zoom)
            if key not in self.trackers:
                return
            if kind == "snapshot":
                self.l2books[key] = L2Book(body)
                self.stats.book_feed["snapshots"] += 1
            else:
                book = self.l2books.get(key)
                if book is None:
                    return          # diff before the snapshot: nothing to apply it to
                book.apply(body)
                self.stats.book_feed["diffs"] += 1
            book = self.l2books[key]
            levels = book.levels()
            hist = self.book_hist.setdefault(key, OrderedDict())
            hist[book.time] = level_key(levels)
            while len(hist) > BOOK_HIST:
                hist.popitem(last=False)
            self.book_rx[key] = now
            self._on_book(coin, zoom, {"coin": coin, "time": book.time, "levels": levels}, now)
        elif ch == "l2Book" and zoom is not None:     # REST fallback snapshot
            self._on_book(data["coin"], zoom, data, now)
        elif ch == "activeAssetCtx":
            self.recorder.write("ctx", data, now)
            self._on_ctx(data["coin"], data["ctx"], now)

    def _on_book(self, coin: str, zoom: str, data: dict, now: int) -> None:
        tr = self.trackers.get((coin, zoom))
        if tr is None:
            return
        m = self.markets[coin]
        t = int(data.get("time", now))
        if t <= m.book_ts.get(zoom, 0):
            return   # feed and REST fallback both feed this zoom: never step back to an older book
        m.book_ts[zoom] = t
        if now - self._book_rec_at.get((coin, zoom), -10 ** 15) >= self.cfg.book_record_s * 1000:
            self._book_rec_at[(coin, zoom)] = now
            self.recorder.write(f"book_{zoom}", {"coin": coin, "time": t, "levels": data["levels"]}, now)
        m.book[zoom] = {"ts": t, **{side: [[float(l["px"]), round(float(l["px"]) * float(l["sz"]), 2), l["n"]]
                                           for l in lv] for side, lv in zip(("bids", "asks"), data["levels"])}}
        events = tr.on_book(data["levels"][0], data["levels"][1], t)
        if events:
            self._on_wall_events(coin, zoom, events)

    def _on_ctx(self, coin: str, ctx: dict, now: int) -> None:
        m = self.markets.get(coin)
        if m is None:
            return
        prev_mark = m.mark
        mark, oracle = float(ctx["markPx"]), float(ctx["oraclePx"])
        if m.oracle is None or oracle != m.oracle:
            m.oracle_changed_ts = now
        m.mark, m.oracle = mark, oracle
        m.premium_bps = (mark - oracle) / oracle * 1e4 if oracle else None
        m.funding_h = float(ctx["funding"])
        m.oi_usd = float(ctx["openInterest"]) * mark
        m.vol24h_usd = float(ctx.get("dayNtlVlm") or 0)
        m.ctx_ts = now
        ring = self._oi[coin]
        ring.append((now, m.oi_usd))
        while ring and now - ring[0][0] > OI_WINDOW_MS:
            ring.popleft()
        oldest = ring[0][1]
        m.oi_chg_15m_pct = (m.oi_usd - oldest) / oldest * 100 if oldest else None
        self.liqmap.set_reference(coin, mark)
        self.engine.set_width(coin, self.liqmap.width(coin))
        # Liquidation rules at most once a second per market: ctx pushes arrive several
        # times a second and the map grows with every wallet discovered.
        if coin in self.liq_coins and now - self._liq_checked.get(coin, -10**12) >= 1000:
            self._liq_checked[coin] = now
            buckets = self.liqmap.buckets(coin, mark)
            self._alerts(self.engine.on_liq(coin, self._liq_prev_mark.get(coin, prev_mark), mark, buckets))
            self._liq_prev_mark[coin] = mark

    def _on_wall_events(self, coin: str, zoom: str, events: list[WallEvent]) -> None:
        m = self.markets[coin]
        if zoom in self.cfg.alert_zooms:
            for e in events:
                if e.kind == "moved":
                    continue
                m.recent_events.insert(0, {"ts": e.ts, "kind": f"wall_{e.kind}", "zoom": zoom, "side": e.wall.side,
                                           "px": e.wall.px, "usd": e.wall.peak_usd if e.kind != "appeared" else e.wall.usd,
                                           "dist_bps": e.dist_bps})
            del m.recent_events[RECENT_EVENTS:]
        if coin in self.alert_coins:
            self._alerts(self.engine.on_wall_events(events, m.mark or 0.0))

    def _alerts(self, alerts: list[Alert]) -> None:
        for a in alerts:
            self.recorder.write("alerts", asdict(a), a.ts)
            if a.suppressed is None:
                self.sender.submit(a)
            if a.kind.startswith("liq_") and a.coin in self.markets:
                m = self.markets[a.coin]
                m.recent_events.insert(0, {"ts": a.ts, "kind": a.kind, "text": a.text.split("\n")[0]})
                del m.recent_events[RECENT_EVENTS:]

    # -- positions ------------------------------------------------------------------
    async def positions_tick(self) -> int:
        lim = self.info.limiter
        cap = lim.pool_caps.get("positions", lim.cap_per_min)
        per_user = WEIGHTS["clearinghouseState"] * len(self.dexes)
        limit = (cap - lim.used_last_minute("positions")) // per_user
        if limit <= 0 or lim.in_backoff():
            return 0
        polled = 0
        coins = set(self.liq_coins)
        for user in self.wallets.due(self.now_ms(), limit):
            positions = []
            for dex in self.dexes:
                resp = await asyncio.to_thread(self.info.clearinghouse_state, user, dex)
                if resp is None:
                    return polled  # refused or failed: try again next tick
                positions += parse_clearinghouse(user, resp, coins, self.now_ms())
            now = self.now_ms()
            self.recorder.write("positions", {"user": user, "positions": [asdict(p) for p in positions]}, now)
            self.liqmap.set_positions(user, positions)
            dists = [abs(p.liq_px - self.markets[p.coin].mark) / self.markets[p.coin].mark * 1e4
                     for p in positions if p.liq_px is not None and self.markets[p.coin].mark]
            self.wallets.record_poll(user, now, sum(p.notional_usd for p in positions),
                                     min(dists) if dists else None)
            polled += 1
        return polled

    async def book_fallback_tick(self) -> int:
        """REST-poll only the books the feed is not refreshing: none received for stale_s (longer
        than a resnap cycle, so a quiet market is not polled), or 2 x fallback_poll_s when that
        zoom's socket is down. Each book at most once per 2 x fallback_poll_s."""
        now = self.now_ms()
        every_ms = 2 * self.cfg.book_poll_s * 1000
        jobs = []
        for c in self.coins:
            for z in self.cfg.zooms:
                limit_s = self.cfg.book_stale_s if self.zoom_ws_up.get(z) else 2 * self.cfg.book_poll_s
                rx = self.book_rx.get((c, z))
                if rx is not None and now - rx <= limit_s * 1000:
                    continue
                if now - self._fallback_at.get((c, z), -10 ** 15) < every_ms:
                    continue
                jobs.append((c, z))
        if not jobs:
            return 0
        results = await asyncio.gather(*(asyncio.to_thread(self.info.l2_book, c, self.cfg.zooms[z]) for c, z in jobs))
        done = 0
        for (c, z), resp in zip(jobs, results):
            if isinstance(resp, dict) and resp.get("levels"):
                self._fallback_at[(c, z)] = now
                self.handle_message({"channel": "l2Book", "data": resp}, z)
                done += 1
        self.stats.book_feed["fallback_polls"] += done
        return done

    async def book_fallback_loop(self) -> None:
        while True:
            try:
                if not self.info.limiter.in_backoff():
                    await self.book_fallback_tick()
            except Exception as exc:
                log(f"book fallback: {type(exc).__name__}: {str(exc)[:120]}")
            await asyncio.sleep(self.cfg.book_poll_s)

    async def book_check_tick(self, coin: str, zoom: str) -> str:
        """Compare one REST book with the rebuilt book at the same block time.
        ok | mismatch (forces a resnapshot of that book) | unseen (time not in feed history) | skipped."""
        resp = await asyncio.to_thread(self.info.l2_book, coin, self.cfg.zooms[zoom])
        if not isinstance(resp, dict) or not resp.get("levels"):
            return "skipped"
        await asyncio.sleep(self.check_wait_s)
        got = self.book_hist.get((coin, zoom), {}).get(int(resp["time"]))
        if got is None:
            self.stats.book_feed["checks_unseen"] += 1
            return "unseen"
        if got == level_key(resp["levels"]):
            self.stats.book_feed["checks_ok"] += 1
            return "ok"
        self.stats.book_feed["checks_mismatch"] += 1
        self.resnap_due[zoom].add(coin)
        log(f"book check: {coin} {zoom} differs from REST at {resp['time']}, resnapshotting")
        return "mismatch"

    async def book_check_loop(self) -> None:
        keys = [(c, z) for z in self.cfg.zooms for c in self.coins]
        i = 0
        while True:
            await asyncio.sleep(self.cfg.book_check_s)
            try:
                if not self.info.limiter.in_backoff():
                    await self.book_check_tick(*keys[i % len(keys)])
            except Exception as exc:
                log(f"book check: {type(exc).__name__}: {str(exc)[:120]}")
            i += 1

    async def vest_tick(self) -> None:
        """Sample Vest's price and HL's mark together and update each mapped market's factor.
        A failed or rejected sample keeps the last good one; its ts ages and the page decides."""
        if self.vest is None:
            return
        quotes = await asyncio.to_thread(self.vest.fetch)
        self.stats.vest_errors = self.vest.count_errors
        if quotes is None:
            return
        now = self.now_ms()
        for coin, q in quotes.items():
            m = self.markets.get(coin)
            if m is not None:
                m.vest = apply_quote(m.vest, q, m.mark, now, self.cfg.vest.max_basis_bps)

    async def vest_loop(self) -> None:
        while True:
            try:
                await self.vest_tick()
            except Exception as exc:
                log(f"vest: {type(exc).__name__}: {str(exc)[:120]}")
            await asyncio.sleep(self.cfg.vest.refresh_s)

    # -- state ----------------------------------------------------------------------
    def tick_state(self) -> dict:
        now = self.now_ms()
        for coin, m in self.markets.items():
            for z in self.cfg.zooms:
                tr = self.trackers[(coin, z)]
                m.walls[z] = [dict(asdict(w), dist_bps=tr.dist_bps(w.px)) for w in tr.walls()]
            if m.mark and coin in self.liq_coins:
                cov = self.liqmap.coverage(coin, m.oi_usd or 0.0)
                m.liq = {"buckets": [asdict(b) for b in self.liqmap.buckets(coin, m.mark)],
                         "coverage": asdict(cov), "ts": cov.oldest_position_ts}
            else:
                m.liq = {"buckets": [], "coverage": None, "ts": None}
        self.stats.weight_used_1m = self.info.limiter.used_last_minute()
        self.stats.count_429 = self.info.limiter.count_429
        return build_state(now, self.markets, self.stats)

    def tick_liq(self) -> dict:
        """liq.json for the Liquidations page: known positions within +/-50 % of mark per market;
        the page groups them. Positions further away (or never liquidated on price) are summed."""
        out = {}
        for coin, m in self.markets.items():
            if coin not in self.liq_coins:
                continue
            rows, beyond = self.liqmap.rows(coin, m.mark or 0.0, max_frac=LIQ_ROWS_MAX_FRAC)
            cov = self.liqmap.coverage(coin, m.oi_usd or 0.0)
            out[coin] = {"mark": m.mark, "oi_usd": m.oi_usd, "beyond_usd": beyond, "display": m.display,
                         "vest": m.vest,   # same Vest view factor as state.json, for the Liquidations page
                         "coverage": {"pct": cov.pct, "positions": self.liqmap.position_count(coin),
                                      "wallets": cov.wallets_positioned},
                         "positions": rows}
        return {"schema_version": 1, "generated_at": self.now_ms(), "version": __version__, "markets": out}

    def record_liqmap(self) -> None:
        """Once a minute: liquidation value per 0.25 % bucket over +/-20 %, for a later
        'how levels built up and got swept' view."""
        now = self.now_ms()
        for coin, m in self.markets.items():
            if m.mark and coin in self.liq_coins:
                self.recorder.write("liqmap", {"coin": coin, "mark": m.mark, "bucket_bps": LIQMAP_BUCKET_BPS,
                                               "buckets": self.liqmap.heat(coin, m.mark, LIQMAP_BUCKET_BPS,
                                                                           LIQMAP_RANGE_BPS)}, now)

    # -- loops ----------------------------------------------------------------------
    async def ws_loop(self, name: str, subs: list[dict], zoom: str | None) -> None:
        backoff = self.backoff_base_s
        while True:
            try:
                async with self.ws_connect(self.cfg.ws_url, ping_interval=None, max_size=2 ** 22) as ws:
                    for s in subs:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": s}))
                    last_rx = last_ping = last_resnap = time.monotonic()
                    if zoom is not None:
                        self.zoom_ws_up[zoom] = True
                    wait_s = min(self.ping_s, self.silence_s, 1.0 if zoom is not None else self.ping_s)
                    while True:
                        if zoom is not None:
                            # Re-subscribe = fresh snapshot (exact order counts; heals any drift).
                            due = self.resnap_due[zoom]
                            if time.monotonic() - last_resnap >= self.resnap_s:
                                redo, last_resnap = list(subs), time.monotonic()
                            else:
                                redo = [s for s in subs if s.get("c") in due]
                            due.clear()
                            for s in redo:
                                await ws.send(json.dumps({"method": "unsubscribe", "subscription": s}))
                                await ws.send(json.dumps({"method": "subscribe", "subscription": s}))
                                self.stats.book_feed["resnaps"] += 1
                        # Ping on a timer, not only after traffic: a quiet book (closed
                        # market) is healthy as long as Hyperliquid answers the ping.
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=wait_s)
                        except asyncio.TimeoutError:
                            raw = None
                        now_m = time.monotonic()
                        if raw is not None:
                            last_rx = now_m
                            backoff = self.backoff_base_s
                            msg = json.loads(raw)
                            if msg.get("channel") not in ("subscriptionResponse", "pong"):
                                self.handle_message(msg, zoom=zoom)
                        if now_m - last_rx > self.silence_s:
                            raise asyncio.TimeoutError
                        if now_m - last_ping >= self.ping_s:
                            await ws.send(json.dumps({"method": "ping"}))
                            last_ping = now_m
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                log(f"ws {name}: silent for {self.silence_s:.0f}s, reconnecting")
            except Exception as exc:
                log(f"ws {name}: {type(exc).__name__}: {str(exc)[:120]}, reconnecting")
            if zoom is not None:
                self.zoom_ws_up[zoom] = False      # the fallback REST-polls this zoom until it is back
            self.stats.ws_reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def positions_loop(self) -> None:
        while True:
            try:
                await self.positions_tick()
            except Exception as exc:
                log(f"positions: {type(exc).__name__}: {str(exc)[:120]}")
            await asyncio.sleep(1.0)

    async def flush_loop(self) -> None:
        """Write buffered raw records every 5 s on a worker thread, off the event loop."""
        while True:
            await asyncio.sleep(5.0)
            try:
                await asyncio.to_thread(self.recorder.flush_buffer, self.recorder.take_buffer())
            except Exception as exc:
                log(f"recorder: {type(exc).__name__}: {str(exc)[:120]}")

    async def state_loop(self) -> None:
        n = 0
        while True:
            try:
                write_state_atomic(self.cfg.state_path, self.tick_state())
            except Exception as exc:
                log(f"state: {type(exc).__name__}: {str(exc)[:120]}")
            if n % LIQ_EVERY_TICKS == 0:
                try:
                    self.refresh_schedule_stats()
                except Exception as exc:
                    log(f"schedule stats: {type(exc).__name__}: {str(exc)[:120]}")
            if n % LIQ_EVERY_TICKS == 0:   # ~60 KB, every 10 s is plenty for liquidation levels
                try:                       # own guard: a state failure must not also starve liq.json
                    write_state_atomic(self.liq_path, self.tick_liq())
                except Exception as exc:
                    log(f"liq: {type(exc).__name__}: {str(exc)[:120]}")
            n += 1
            await asyncio.sleep(1.0)

    async def slow_loop(self) -> None:
        """Once a minute: disk check, REST cross-check of ctx, collector stats record."""
        while True:
            try:
                level = self.recorder.check_disk()
                self.stats.recorder = level
                if level in ("warn", "stop"):
                    a = self.engine.disk_alert(self.recorder.disk_fraction())
                    if a:
                        self._alerts([a])
                for dex in self.ctx_dexes:
                    resp = await asyncio.to_thread(self.info.meta_and_ctxs, dex)
                    if resp:
                        self._rest_ctx_fallback(resp)
                self.recorder.write("collector", asdict(self.stats), self.now_ms())
                self.record_liqmap()
            except Exception as exc:
                log(f"slow: {type(exc).__name__}: {str(exc)[:120]}")
            await asyncio.sleep(60.0)

    def _rest_ctx_fallback(self, resp) -> None:
        meta, ctxs = resp
        now = self.now_ms()
        for a, ctx in zip(meta["universe"], ctxs):
            m = self.markets.get(a["name"])
            if m is not None and (m.ctx_ts is None or now - m.ctx_ts > 60_000):
                self._on_ctx(a["name"], ctx, now)  # WS ctx is stale: keep mark/OI alive from REST

    def refresh_schedule_stats(self) -> None:
        self.stats.wallet_schedule = self.wallets.schedule_stats(self.now_ms())

    def startup(self) -> None:
        """The liquidation map is rebuilt from polls: re-poll every known wallet now
        (the scheduler still spends only the positions budget per minute)."""
        n = self.wallets.reset_due(self.now_ms())
        log(f"collector: {n} known wallets re-queued to rebuild the liquidation map")

    async def run(self) -> None:
        self.startup()
        log(f"collector: {len(self.coins)} markets, zooms {list(self.cfg.zooms)}, "
            f"{self.wallets.count()} wallets known, cap {self.info.limiter.cap_per_min}/min")
        tasks = [self.ws_loop("main", self.main_subscriptions(), None)]
        tasks += [self.ws_loop(f"book-{z}", self.zoom_subscriptions(z), z) for z in self.cfg.zooms]
        if self.vest is not None:
            tasks.append(self.vest_loop())
        tasks += [self.positions_loop(), self.book_fallback_loop(), self.book_check_loop(), self.state_loop(), self.slow_loop(), self.flush_loop()]
        try:
            await asyncio.gather(*tasks)
        finally:
            self.recorder.flush()


def main() -> None:
    import websockets
    from .notify import AsyncSender, Notifier
    from .wallets import WalletBook

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--require-sentinel", dest="require_sentinel", action="store_true", default=None,
                    help="refuse to record unless data_dir holds the .hodata sentinel (overrides the config)")
    ap.add_argument("--no-require-sentinel", dest="require_sentinel", action="store_false",
                    help="record even without the sentinel (the default for local and Docker runs)")
    ap.add_argument("--serve", type=int, default=None, metavar="PORT",
                    help="also serve the read-only API and the static page on this port")
    ap.add_argument("--bind", default="0.0.0.0", help="bind address for --serve (default 0.0.0.0)")
    ap.add_argument("--static", default=None, metavar="DIR",
                    help="directory holding index.html / liquidations.html, served next to the API")
    args = ap.parse_args()
    cfg = load_config(args.config)
    require_sentinel = cfg.require_sentinel if args.require_sentinel is None else args.require_sentinel
    try:
        recorder = Recorder(cfg.data_dir, require_sentinel=require_sentinel,
                            warn=cfg.disk_warn, stop=cfg.disk_stop, auto_flush=False)
    except DataDirNotMounted as exc:
        print(f"collector: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)
    os.makedirs(os.path.dirname(cfg.state_db) or ".", exist_ok=True)

    if args.serve:
        from .server import make_server
        srv = make_server(args.bind, args.serve, cfg.state_path, args.static)
        threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
        where = f"http://{args.bind}:{args.serve}"
        log(f"serving {where}/api/state" + (f" and {where}/" if args.static else ""))
    limiter = WeightLimiter(cfg.weight_cap_per_min, pool_caps={"positions": cfg.positions_weight_per_min,
                                                                "book": cfg.book_weight_per_min})
    info = InfoClient(cfg.api_url, limiter)
    sender = AsyncSender(Notifier(cfg.token_file, cfg.chat_file, log=log))
    vest = (VestTicker(cfg.vest.url, cfg.vest.pairs, timeout=cfg.vest.timeout_s)
            if cfg.vest.enabled and cfg.vest.pairs else None)
    c = Collector(cfg, ws_connect=websockets.connect, info=info, recorder=recorder, sender=sender,
                  wallets=WalletBook(cfg.state_db), vest=vest)
    try:
        asyncio.run(c.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
