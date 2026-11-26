"""Telegram delivery, adapted from solana_desk/telegram.py.

- The token is read from a file and never logged, returned or put in an exception text.
- The alert engine owns cooldown; this module only sends.
- AsyncSender keeps sends off the collector's loop: submit() never blocks; when the
  queue is full the oldest pending alert is dropped (and counted).

CLI (run once at install):  python -m hypeorders.notify --config config.toml --detect-chat | --test
"""
from __future__ import annotations

import argparse
import json
import pathlib
import queue
import threading
import urllib.error
import urllib.request

API = "https://api.telegram.org/bot{token}/{method}"


class Notifier:
    def __init__(self, token_file: str, chat_file: str, log=print):
        self.token_file = pathlib.Path(token_file)
        self.chat_file = pathlib.Path(chat_file)
        self.log = log
        self.sent = 0
        self.failed = 0

    def _token(self) -> str | None:
        try:
            return self.token_file.read_text().strip() or None
        except OSError:
            return None

    def _chat_id(self) -> str | None:
        try:
            return self.chat_file.read_text().strip() or None
        except OSError:
            return None

    def configured(self) -> tuple[bool, str]:
        if not self._token():
            return False, f"no token at {self.token_file}"
        if not self._chat_id():
            return False, f"no chat id at {self.chat_file} (message the bot, then run --detect-chat)"
        return True, "ok"

    def _call(self, method: str, payload: dict) -> dict:
        token = self._token()
        if not token:
            raise RuntimeError("no token configured")
        req = urllib.request.Request(API.format(token=token, method=method), json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)

    def send(self, text: str) -> bool:
        ok, why = self.configured()
        if not ok:
            self.log(f"notify: not configured: {why}")
            return False
        try:
            self._call("sendMessage", {"chat_id": self._chat_id(), "text": text,
                                       "disable_web_page_preview": True})
        except urllib.error.HTTPError as exc:
            self.failed += 1
            self.log(f"notify: send failed: http {exc.code}")
            return False
        except Exception as exc:  # never str(exc): urllib errors can carry the URL
            self.failed += 1
            self.log(f"notify: send failed: {type(exc).__name__}")
            return False
        self.sent += 1
        return True

    def detect_chat(self) -> str | None:
        updates = self._call("getUpdates", {"limit": 20})
        for update in updates.get("result", []):
            for key in ("message", "channel_post", "edited_message"):
                chat = (update.get(key) or {}).get("chat")
                if chat and chat.get("id"):
                    self.chat_file.parent.mkdir(parents=True, exist_ok=True)
                    self.chat_file.write_text(str(chat["id"]))
                    self.chat_file.chmod(0o600)
                    return str(chat["id"])
        return None


class AsyncSender:
    def __init__(self, notifier, maxsize: int = 100):
        self.notifier = notifier
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="telegram-sender", daemon=True)
        self._thread.start()

    def submit(self, alert) -> None:
        while True:
            try:
                self.q.put_nowait(alert.text)
                return
            except queue.Full:
                try:
                    self.q.get_nowait()
                    self.dropped += 1
                except queue.Empty:
                    pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                text = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.notifier.send(text)
            except Exception:
                pass  # Notifier already counts and logs; the sender must never die

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


def main() -> None:
    from .config import load_config
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--detect-chat", action="store_true")
    g.add_argument("--test", action="store_true")
    args = ap.parse_args()
    cfg = load_config(args.config)
    n = Notifier(cfg.token_file, cfg.chat_file)
    if args.detect_chat:
        chat = n.detect_chat()
        print(f"chat id saved to {cfg.chat_file}" if chat else "no chat found: send the bot a message first")
    else:
        print("sent" if n.send("hype-orders: test page") else "send failed (see log line above)")


if __name__ == "__main__":
    main()
