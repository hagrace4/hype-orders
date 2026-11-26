"""Alert rules. Turn wall events and liquidation buckets into Alerts, with cooldown and
quiet hours applied. Suppressed alerts are still returned (the recorder logs them);
`deliverable()` is what goes to Telegram.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from .config import Config
from .liqmap import Bucket
from .walls import WallEvent

WALL_KINDS = {"appeared": "wall_appeared", "eaten": "wall_eaten", "pulled": "wall_pulled"}


@dataclass(frozen=True)
class Alert:
    kind: str            # wall_appeared | wall_eaten | wall_pulled | liq_near | liq_crossed | disk_warn
    coin: str
    key: str
    text: str
    ts: int
    suppressed: str | None   # None | "quiet" | "cooldown"


def fmt_usd(v: float) -> str:
    v = abs(v)
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}k"
    return f"${v:.0f}"


def fmt_age(ms: int) -> str:
    s = max(int(ms / 1000), 0)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def fmt_px(px: float) -> str:
    return f"{px:.10g}"


def short(coin: str) -> str:
    return coin.split(":", 1)[-1]


class AlertEngine:
    def __init__(self, cfg: Config, clock: Callable[[], int]):
        self.cfg = cfg
        self.clock = clock
        self._width: dict[str, float] = {}
        self._last: dict[str, int] = {}
        self._disk_days: set[str] = set()

    def set_width(self, coin: str, width: float) -> None:
        self._width[coin] = width

    # -- gating ---------------------------------------------------------------------
    def _is_quiet(self, ms: int) -> bool:
        local = datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(self.cfg.tz).time()
        start, end = self.cfg.quiet_start, self.cfg.quiet_end
        if start <= end:
            return start <= local < end
        return local >= start or local < end   # window wraps midnight

    def _make(self, kind: str, coin: str, px: float, text: str) -> Alert:
        now = self.clock()
        width = self._width.get(coin) or px or 1.0
        key = f"{kind}:{coin}:{round(px / width)}"
        suppressed = None
        last = self._last.get(key)
        if last is not None and now - last < self.cfg.cooldown_s * 1000:
            suppressed = "cooldown"
        elif self._is_quiet(now):
            suppressed = "quiet"
        else:
            self._last[key] = now
        return Alert(kind=kind, coin=coin, key=key, text=text, ts=now, suppressed=suppressed)

    @staticmethod
    def deliverable(alerts: list[Alert]) -> list[Alert]:
        return [a for a in alerts if a.suppressed is None]

    # -- rules ----------------------------------------------------------------------
    def on_wall_events(self, events: list[WallEvent], mark: float) -> list[Alert]:
        out = []
        for e in events:
            kind = WALL_KINDS.get(e.kind)
            if kind is None or e.zoom not in self.cfg.alert_zooms:
                continue
            if abs(e.dist_bps) > self.cfg.wall_alert_bps:
                continue
            w = e.wall
            verb = {"wall_appeared": "wall appeared", "wall_eaten": "wall EATEN",
                    "wall_pulled": "wall PULLED"}[kind]
            text = (f"{short(e.coin)} {w.side} {verb} {fmt_px(w.px)} ({e.dist_bps:+.1f} bps) "
                    f"{fmt_usd(w.usd if kind == 'wall_appeared' else w.peak_usd)} · {w.orders} ord · "
                    f"held {fmt_age(e.ts - w.first_seen)}\n{self.cfg.panel_url}")
            out.append(self._make(kind, e.coin, w.px, text))
        return out

    def on_liq(self, coin: str, prev_mark: float | None, mark: float, buckets: list[Bucket]) -> list[Alert]:
        threshold = self.cfg.market(coin).liq_alert_usd
        out = []
        for b in buckets:
            total = b.long_usd + b.short_usd
            if total < threshold:
                continue
            side = "longs" if b.long_usd >= b.short_usd else "shorts"
            crossed = (prev_mark is not None and prev_mark != mark
                       and min(prev_mark, mark) <= b.px <= max(prev_mark, mark))
            if crossed:
                kind, verb = "liq_crossed", "liq level CROSSED"
            elif abs(b.dist_bps) <= self.cfg.liq_alert_bps:
                kind, verb = "liq_near", "liq cluster near"
            else:
                continue
            text = (f"{short(coin)} {verb}: {side} {fmt_usd(total)} at {fmt_px(b.px)} "
                    f"({b.dist_bps:+.1f} bps) · {b.wallets} wallets\n{self.cfg.panel_url}")
            out.append(self._make(kind, coin, b.px, text))
        return out

    def disk_alert(self, fraction: float) -> Alert | None:
        """Ops alert: once per UTC day, never held back by quiet hours."""
        now = self.clock()
        day = datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%Y-%m-%d")
        if day in self._disk_days:
            return None
        self._disk_days.add(day)
        text = (f"hype-orders data disk {fraction:.0%} full (warn at {self.cfg.disk_warn:.0%}, "
                f"recorder pauses at {self.cfg.disk_stop:.0%})\n{self.cfg.panel_url}")
        return Alert(kind="disk_warn", coin="-", key=f"disk_warn:{day}", text=text, ts=now, suppressed=None)
