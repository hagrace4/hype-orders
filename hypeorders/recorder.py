"""Append-only raw capture: everything the panel is computed from, replayable later.

Layout: <data_dir>/raw/YYYY-MM-DD/<stream>.jsonl.gz (UTC day of the record's ts),
one gzip member per flush, envelope {"v": 1, "ts": ms, "stream": name, "data": {...}}.

The recorder refuses to start unless <data_dir>/.hodata exists. That file lives on the
dedicated data disk; if the disk is not mounted the directory is an empty folder on the
root filesystem (and inside the container a bind mount looks mounted either way), so
the sentinel is the only check that tells the two apart.
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import time
from datetime import datetime, timezone
from typing import Iterator

SCHEMA_VERSION = 1
SENTINEL = ".hodata"
FLUSH_S = 5.0


class DataDirNotMounted(RuntimeError):
    pass


def _day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


class Recorder:
    def __init__(self, data_dir: str, require_sentinel: bool = True, clock=time.time,
                 disk_usage=shutil.disk_usage, warn: float = 0.80, stop: float = 0.95,
                 auto_flush: bool = True):
        sentinel = os.path.join(data_dir, SENTINEL)
        if require_sentinel and not os.path.exists(sentinel):
            raise DataDirNotMounted(f"{sentinel} missing: data disk not mounted? refusing to record")
        self.data_dir = data_dir
        self.sentinel = sentinel
        self.require_sentinel = require_sentinel
        self.auto_flush = auto_flush
        self.clock = clock
        self.disk_usage = disk_usage
        self.warn, self.stop = warn, stop
        self.paused = False
        self._buf: dict[tuple[str, str], list[bytes]] = {}
        self._last_flush = clock()
        self.bytes_written = 0

    def write(self, stream: str, data, ts: int) -> bool:
        if self.paused:
            return False
        line = json.dumps({"v": SCHEMA_VERSION, "ts": ts, "stream": stream, "data": data},
                          separators=(",", ":")).encode() + b"\n"
        self._buf.setdefault((_day(ts), stream), []).append(line)
        if self.auto_flush and self.clock() - self._last_flush >= FLUSH_S:
            self.flush()
        return True

    def take_buffer(self) -> dict:
        """Swap out the pending records so they can be written off the event loop."""
        buf, self._buf = self._buf, {}
        self._last_flush = self.clock()
        return buf

    def flush(self) -> None:
        self.flush_buffer(self.take_buffer())

    def flush_buffer(self, buf: dict) -> None:
        if self.require_sentinel and not os.path.exists(self.sentinel):
            return  # disk gone: never write into the bare directory on the root fs
        for (day, stream), lines in buf.items():
            if not lines:
                continue
            d = os.path.join(self.data_dir, "raw", day)
            os.makedirs(d, exist_ok=True)
            blob = gzip.compress(b"".join(lines))
            with open(os.path.join(d, f"{stream}.jsonl.gz"), "ab") as fh:
                fh.write(blob)
            self.bytes_written += len(blob)

    def disk_fraction(self) -> float:
        u = self.disk_usage(self.data_dir)
        return u.used / u.total if u.total else 1.0

    def check_disk(self) -> str:
        if self.require_sentinel and not os.path.exists(self.sentinel):
            self.paused = True  # the data disk disappeared at runtime
            return "stop"
        f = self.disk_fraction()
        if f >= self.stop:
            if not self.paused:
                self.flush()
            self.paused = True
            return "stop"
        self.paused = False
        return "warn" if f >= self.warn else "ok"

    def close(self) -> None:
        self.flush()


def read_stream(data_dir: str, day: str, stream: str) -> Iterator[dict]:
    path = os.path.join(data_dir, "raw", day, f"{stream}.jsonl.gz")
    if not os.path.exists(path):
        return
    with gzip.open(path, "rb") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)
