import io
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from hypeorders.alerts import AlertEngine, fmt_usd
from hypeorders.config import load_config
from hypeorders.liqmap import Bucket
from hypeorders.notify import AsyncSender, Notifier
from hypeorders.walls import Wall, WallEvent

ROOT = Path(__file__).resolve().parent.parent
CFG = load_config(str(ROOT / "config.toml"))


def utc_ms(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)


# 2026-11-23 is CST (UTC-6): 12:00 CT = 18:00 UTC, outside quiet hours.
NOON_CT = utc_ms(2026, 11, 23, 18, 0)


class Clock:
    def __init__(self, ms):
        self.ms = ms

    def __call__(self):
        return self.ms


def wall_event(kind="appeared", zoom="mid", dist=12.0, px=7090.0, usd=5_200_000, side="ask",
               first_seen=None, ts=NOON_CT, coin="xyz:SP500"):
    w = Wall(side=side, px=px, size=usd / px, usd=usd, orders=134,
             first_seen=first_seen if first_seen is not None else ts - 34 * 60_000, last_seen=ts,
             peak_usd=usd, status="active")
    return WallEvent(kind=kind, coin=coin, zoom=zoom, wall=w, ts=ts, dist_bps=dist)


def engine(ms=NOON_CT):
    clock = Clock(ms)
    e = AlertEngine(CFG, clock)
    e.set_width("xyz:SP500", 5.0)
    e.set_width("xyz:CL", 0.05)
    return e, clock


class AlertRuleTests(unittest.TestCase):
    def test_wall_alert_zoom_and_distance(self):
        e, _ = engine()
        self.assertEqual(e.on_wall_events([wall_event(zoom="wide")], 7072), [])
        self.assertEqual(e.on_wall_events([wall_event(zoom="fine")], 7072), [])
        self.assertEqual(e.on_wall_events([wall_event(dist=31.0)], 7072), [])
        got = e.on_wall_events([wall_event(dist=-29.9, side="bid", px=7051.0)], 7072)
        self.assertEqual([(a.kind, a.suppressed) for a in got], [("wall_appeared", None)])
        for kind in ("eaten", "pulled"):
            got = e.on_wall_events([wall_event(kind=kind, px=7100.0)], 7072)
            self.assertEqual([a.kind for a in got], [f"wall_{kind}"])

    def test_moved_never_alerts(self):
        e, _ = engine()
        self.assertEqual(e.on_wall_events([wall_event(kind="moved", dist=1.0)], 7072), [])

    def test_liq_near_threshold_per_market(self):
        e, _ = engine()
        sp_small = Bucket(px=7060.0, long_usd=900_000, short_usd=0, wallets=3, dist_bps=-17.0)
        sp_big = Bucket(px=7060.0, long_usd=600_000, short_usd=500_000, wallets=4, dist_bps=-17.0)
        sp_far = Bucket(px=7000.0, long_usd=5_000_000, short_usd=0, wallets=9, dist_bps=-101.0)
        self.assertEqual(e.on_liq("xyz:SP500", 7072, 7072, [sp_small, sp_far]), [])
        self.assertEqual([a.kind for a in e.on_liq("xyz:SP500", 7072, 7072, [sp_big])], ["liq_near"])
        cl = Bucket(px=83.0, long_usd=260_000, short_usd=0, wallets=2, dist_bps=-10.0)
        self.assertEqual([a.kind for a in e.on_liq("xyz:CL", 83.08, 83.08, [cl])], ["liq_near"])

    def test_liq_crossed_straddle(self):
        e, _ = engine()
        b = Bucket(px=7060.0, long_usd=2_000_000, short_usd=0, wallets=5, dist_bps=-1.0)
        got = e.on_liq("xyz:SP500", 7062.0, 7059.0, [b])
        self.assertEqual([a.kind for a in got], ["liq_crossed"])  # crossed replaces near
        self.assertEqual(e.on_liq("xyz:SP500", None, 7059.0, [Bucket(7300.0, 2e6, 0, 5, 340)]), [])

    def test_cooldown_suppresses_repeat_then_releases(self):
        e, clock = engine()
        ev = wall_event()
        self.assertIsNone(e.on_wall_events([ev], 7072)[0].suppressed)
        clock.ms += 600_000
        self.assertEqual(e.on_wall_events([ev], 7072)[0].suppressed, "cooldown")
        clock.ms += 301_000  # 901 s after the first
        self.assertIsNone(e.on_wall_events([ev], 7072)[0].suppressed)
        # a different price bucket is a different key
        self.assertIsNone(e.on_wall_events([wall_event(px=7120.0)], 7072)[0].suppressed)

    def test_quiet_hours_wrap_midnight(self):
        cases = [  # (utc instant, quiet?)  -- CST (UTC-6) in November, CDT (UTC-5) in July
            (utc_ms(2026, 11, 24, 5, 30), True),    # 23:30 CST
            (utc_ms(2026, 11, 24, 11, 59), True),   # 05:59 CST
            (utc_ms(2026, 11, 24, 12, 0), False),   # 06:00 CST
            (utc_ms(2026, 11, 24, 3, 59), False),   # 21:59 CST
            (utc_ms(2026, 7, 15, 4, 30), True),     # 23:30 CDT
            (utc_ms(2026, 7, 15, 10, 59), True),    # 05:59 CDT
            (utc_ms(2026, 7, 15, 11, 0), False),    # 06:00 CDT
            (utc_ms(2026, 7, 15, 2, 59), False),    # 21:59 CDT
        ]
        for ms, quiet in cases:
            e, _ = engine(ms)
            a = e.on_wall_events([wall_event(ts=ms)], 7072)[0]
            self.assertEqual(a.suppressed, "quiet" if quiet else None, datetime.fromtimestamp(ms / 1000, timezone.utc))
            self.assertEqual(e.deliverable([a]), [] if quiet else [a])

    def test_text_format(self):
        e, _ = engine()
        a = e.on_wall_events([wall_event(dist=25.3)], 7072)[0]
        for part in ("SP500", "ask", "7090", "+25.3 bps", "$5.2M", "34m", CFG.panel_url):
            self.assertIn(part, a.text)
        b = Bucket(px=7060.0, long_usd=3_400_000, short_usd=0, wallets=12, dist_bps=-17.0)
        t = e.on_liq("xyz:SP500", 7072, 7072, [b])[0].text
        for part in ("SP500", "long", "7060", "-17.0 bps", "$3.4M", "12 wallets", CFG.panel_url):
            self.assertIn(part, t)

    def test_fmt_usd(self):
        self.assertEqual(fmt_usd(5_204_000), "$5.2M")
        self.assertEqual(fmt_usd(950_000), "$950k")
        self.assertEqual(fmt_usd(512), "$512")

    def test_disk_warn_once_per_utc_day_and_not_quiet(self):
        e, clock = engine(utc_ms(2026, 11, 24, 5, 30))  # inside quiet hours
        a = e.disk_alert(0.83)
        self.assertEqual((a.kind, a.suppressed), ("disk_warn", None))
        self.assertIn("83%", a.text)
        clock.ms += 3_600_000
        self.assertIsNone(e.disk_alert(0.85))
        clock.ms += 24 * 3_600_000
        self.assertIsNotNone(e.disk_alert(0.86))


class NotifierTests(unittest.TestCase):
    def _files(self, tmp, token="123:SECRET-TOKEN", chat="42"):
        tf, cf = Path(tmp) / "token", Path(tmp) / "chat"
        tf.write_text(token)
        cf.write_text(chat)
        return str(tf), str(cf)

    def test_notifier_token_never_logged(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tf, cf = self._files(tmp)
            logs = []
            n = Notifier(tf, cf, log=logs.append)

            def boom(method, payload):
                raise RuntimeError("failed calling https://api.telegram.org/bot123:SECRET-TOKEN/sendMessage")
            n._call = boom
            self.assertFalse(n.send("hello"))

            def http(method, payload):
                raise urllib.error.HTTPError("https://api.telegram.org/bot123:SECRET-TOKEN/sendMessage",
                                             401, "Unauthorized", {}, io.BytesIO(b'{"ok":false}'))
            n._call = http
            self.assertFalse(n.send("hello"))
            self.assertEqual(n.failed, 2)
            self.assertTrue(logs)
            self.assertFalse(any("SECRET" in line for line in logs), logs)

    def test_not_configured_is_false_not_exception(self):
        logs = []
        n = Notifier("/nonexistent/token", "/nonexistent/chat", log=logs.append)
        self.assertFalse(n.send("x"))
        self.assertIn("not configured", logs[0])

    def test_async_sender_never_blocks(self):
        class Slow:
            def __init__(self):
                self.sent = 0

            def send(self, text):
                time.sleep(0.05)
                self.sent += 1
                return True

        slow = Slow()
        s = AsyncSender(slow, maxsize=100)
        e, _ = engine()
        alert = e.on_wall_events([wall_event()], 7072)[0]
        t0 = time.perf_counter()
        for _ in range(200):
            s.submit(alert)
        self.assertLess(time.perf_counter() - t0, 0.05)
        self.assertLessEqual(s.dropped, 101)
        self.assertGreaterEqual(s.dropped, 99)
        s.stop()


if __name__ == "__main__":
    unittest.main()
