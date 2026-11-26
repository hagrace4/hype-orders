"""Every wallet ever seen trading the tracked markets, and when to poll it next.

SQLite on the state volume, so the set survives restarts and only grows. The poll
schedule spends the positions weight budget where liquidations could actually happen:
big positions near price often, far/small ones rarely, flat wallets on a slow sweep.

v0.8.0: the budget (~210 polls/min) is far smaller than the wallet set wants, so overdue wallets
are polled by priority, most important first, and a short budget starves the small and far ones,
never the ones near liquidation. A wallet's position can only change in our coins by trading,
which we see: flat wallets are re-checked when they trade again (at most every 5 min), not on a
30-minute timer (measured 2026-11-24: 6,519 of 10,662 wallets flat; 71 held 81% of notional).
"""
from __future__ import annotations

import sqlite3
from typing import Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS wallets (
    user TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_polled INTEGER,
    next_due INTEGER NOT NULL,
    last_notional REAL NOT NULL DEFAULT 0,
    min_dist_bps REAL,
    prio INTEGER NOT NULL DEFAULT 2
);
CREATE INDEX IF NOT EXISTS wallets_due ON wallets(next_due);
"""


NEW_PRIO = 2            # never polled, or traded since the last poll: position unknown
REARM_MS = 300_000      # a wallet trading again is re-checked at most every 5 min


def poll_plan(notional_usd: float, min_dist_bps: float | None) -> tuple[int, int]:
    """(seconds until the next poll, priority: lower is polled first when overdue)."""
    near1 = min_dist_bps is not None and min_dist_bps <= 100
    near3 = min_dist_bps is not None and min_dist_bps <= 300
    if notional_usd <= 0:
        return 86_400, 6                        # flat: re-checked when it trades
    if notional_usd < 5_000:
        return 14_400, 5                        # dust: never a visible cluster
    if notional_usd < 25_000:
        return (300, 4) if near3 else (3_600, 4)
    if near1:
        return (30, 0) if notional_usd >= 100_000 else (60, 1)
    if near3:
        return 120, 1
    return (600, 3) if notional_usd >= 1_000_000 else (900, 3)


def poll_interval_s(notional_usd: float, min_dist_bps: float | None) -> int:
    return poll_plan(notional_usd, min_dist_bps)[0]


class WalletBook:
    def __init__(self, db_path: str, clock=None):
        self.db = sqlite3.connect(db_path)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(wallets)")}
        if cols and "prio" not in cols:          # v0.7 database: add priorities from the last poll
            self.db.execute("ALTER TABLE wallets ADD COLUMN prio INTEGER NOT NULL DEFAULT 2")
            rows = self.db.execute("SELECT user, last_notional, min_dist_bps FROM wallets WHERE last_polled IS NOT NULL").fetchall()
            self.db.executemany("UPDATE wallets SET prio = ? WHERE user = ?",
                                [(poll_plan(n or 0.0, d)[1], u) for u, n, d in rows])
        self.db.executescript(SCHEMA)
        self.db.execute("CREATE INDEX IF NOT EXISTS wallets_prio_due ON wallets(prio, next_due)")
        self.db.commit()
        self.rearmed = 0

    def discover(self, users: Iterable[str], ts: int) -> int:
        """Add new wallets (due now). A known wallet trading again is due now too (its position just
        changed), at most every REARM_MS. Returns the number of new wallets."""
        users = list(users)
        before = self.count()
        self.db.executemany("INSERT OR IGNORE INTO wallets(user, first_seen, next_due) VALUES (?, ?, ?)",
                            [(u, ts, ts) for u in users])
        cur = self.db.executemany(
            f"UPDATE wallets SET next_due = ?, prio = MIN(prio, {NEW_PRIO}) WHERE user = ? AND next_due > ? "
            "AND last_polled IS NOT NULL AND last_polled <= ?", [(ts, u, ts, ts - REARM_MS) for u in users])
        self.rearmed += max(cur.rowcount, 0)
        self.db.commit()
        return self.count() - before

    def due(self, now: int, limit: int) -> list[str]:
        rows = self.db.execute("SELECT user FROM wallets WHERE next_due <= ? "
                               "ORDER BY prio, next_due, first_seen, user LIMIT ?", (now, max(limit, 0)))
        return [r[0] for r in rows]

    def record_poll(self, user: str, now: int, notional_usd: float, min_dist_bps: float | None) -> None:
        every_s, prio = poll_plan(notional_usd, min_dist_bps)
        self.db.execute("UPDATE wallets SET last_polled = ?, next_due = ?, last_notional = ?, "
                        "min_dist_bps = ?, prio = ? WHERE user = ?",
                        (now, now + every_s * 1000, notional_usd, min_dist_bps, prio, user))
        self.db.commit()

    def reset_due(self, now: int) -> int:
        """Make every known wallet due (after a restart the in-memory liq map is empty)."""
        cur = self.db.execute("UPDATE wallets SET next_due = ? WHERE next_due > ?", (now, now))
        self.db.commit()
        return cur.rowcount

    def schedule_stats(self, now: int) -> dict:
        """Overdue wallets per priority, and how stale the near-liquidation (prio 0-1) checks are."""
        over = {str(p): n for p, n in self.db.execute(
            "SELECT prio, COUNT(*) FROM wallets WHERE next_due <= ? GROUP BY prio ORDER BY prio", (now,))}
        n, oldest = self.db.execute("SELECT COUNT(*), MIN(last_polled) FROM wallets WHERE prio <= 1 AND last_polled IS NOT NULL").fetchone()
        return {"overdue_by_prio": over, "near_wallets": n,
                "near_oldest_s": None if oldest is None else round((now - oldest) / 1000), "rearmed": self.rearmed}

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM wallets").fetchone()[0]

    def close(self) -> None:
        self.db.close()
