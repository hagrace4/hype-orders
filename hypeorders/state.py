"""The state.json contract the API and the page read. Producer timestamps only."""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field

from .version import __version__

SCHEMA_VERSION = 1


@dataclass
class MarketState:
    coin: str
    mark: float | None = None
    oracle: float | None = None
    premium_bps: float | None = None
    funding_h: float | None = None
    oi_usd: float | None = None
    oi_chg_15m_pct: float | None = None
    vol24h_usd: float | None = None
    ctx_ts: int | None = None
    oracle_changed_ts: int | None = None
    book_ts: dict = field(default_factory=dict)
    book: dict = field(default_factory=dict)
    vest: dict | None = None   # Vest view: {symbol, mark_px, index_px, funding_h, status, factor, basis_bps, ref_mark, ts}      # zoom -> {ts, bids, asks: [[px, usd, orders]]} for the ladder
    walls: dict = field(default_factory=dict)
    liq: dict = field(default_factory=lambda: {"buckets": [], "coverage": None, "ts": None})
    recent_events: list = field(default_factory=list)
    display: dict = field(default_factory=dict)   # panel thresholds from config (tiers_usd, liq_show_usd)


@dataclass
class CollectorStats:
    started_at: int
    version: str = __version__
    zooms: dict = field(default_factory=dict)   # zoom name -> l2Book nSigFigs (None = full precision)
    last_ws_msg_ts: int | None = None
    ws_reconnects: int = 0
    weight_used_1m: int = 0
    count_429: int = 0
    wallets_known: int = 0
    recorder: str = "ok"
    vest_errors: int = 0
    # l2 book feed counters (v0.6.0): snapshots/diffs applied, re-subscriptions, REST spot-checks
    # (ok / mismatch / unseen = REST block time not in recent feed history), REST fallback polls
    book_feed: dict = field(default_factory=lambda: {k: 0 for k in (
        "snapshots", "diffs", "resnaps", "checks_ok", "checks_mismatch", "checks_unseen", "fallback_polls")})
    # wallet poll schedule (v0.8.0): overdue wallets per priority (0 = big and near liquidation),
    # oldest check among near-liquidation wallets, wallets re-queued because they traded again
    wallet_schedule: dict = field(default_factory=dict)


def build_state(now_ms: int, markets: dict[str, MarketState], collector: CollectorStats) -> dict:
    return {"schema_version": SCHEMA_VERSION, "generated_at": now_ms, "collector": asdict(collector),
            "markets": {coin: asdict(m) for coin, m in markets.items()}}


def write_state_atomic(path: str, state: dict) -> None:
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=d)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
