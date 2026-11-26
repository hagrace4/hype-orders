import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from hypeorders.server import make_server


def get(url, method="GET"):
    req = urllib.request.Request(url, method=method, data=b"x" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state.json")
        self.static = os.path.join(self.tmp.name, "html")
        os.makedirs(self.static)
        Path(self.static, "index.html").write_text("<p id=ho-cards>hi</p>")
        self.srv = None

    def start(self, static=None):
        self.srv = make_server("127.0.0.1", 0, self.state, static_dir=static)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
        self.tmp.cleanup()

    def write_state(self, generated_age_s, ws_age_s):
        now = int(time.time() * 1000)
        Path(self.state).write_text(json.dumps({
            "schema_version": 1, "generated_at": now - generated_age_s * 1000,
            "collector": {"last_ws_msg_ts": now - ws_age_s * 1000}, "markets": {}}))

    def test_state_served_no_store(self):
        self.write_state(1, 1)
        self.start()
        code, headers, body = get(self.base + "/api/state")
        self.assertEqual(code, 200)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        doc = json.loads(body)
        self.assertEqual(doc["schema_version"], 1)
        self.assertIn("served_at", doc)

    def test_liq_served_no_store_with_served_at(self):
        liq = os.path.join(self.tmp.name, "liq.json")
        Path(liq).write_text(json.dumps({"schema_version": 1, "generated_at": 1, "markets": {"xyz:SP500": {"positions": []}}}))
        self.srv = make_server("127.0.0.1", 0, self.state, liq_path=liq)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        code, headers, body = get(base + "/api/liq")
        self.assertEqual(code, 200)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        doc = json.loads(body)
        self.assertIn("served_at", doc)
        self.assertEqual(doc["markets"]["xyz:SP500"]["positions"], [])
        self.assertEqual(get(base + "/api/liq", "POST")[0], 405)

    def test_liq_missing_503(self):
        self.srv = make_server("127.0.0.1", 0, self.state, liq_path=os.path.join(self.tmp.name, "nope.json"))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        code, _, _ = get(f"http://127.0.0.1:{self.srv.server_address[1]}/api/liq")
        self.assertEqual(code, 503)

    def test_liq_path_defaults_beside_state(self):
        Path(os.path.join(self.tmp.name, "liq.json")).write_text('{"markets": {}}')
        self.start()
        self.assertEqual(get(self.base + "/api/liq")[0], 200)

    def test_healthz_reports_version(self):
        from hypeorders.version import __version__
        self.write_state(1, 1)
        self.start()
        code, _, body = get(self.base + "/api/healthz")
        self.assertEqual(json.loads(body)["version"], __version__)

    def test_state_missing_503(self):
        self.start()
        code, _, body = get(self.base + "/api/state")
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(body), {"error": "no state yet"})
        Path(self.state).write_text("{not json")
        self.assertEqual(get(self.base + "/api/state")[0], 503)

    def test_healthz_fresh_200_stale_503(self):
        self.write_state(2, 3)
        self.start()
        code, _, body = get(self.base + "/api/healthz")
        self.assertEqual(code, 200)
        doc = json.loads(body)
        self.assertTrue(doc["ok"])
        self.assertLess(doc["data_age_s"], 5)
        # The state writer ticks every second even when the feed is dead, so liveness is
        # the OLDER of the two producer timestamps: both must be fresh.
        self.write_state(1, 45)
        code, _, body = get(self.base + "/api/healthz")
        self.assertEqual(code, 503)
        self.assertFalse(json.loads(body)["ok"])
        self.write_state(45, 1)
        self.assertEqual(get(self.base + "/api/healthz")[0], 503)

    def test_healthz_no_state_503(self):
        self.start()
        self.assertEqual(get(self.base + "/api/healthz")[0], 503)

    def test_post_405(self):
        self.write_state(1, 1)
        self.start()
        self.assertEqual(get(self.base + "/api/state", method="POST")[0], 405)
        self.assertEqual(get(self.base + "/api/healthz", method="DELETE")[0], 405)

    def test_unknown_404(self):
        self.start()
        self.assertEqual(get(self.base + "/api/nope")[0], 404)
        self.assertEqual(get(self.base + "/")[0], 404)

    def test_static_only_when_flag(self):
        self.start(static=self.static)
        code, headers, body = get(self.base + "/")
        self.assertEqual(code, 200)
        self.assertIn(b"ho-cards", body)
        self.assertEqual(get(self.base + "/../state.json")[0], 404)

    def test_static_serves_icons_with_real_content_types(self):
        Path(self.static, "favicon.svg").write_text("<svg/>")
        Path(self.static, "favicon.ico").write_bytes(b"ico")
        self.start(static=self.static)
        code, headers, _ = get(self.base + "/favicon.svg")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "image/svg+xml")
        self.assertEqual(get(self.base + "/favicon.ico")[0], 200)


if __name__ == "__main__":
    unittest.main()
