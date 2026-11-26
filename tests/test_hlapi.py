import io
import json
import unittest
import urllib.error

from hypeorders.hlapi import WEIGHTS, InfoClient
from hypeorders.ratelimit import WeightLimiter

URL = "https://api.hyperliquid.xyz/info"


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Records every request; replies with `replies` in order (an Exception is raised)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, req, timeout=None):
        self.calls.append(json.loads(req.data))
        reply = self.replies.pop(0) if self.replies else {"ok": True}
        if isinstance(reply, Exception):
            raise reply
        return FakeResponse(json.dumps(reply).encode())


def http_error(code):
    return urllib.error.HTTPError("https://api.hyperliquid.xyz/info", code, "x", {}, io.BytesIO(b""))


class LimiterTests(unittest.TestCase):
    def test_sliding_window_cap(self):
        clock = FakeClock()
        lim = WeightLimiter(900, clock=clock)
        self.assertTrue(all(lim.try_acquire(1) for _ in range(900)))
        self.assertFalse(lim.try_acquire(1))
        self.assertEqual(lim.used_last_minute(), 900)
        clock.t += 60.01
        self.assertTrue(lim.try_acquire(1))
        self.assertEqual(lim.used_last_minute(), 1)

    def test_pool_cap(self):
        lim = WeightLimiter(900, clock=FakeClock(), pool_caps={"positions": 700})
        self.assertTrue(all(lim.try_acquire(1, "positions") for _ in range(700)))
        self.assertFalse(lim.try_acquire(1, "positions"))
        self.assertTrue(lim.try_acquire(1))  # default pool still has room
        self.assertEqual(lim.used_last_minute("positions"), 700)


class InfoClientTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.lim = WeightLimiter(900, clock=self.clock, pool_caps={"positions": 700})

    def test_weights_table(self):
        self.assertEqual(WEIGHTS, {"l2Book": 2, "clearinghouseState": 2, "metaAndAssetCtxs": 20})

    def test_429_enters_backoff(self):
        opener = FakeOpener([http_error(429)])
        c = InfoClient("https://api.hyperliquid.xyz/info", self.lim, opener=opener)
        self.assertIsNone(c.clearinghouse_state("0xabc", "xyz"))
        self.assertEqual(self.lim.count_429, 1)
        self.assertTrue(self.lim.in_backoff())
        self.clock.t += 59
        self.assertIsNone(c.meta_and_ctxs("xyz"))
        self.assertEqual(len(opener.calls), 1, "no request may be sent during backoff")
        self.clock.t += 1.1
        self.assertFalse(self.lim.in_backoff())
        self.assertEqual(c.meta_and_ctxs("xyz"), {"ok": True})
        self.assertEqual(len(opener.calls), 2)

    def test_consecutive_429_backoff_doubles_and_caps(self):
        opener = FakeOpener([http_error(429)] * 6)
        c = InfoClient(URL, self.lim, opener=opener)
        waits = []
        for _ in range(6):
            c.l2_book("xyz:SP500", None)
            waits.append(round(self.lim.backoff_until - self.clock.t))
            self.clock.t = self.lim.backoff_until + 0.01
        self.assertEqual(waits, [60, 120, 240, 300, 300, 300])

    def test_5xx_returns_none_without_backoff_storm(self):
        opener = FakeOpener([http_error(500)])
        c = InfoClient(URL, self.lim, opener=opener)
        self.assertIsNone(c.l2_book("xyz:SP500", 4))
        self.clock.t += 4.9
        self.assertIsNone(c.l2_book("xyz:SP500", 4))
        self.assertEqual(len(opener.calls), 1)
        self.clock.t += 0.2
        self.assertEqual(c.l2_book("xyz:SP500", 4), {"ok": True})
        self.assertEqual(self.lim.count_429, 0)

    def test_post_shapes_payload(self):
        opener = FakeOpener([{"assetPositions": []}, {"levels": [[], []]}, {"levels": [[], []]}])
        c = InfoClient(URL, self.lim, opener=opener)
        c.clearinghouse_state("0xabc", "xyz")
        c.l2_book("xyz:CL", None)
        c.l2_book("xyz:CL", 3)
        self.assertEqual(opener.calls[0], {"type": "clearinghouseState", "user": "0xabc", "dex": "xyz"})
        self.assertEqual(opener.calls[1], {"type": "l2Book", "coin": "xyz:CL"})
        self.assertEqual(opener.calls[2], {"type": "l2Book", "coin": "xyz:CL", "nSigFigs": 3})
        self.assertEqual(self.lim.used_last_minute("positions"), 2)
        self.assertEqual(self.lim.used_last_minute(), 6)

    def test_refused_by_limiter_sends_nothing(self):
        opener = FakeOpener([])
        lim = WeightLimiter(10, clock=self.clock)
        c = InfoClient(URL, lim, opener=opener)
        self.assertIsNone(c.meta_and_ctxs("xyz"))  # weight 20 > cap 10
        self.assertEqual(opener.calls, [])


if __name__ == "__main__":
    unittest.main()


class LimiterThreadTests(unittest.TestCase):
    """REST calls run on worker threads while the event loop reads the limiter
    ("deque mutated during iteration" in production, 2026-11-24)."""

    def test_concurrent_acquire_never_exceeds_the_pool_and_reads_never_crash(self):
        import threading
        lim = WeightLimiter(10_000, pool_caps={"positions": 2_000})
        errors, granted = [], []

        def worker():
            n = 0
            for _ in range(3_000):
                if lim.try_acquire(2, "positions"):
                    n += 1
            granted.append(n)

        def reader():
            try:
                for _ in range(3_000):
                    lim.used_last_minute(); lim.used_last_minute("positions")
            except RuntimeError as exc:
                errors.append(exc)
        ts = [threading.Thread(target=worker) for _ in range(8)] + [threading.Thread(target=reader) for _ in range(2)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sum(granted), 1_000)             # exactly the pool, never more
        self.assertEqual(lim.used_last_minute("positions"), 2_000)
