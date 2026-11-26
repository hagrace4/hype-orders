"""Read-only client for Hyperliquid's `info` endpoint, behind the weight limiter.

Every method returns the parsed JSON, or None when the request was not sent (limiter
refused, backoff) or failed. Callers treat None as "try again on a later tick".
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .ratelimit import WeightLimiter

# Documented weights (docs: for-developers/api/rate-limits-and-user-limits, 2026-11-22).
WEIGHTS = {"l2Book": 2, "clearinghouseState": 2, "metaAndAssetCtxs": 20}

BACKOFF_429_S = 60.0
BACKOFF_429_MAX_S = 300.0
BACKOFF_ERROR_S = 5.0


class InfoClient:
    def __init__(self, api_url: str, limiter: WeightLimiter, opener=urllib.request.urlopen,
                 timeout: float = 15.0):
        self.api_url = api_url
        self.limiter = limiter
        self.opener = opener
        self.timeout = timeout
        self._consecutive_429 = 0
        self.count_errors = 0

    def post(self, payload: dict, weight: int, pool: str = "default"):
        if not self.limiter.try_acquire(weight, pool):
            return None
        req = urllib.request.Request(self.api_url, json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with self.opener(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                self._consecutive_429 += 1
                self.limiter.count_429 += 1
                wait = min(BACKOFF_429_S * 2 ** (self._consecutive_429 - 1), BACKOFF_429_MAX_S)
                self.limiter.backoff(wait)
            else:
                self.count_errors += 1
                self.limiter.backoff(BACKOFF_ERROR_S)
            return None
        except (urllib.error.URLError, TimeoutError, OSError):
            self.count_errors += 1
            self.limiter.backoff(BACKOFF_ERROR_S)
            return None
        self._consecutive_429 = 0
        try:
            return json.loads(body)
        except ValueError:
            self.count_errors += 1
            return None

    def clearinghouse_state(self, user: str, dex: str):
        return self.post({"type": "clearinghouseState", "user": user, "dex": dex},
                         WEIGHTS["clearinghouseState"], pool="positions")

    def meta_and_ctxs(self, dex: str):
        return self.post({"type": "metaAndAssetCtxs", "dex": dex}, WEIGHTS["metaAndAssetCtxs"])

    def l2_book(self, coin: str, n_sig_figs: int | None):
        payload: dict = {"type": "l2Book", "coin": coin}
        if n_sig_figs is not None:
            payload["nSigFigs"] = n_sig_figs
        return self.post(payload, WEIGHTS["l2Book"], pool="book")
