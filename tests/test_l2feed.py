"""The `l2` websocket feed: a snapshot, then diffs. Rebuilt books must equal REST l2Book."""
import base64
import json
import unittest
import zlib
from pathlib import Path

from hypeorders.l2feed import DEPTH, L2Book, decode, same_levels

FIX = Path(__file__).resolve().parent / "fixtures"


def snap(bids, asks, t=1000, coin="xyz:SP500"):
    lv = lambda side: [{"px": p, "sz": s, "n": n} for p, s, n in side]
    return {"coin": coin, "time": t, "levels": [lv(bids), lv(asks)], "spread": "1"}


def diff(t, add_b=(), add_a=(), rm_b=(), rm_a=(), coin="xyz:SP500"):
    return {"c": coin, "t": t, "l": [[{"p": p, "s": s} for p, s in add_b], [{"p": p, "s": s} for p, s in add_a]],
            "r": [list(rm_b), list(rm_a)], "s": "1"}


class DecodeTests(unittest.TestCase):
    def test_snapshot(self):
        kind, body = decode({"s": snap([("10", "1", 1)], [("11", "1", 1)])})
        self.assertEqual(kind, "snapshot")
        self.assertEqual(body["coin"], "xyz:SP500")

    def test_uncompressed_diff(self):
        d = diff(5, add_b=[("10", "2")])
        self.assertEqual(decode({"u": d}), ("diff", d))

    def test_compressed_diff_is_raw_deflate_base64(self):
        d = diff(6, add_a=[("11", "3")])
        co = zlib.compressobj(wbits=-15)
        packed = base64.b64encode(co.compress(json.dumps(d).encode()) + co.flush()).decode()
        self.assertEqual(decode({"c": packed}), ("diff", d))

    def test_docs_example_payload(self):
        # the worked example from Hyperliquid's subscriptions page (fastAssetCtxs uses the same codec)
        raw = "q1ZyCnFWsqpWyk0syg6oULJSsjQ3NTDQM1Wq1VFyDfFAkTI2MzXQMwJLVVRWWfmFuTiiyBuamOoZKdXWAgA="
        self.assertEqual(json.loads(zlib.decompress(base64.b64decode(raw), wbits=-15))["BTC"]["markPx"], "97500.5")


class BookTests(unittest.TestCase):
    def book(self):
        return L2Book(snap([("10", "1", 3), ("9", "2", 4), ("8", "3", 5)],
                           [("11", "1", 2), ("12", "2", 6), ("13", "3", 7)]))

    def test_snapshot_round_trips(self):
        s = snap([("10", "1", 3)], [("11", "1", 2)], t=42)
        b = L2Book(s)
        self.assertEqual(b.time, 42)
        self.assertEqual(b.levels(), s["levels"])

    def test_replace_keeps_order_count_new_level_counts_one(self):
        b = self.book()
        b.apply(diff(1001, add_b=[("9", "5"), ("9.5", "7")]))
        self.assertEqual(b.levels()[0], [{"px": "10", "sz": "1", "n": 3}, {"px": "9.5", "sz": "7", "n": 1},
                                         {"px": "9", "sz": "5", "n": 4}, {"px": "8", "sz": "3", "n": 5}])
        self.assertEqual(b.time, 1001)

    def test_removals_are_indexes_into_the_previous_book_applied_before_adds(self):
        b = self.book()
        # remove ask index 0 (11) and bid index 1 (9); add a new best ask 11.5
        b.apply(diff(1002, add_a=[("11.5", "4")], rm_b=[1], rm_a=[0]))
        self.assertEqual([l["px"] for l in b.levels()[0]], ["10", "8"])
        self.assertEqual([l["px"] for l in b.levels()[1]], ["11.5", "12", "13"])

    def test_asks_ascending_bids_descending_numerically(self):
        b = L2Book(snap([("100", "1", 1)], [("101", "1", 1)]))
        b.apply(diff(2, add_b=[("99.5", "1"), ("100.25", "1")], add_a=[("1000", "1"), ("101.5", "1")]))
        self.assertEqual([l["px"] for l in b.levels()[0]], ["100.25", "100", "99.5"])
        self.assertEqual([l["px"] for l in b.levels()[1]], ["101", "101.5", "1000"])

    def test_truncated_to_depth(self):
        b = L2Book(snap([(str(100 - i), "1", 1) for i in range(DEPTH)], [("200", "1", 1)]))
        b.apply(diff(3, add_b=[("100.5", "1")]))
        bids = b.levels()[0]
        self.assertEqual(len(bids), DEPTH)
        self.assertEqual(bids[0]["px"], "100.5")
        self.assertEqual(bids[-1]["px"], str(100 - DEPTH + 2))

    def test_same_levels_ignores_order_counts(self):
        a = snap([("10", "1", 3)], [("11", "1", 2)])["levels"]
        b = snap([("10", "1", 9)], [("11", "1", 2)])["levels"]
        c = snap([("10", "1.5", 3)], [("11", "1", 2)])["levels"]
        self.assertTrue(same_levels(a, b))
        self.assertFalse(same_levels(a, c))

    def test_real_feed_rebuilds_the_rest_book_at_the_same_block_time(self):
        """Captured from production feeds 2026-11-23: l2 SP500 s=4, snapshot + 30 diffs, then the
        REST l2Book (nSigFigs 4) whose time equals the last diff's."""
        fx = json.loads((FIX / "l2_feed_SP500_mid.json").read_text())
        msgs, rest = fx["messages"], fx["rest"]
        kind, first = decode(msgs[0]["data"])
        self.assertEqual(kind, "snapshot")
        b = L2Book(first)
        for m in msgs[1:]:
            kind, d = decode(m["data"])
            self.assertEqual(kind, "diff")
            b.apply(d)
        self.assertEqual(b.time, rest["time"])
        self.assertTrue(same_levels(b.levels(), rest["levels"]))
        self.assertGreaterEqual(len(msgs), 20)


if __name__ == "__main__":
    unittest.main()
