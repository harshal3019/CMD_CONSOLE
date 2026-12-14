"""SQLite state: history of every change, pins and snapshots."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    op TEXT NOT NULL,
    ecosystem TEXT NOT NULL,
    name TEXT NOT NULL,
    from_version TEXT,
    to_version TEXT,
    status TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS pins (
    ecosystem TEXT NOT NULL,
    name TEXT NOT NULL,
    version TEXT,
    ts TEXT NOT NULL,
    PRIMARY KEY (ecosystem, name)
);
CREATE TABLE IF NOT EXISTS snapshots (
    name TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    data TEXT NOT NULL
);
"""


def now() -> str:
    """UTC timestamp in ISO format."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class HistoryEntry:
    """One recorded state change."""

    id: int
    ts: str
    op: str
    ecosystem: str
    name: str
    from_version: str | None
    to_version: str | None
    status: str
    detail: str | None
    scope: str = "global"


class StateDB:
    """Thin wrapper over the smartpm SQLite database."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """Add columns introduced after the first release (idempotent)."""
        cols = {r["name"] for r in c.execute("PRAGMA table_info(history)").fetchall()}
        if "scope" not in cols:
            c.execute("ALTER TABLE history ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ----- history -----------------------------------------------------
    def record(
        self,
        op: str,
        ecosystem: str,
        name: str,
        from_version: str | None,
        to_version: str | None,
        status: str,
        detail: str | None = None,
        scope: str = "global",
    ) -> int:
        """Append a history row and return its id."""
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO history (ts, op, ecosystem, name, from_version, to_version, status, detail, scope)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now(), op, ecosystem, name, from_version, to_version, status, detail, scope),
            )
            return int(cur.lastrowid)

    def history(self, limit: int = 50) -> list[HistoryEntry]:
        """Most recent history entries first."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [HistoryEntry(**dict(r)) for r in rows]

    def entry(self, entry_id: int) -> HistoryEntry | None:
        """A single history entry."""
        with self._conn() as c:
            row = c.execute("SELECT * FROM history WHERE id = ?", (entry_id,)).fetchone()
        return HistoryEntry(**dict(row)) if row else None

    def last_successful_change(self) -> HistoryEntry | None:
        """Most recent successful entry that changed state (for ``rollback``)."""
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM history WHERE status = 'ok' AND op IN ('install','uninstall','upgrade','rollback','use')"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return HistoryEntry(**dict(row)) if row else None

    # ----- pins --------------------------------------------------------
    def set_pin(self, ecosystem: str, name: str, version: str | None) -> None:
        """Pin a package (version None = hold whatever is installed)."""
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO pins (ecosystem, name, version, ts) VALUES (?, ?, ?, ?)",
                (ecosystem, name.lower(), version, now()),
            )

    def remove_pin(self, ecosystem: str, name: str) -> bool:
        """Remove a pin; True if one existed."""
        with self._conn() as c:
            cur = c.execute("DELETE FROM pins WHERE ecosystem = ? AND name = ?", (ecosystem, name.lower()))
            return cur.rowcount > 0

    def get_pin(self, ecosystem: str, name: str) -> dict[str, Any] | None:
        """The pin for a package, if any."""
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM pins WHERE ecosystem = ? AND name = ?", (ecosystem, name.lower())
            ).fetchone()
        return dict(row) if row else None

    def pins(self) -> list[dict[str, Any]]:
        """All pins."""
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM pins ORDER BY ecosystem, name").fetchall()]

    # ----- snapshots ---------------------------------------------------
    def save_snapshot(self, name: str, data: dict[str, Any]) -> None:
        """Store (or overwrite) a named snapshot."""
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO snapshots (name, ts, data) VALUES (?, ?, ?)",
                (name, now(), json.dumps(data)),
            )

    def get_snapshot(self, name: str) -> dict[str, Any] | None:
        """Load a snapshot's data."""
        with self._conn() as c:
            row = c.execute("SELECT data FROM snapshots WHERE name = ?", (name,)).fetchone()
        return json.loads(row["data"]) if row else None

    def snapshots(self) -> list[dict[str, Any]]:
        """Snapshot names and timestamps, newest first."""
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT name, ts FROM snapshots ORDER BY ts DESC").fetchall()]
