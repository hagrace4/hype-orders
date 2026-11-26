import os
import tempfile
import unittest
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

from hypeorders.recorder import DataDirNotMounted, Recorder, read_stream

Usage = namedtuple("Usage", "total used free")


def ms(y, mo, d, h, mi, s=0.0):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000 + s * 1000)


class FakeDisk:
    def __init__(self, frac):
        self.frac = frac

    def __call__(self, path):
        return Usage(1000, int(self.frac * 1000), 1000 - int(self.frac * 1000))


class RecorderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_refuses_without_sentinel(self):
        with self.assertRaises(DataDirNotMounted) as cm:
            Recorder(self.dir, require_sentinel=True)
        self.assertIn(".hodata", str(cm.exception))
        self.assertIn("not mounted", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "raw")), "must not write anything")
        Path(self.dir, ".hodata").touch()
        Recorder(self.dir, require_sentinel=True).close()

    def test_roundtrip_envelope(self):
        r = Recorder(self.dir, require_sentinel=False)
        t = ms(2026, 11, 23, 12, 0)
        for i in range(3):
            self.assertTrue(r.write("trades", {"i": i}, t + i))
        r.close()
        rows = list(read_stream(self.dir, "2026-11-23", "trades"))
        self.assertEqual([x["data"]["i"] for x in rows], [0, 1, 2])
        self.assertTrue(all(x["v"] == 1 and x["stream"] == "trades" for x in rows))
        self.assertEqual(rows[0]["ts"], t)
        self.assertTrue(Path(self.dir, "raw", "2026-11-23", "trades.jsonl.gz").exists())

    def test_rotates_at_utc_midnight(self):
        r = Recorder(self.dir, require_sentinel=False)
        r.write("ctx", {"a": 1}, ms(2026, 11, 23, 23, 59, 59.9))
        r.write("ctx", {"a": 2}, ms(2026, 11, 24, 0, 0, 0.1))
        r.close()
        self.assertEqual([x["data"]["a"] for x in read_stream(self.dir, "2026-11-23", "ctx")], [1])
        self.assertEqual([x["data"]["a"] for x in read_stream(self.dir, "2026-11-24", "ctx")], [2])

    def test_survives_reopen_appends(self):
        t = ms(2026, 11, 23, 12, 0)
        r1 = Recorder(self.dir, require_sentinel=False)
        r1.write("positions", {"n": 1}, t)
        r1.close()
        r2 = Recorder(self.dir, require_sentinel=False)
        r2.write("positions", {"n": 2}, t + 1)
        r2.close()
        self.assertEqual([x["data"]["n"] for x in read_stream(self.dir, "2026-11-23", "positions")], [1, 2])

    def test_flushes_within_five_seconds(self):
        now = [1000.0]
        r = Recorder(self.dir, require_sentinel=False, clock=lambda: now[0])
        t = ms(2026, 11, 23, 12, 0)
        r.write("trades", {"n": 1}, t)
        self.assertEqual(list(read_stream(self.dir, "2026-11-23", "trades")), [])  # still buffered
        now[0] += 5.1
        r.write("trades", {"n": 2}, t + 1)
        self.assertEqual(len(list(read_stream(self.dir, "2026-11-23", "trades"))), 2)
        r.close()

    def test_pause_at_stop_and_resume(self):
        disk = FakeDisk(0.96)
        r = Recorder(self.dir, require_sentinel=False, disk_usage=disk)
        self.assertEqual(r.check_disk(), "stop")
        self.assertFalse(r.write("trades", {"x": 1}, ms(2026, 11, 23, 12, 0)))
        disk.frac = 0.90
        self.assertEqual(r.check_disk(), "warn")
        self.assertTrue(r.write("trades", {"x": 2}, ms(2026, 11, 23, 12, 0)))
        r.close()
        self.assertEqual([x["data"]["x"] for x in read_stream(self.dir, "2026-11-23", "trades")], [2])

    def test_warn_threshold(self):
        r = Recorder(self.dir, require_sentinel=False, disk_usage=FakeDisk(0.81))
        self.assertEqual(r.check_disk(), "warn")
        self.assertAlmostEqual(r.disk_fraction(), 0.81)
        r.disk_usage = FakeDisk(0.50)
        self.assertEqual(r.check_disk(), "ok")
        r.close()

    def test_read_missing_stream_is_empty(self):
        self.assertEqual(list(read_stream(self.dir, "2026-01-01", "trades")), [])

    def test_sentinel_rechecked_at_runtime(self):
        Path(self.dir, ".hodata").touch()
        r = Recorder(self.dir, require_sentinel=True, disk_usage=FakeDisk(0.1))
        self.assertEqual(r.check_disk(), "ok")
        os.unlink(os.path.join(self.dir, ".hodata"))  # disk vanished under us
        self.assertEqual(r.check_disk(), "stop")
        self.assertFalse(r.write("trades", {"x": 1}, ms(2026, 11, 23, 12, 0)))

    def test_no_auto_flush_and_off_thread_flush(self):
        now = [1000.0]
        r = Recorder(self.dir, require_sentinel=False, clock=lambda: now[0], auto_flush=False)
        t = ms(2026, 11, 23, 12, 0)
        r.write("trades", {"n": 1}, t)
        now[0] += 60
        r.write("trades", {"n": 2}, t + 1)
        self.assertEqual(list(read_stream(self.dir, "2026-11-23", "trades")), [])  # caller owns flushing
        buf = r.take_buffer()
        r.write("trades", {"n": 3}, t + 2)  # keeps buffering while the old buffer is written
        r.flush_buffer(buf)
        self.assertEqual([x["data"]["n"] for x in read_stream(self.dir, "2026-11-23", "trades")], [1, 2])
        r.close()
        self.assertEqual(len(list(read_stream(self.dir, "2026-11-23", "trades"))), 3)


if __name__ == "__main__":
    unittest.main()
