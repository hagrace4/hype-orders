"""Read-only HTTP API over state.json (stdlib http.server).

    python -m hypeorders.server --bind 0.0.0.0 --port 8095 --state /state/state.json [--static DIR]

GET /api/state    -> state.json + served_at, no-store; 503 until the collector has written one
GET /api/healthz  -> 200 while the producer is fresh, else 503 (same body, ok=false)
GET /api/liq      -> liq.json (known liquidation positions, Liquidations page) + served_at; 503 until written
Anything but GET/HEAD -> 405. The server never writes.

Liveness is the OLDER of the collector's last WS message and the state file's
generated_at: the state writer ticks every second even when the feed is dead, so the
newer of the two would report a dead feed as healthy.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .version import __version__

FRESH_S = 30


def _read_state(path: str) -> dict | None:
    try:
        with open(path) as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def data_age_s(doc: dict, now_ms: int) -> float | None:
    ts = [doc.get("generated_at"), (doc.get("collector") or {}).get("last_ws_msg_ts")]
    if any(not isinstance(t, (int, float)) for t in ts):
        return None
    return (now_ms - min(ts)) / 1000


def make_server(bind: str, port: int, state_path: str, static_dir: str | None = None,
                liq_path: str | None = None) -> ThreadingHTTPServer:
    liq_path = liq_path or os.path.join(os.path.dirname(state_path), "liq.json")
    static_root = os.path.realpath(static_dir) if static_dir else None

    class Handler(BaseHTTPRequestHandler):
        server_version = "hype-orders"
        sys_version = ""

        def log_message(self, format, *args):  # quiet: the page polls every 2 s
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json", head: bool = False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _json(self, code: int, doc: dict, head: bool = False):
            self._send(code, json.dumps(doc, separators=(",", ":")).encode(), head=head)

        def _get(self, head: bool):
            path = self.path.split("?", 1)[0]
            now = int(time.time() * 1000)
            if path == "/api/state":
                doc = _read_state(state_path)
                if doc is None:
                    return self._json(503, {"error": "no state yet"}, head)
                doc["served_at"] = now
                return self._json(200, doc, head)
            if path == "/api/liq":
                doc = _read_state(liq_path)
                if doc is None:
                    return self._json(503, {"error": "no liquidation snapshot yet"}, head)
                doc["served_at"] = now
                return self._json(200, doc, head)
            if path == "/api/healthz":
                doc = _read_state(state_path)
                age = data_age_s(doc, now) if doc else None
                ok = age is not None and age <= FRESH_S
                return self._json(200 if ok else 503, {"ok": ok, "data_age_s": age, "version": __version__}, head)
            if static_root and not path.startswith("/api/"):
                rel = "index.html" if path in ("", "/") else path.lstrip("/")
                full = os.path.realpath(os.path.join(static_root, rel))
                if full.startswith(static_root + os.sep) and os.path.isfile(full):
                    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                    if ctype.startswith("text/"):
                        ctype += "; charset=utf-8"
                    with open(full, "rb") as fh:
                        return self._send(200, fh.read(), ctype, head)
            return self._json(404, {"error": "not found"}, head)

        def do_GET(self):
            self._get(head=False)

        def do_HEAD(self):
            self._get(head=True)

        def _405(self):
            self._json(405, {"error": "read-only"})

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _405

    return ThreadingHTTPServer((bind, port), Handler)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--state", default="/state/state.json")
    ap.add_argument("--liq", default=None, help="default: liq.json beside --state")
    ap.add_argument("--static", default=None, help="local page development only")
    args = ap.parse_args()
    srv = make_server(args.bind, args.port, args.state, args.static, args.liq)
    print(f"server: http://{args.bind}:{args.port} state={args.state} static={args.static}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
