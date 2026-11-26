import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path

from hypeorders.config import load_config
from hypeorders.vestapi import VestTicker, apply_quote

ROOT = Path(__file__).resolve().parent.parent
FIX = json.loads((ROOT / "tests/fixtures/vest_ticker_latest.json").read_text())   # real response, 2026-11-23 08:38 UTC
PAIRS = {"xyz:SP500": "SPX-USD-PERP", "xyz:XYZ100": "NDX-USD-PERP"}


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    def __init__(self, body=None, exc=None):
        self.body, self.exc, self.requests = body, exc, []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        if self.exc:
            raise self.exc
        return FakeResponse(self.body)


def ticker(body=None, exc=None, pairs=PAIRS):
    op = Opener(json.dumps(FIX).encode() if body is None and exc is None else body, exc)
    return VestTicker("https://vest.example/v3/ticker/latest", pairs, opener=op), op


class VestConfigTests(unittest.TestCase):
    def test_ships_disabled_so_the_public_default_is_plain_hyperliquid(self):
        v = load_config(str(ROOT / "config.toml")).vest
        self.assertFalse(v.enabled)
        self.assertEqual(v.pairs, {})                     # no venue wired until you add one
        self.assertEqual(v.refresh_s, 15.0)
        self.assertEqual(v.max_basis_bps, 100.0)

    def test_rejects_pair_for_unknown_market(self):
        text = (ROOT / "config.toml").read_text().replace(
            "[vest.pairs]", '[vest.pairs]\n"xyz:NOPE" = "NDX-USD-PERP"')
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
            fh.write(text)
        try:
            with self.assertRaises(ValueError):
                load_config(fh.name)
        finally:
            os.unlink(fh.name)


class VestTickerTests(unittest.TestCase):
    def test_maps_es_and_nq_to_their_vest_symbols(self):
        t, op = ticker()
        q = t.fetch()
        self.assertEqual(set(q), {"xyz:SP500", "xyz:XYZ100"})
        self.assertEqual(q["xyz:SP500"]["symbol"], "SPX-USD-PERP")
        self.assertEqual(q["xyz:XYZ100"]["symbol"], "NDX-USD-PERP")
        self.assertEqual(q["xyz:SP500"]["mark_px"], 7098.87)
        self.assertEqual(q["xyz:SP500"]["index_px"], 7098.88)
        self.assertEqual(q["xyz:SP500"]["status"], "TRADING")
        self.assertEqual(op.requests[0].get_header("Cache-control"), "no-cache")

    def test_missing_symbol_omits_only_that_market(self):
        t, _ = ticker(pairs={**PAIRS, "xyz:XYZ100": "NQ-USD-PERP"})   # the trap: there is no NQ-USD-PERP
        q = t.fetch()
        self.assertEqual(set(q), {"xyz:SP500"})

    def test_http_error_returns_none_and_counts(self):
        t, _ = ticker(exc=urllib.error.URLError("down"))
        self.assertIsNone(t.fetch())
        self.assertEqual(t.count_errors, 1)

    def test_garbage_body_returns_none_and_counts(self):
        t, _ = ticker(body=b"<html>502</html>")
        self.assertIsNone(t.fetch())
        self.assertEqual(t.count_errors, 1)


class ApplyQuoteTests(unittest.TestCase):
    Q = {"symbol": "SPX-USD-PERP", "mark_px": 7098.87, "index_px": 7098.88, "funding_h": 7.3e-7, "status": "TRADING"}

    def test_factor_is_vest_mark_over_hl_mark(self):
        v = apply_quote(None, self.Q, hl_mark=7087.7, ts=123, max_basis_bps=100)
        self.assertAlmostEqual(v["factor"], 7098.87 / 7087.7, places=9)
        self.assertAlmostEqual(v["basis_bps"], 15.76, delta=0.01)
        self.assertEqual(v["ref_mark"], 7087.7)
        self.assertEqual(v["ts"], 123)
        self.assertAlmostEqual(7087.7 * v["factor"], 7098.87, places=6)   # converted mark == Vest's price

    def test_implausible_basis_keeps_previous(self):
        prev = apply_quote(None, self.Q, hl_mark=7087.7, ts=1, max_basis_bps=100)
        bad = dict(self.Q, mark_px=7300.0)                                   # +300 bps: a bad factor looks plausible
        self.assertIs(apply_quote(prev, bad, hl_mark=7087.7, ts=2, max_basis_bps=100), prev)

    def test_no_hl_mark_or_bad_price_keeps_previous(self):
        self.assertIsNone(apply_quote(None, self.Q, hl_mark=None, ts=1, max_basis_bps=100))
        self.assertIsNone(apply_quote(None, dict(self.Q, mark_px=0.0), hl_mark=7087.7, ts=1, max_basis_bps=100))


if __name__ == "__main__":
    unittest.main()
