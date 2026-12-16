"""A local record of every smartpm command: what ran, how it ended, and the error the user saw.

Kept in ``<data_dir>/activity.jsonl`` (the newest ``KEEP`` commands). Joined machines send the
recent part with each dashboard report, so an admin can see the problems a user ran into and
help. Secrets never get here: values of options such as ``--code`` or ``--password`` and the
user:password part of URLs are replaced by ``***`` before anything is written.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from smartpm import paths

KEEP = 300
#: How many recent commands go into a dashboard report.
REPORTED = 60
#: Options whose value is a secret (the value is masked).
SECRET_OPTIONS = {"--code", "--join-code", "--token", "--password", "--secret", "--key", "--api-key", "--tls-key"}
#: Commands smartpm starts by itself in the background; not the user's activity.
INTERNAL = {("report", "--quiet"), ("updates", "--refresh")}
#: Minimum seconds between two error reports sent to the dashboard.
REPORT_GAP = 45
#: After any other command, a joined machine sends a report when its last one is older than this,
#: so commands such as ``info`` or ``search`` reach the dashboard statistics too.
REFRESH_GAP = 3600

_lock = threading.Lock()
_URL_AUTH = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_TOKENISH = re.compile(r"(?i)\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_-]{10,})")


def log_path() -> Path:
    return paths.data_dir() / "activity.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def scrub(text: str) -> str:
    """Remove secrets from free text (URL credentials, API tokens)."""
    text = _URL_AUTH.sub(r"\1***@", text)
    return _TOKENISH.sub("***", text)


def clean_args(argv: list[str]) -> list[str]:
    """The command line with secret option values masked."""
    out: list[str] = []
    hide_next = False
    for a in argv:
        if hide_next:
            out.append("***")
            hide_next = False
            continue
        name, eq, _ = a.partition("=")
        if name.lower() in SECRET_OPTIONS:
            if eq:
                out.append(name + "=***")
            else:
                out.append(a)
                hide_next = True
            continue
        out.append(scrub(a))
    return out


def internal(argv: list[str]) -> bool:
    words = [a for a in argv if not a.startswith("-")]
    return bool(words) and any(words[0] == cmd and flag in argv for cmd, flag in INTERNAL)


def command_name(argv: list[str]) -> str:
    """The subcommand words (``install``, ``server start``), without options and arguments."""
    words = [a for a in argv if not a.startswith("-")]
    if not words:
        return ""
    two = {"server", "bundle", "policy", "link", "pin", "snapshot", "help"}
    return " ".join(words[:2]) if words[0] in two and len(words) > 1 and words[0] != "help" else words[0]


def crash_where(exc: BaseException) -> str:
    """``file.py:line in function`` of the innermost smartpm frame of a crash."""
    home = str(Path(__file__).resolve().parent)
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if str(Path(f.filename).resolve()).startswith(home)]
    if not frames:
        return ""
    f = frames[-1]
    return f"{Path(f.filename).name}:{f.lineno} in {f.name}"


def record(argv: list[str], exit_code: int, *, error: str | None = None, hint: str | None = None,
           kind: str | None = None, where: str | None = None, seconds: float | None = None,
           version: str = "") -> dict[str, Any] | None:
    """Append one command to the activity log. Never raises."""
    if os.environ.get("SMARTPM_NO_ACTIVITY") or internal(argv):
        return None
    if kind is None:
        kind = "ok" if exit_code == 0 else ("blocked" if exit_code == 2 else "failed")
    entry = {"when": _now(), "command": command_name(argv), "args": " ".join(clean_args(argv))[:400],
             "exit_code": exit_code, "kind": kind, "error": scrub(error)[:1000] if error else None,
             "hint": scrub(hint)[:500] if hint else None, "where": where,
             "seconds": round(seconds, 1) if seconds is not None else None, "version": version}
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            lines.append(json.dumps(entry))
            path.write_text("\n".join(lines[-KEEP:]) + "\n", encoding="utf-8")
    except OSError:
        return None
    return entry


def recent(limit: int = REPORTED) -> list[dict[str, Any]]:
    """The newest commands first."""
    try:
        lines = log_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
        if len(out) >= limit:
            break
    return out


def problems(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if e.get("kind") not in ("ok", None)]


def for_report() -> dict[str, Any]:
    """What a dashboard report carries: recent commands and the problems among them."""
    entries = recent()
    probs = problems(entries)
    return {"recent": entries, "problems": len(probs),
            "last_problem": probs[0]["when"] if probs else None}


def mark_path() -> Path:
    """Touched whenever a dashboard report is sent or started."""
    return paths.data_dir() / "activity.reported"


def report_soon(gap: float = REPORT_GAP) -> bool:
    """Send a dashboard report in the background unless one went out in the last ``gap`` seconds.

    Called after a failed command (short gap) and after any other command (``REFRESH_GAP``).
    """
    from smartpm import agent

    mark = mark_path()
    try:
        if mark.exists() and time.time() - mark.stat().st_mtime < gap:
            return False
        if not agent.load():
            return False
    except OSError:
        return False
    return agent.report_in_background()
