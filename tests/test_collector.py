import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from hypeorders.collector import Collector
from hypeorders.config import load_config
from hypeorders.hlapi import InfoClient
from hypeorders.ratelimit import WeightLimiter
from hypeorders.state import CollectorStats, MarketState, build_state, write_state_atomic
from hypeorders.wallets import WalletBook

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
CFG = load_config(str(ROOT / "config.toml"))

MARKET_KEYS = {"coin", "mark", "oracle", "premium_bps", "funding_h", "oi_usd", "oi_chg_15m_pct",
               "vol24h_usd", "ctx_ts", "oracle_changed_ts", "book_ts", "book", "walls", "liq", "recent_events", "vest",
               "display"}
COLLECTOR_KEYS = {"version", "zooms", "vest_errors", "started_at", "last_ws_msg_ts", "ws_reconnects", "weight_used_1m", "count_429",
                  "wallets_known", "recorder", "book_feed", "wallet_schedule"}


def fx(name):
    return json.loads((FIX / f"{name}.json").read_text())


class Clock:
    def __init__(self, s=1_795_400_000.0):
        self.s = s

    def __call__(self):
        return self.s


class FakeRecorder:
    def __init__(self):
        self.rows = []
        self.paused = False

    def write(self, stream, data, ts):
        self.rows.append((stream, data, ts))
        return True

    def streams(self):
        return {s for s, _, _ in self.rows}

    def check_disk(self):
        return "ok"

    def disk_fraction(self):
        return 0.1

    def flush(self):
        pass


class FakeSender:
    def __init__(self):
        self.alerts = []

    def submit(self, alert):
        self.alerts.append(alert)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


class Opener:
    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        return FakeResponse(json.dumps(self.reply(json.loads(req.data))).encode())


def make(tmp, clock=None, pool_cap=420, reply=None, vest=None):
    clock = clock or Clock()
    lim = WeightLimiter(900, clock=clock, pool_caps={"positions": pool_cap, "book": 480})
    opener = Opener(reply or (lambda p: {"assetPositions": []}))
    info = InfoClient(CFG.api_url, lim, opener=opener)
    rec, sender = FakeRecorder(), FakeSender()
    wallets = WalletBook(os.path.join(tmp, "w.db"))
    c = Collector(CFG, ws_connect=None, info=info, recorder=rec, sender=sender, wallets=wallets, clock=clock, vest=vest)
    return c, rec, sender, wallets, opener, clock


class FakeSilentWS:
    def __init__(self):
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def send(self, m):
        self.sent.append(m)

    async def recv(self):
        await asyncio.Event().wait()


class StateTests(unittest.TestCase):
    def test_state_contract_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            state = c.tick_state()
        self.assertEqual(set(state), {"schema_version", "generated_at", "collector", "markets"})
        self.assertEqual(state["schema_version"], 1)
        self.assertEqual(set(state["collector"]), COLLECTOR_KEYS)
        self.assertEqual(set(state["markets"]), {m.coin for m in CFG.markets})
        for m in state["markets"].values():
            self.assertEqual(set(m), MARKET_KEYS)
            self.assertEqual(set(m["walls"]), {"fine", "mid", "wide"})
            self.assertEqual(set(m["liq"]), {"buckets", "coverage", "ts"})
        self.assertEqual(state["markets"]["xyz:SP500"]["display"],
                         {"tiers_usd": {"fine": [1_600_000, 2_200_000], "mid": [1_600_000, 2_200_000],
                                        "wide": [5_000_000, 7_500_000]}, "liq_show_usd": 100_000, "liq_tracked": True})
        self.assertEqual(state["markets"]["xyz:CL"]["display"]["liq_show_usd"], 25_000)
        self.assertEqual(state["collector"]["zooms"], {"fine": None, "mid": 4, "wide": 3})

    def test_build_state_direct(self):
        s = build_state(5, {"x": MarketState(coin="x")}, CollectorStats(started_at=1))
        self.assertEqual(s["generated_at"], 5)
        self.assertEqual(s["markets"]["x"]["book_ts"], {})

    def test_state_write_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "state.json")
            write_state_atomic(path, {"a": 1})
            write_state_atomic(path, {"a": 2})
            self.assertEqual(json.loads(Path(path).read_text()), {"a": 2})
            self.assertEqual(os.listdir(os.path.dirname(path)), ["state.json"])


def feed_fixture():
    return json.loads((FIX / "l2_feed_SP500_mid.json").read_text())


def l2(msg):
    return {"channel": "l2", "data": msg["data"]}


class BookFeedTests(unittest.TestCase):
    """v0.6.0: books come from the `l2` websocket diff feed (~0.5 s, no REST weight). REST is only a
    fallback for stale books and a slow spot-check that the rebuilt book equals REST."""

    def _rest_book(self, coin, t):
        d = json.loads(json.dumps(fx("l2_SP500_wide")[0]["data"]))
        d["coin"], d["time"] = coin, t
        return d

    def _fed(self, tmp, **kw):
        c, rec, *rest = make(tmp, **kw)
        for m in feed_fixture()["messages"]:
            c.handle_message(l2(m), "mid")
        return c, rec

    def test_zoom_subscriptions_use_the_l2_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            self.assertEqual(c.zoom_subscriptions("mid")[0], {"type": "l2", "c": "xyz:SP500", "s": 4})
            self.assertEqual(c.zoom_subscriptions("fine")[0], {"type": "l2", "c": "xyz:SP500"})
            self.assertEqual(len(c.main_subscriptions()) + 3 * len(c.zoom_subscriptions("wide")), 5 * len(c.coins))

    def test_snapshot_then_diffs_publish_the_rebuilt_book(self):
        rest = feed_fixture()["rest"]
        with tempfile.TemporaryDirectory() as tmp:
            c, rec = self._fed(tmp)
            book = c.tick_state()["markets"]["xyz:SP500"]["book"]["mid"]
        self.assertEqual(book["ts"], rest["time"])
        self.assertEqual([b[0] for b in book["bids"]], [float(l["px"]) for l in rest["levels"][0]])
        self.assertEqual([b[1] for b in book["asks"]],
                         [round(float(l["px"]) * float(l["sz"]), 2) for l in rest["levels"][1]])
        self.assertTrue(all(isinstance(b[2], int) and b[2] >= 1 for b in book["bids"] + book["asks"]))
        self.assertEqual(c.stats.book_feed["snapshots"], 1)
        self.assertEqual(c.stats.book_feed["diffs"], len(feed_fixture()["messages"]) - 1)
        self.assertEqual(c.markets["xyz:SP500"].book_ts["mid"], rest["time"])

    def test_diff_before_any_snapshot_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            c.handle_message(l2(feed_fixture()["messages"][5]), "mid")
        self.assertNotIn("mid", c.markets["xyz:SP500"].book)
        self.assertEqual(c.stats.book_feed["diffs"], 0)

    def test_books_recorded_at_most_every_record_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, rec = self._fed(tmp)       # 31 messages at one clock instant
            self.assertEqual(sum(1 for s, _, _ in rec.rows if s == "book_mid"), 1)
            t = c.markets["xyz:SP500"].book_ts["mid"]
            nxt = {"c": "xyz:SP500", "t": t + 500, "l": [[], []], "r": [[], []], "s": "1"}
            c.handle_message({"channel": "l2", "data": {"u": nxt}}, "mid")     # too soon: not recorded
            self.assertEqual(sum(1 for s, _, _ in rec.rows if s == "book_mid"), 1)
            c.clock.s += CFG.book_record_s
            c.handle_message({"channel": "l2", "data": {"u": dict(nxt, t=t + 1000)}}, "mid")
        rows = [d for s, d, _ in rec.rows if s == "book_mid"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[1]), {"coin", "time", "levels"})
        self.assertEqual(rows[1]["time"], t + 1000)

    def test_older_book_never_overwrites_newer(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, rec = self._fed(tmp)
            t = c.markets["xyz:SP500"].book_ts["mid"]
            c.handle_message({"channel": "l2Book", "data": self._rest_book("xyz:SP500", t - 5)}, "mid")
        self.assertEqual(c.markets["xyz:SP500"].book["mid"]["ts"], t)

    def test_spot_check_matches_rest_at_the_same_block_time(self):
        rest = feed_fixture()["rest"]
        with tempfile.TemporaryDirectory() as tmp:
            c, _ = self._fed(tmp, reply=lambda p: rest)
            c.check_wait_s = 0
            verdict = asyncio.run(c.book_check_tick("xyz:SP500", "mid"))
        self.assertEqual(verdict, "ok")
        self.assertEqual(c.stats.book_feed["checks_ok"], 1)
        self.assertEqual(c.info.limiter.used_last_minute("book"), 2)

    def test_spot_check_mismatch_forces_a_resnapshot(self):
        bad = json.loads(json.dumps(feed_fixture()["rest"]))
        bad["levels"][0][3]["sz"] = "123456.0"
        with tempfile.TemporaryDirectory() as tmp:
            c, _ = self._fed(tmp, reply=lambda p: bad)
            c.check_wait_s = 0
            verdict = asyncio.run(c.book_check_tick("xyz:SP500", "mid"))
        self.assertEqual(verdict, "mismatch")
        self.assertEqual(c.stats.book_feed["checks_mismatch"], 1)
        self.assertIn("xyz:SP500", c.resnap_due["mid"])

    def test_spot_check_at_a_time_the_feed_never_had_is_not_judged(self):
        other = json.loads(json.dumps(feed_fixture()["rest"]))
        other["time"] += 777
        with tempfile.TemporaryDirectory() as tmp:
            c, _ = self._fed(tmp, reply=lambda p: other)
            c.check_wait_s = 0
            verdict = asyncio.run(c.book_check_tick("xyz:SP500", "mid"))
        self.assertEqual(verdict, "unseen")
        self.assertEqual(c.stats.book_feed["checks_unseen"], 1)
        self.assertNotIn("xyz:SP500", c.resnap_due["mid"])

    def test_fallback_polls_only_books_the_feed_is_not_refreshing(self):
        seen = []
        def reply(p):
            seen.append((p["coin"], p.get("nSigFigs")))
            return self._rest_book(p["coin"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            c, _ = self._fed(tmp, reply=reply)
            for z in CFG.zooms:
                c.zoom_ws_up[z] = True
            n = asyncio.run(c.book_fallback_tick())
            self.assertEqual(n, 3 * len(c.coins) - 1)                 # never-fed books are stale
            self.assertNotIn(("xyz:SP500", 4), seen)                   # the live feed book is not polled
            for coin in c.coins:
                for z in CFG.zooms:
                    c.book_rx[(coin, z)] = c.now_ms()
            used = c.info.limiter.used_last_minute("book")
            self.assertEqual(asyncio.run(c.book_fallback_tick()), 0)
            self.assertEqual(c.info.limiter.used_last_minute("book"), used)
            c.clock.s += CFG.book_stale_s + 1                          # feed silent past a resnap cycle
            self.assertEqual(asyncio.run(c.book_fallback_tick()), 3 * len(c.coins))
            self.assertEqual(c.stats.book_feed["fallback_polls"], 6 * len(c.coins) - 1)

    def test_fallback_is_quick_when_the_zoom_socket_is_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, _ = self._fed(tmp, reply=lambda p: self._rest_book(p["coin"], 1))
            for coin in c.coins:
                for z in CFG.zooms:
                    c.book_rx[(coin, z)] = c.now_ms()
            c.zoom_ws_up.update({"fine": True, "mid": False, "wide": True})
            c.clock.s += 2 * CFG.book_poll_s + 0.5
            self.assertEqual(asyncio.run(c.book_fallback_tick()), len(c.coins))   # the mid books only

    def test_fallback_respects_the_book_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp, reply=lambda p: self._rest_book(p["coin"], 5))
            c.info.limiter.pool_caps["book"] = 4          # room for two requests only
            self.assertEqual(asyncio.run(c.book_fallback_tick()), 2)

    def test_state_reports_feed_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, _ = self._fed(tmp)
            bf = c.tick_state()["collector"]["book_feed"]
        self.assertEqual(set(bf), {"snapshots", "diffs", "resnaps", "checks_ok", "checks_mismatch", "checks_unseen",
                                   "fallback_polls"})
        self.assertEqual(bf["snapshots"], 1)


class BookOnlyMarketTests(unittest.TestCase):
    """BTC is a book-only market: book and walls only. It must not cost wallet-polling budget,
    must not fill the wallet book with BTC traders, sends no alerts, and is not on the Liquidations page."""

    def test_btc_is_tracked_book_only(self):
        btc = CFG.market("BTC")
        self.assertEqual(btc.dex, "")
        self.assertFalse(btc.liq)
        self.assertFalse(btc.alerts)
        self.assertTrue(all(m.liq and m.alerts for m in CFG.markets if m.coin != "BTC"))

    def test_wallet_polling_stays_on_liquidation_dexes_but_stats_cover_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
        self.assertEqual(c.dexes, ["xyz"])                 # clearinghouseState per wallet: xyz only
        self.assertEqual(c.ctx_dexes, ["", "xyz"])         # metaAndAssetCtxs fallback: main dex too
        self.assertIn({"type": "activeAssetCtx", "coin": "BTC"}, c.main_subscriptions())
        self.assertIn({"type": "l2", "c": "BTC", "s": 3}, c.zoom_subscriptions("wide"))

    def test_btc_trades_do_not_discover_wallets(self):
        trade = lambda coin, u: {"coin": coin, "px": "61000", "sz": "0.1", "time": 1, "users": [u, u + "b"]}
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, _, wallets, *_ = make(tmp)
            c.handle_message({"channel": "trades", "data": [trade("BTC", "0xbtc")]})
            self.assertEqual(wallets.count(), 0)
            c.handle_message({"channel": "trades", "data": [trade("xyz:SP500", "0xes")]})
            self.assertEqual(wallets.count(), 2)
        self.assertEqual(sum(1 for s, _, _ in rec.rows if s == "trades"), 2)   # BTC trades still recorded

    def test_btc_wall_events_reach_the_panel_but_send_no_alert(self):
        from hypeorders.walls import Wall, WallEvent
        w = Wall(side="bid", px=60000.0, size=100.0, usd=6_000_000.0, orders=9, first_seen=0, last_seen=0,
                 peak_usd=6_000_000.0, status="active")
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, sender, *_ = make(tmp)
            c.markets["BTC"].mark = 60010.0
            c._on_wall_events("BTC", "mid", [WallEvent(kind="appeared", coin="BTC", zoom="mid", wall=w, ts=1, dist_bps=-1.7)])
        self.assertEqual(c.markets["BTC"].recent_events[0]["kind"], "wall_appeared")
        self.assertEqual(sender.alerts, [])
        self.assertFalse(any(s == "alerts" for s, _, _ in rec.rows))

    def test_btc_has_no_liquidation_block_and_is_not_on_the_liquidations_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, *_ = make(tmp)
            for coin in c.coins:
                c.markets[coin].mark, c.markets[coin].oi_usd = 100.0, 1e6
            state = c.tick_state()
            liq = c.tick_liq()
            c.record_liqmap()
        self.assertFalse(state["markets"]["BTC"]["display"]["liq_tracked"])
        self.assertTrue(state["markets"]["xyz:SP500"]["display"]["liq_tracked"])
        self.assertIsNone(state["markets"]["BTC"]["liq"]["coverage"])
        self.assertIsNotNone(state["markets"]["xyz:SP500"]["liq"]["coverage"])
        self.assertNotIn("BTC", liq["markets"])
        self.assertEqual(set(liq["markets"]), {m.coin for m in CFG.markets if m.liq})
        self.assertNotIn("BTC", {d["coin"] for s, d, _ in rec.rows if s == "liqmap"})


class ResnapWS(FakeSilentWS):
    """Answers pings so a quiet socket stays up; records everything sent."""
    def __init__(self):
        super().__init__()
        self.q = asyncio.Queue()

    async def send(self, m):
        self.sent.append(json.loads(m))
        if self.sent[-1].get("method") == "ping":
            await self.q.put(json.dumps({"channel": "pong"}))

    async def recv(self):
        return await self.q.get()


class ResnapTests(unittest.TestCase):
    def _run(self, c, secs, before=None):
        ws = ResnapWS()
        c.ws_connect = lambda url, **kw: ws
        c.ping_s = 0.01

        async def run():
            task = asyncio.create_task(c.ws_loop("book-mid", c.zoom_subscriptions("mid"), zoom="mid"))
            await asyncio.sleep(0.05)
            if before:
                before()
            await asyncio.sleep(secs)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(run())
        return [m for m in ws.sent if m.get("method") in ("subscribe", "unsubscribe")]

    def test_every_book_is_resubscribed_each_resnap_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            c.resnap_s = 0.1
            sent = self._run(c, 0.25)
        unsubs = [m["subscription"] for m in sent if m["method"] == "unsubscribe"]
        self.assertGreaterEqual(len(unsubs), len(c.coins))
        self.assertEqual({u["c"] for u in unsubs}, set(c.coins))
        i = next(k for k, m in enumerate(sent) if m["method"] == "unsubscribe")
        self.assertEqual(sent[i + 1], {"method": "subscribe", "subscription": sent[i]["subscription"]})
        self.assertTrue(c.zoom_ws_up["mid"])
        self.assertGreaterEqual(c.stats.book_feed["resnaps"], len(c.coins))

    def test_a_forced_resnap_resubscribes_just_that_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            c.resnap_s = 3600
            sent = self._run(c, 0.1, before=lambda: c.resnap_due["mid"].add("xyz:CL"))
        unsubs = [m["subscription"] for m in sent if m["method"] == "unsubscribe"]
        self.assertEqual(unsubs, [{"type": "l2", "c": "xyz:CL", "s": 4}])
        self.assertEqual(c.resnap_due["mid"], set())


class VestTickTests(unittest.TestCase):
    """Vest view: the collector samples Vest's ES/NQ price and HL's mark together every 15 s."""

    class FakeVest:
        def __init__(self, quotes):
            self.quotes, self.count_errors = quotes, 0

        def fetch(self):
            if self.quotes is None:
                self.count_errors += 1
            return self.quotes

    Q = {"xyz:SP500": {"symbol": "SPX-USD-PERP", "mark_px": 7098.87, "index_px": 7098.88, "funding_h": 7.3e-7, "status": "TRADING"},
         "xyz:XYZ100": {"symbol": "NDX-USD-PERP", "mark_px": 25915.0, "index_px": 25903.12, "funding_h": 8.5e-6, "status": "TRADING"}}

    def _marks(self, c):
        for coin, px in (("xyz:SP500", 7087.7), ("xyz:XYZ100", 25854.0), ("xyz:CL", 82.676), ("xyz:BRENTOIL", 89.192)):
            c.markets[coin].mark = px

    def test_tick_sets_factor_on_es_and_nq_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp, vest=self.FakeVest(self.Q))
            self._marks(c)
            asyncio.run(c.vest_tick())
            st = c.tick_state()
        sp = st["markets"]["xyz:SP500"]["vest"]
        self.assertEqual(set(sp), {"symbol", "mark_px", "index_px", "funding_h", "status", "factor", "basis_bps", "ref_mark", "ts"})
        self.assertAlmostEqual(sp["factor"], 7098.87 / 7087.7, places=9)
        self.assertEqual(sp["ts"], c.now_ms())
        self.assertAlmostEqual(st["markets"]["xyz:XYZ100"]["vest"]["factor"], 25915.0 / 25854.0, places=9)
        self.assertIsNone(st["markets"]["xyz:CL"]["vest"])            # oil not wired
        self.assertIsNone(st["markets"]["xyz:BRENTOIL"]["vest"])

    def test_liquidations_file_carries_the_same_vest_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp, vest=self.FakeVest(self.Q))
            self._marks(c)
            asyncio.run(c.vest_tick())
            liq = c.tick_liq()
        self.assertEqual(liq["markets"]["xyz:SP500"]["vest"], c.markets["xyz:SP500"].vest)
        self.assertIsNone(liq["markets"]["xyz:CL"]["vest"])

    def test_failed_refresh_keeps_last_good_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = self.FakeVest(self.Q)
            c, *_ = make(tmp, vest=fake)
            self._marks(c)
            asyncio.run(c.vest_tick())
            good = c.markets["xyz:SP500"].vest
            fake.quotes = None
            asyncio.run(c.vest_tick())
            st = c.tick_state()                                         # state still builds
        self.assertIs(c.markets["xyz:SP500"].vest, good)
        self.assertEqual(st["collector"]["vest_errors"], 1)

    def test_disabled_means_null_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp, vest=None)
            self._marks(c)
            asyncio.run(c.vest_tick())
            st = c.tick_state()
        self.assertTrue(all(m["vest"] is None for m in st["markets"].values()))


class LiqFileTests(unittest.TestCase):
    def _seed(self, c):
        from hypeorders.liqmap import Position
        m = c.markets["xyz:SP500"]
        m.mark, m.oi_usd = 7000.0, 1_000_000.0
        c.liqmap.set_reference("xyz:SP500", 7000.0)
        c.liqmap.set_positions("0xa", [
            Position("0xa", "xyz:SP500", 1.0, 100_000, 6800.0, 10, 5),     # near: drawn
            Position("0xa", "xyz:SP500", -1.0, 50_000, 15000.0, 2, 5),     # >50 % away: beyond
            Position("0xa", "xyz:SP500", 1.0, 25_000, None, 1, 5)])        # never: beyond

    def test_tick_liq_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            self._seed(c)
            doc = c.tick_liq()
        from hypeorders.version import __version__
        self.assertEqual(set(doc), {"schema_version", "generated_at", "version", "markets"})
        self.assertEqual(doc["version"], __version__)
        self.assertEqual(set(doc["markets"]), {m.coin for m in CFG.markets if m.liq})
        sp = doc["markets"]["xyz:SP500"]
        self.assertEqual(set(sp), {"mark", "oi_usd", "coverage", "beyond_usd", "display", "positions", "vest"})
        self.assertIsNone(sp["vest"])                                  # no Vest sample in this test
        self.assertEqual(sp["positions"], [[6800.0, 1, 100_000, 10, 0, 5]])
        self.assertEqual(sp["beyond_usd"], 75_000)
        self.assertEqual(sp["coverage"], {"pct": 0.175, "positions": 3, "wallets": 1})
        self.assertEqual(sp["display"]["liq_show_usd"], 100_000)
        cl = doc["markets"]["xyz:CL"]                  # no mark yet: present, empty, not a crash
        self.assertIsNone(cl["mark"])
        self.assertEqual(cl["positions"], [])

    def test_liqmap_history_recorded_per_market_with_mark(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, *_ = make(tmp)
            self._seed(c)
            c.record_liqmap()
        rows = [d for s, d, _ in rec.rows if s == "liqmap"]
        self.assertEqual(len(rows), 1)                 # only SP500 has a mark
        self.assertEqual(rows[0]["coin"], "xyz:SP500")
        self.assertEqual(rows[0]["bucket_bps"], 25)
        self.assertEqual(rows[0]["mark"], 7000.0)
        self.assertEqual(rows[0]["buckets"], [[6807.5, 100_000, 0.0]])

    def test_liq_written_even_when_state_tick_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            c.liq_path = os.path.join(tmp, "liq.json")
            c.cfg = type(c.cfg)(**{**c.cfg.__dict__, "state_path": os.path.join(tmp, "state.json")})
            c.tick_state = lambda: (_ for _ in ()).throw(RuntimeError("boom"))

            async def run():
                try:
                    await asyncio.wait_for(c.state_loop(), 0.3)
                except asyncio.TimeoutError:
                    pass
            asyncio.run(run())
            self.assertTrue(os.path.exists(c.liq_path))

    def test_liq_path_sits_beside_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
        self.assertEqual(c.liq_path, os.path.join(os.path.dirname(CFG.state_path), "liq.json"))


class RoutingTests(unittest.TestCase):
    def test_message_routing_records_and_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, _, wallets, *_ = make(tmp)
            c.handle_message(fx("ctx_SP500")[0])
            for m in fx("trades_SP500"):
                c.handle_message(m)
            for z in ("fine", "mid", "wide"):
                c.handle_message(fx(f"l2_SP500_{z}")[0], zoom=z)
            self.assertTrue({"trades", "book_fine", "book_mid", "book_wide", "ctx"} <= rec.streams())
            self.assertGreaterEqual(wallets.count(), 2)
            m = c.tick_state()["markets"]["xyz:SP500"]
            self.assertEqual(m["mark"], 7074.0)
            self.assertEqual(m["oracle"], 7069.7)
            self.assertAlmostEqual(m["premium_bps"], (7074.0 - 7069.7) / 7069.7 * 1e4)
            self.assertAlmostEqual(m["oi_usd"], 66294.156 * 7074.0)
            self.assertEqual(set(m["book_ts"]), {"fine", "mid", "wide"})
            self.assertGreater(c.stats.last_ws_msg_ts, 0)

    def test_wall_alert_flows_to_sender_and_recorder(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, sender, _, _, clock = make(tmp)
            clock.s = 1_795_442_400.0  # 2026-11-23 12:00 CT: outside quiet hours
            c.handle_message(fx("ctx_SP500")[0])
            book = fx("l2_SP500_mid")[0]
            c.handle_message(book, zoom="mid")
            clock.s += 61
            later = json.loads(json.dumps(book))
            later["data"]["time"] += 61_000
            c.handle_message(later, zoom="mid")
            alerts = [d for s, d, _ in rec.rows if s == "alerts"]
            near = [a for a in alerts if a["kind"] == "wall_appeared"]
            self.assertTrue(near, "a mid-zoom wall within 30 bps should alert")
            self.assertEqual(len(sender.alerts), len([a for a in alerts if a["suppressed"] is None]))
            ev = c.tick_state()["markets"]["xyz:SP500"]["recent_events"]
            self.assertTrue(ev and ev[0]["kind"].startswith("wall_"))

    def test_oracle_age_reported_when_oracle_flat(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, _, _, _, _, clock = make(tmp)
            t0 = clock.s
            msg = fx("ctx_SP500")[0]
            for i in range(11):
                clock.s = t0 + 60 * i
                c.handle_message(msg)
            m = c.tick_state()["markets"]["xyz:SP500"]
            self.assertEqual(m["oracle_changed_ts"], int(t0 * 1000))
            self.assertEqual(m["ctx_ts"], int((t0 + 600) * 1000))


class PositionsTests(unittest.TestCase):
    def test_positions_tick_respects_pool(self):
        def reply(p):
            return {"assetPositions": [{"position": {"coin": "xyz:SP500", "szi": "10", "positionValue": "70740",
                                                     "liquidationPx": "7060", "leverage": {"value": 20}}}]}
        with tempfile.TemporaryDirectory() as tmp:
            c, rec, _, wallets, opener, clock = make(tmp, pool_cap=10, reply=reply)
            c.handle_message(fx("ctx_SP500")[0])  # mark 7074
            wallets.discover([f"0x{i:02d}" for i in range(20)], int(clock.s * 1000))
            n = asyncio.run(c.positions_tick())
            self.assertEqual(n, 5)
            self.assertEqual(opener.calls, 5)
            self.assertEqual(asyncio.run(c.positions_tick()), 0)
            self.assertEqual(len([r for r in rec.rows if r[0] == "positions"]), 5)
            liq = c.tick_state()["markets"]["xyz:SP500"]["liq"]
            self.assertEqual(liq["coverage"]["wallets_positioned"], 5)
            self.assertEqual([b["px"] for b in liq["buckets"]], [7060.0])


class WalletScheduleWiringTests(unittest.TestCase):
    def test_a_known_wallet_trading_again_is_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, _, _, wallets, _, clock = make(tmp)
            now = int(clock.s * 1000)
            wallets.discover(["0xf"], now)
            wallets.record_poll("0xf", now, 0, None)
            clock.s += 600
            c.handle_message({"channel": "trades", "data": [{"coin": "xyz:SP500", "px": "7000", "sz": "1",
                                                             "time": int(clock.s * 1000), "users": ["0xf", "0xnew"]}]})
            self.assertEqual(sorted(wallets.due(int(clock.s * 1000), 10)), ["0xf", "0xnew"])
            self.assertEqual(c.stats.wallets_known, 1)

    def test_state_carries_schedule_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, _, _, wallets, _, clock = make(tmp)
            wallets.discover(["0xa"], int(clock.s * 1000))
            c.refresh_schedule_stats()
            st = c.tick_state()["collector"]["wallet_schedule"]
        self.assertEqual(st["overdue_by_prio"], {"2": 1})
        self.assertIn("near_oldest_s", st)


class WSTests(unittest.TestCase):
    def test_silent_ws_triggers_reconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            conns = []

            def connect(url, **kw):
                ws = FakeSilentWS()
                conns.append(ws)
                return ws
            c.ws_connect = connect
            c.silence_s = 0.05
            c.backoff_base_s = 0.01

            async def run():
                task = asyncio.create_task(c.ws_loop("main", c.main_subscriptions(), zoom=None))
                await asyncio.sleep(0.4)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            asyncio.run(run())
            self.assertGreaterEqual(c.stats.ws_reconnects, 2)
            self.assertGreaterEqual(len(conns), 2)
            first = [json.loads(m)["subscription"] for m in conns[0].sent if "subscription" in m]
            self.assertIn({"type": "trades", "coin": "xyz:SP500"}, first)
            self.assertIn({"type": "activeAssetCtx", "coin": "xyz:BRENTOIL"}, first)


class PongWS(FakeSilentWS):
    """Quiet socket that answers every ping with a pong, like Hyperliquid."""
    def __init__(self):
        super().__init__()
        self.q = asyncio.Queue()

    async def send(self, m):
        self.sent.append(m)
        if json.loads(m).get("method") == "ping":
            await self.q.put(json.dumps({"channel": "pong"}))

    async def recv(self):
        return await self.q.get()


class KeepAliveTests(unittest.TestCase):
    def test_quiet_but_ponging_socket_is_not_reconnected(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, *_ = make(tmp)
            conns = []
            c.ws_connect = lambda url, **kw: conns.append(PongWS()) or conns[-1]
            c.silence_s, c.ping_s, c.backoff_base_s = 0.3, 0.05, 0.01

            async def run():
                task = asyncio.create_task(c.ws_loop("book-mid", c.zoom_subscriptions("mid"), zoom="mid"))
                await asyncio.sleep(1.0)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            asyncio.run(run())
            self.assertEqual(c.stats.ws_reconnects, 0)
            self.assertEqual(len(conns), 1)
            self.assertGreaterEqual(sum('"ping"' in m for m in conns[0].sent), 5)


class LiqThrottleTests(unittest.TestCase):
    def test_liq_rules_run_at_most_once_per_second_per_market(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, _, _, _, _, clock = make(tmp)
            calls = []
            real = c.engine.on_liq
            c.engine.on_liq = lambda *a, **k: calls.append(a) or real(*a, **k)
            msg = fx("ctx_SP500")[0]
            for i in range(10):
                clock.s += 0.05
                c.handle_message(msg)
            self.assertEqual(len(calls), 1)
            clock.s += 1.0
            c.handle_message(msg)
            self.assertEqual(len(calls), 2)


class RestartTests(unittest.TestCase):
    def test_startup_makes_every_known_wallet_due(self):
        """The liq map is in memory: after a restart every known wallet must be re-polled,
        or the map stays blind until each wallet's old next_due (up to 30 min)."""
        with tempfile.TemporaryDirectory() as tmp:
            c, _, _, wallets, _, clock = make(tmp)
            now = int(clock.s * 1000)
            wallets.discover(["0xa", "0xb"], now)
            wallets.record_poll("0xa", now, 0, None)            # next due in 30 min
            wallets.record_poll("0xb", now, 500_000, 50.0)      # next due in 30 s
            self.assertEqual(wallets.due(now + 1000, 10), [])
            c.startup()
            self.assertEqual(sorted(wallets.due(now + 1000, 10)), ["0xa", "0xb"])


if __name__ == "__main__":
    unittest.main()
