"""Vest's public ticker (read-only, no auth) for the panel's Vest view.

One GET returns every symbol. The page cannot call it (no CORS), so the collector samples Vest's
price for each mapped market together with Hyperliquid's mark and publishes the factor
`Vest markPrice / HL markPx` ("same distance from price": the converted HL mark equals Vest's
price, and a level N bps from HL's price shows N bps from Vest's).

Traps (from the 2026-11-23 handoff): the NQ market is NDX-USD-PERP (there is no NQ-USD-PERP, and
the endpoint ignores ?symbol=, so a wrong name fails silently); never use marginMarkPrice.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class VestTicker:
    def __init__(self, url: str, pairs: dict[str, str], opener=urllib.request.urlopen, timeout: float = 8.0):
        self.url, self.pairs, self.opener, self.timeout = url, dict(pairs), opener, timeout
        self.count_errors = 0

    def fetch(self) -> dict[str, dict] | None:
        """{coin: {symbol, mark_px, index_px, funding_h, status}} for mapped symbols present in
        the response; None (and count_errors += 1) when the request or the body fails."""
        req = urllib.request.Request(self.url, headers={"Cache-Control": "no-cache", "Accept": "application/json"})
        try:
            with self.opener(req, timeout=self.timeout) as resp:
                doc = json.loads(resp.read())
            by_symbol = {t["symbol"]: t for t in doc["tickers"]}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError):
            self.count_errors += 1
            return None
        out = {}
        for coin, symbol in self.pairs.items():
            t = by_symbol.get(symbol)
            if t is None:
                continue          # absent: omit this market, never borrow another symbol's price
            try:
                out[coin] = {"symbol": symbol, "mark_px": float(t["markPrice"]), "index_px": float(t["indexPrice"]),
                             "funding_h": float(t.get("oneHrFundingRate") or 0.0), "status": str(t.get("status", ""))}
            except (KeyError, TypeError, ValueError):
                continue
        return out


def apply_quote(prev: dict | None, quote: dict, hl_mark: float | None, ts: int, max_basis_bps: float) -> dict | None:
    """New vest block for a market, or `prev` unchanged when the sample is unusable (no HL mark,
    non-positive price, or a basis beyond max_basis_bps)."""
    vest_px = quote.get("mark_px") or 0.0
    if not hl_mark or hl_mark <= 0 or vest_px <= 0:
        return prev
    factor = vest_px / hl_mark
    basis_bps = (factor - 1) * 1e4
    if abs(basis_bps) > max_basis_bps:
        return prev
    return {**quote, "factor": factor, "basis_bps": round(basis_bps, 3), "ref_mark": hl_mark, "ts": ts}
