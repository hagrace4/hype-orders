import json
import unittest
from pathlib import Path

from hypeorders.walls import WallTracker, bucket_width

FIX = Path(__file__).resolve().parent / "fixtures"


def fixture_book(name):
    data = json.loads((FIX / f"{name}.json").read_text())[0]["data"]
    return data["levels"][0], data["levels"][1]


def lv(px, sz, n=1):
    return {"px": str(px), "sz": str(sz), "n": n}


def book(wall_side=None, wall_px=None, wall_sz=2000.0, extra=None):
    """10 bids 99.9..99.0 and 10 asks 100.1..101.0, 10 each (~$1k/level), plus an optional wall."""
    bids = [lv(round(99.9 - i * 0.1, 1), 10) for i in range(10)]
    asks = [lv(round(100.1 + i * 0.1, 1), 10) for i in range(10)]
    for side, px, sz in ([(wall_side, wall_px, wall_sz)] if wall_side else []) + (extra or []):
        target = bids if side == "bid" else asks
        for i, level in enumerate(target):
            if float(level["px"]) == px:
                target[i] = lv(px, sz, 5)
    return bids, asks


def tracker(**kw):
    args = dict(coin="T", zoom="fine", n_sig_figs=None, mult=5, floor_usd=100_000, min_age_s=60)
    args.update(kw)
    return WallTracker(**args)


S = 1000  # ms per second


class BucketWidthTests(unittest.TestCase):
    def test_bucket_width(self):
        self.assertEqual(bucket_width(7072, 3), 10.0)
        self.assertEqual(bucket_width(7072, 4), 1.0)
        self.assertAlmostEqual(bucket_width(82.9, 3), 0.1)
        self.assertIsNone(bucket_width(7072, None))


class WallTrackerTests(unittest.TestCase):
    def test_qualifies_on_fixture_wide(self):
        t = tracker(coin="xyz:SP500", zoom="wide", n_sig_figs=3, floor_usd=500_000)
        bids, asks = fixture_book("l2_SP500_wide")
        self.assertEqual(t.on_book(bids, asks, 0), [])
        ev = t.on_book(bids, asks, 61 * S)
        appeared = {(e.wall.side, e.wall.px) for e in ev if e.kind == "appeared"}
        self.assertIn(("ask", 7090.0), appeared)
        for e in ev:  # every reported wall clears both the floor and 5x the median
            self.assertGreaterEqual(e.wall.usd, 500_000)
        self.assertEqual({(w.side, w.px) for w in t.walls()}, appeared)

    def test_fine_fixture_big_level_qualifies(self):
        t = tracker(coin="xyz:SP500", floor_usd=500_000)
        bids, asks = fixture_book("l2_SP500_fine")
        t.on_book(bids, asks, 0)
        ev = t.on_book(bids, asks, 61 * S)
        self.assertIn(("bid", 7072.2), {(e.wall.side, e.wall.px) for e in ev})

    def test_appeared_after_min_age_only(self):
        t = tracker()
        b = book("ask", 100.5)
        self.assertEqual(t.on_book(*b, 0), [])
        self.assertEqual(t.on_book(*b, 30 * S), [])
        self.assertEqual(t.walls(), [])
        ev = t.on_book(*b, 61 * S)
        self.assertEqual([(e.kind, e.wall.side, e.wall.px) for e in ev], [("appeared", "ask", 100.5)])
        self.assertEqual(t.on_book(*b, 90 * S), [])  # once only
        w = t.walls()[0]
        self.assertEqual(w.first_seen, 0)
        self.assertEqual(w.status, "active")
        self.assertAlmostEqual(ev[0].dist_bps, 50.0, places=3)  # mid 100.0 -> 100.5

    def _active_ask(self):
        t = tracker()
        t.on_book(*book("ask", 100.5, 300 * 10), 0)
        t.on_book(*book("ask", 100.5, 300 * 10), 61 * S)
        return t

    def test_eaten_vs_pulled(self):
        t = self._active_ask()  # wall size 3000
        t.on_trade(100.5, 1000, 62 * S)
        t.on_trade(100.6, 900, 62 * S)  # through the level counts too
        ev = t.on_book(*book(), 63 * S)
        self.assertEqual([e.kind for e in ev], ["eaten"])
        self.assertEqual(t.walls(), [])

        t = self._active_ask()
        t.on_trade(100.4, 5000, 62 * S)  # below an ask wall: not at/through it
        self.assertEqual(t.on_book(*book(), 63 * S), [])  # pending, not yet pulled
        self.assertEqual(t.on_book(*book(), 66 * S), [])
        ev = t.on_book(*book(), 68.1 * S)
        self.assertEqual([e.kind for e in ev], ["pulled"])

    def test_moved_when_requoted_nearby(self):
        t = self._active_ask()
        t.on_book(*book(), 62 * S)  # gone, no trades -> pending
        # 0.9x size reappears 4 bps away (100.5 -> 100.54 is outside the synthetic grid; use 100.5 neighbour)
        bids, asks = book()
        asks.append(lv(100.54, 2700, 5))
        ev = t.on_book(bids, asks, 64 * S)
        self.assertEqual([e.kind for e in ev], ["moved"])
        # the requoted level inherits the original's age: no second "appeared"
        self.assertEqual(t.on_book(bids, asks, 200 * S), [])
        self.assertEqual([(w.px, w.first_seen) for w in t.walls()], [(100.54, 0)])

    def test_candidate_vanish_is_silent(self):
        t = tracker()
        t.on_book(*book("ask", 100.5), 0)
        self.assertEqual(t.on_book(*book(), 10 * S), [])
        self.assertEqual(t.on_book(*book(), 30 * S), [])

    def test_flicker_back_within_grace_is_silent(self):
        t = self._active_ask()
        self.assertEqual(t.on_book(*book(), 62 * S), [])
        self.assertEqual(t.on_book(*book("ask", 100.5, 3000), 63 * S), [])
        self.assertEqual(t.on_book(*book("ask", 100.5, 3000), 70 * S), [])
        self.assertEqual(len(t.walls()), 1)

    def test_empty_side_and_single_level(self):
        t = tracker()
        self.assertEqual(t.on_book([lv(100, 5000)], [], 0), [])
        self.assertEqual(t.on_book([lv(100, 5000)], [], 61 * S), [])
        self.assertEqual(t.on_book([], [], 62 * S), [])
        self.assertEqual(t.walls(), [])

    def test_thin_snapshot_does_not_kill_active_walls(self):
        t = self._active_ask()
        self.assertEqual(t.on_book([], [], 62 * S), [])  # no information, not "gone"
        self.assertEqual(len(t.walls()), 1)

    def test_wall_drifting_out_of_view_is_silent(self):
        t = tracker()
        b = book("ask", 101.0, 3000)  # 101.0 is the deepest ask level shown
        t.on_book(*b, 0)
        t.on_book(*b, 61 * S)
        # price moves down: the visible asks now stop at 100.9, so 101.0 is out of view
        bids = [lv(round(99.8 - i * 0.1, 1), 10) for i in range(10)]
        asks = [lv(round(100.0 + i * 0.1, 1), 10) for i in range(10)]
        for ts in (62, 66, 70):
            self.assertEqual(t.on_book(bids, asks, ts * S), [], "out of view is not pulled")

    def test_trade_buffer_is_bounded_and_stale_trades_ignored(self):
        t = self._active_ask()  # wall 3000 at 100.5, last book at 61 s
        for i in range(50_000):  # book feed stalled: trades pile up
            t.on_trade(100.5, 1.0, 61 * S + i)
        self.assertLessEqual(len(t._trades), 10_000)
        t2 = self._active_ask()
        t2.on_trade(100.5, 3000, 40 * S)  # older than the previous snapshot: not evidence
        t2.on_book(*book(), 75 * S)
        self.assertEqual(t2.on_book(*book(), 81 * S)[0].kind, "pulled")


if __name__ == "__main__":
    unittest.main()
