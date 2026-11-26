import os
import tempfile
import unittest
from datetime import time
from pathlib import Path

from hypeorders.config import load_config

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.toml"


def _write_variant(old: str, new: str) -> str:
    text = CONFIG.read_text()
    assert old in text, old
    fd, path = tempfile.mkstemp(suffix=".toml")
    with os.fdopen(fd, "w") as fh:
        fh.write(text.replace(old, new, 1))
    return path


class ConfigTests(unittest.TestCase):
    def test_defaults_loaded(self):
        cfg = load_config(str(CONFIG))
        self.assertEqual([m.coin for m in cfg.markets],
                         ["xyz:SP500", "xyz:XYZ100", "xyz:CL", "xyz:BRENTOIL", "BTC"])
        self.assertTrue(all(m.dex == "xyz" for m in cfg.markets if m.liq))
        self.assertEqual(cfg.market("BTC").dex, "")
        self.assertEqual(cfg.wall_mult, 5)
        self.assertEqual(cfg.wall_min_age_s, 60)
        self.assertEqual(cfg.wall_alert_bps, 30)
        self.assertEqual(cfg.liq_bucket_bps, 5)
        self.assertEqual(cfg.liq_range_bps, 300)
        self.assertEqual(cfg.liq_alert_bps, 20)
        self.assertEqual(cfg.cooldown_s, 900)
        self.assertEqual(cfg.weight_cap_per_min, 900)
        self.assertEqual(cfg.positions_weight_per_min, 420)
        self.assertEqual(cfg.book_weight_per_min, 240)
        self.assertEqual(cfg.book_poll_s, 3.0)
        self.assertEqual(cfg.book_resnap_s, 30.0)
        self.assertEqual(cfg.book_check_s, 10.0)
        self.assertEqual(cfg.book_stale_s, 35.0)
        self.assertEqual(cfg.book_record_s, 3.0)
        self.assertEqual(cfg.zooms, {"fine": None, "mid": 4, "wide": 3})
        self.assertEqual(cfg.alert_zooms, ["mid"])
        by = {m.coin: m for m in cfg.markets}
        self.assertEqual(by["xyz:SP500"].wall_floor_usd, 500_000)
        self.assertEqual(by["xyz:XYZ100"].wall_floor_usd, 500_000)
        self.assertEqual(by["xyz:CL"].wall_floor_usd, 150_000)
        self.assertEqual(by["xyz:BRENTOIL"].wall_floor_usd, 150_000)
        self.assertEqual(by["xyz:SP500"].liq_alert_usd, 1_000_000)
        self.assertEqual(by["xyz:BRENTOIL"].liq_alert_usd, 250_000)
        # measured p50 / p90 of qualifying walls per zoom (docs/measurements.md); fine = mid
        self.assertEqual(by["xyz:SP500"].tier_usd, {"fine": (1_600_000, 2_200_000), "mid": (1_600_000, 2_200_000),
                                                    "wide": (5_000_000, 7_500_000)})
        self.assertEqual(by["xyz:XYZ100"].tier_usd["wide"], (8_500_000, 12_500_000))
        self.assertEqual(by["xyz:CL"].tier_usd["wide"], (1_350_000, 3_450_000))
        self.assertEqual(by["xyz:BRENTOIL"].tier_usd["wide"], (1_050_000, 1_800_000))
        self.assertEqual(by["xyz:BRENTOIL"].tier_usd["fine"], by["xyz:BRENTOIL"].tier_usd["mid"])
        self.assertEqual(by["xyz:SP500"].liq_show_usd, 100_000)
        self.assertEqual(by["xyz:CL"].liq_show_usd, 25_000)
        self.assertEqual(cfg.quiet_start, time(22, 0))
        self.assertEqual(cfg.quiet_end, time(6, 0))
        self.assertEqual(str(cfg.tz), "America/Chicago")
        self.assertEqual(cfg.disk_warn, 0.80)
        self.assertEqual(cfg.disk_stop, 0.95)
        self.assertEqual(cfg.data_dir, "data")
        self.assertEqual(cfg.state_path, "data/state.json")
        self.assertEqual(cfg.chat_file, "data/telegram-chat")
        self.assertFalse(cfg.require_sentinel)      # Docker default: a volume is always "mounted"

    def test_rejects_positions_budget_over_cap(self):
        path = _write_variant("positions_weight_per_min = 420", "positions_weight_per_min = 950")
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)

    def test_rejects_pools_over_the_cap(self):
        path = _write_variant("book_weight_per_min = 240", "book_weight_per_min = 600")
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)

    def test_rejects_stale_limit_inside_the_resnap_cycle(self):
        # a quiet book only refreshes at each resnap: a shorter stale limit would REST-poll it forever
        path = _write_variant("stale_s = 35", "stale_s = 20")
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)

    def test_rejects_unordered_tiers(self):
        path = _write_variant("wide = [5000000, 7500000]", "wide = [7500000, 5000000]")
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)

    def test_rejects_unknown_zoom_in_alert_zooms(self):
        path = _write_variant('alert_zooms = ["mid"]', 'alert_zooms = ["mid", "ultra"]')
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
