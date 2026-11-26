"""One sliding-window weight limiter for every REST call this process makes.

Hyperliquid allows 1200 weight/min per IP; the tracker caps itself lower (config) so a
future tool on the same egress keeps headroom. A 429 puts the whole limiter into
backoff: nothing is sent until it expires, so a refusal can never become a retry storm.
REST calls run on worker threads (asyncio.to_thread) while the event loop reads the totals,
so every method holds one lock: check-and-append is atomic and reads never see a moving deque.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable

WINDOW_S = 60.0


class WeightLimiter:
    def __init__(self, cap_per_min: int, clock: Callable[[], float] = time.monotonic,
                 pool_caps: dict[str, int] | None = None):
        self.cap_per_min = cap_per_min
        self.clock = clock
        self.pool_caps = dict(pool_caps or {})
        self._events: deque[tuple[float, int, str]] = deque()
        self.backoff_until = 0.0
        self.count_429 = 0
        self._lock = threading.Lock()

    def _purge(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= WINDOW_S:
            self._events.popleft()

    def _used(self, pool: str | None) -> int:
        return sum(w for _, w, p in self._events if pool is None or p == pool)

    def used_last_minute(self, pool: str | None = None) -> int:
        with self._lock:
            self._purge(self.clock())
            return self._used(pool)

    def try_acquire(self, weight: int, pool: str = "default") -> bool:
        with self._lock:
            now = self.clock()
            if now < self.backoff_until:
                return False
            self._purge(now)
            if self._used(None) + weight > self.cap_per_min:
                return False
            cap = self.pool_caps.get(pool)
            if cap is not None and self._used(pool) + weight > cap:
                return False
            self._events.append((now, weight, pool))
            return True

    def backoff(self, seconds: float) -> None:
        with self._lock:
            self.backoff_until = max(self.backoff_until, self.clock() + seconds)

    def in_backoff(self) -> bool:
        return self.clock() < self.backoff_until
