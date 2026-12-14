"""Append-only audit log: one JSON object per line for every state change or refusal.

Default file: ``<data_dir>/audit.jsonl``; ``SMARTPM_AUDIT_LOG`` moves it (e.g. to a
share collected by a SIEM). Each event records who, on which machine, which
command line, what changed (before/after) and the result. The file is only ever
opened for appending; smartpm never rewrites or trims it.
"""

from __future__ import annotations

import getpass
import json
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from smartpm import __version__
from smartpm.paths import data_dir


def audit_path() -> Path:
    override = os.environ.get("SMARTPM_AUDIT_LOG")
    return Path(override) if override else data_dir() / "audit.jsonl"


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no user database (containers)
        return os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"


class AuditLog:
    """Writes audit events. ``command`` is the smartpm command line being run."""

    def __init__(self, path: Path | None = None, command: list[str] | None = None) -> None:
        self.path = path or audit_path()
        self.command = command if command is not None else ["smartpm", *sys.argv[1:]]
        self.user = _user()
        self.host = socket.gethostname()

    def write(self, op: str, ecosystem: str, name: str, before: str | None, after: str | None,
              status: str, detail: str | None = None, **extra: Any) -> dict[str, Any]:
        """Append one event (never raises: auditing must not break the action itself)."""
        event = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "user": self.user, "host": self.host, "pid": os.getpid(), "smartpm": __version__,
            "command": " ".join(self.command),
            "op": op, "ecosystem": ecosystem, "name": name, "before": before, "after": after,
            "status": status, "detail": detail, **{k: v for k, v in extra.items() if v is not None},
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            print(f"smartpm: warning: could not write audit log {self.path}: {exc}", file=sys.stderr)
        return event


def read_events(path: Path | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    """Newest-last events; malformed lines are skipped, never fatal."""
    p = path or audit_path()
    if not p.is_file():
        return []
    events = []
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events[-limit:] if limit else events
