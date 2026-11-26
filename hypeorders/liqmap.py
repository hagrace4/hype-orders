"""Liquidation map: real positions -> notional to be liquidated per price bucket.

Built only from wallets we have seen trade and then polled, so it is never complete;
`coverage()` says how much of the market's open interest it actually represents.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class Position:
    user: str
    coin: str
    szi: float              # signed size: > 0 long, < 0 short
    notional_usd: float     # abs position value
    liq_px: float | None
    leverage: float
    ts: int                 # ms, when we polled it


@dataclass(frozen=True)
class Bucket:
    px: float
    long_usd: float
    short_usd: float
    wallets: int
    dist_bps: float


@dataclass(frozen=True)
class Coverage:
    known_usd: float
    oi_usd: float
    pct: float
    wallets_known: int
    wallets_positioned: int
    oldest_position_ts: int | None


def _f(v) -> float | None:
    return None if v is None else float(v)


def parse_clearinghouse(user: str, resp: dict, coins: set[str], ts: int) -> list[Position]:
    out = []
    for ap in (resp or {}).get("assetPositions", []) or []:
        p = ap.get("position") or {}
        if p.get("coin") not in coins:
            continue
        lev = p.get("leverage") or {}
        out.append(Position(user=user, coin=p["coin"], szi=float(p["szi"]),
                            notional_usd=abs(float(p["positionValue"])), liq_px=_f(p.get("liquidationPx")),
                            leverage=float(lev.get("value", 0)) if isinstance(lev, dict) else float(lev),
                            ts=ts))
    return out


def nice_width(raw: float) -> float:
    """Round to the nearest 1/2/5 x 10^k on a log scale."""
    k = math.floor(math.log10(raw))
    candidates = [m * 10.0 ** e for e in (k - 1, k, k + 1) for m in (1, 2, 5)]
    best = min(candidates, key=lambda c: abs(math.log10(c) - math.log10(raw)))
    return float(f"{best:.10g}")


class LiqMap:
    def __init__(self, bucket_bps: float, range_bps: float):
        self.bucket_bps = bucket_bps
        self.range_bps = range_bps
        self._width: dict[str, float] = {}
        self._by_coin: dict[str, dict[str, list[Position]]] = {}
        self._users: set[str] = set()

    def set_reference(self, coin: str, px: float) -> None:
        if coin not in self._width and px > 0:
            self._width[coin] = nice_width(px * self.bucket_bps / 1e4)

    def width(self, coin: str) -> float:
        return self._width[coin]

    def set_positions(self, user: str, positions: Iterable[Position]) -> None:
        self._users.add(user)
        for per_user in self._by_coin.values():
            per_user.pop(user, None)
        for p in positions:
            self._by_coin.setdefault(p.coin, {}).setdefault(user, []).append(p)

    def _positions(self, coin: str) -> list[Position]:
        return [p for ps in self._by_coin.get(coin, {}).values() for p in ps]

    def buckets(self, coin: str, mark: float) -> list[Bucket]:
        width = self._width.get(coin)
        if not width or not mark:
            return []
        acc: dict[float, list] = {}
        for p in self._positions(coin):
            if p.liq_px is None or abs(p.liq_px - mark) / mark * 1e4 > self.range_bps:
                continue
            key = float(f"{round(p.liq_px / width) * width:.10g}")
            slot = acc.setdefault(key, [0.0, 0.0, set()])
            slot[0 if p.szi > 0 else 1] += p.notional_usd
            slot[2].add(p.user)
        return [Bucket(px=k, long_usd=v[0], short_usd=v[1], wallets=len(v[2]),
                       dist_bps=(k - mark) / mark * 1e4) for k, v in sorted(acc.items())]

    def position_count(self, coin: str) -> int:
        return len(self._positions(coin))

    def rows(self, coin: str, mark: float, max_frac: float = 0.5) -> tuple[list[list], float]:
        """Known positions whose liquidation price is within max_frac of mark, as compact rows
        [liq_px, side (+1 long / -1 short), notional_usd, leverage, wallet_idx, polled_ts];
        wallet_idx indexes the sorted wallets of this call. Second value: notional that
        liquidates further away, or never on price (liq_px None)."""
        if not mark:
            return [], 0.0
        ps = sorted(self._positions(coin), key=lambda p: (p.user, p.liq_px or 0.0))
        idx = {u: i for i, u in enumerate(sorted({p.user for p in ps}))}
        rows, beyond = [], 0.0
        for p in ps:
            if p.liq_px is None or abs(p.liq_px - mark) / mark > max_frac:
                beyond += p.notional_usd
                continue
            rows.append([p.liq_px, 1 if p.szi > 0 else -1, p.notional_usd, p.leverage, idx[p.user], p.ts])
        return rows, beyond

    def heat(self, coin: str, mark: float, bucket_bps: float = 25, range_bps: float = 2000) -> list[list]:
        """History snapshot: [px, long_usd, short_usd] per bucket of bucket_bps (of mark) within range_bps."""
        if not mark:
            return []
        width = mark * bucket_bps / 1e4
        acc: dict[float, list] = {}
        for p in self._positions(coin):
            if p.liq_px is None or abs(p.liq_px - mark) / mark * 1e4 > range_bps:
                continue
            key = float(f"{round(p.liq_px / width) * width:.10g}")
            slot = acc.setdefault(key, [0.0, 0.0])
            slot[0 if p.szi > 0 else 1] += p.notional_usd
        return [[k, v[0], v[1]] for k, v in sorted(acc.items())]

    def coverage(self, coin: str, oi_usd: float) -> Coverage:
        ps = self._positions(coin)
        known = sum(p.notional_usd for p in ps)
        return Coverage(known_usd=known, oi_usd=oi_usd,
                        pct=min(known / oi_usd, 1.0) if oi_usd > 0 else 0.0,
                        wallets_known=len(self._users),
                        wallets_positioned=len({p.user for p in ps}),
                        oldest_position_ts=min((p.ts for p in ps), default=None))
