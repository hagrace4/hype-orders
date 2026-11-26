import json
import os
import tempfile
import unittest
from pathlib import Path

from hypeorders.liqmap import LiqMap, Position, parse_clearinghouse
from hypeorders.wallets import WalletBook, poll_interval_s, poll_plan

FIX = Path(__file__).resolve().parent / "fixtures"
TRACKED = {"xyz:SP500", "xyz:XYZ100", "xyz:CL", "xyz:BRENTOIL"}


def pos(user, szi, notional, liq, coin="xyz:SP500", ts=1000):
    return Position(user=user, coin=coin, szi=szi, notional_usd=notional, liq_px=liq, leverage=10, ts=ts)


class ParseTests(unittest.TestCase):
    def test_parse_fixture(self):
        d = json.loads((FIX / "chs_with_positions.json").read_text())
        allpos = []
        for w in d["wallets"]:
            got = parse_clearinghouse(w["user"], w["response"], TRACKED, ts=5)
            self.assertTrue(all(p.coin in TRACKED for p in got))
            self.assertTrue(all(isinstance(p.szi, float) and isinstance(p.notional_usd, float) for p in got))
            self.assertTrue(all(p.ts == 5 and p.user == w["user"] for p in got))
            allpos += got
        self.assertTrue(any(p.liq_px is None for p in allpos), "fixture has a null liquidationPx")
        self.assertTrue(any(p.szi < 0 for p in allpos) and any(p.szi > 0 for p in allpos))
        self.assertTrue(all(p.notional_usd > 0 for p in allpos))
        # untracked coins (stock perps etc.) dropped
        raw_coins = {ap["position"]["coin"] for w in d["wallets"] for ap in w["response"]["assetPositions"]}
        self.assertTrue(raw_coins - TRACKED)

    def test_parse_empty_response(self):
        self.assertEqual(parse_clearinghouse("0x1", {}, TRACKED, ts=1), [])
        self.assertEqual(parse_clearinghouse("0x1", {"assetPositions": []}, TRACKED, ts=1), [])


class LiqMapTests(unittest.TestCase):
    def setUp(self):
        self.m = LiqMap(bucket_bps=5, range_bps=300)
        self.m.set_reference("xyz:SP500", 7072.0)

    def test_bucket_width_fixed_after_reference(self):
        self.assertEqual(self.m.width("xyz:SP500"), 5.0)
        self.m.set_reference("xyz:SP500", 9000.0)  # second call does not move the grid
        self.assertEqual(self.m.width("xyz:SP500"), 5.0)
        self.m.set_reference("xyz:CL", 82.9)
        self.assertAlmostEqual(self.m.width("xyz:CL"), 0.05)
        self.m.set_reference("xyz:XYZ100", 25781.0)
        self.assertEqual(self.m.width("xyz:XYZ100"), 10.0)

    def test_buckets_long_short_sides(self):
        self.m.set_positions("0xa", [pos("0xa", 2.0, 1_000_000, 7001.2)])
        self.m.set_positions("0xb", [pos("0xb", 1.0, 500_000, 6999.0)])
        self.m.set_positions("0xc", [pos("0xc", -3.0, 2_000_000, 7150.0)])
        b = {x.px: x for x in self.m.buckets("xyz:SP500", 7072.0)}
        self.assertEqual(sorted(b), [7000.0, 7150.0])
        self.assertEqual(b[7000.0].long_usd, 1_500_000)
        self.assertEqual(b[7000.0].short_usd, 0)
        self.assertEqual(b[7000.0].wallets, 2)
        self.assertEqual(b[7150.0].short_usd, 2_000_000)
        self.assertAlmostEqual(b[7000.0].dist_bps, (7000 - 7072) / 7072 * 1e4)

    def test_absurd_and_null_excluded_but_counted(self):
        self.m.set_positions("0xa", [pos("0xa", -6224.0, 44_000_000, 19404.6)])   # absurd short
        self.m.set_positions("0xb", [pos("0xb", 22.0, 157_000, None)])            # null
        self.m.set_positions("0xc", [pos("0xc", 0.07, 509, 4998.3)])              # far long
        self.m.set_positions("0xd", [pos("0xd", 1.0, 100_000, 7050.0)])           # in range
        self.assertEqual([x.px for x in self.m.buckets("xyz:SP500", 7072.0)], [7050.0])
        cov = self.m.coverage("xyz:SP500", oi_usd=476_000_000)
        self.assertEqual(cov.known_usd, 44_000_000 + 157_000 + 509 + 100_000)
        self.assertEqual(cov.wallets_known, 4)
        self.assertEqual(cov.wallets_positioned, 4)

    def test_set_positions_replaces_user(self):
        self.m.set_positions("0xa", [pos("0xa", 1.0, 100_000, 7050.0)])
        self.m.set_positions("0xa", [pos("0xa", 1.0, 300_000, 7100.0)])
        b = self.m.buckets("xyz:SP500", 7072.0)
        self.assertEqual([(x.px, x.long_usd) for x in b], [(7100.0, 300_000)])
        self.m.set_positions("0xa", [])  # closed everything
        self.assertEqual(self.m.buckets("xyz:SP500", 7072.0), [])
        self.assertEqual(self.m.coverage("xyz:SP500", 1e6).wallets_positioned, 0)
        self.assertEqual(self.m.coverage("xyz:SP500", 1e6).wallets_known, 1)

    def test_coverage_pct_capped(self):
        self.m.set_positions("0xa", [pos("0xa", 1.0, 2_000_000, 7050.0, ts=111)])
        cov = self.m.coverage("xyz:SP500", oi_usd=1_000_000)
        self.assertEqual(cov.pct, 1.0)
        self.assertEqual(cov.oldest_position_ts, 111)
        self.assertEqual(self.m.coverage("xyz:SP500", oi_usd=0).pct, 0.0)
        self.assertIsNone(self.m.coverage("xyz:CL", oi_usd=1e6).oldest_position_ts)

    def test_buckets_before_reference_is_empty(self):
        m = LiqMap(5, 300)
        m.set_positions("0xa", [pos("0xa", 1.0, 1e6, 7050.0)])
        self.assertEqual(m.buckets("xyz:SP500", 7072.0), [])


class LiqRowsTests(unittest.TestCase):
    def setUp(self):
        self.m = LiqMap(bucket_bps=10, range_bps=300)
        self.m.set_positions("0xb", [pos("0xb", 1, 1000, 95.0), pos("0xb", -1, 500, 140.0, ts=7)])
        self.m.set_positions("0xa", [pos("0xa", -2, 2000, 104.0), pos("0xa", 1, 300, None)])
        self.m.set_positions("0xc", [pos("0xc", 1, 50, 99.0, coin="xyz:CL")])

    def test_rows_keep_near_and_count_far_and_null_as_beyond(self):
        rows, beyond = self.m.rows("xyz:SP500", 100.0, max_frac=0.3)
        self.assertEqual(sorted(r[0] for r in rows), [95.0, 104.0])
        self.assertEqual(beyond, 500 + 300)  # 140 is 40 % away; None never liquidates on price

    def test_row_shape_side_and_stable_wallet_index(self):
        rows, _ = self.m.rows("xyz:SP500", 100.0, max_frac=0.5)
        by_px = {r[0]: r for r in rows}
        self.assertEqual(by_px[95.0][:4], [95.0, 1, 1000, 10])
        self.assertEqual(by_px[140.0][1], -1)
        self.assertEqual(by_px[140.0][5], 7)
        self.assertEqual(by_px[104.0][4], 0)   # wallets indexed in sorted order: 0xa=0, 0xb=1
        self.assertEqual(by_px[95.0][4], 1)

    def test_rows_without_mark_are_empty(self):
        self.assertEqual(self.m.rows("xyz:SP500", 0.0), ([], 0.0))

    def test_heat_buckets_by_side_within_range(self):
        heat = self.m.heat("xyz:SP500", 100.0, bucket_bps=100, range_bps=1000)
        self.assertEqual(heat, [[95.0, 1000, 0.0], [104.0, 0.0, 2000]])


class WalletBookTests(unittest.TestCase):
    """v0.8.0: the positions budget (~210 polls/min) goes to liquidations that can matter on the page.
    Measured 2026-11-24: 71 wallets held 81% of tracked notional, 6,519 of 10,662 were flat, and
    near-liquidation wallets waited ~19 min in one first-come queue."""

    def test_poll_plan_tiers(self):
        # (notional, distance bps) -> (interval s, priority; lower is polled first)
        self.assertEqual(poll_plan(250_000, 80.0), (30, 0))       # big and within 1%
        self.assertEqual(poll_plan(50_000, 80.0), (60, 1))        # $25k-100k within 1%
        self.assertEqual(poll_plan(250_000, 250.0), (120, 1))     # within 3%
        self.assertEqual(poll_plan(2_000_000, 900.0), (600, 3))   # far, $1M+
        self.assertEqual(poll_plan(250_000, 900.0), (900, 3))     # far
        self.assertEqual(poll_plan(250_000, None), (900, 3))      # no liquidation price
        self.assertEqual(poll_plan(10_000, 200.0), (300, 4))      # $5k-25k near
        self.assertEqual(poll_plan(10_000, 900.0), (3600, 4))     # $5k-25k far
        self.assertEqual(poll_plan(3_000, 50.0), (14_400, 5))     # dust, even when near
        self.assertEqual(poll_plan(0, None), (86_400, 6))         # flat: re-checked when it trades
        self.assertEqual(poll_interval_s(250_000, 80.0), 30)      # interval-only helper still works

    def test_due_orders_and_persists(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            wb = WalletBook(path)
            self.assertEqual(wb.discover(["0xa", "0xb", "0xc"], ts=1_000), 3)
            self.assertEqual(wb.discover(["0xa", "0xd"], ts=2_000), 1)
            self.assertEqual(wb.count(), 4)
            self.assertEqual(wb.due(now=2_000, limit=10), ["0xa", "0xb", "0xc", "0xd"])
            self.assertEqual(wb.due(now=2_000, limit=2), ["0xa", "0xb"])
            wb.record_poll("0xa", now=3_000, notional_usd=250_000, min_dist_bps=50.0)  # 30 s
            self.assertNotIn("0xa", wb.due(now=3_000 + 10_000, limit=10))
            self.assertIn("0xa", wb.due(now=3_000 + 30_000, limit=10))
            wb.close()
            wb2 = WalletBook(path)
            self.assertEqual(wb2.count(), 4)
            self.assertNotIn("0xa", wb2.due(now=3_000 + 10_000, limit=10))
            wb2.close()
        finally:
            os.unlink(path)

    def _book(self):
        fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
        self.addCleanup(os.unlink, path)
        return WalletBook(path)

    def test_overdue_wallets_are_polled_most_important_first(self):
        wb = self._book()
        wb.discover(["flat", "dust", "far", "near", "big_near", "new"], ts=0)
        wb.record_poll("flat", 0, 0, None)
        wb.record_poll("dust", 0, 3_000, 50.0)
        wb.record_poll("far", 0, 2_000_000, 900.0)
        wb.record_poll("near", 0, 50_000, 250.0)
        wb.record_poll("big_near", 0, 250_000, 80.0)
        later = 2 * 86_400_000      # everyone overdue; "new" was never polled
        self.assertEqual(wb.due(later, 6), ["big_near", "near", "new", "far", "dust", "flat"])
        self.assertEqual(wb.due(later, 2), ["big_near", "near"])   # a short budget skips the small and far ones

    def test_a_flat_wallet_is_rechecked_when_it_trades_again(self):
        wb = self._book()
        wb.discover(["0xf"], ts=0)
        wb.record_poll("0xf", 0, 0, None)                           # flat: next check in 24 h
        self.assertEqual(wb.due(400_000, 10), [])
        self.assertEqual(wb.discover(["0xf"], ts=400_000), 0)        # trades again: not new...
        self.assertEqual(wb.due(400_000, 10), ["0xf"])               # ...but due now
        self.assertEqual(wb.rearmed, 1)

    def test_a_retrade_jumps_ahead_of_routine_polls_but_not_near_liquidation_ones(self):
        wb = self._book()
        wb.discover(["flat", "far", "big_near"], ts=0)
        wb.record_poll("flat", 0, 0, None)
        wb.record_poll("far", 0, 2_000_000, 900.0)
        wb.record_poll("big_near", 0, 250_000, 80.0)
        wb.discover(["flat"], ts=700_000)
        self.assertEqual(wb.due(700_000, 3), ["big_near", "flat", "far"])

    def test_a_busy_trader_is_rechecked_at_most_every_5_minutes(self):
        wb = self._book()
        wb.discover(["0xb"], ts=0)
        wb.record_poll("0xb", 0, 0, None)
        wb.discover(["0xb"], ts=60_000)                              # 1 min after its last check
        self.assertEqual(wb.due(60_000, 10), [])
        wb.discover(["0xb"], ts=300_000)                             # 5 min after
        self.assertEqual(wb.due(300_000, 10), ["0xb"])

    def test_old_database_gets_priorities_on_open(self):
        import sqlite3
        fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
        self.addCleanup(os.unlink, path)
        db = sqlite3.connect(path)       # v0.7 schema: no prio column
        db.executescript("""CREATE TABLE wallets (user TEXT PRIMARY KEY, first_seen INTEGER NOT NULL, last_polled INTEGER,
            next_due INTEGER NOT NULL, last_notional REAL NOT NULL DEFAULT 0, min_dist_bps REAL);
            INSERT INTO wallets VALUES ('flat', 0, 0, 0, 0, NULL), ('big_near', 0, 0, 0, 250000, 80), ('new', 0, NULL, 0, 0, NULL);""")
        db.commit(); db.close()
        wb = WalletBook(path)
        self.assertEqual(wb.due(1, 3), ["big_near", "new", "flat"])
        wb.close()

    def test_schedule_stats(self):
        wb = self._book()
        wb.discover(["a", "b", "c"], ts=0)
        wb.record_poll("a", 0, 250_000, 80.0)
        wb.record_poll("b", 0, 0, None)
        st = wb.schedule_stats(now=100_000)
        self.assertEqual(st["overdue_by_prio"], {"0": 1, "2": 1})    # a (30 s) and never-polled c
        self.assertEqual(st["near_oldest_s"], 100)                  # oldest check among prio 0-1 wallets
        self.assertEqual(st["near_wallets"], 1)


if __name__ == "__main__":
    unittest.main()
