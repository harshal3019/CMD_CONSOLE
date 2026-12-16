"""``smartpm server``: the central dashboard for many machines.

An admin runs ``smartpm server start`` on one machine. Every other machine runs
``smartpm join <url> --code <join code>`` once; from then on smartpm sends a report (system, load
per package, installed and outdated packages, recent changes and commands) after each
install/upgrade/uninstall, after an error, at most hourly while smartpm is used, and on
``smartpm report``. The server keeps the changes, commands and daily package use for the
statistics (``Store.stats``).

People sign in with a username and password:

* the admin (created on first start; password shown once) sees every machine;
* each joined machine gets its own user (password shown once at join) who sees only that machine.

Each machine's page is ``<server>/machine/<its IP>``.

Security model:

* Passwords are stored as PBKDF2-SHA256 hashes, machine tokens and sessions as SHA-256 hashes; a
  password is shown once and cannot be read back (``reset-password`` makes a new one).
* Joining needs the join code; reports need the machine's own token. Sign-in failures and join
  attempts are rate limited per address.
* Sessions are ``HttpOnly; SameSite=Strict`` cookies (``Secure`` with TLS). Every POST must be JSON,
  which browsers cannot send cross-site without a CORS preflight that is never answered.
* The page loads nothing from outside, uses a strict CSP and renders data as text, never as HTML.
* Plain HTTP is readable on the network. Use ``--tls-cert``/``--tls-key`` for HTTPS on shared networks.
* The server is read-only: nothing on it can install or remove software on a machine.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from smartpm import __version__
from smartpm.paths import data_dir

DEFAULT_PORT = 8800
SESSION_SECONDS = 12 * 3600
MAX_BODY = 64 * 1024
MAX_REPORT = 4 * 1024 * 1024
PBKDF2_ROUNDS = 240_000
SAMPLES_KEPT = 288  # load history per machine (one per report)
FAIL_WINDOW = 300
FAIL_LIMIT = 10
OFFLINE_DAYS = 3  # a machine without a report for this long is shown as offline
PROBLEM_DAYS = 14  # problems older than this are no longer listed
STATS_KEPT_DAYS = 400  # installs, commands and daily package use are kept this long for the statistics
LOOKUP_COMMANDS = ("info", "search", "why")  # commands that look a package up
LOOKUP_VALUE_OPTIONS = {"--eco", "-e", "--limit"}  # options of those commands that take a value
COOKIE = "smartpm_session"
ADMIN = "admin"
_PW_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def server_db_path() -> Path:
    d = data_dir() / "server"
    d.mkdir(parents=True, exist_ok=True)
    return d / "server.db"


def new_password(length: int = 14) -> str:
    return "".join(secrets.choice(_PW_ALPHABET) for _ in range(length))


def hash_password(password: str, rounds: int = PBKDF2_ROUNDS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(got.hex(), digest)
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_username(name: str) -> str:
    s = re.sub(r"[^a-z0-9._-]+", "-", (name or "").lower()).strip("-._")[:32]
    return s if s and s != ADMIN else "user"


class FleetError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Store:
    """The server's SQLite database. Thread-safe (one connection, one lock)."""

    def __init__(self, path: Path | str, clock: Callable[[], float] = time.time,
                 rounds: int = PBKDF2_ROUNDS) -> None:
        self.clock = clock
        self.rounds = rounds
        self._dummy = hash_password(secrets.token_hex(8), rounds)  # unknown users cost the same time
        self.lock = threading.Lock()
        new = str(path) != ":memory:" and not Path(path).exists()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if new:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, pw_hash TEXT NOT NULL,
                    role TEXT NOT NULL, created INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS machines (id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
                    username TEXT NOT NULL, hostname TEXT, os_user TEXT, seen_ip TEXT, created INTEGER NOT NULL,
                    last_seen INTEGER, report TEXT);
                CREATE TABLE IF NOT EXISTS samples (machine_id TEXT NOT NULL, ts INTEGER NOT NULL,
                    cpu REAL, ram REAL);
                CREATE INDEX IF NOT EXISTS samples_machine ON samples (machine_id, ts);
                CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, username TEXT NOT NULL,
                    expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS resolved (machine_id TEXT NOT NULL, happened TEXT NOT NULL,
                    by_user TEXT NOT NULL, at INTEGER NOT NULL, note TEXT, PRIMARY KEY (machine_id, happened));
                CREATE TABLE IF NOT EXISTS changes (machine_id TEXT NOT NULL, happened TEXT NOT NULL,
                    op TEXT NOT NULL, package TEXT NOT NULL, from_v TEXT, to_v TEXT, status TEXT,
                    PRIMARY KEY (machine_id, happened, op, package));
                CREATE INDEX IF NOT EXISTS changes_when ON changes (happened);
                CREATE TABLE IF NOT EXISTS commands (machine_id TEXT NOT NULL, happened TEXT NOT NULL,
                    command TEXT NOT NULL, args TEXT NOT NULL, kind TEXT, PRIMARY KEY (machine_id, happened, args));
                CREATE INDEX IF NOT EXISTS commands_when ON commands (happened);
                CREATE TABLE IF NOT EXISTS usage_days (machine_id TEXT NOT NULL, day TEXT NOT NULL,
                    package TEXT NOT NULL, source TEXT, reports INTEGER NOT NULL, cpu REAL NOT NULL,
                    ram_mb REAL NOT NULL, PRIMARY KEY (machine_id, day, package));
            """)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(machines)")}
            if "license_key" not in cols:  # servers created before licenses
                self.db.execute("ALTER TABLE machines ADD COLUMN license_key TEXT")
                self.db.execute("ALTER TABLE machines ADD COLUMN license_hash TEXT")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS machines_license ON machines (license_key)")

    def now(self) -> int:
        return int(self.clock())

    # -- accounts -----------------------------------------------------------------------------

    def ensure_admin(self) -> str | None:
        """Create the admin account on first use; return its password then (only then)."""
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM users WHERE username = ?", (ADMIN,)).fetchone():
                return None
            pw = new_password()
            self.db.execute("INSERT INTO users VALUES (?, ?, 'admin', ?)", (ADMIN, hash_password(pw, self.rounds), self.now()))
            return pw

    def reset_password(self, username: str) -> str:
        pw = new_password()
        with self.lock, self.db:
            cur = self.db.execute("UPDATE users SET pw_hash = ? WHERE username = ?",
                                  (hash_password(pw, self.rounds), username))
            if cur.rowcount == 0:
                raise FleetError(404, f"No user named {username!r}.")
            self.db.execute("DELETE FROM sessions WHERE username = ?", (username,))
        return pw

    def users(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT u.username, u.role, m.id AS machine_id, m.hostname, m.seen_ip, m.last_seen"
                " FROM users u LEFT JOIN machines m ON m.username = u.username ORDER BY u.role, u.username").fetchall()
        return [dict(r) for r in rows]

    def join_code(self, renew: bool = False) -> str:
        with self.lock, self.db:
            row = self.db.execute("SELECT value FROM meta WHERE key = 'join_code'").fetchone()
            if row and not renew:
                return row["value"]
            code = "-".join(new_password(4) for _ in range(3))
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('join_code', ?)", (code,))
            return code

    def check_join_code(self, code: str) -> bool:
        return hmac.compare_digest((code or "").strip().encode(), self.join_code().encode())

    # -- machines -----------------------------------------------------------------------------

    def _by_license(self, key: str, secret: str) -> sqlite3.Row | None:
        """The machine registered with this license key; FleetError when the secret does not match."""
        row = self.db.execute("SELECT id, username, license_hash FROM machines WHERE license_key = ?", (key,)).fetchone()
        if row and not hmac.compare_digest(row["license_hash"] or "", token_hash(secret)):
            raise FleetError(403, "This license key is registered to another machine.")
        return row

    def register(self, key: str, secret: str, hostname: str, os_user: str, ip: str) -> dict[str, Any]:
        """Register by license (no join code). The same license gets the same machine and user back:
        a new token, but the password is kept (``password`` is None then)."""
        token = secrets.token_urlsafe(32)
        with self.lock, self.db:
            row = self._by_license(key, secret)
            if row:
                self.db.execute("UPDATE machines SET token_hash = ?, seen_ip = ?, hostname = ?, os_user = ? WHERE id = ?",
                                (token_hash(token), ip, hostname, os_user, row["id"]))
                return {"machine_id": row["id"], "token": token, "username": row["username"], "password": None,
                        "ip": ip, "new": False}
            pw = new_password()
            username = self._new_username(os_user or hostname)
            mid = uuid.uuid4().hex
            self.db.execute("INSERT INTO users VALUES (?, ?, 'user', ?)", (username, hash_password(pw, self.rounds), self.now()))
            self.db.execute("INSERT INTO machines (id, token_hash, username, hostname, os_user, seen_ip, created,"
                            " license_key, license_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (mid, token_hash(token), username, hostname, os_user, ip, self.now(), key, token_hash(secret)))
        return {"machine_id": mid, "token": token, "username": username, "password": pw, "ip": ip, "new": True}

    def _new_username(self, wanted: str) -> str:
        base = clean_username(wanted)
        username, n = base, 1
        while self.db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            n += 1
            username = f"{base}-{n}"
        return username

    def attach_license(self, machine_id: str, key: str, secret: str) -> None:
        """Record the license of a machine that joined with a code (or before licenses existed)."""
        with self.lock, self.db:
            row = self._by_license(key, secret)
            if row is None:
                self.db.execute("UPDATE machines SET license_key = ?, license_hash = ? WHERE id = ? AND license_key IS NULL",
                                (key, token_hash(secret), machine_id))

    def join(self, hostname: str, os_user: str, ip: str, license_key: str = "", secret: str = "") -> dict[str, str]:
        """Register a machine (or re-register the same license, or hostname + login): new token and password."""
        token = secrets.token_urlsafe(32)
        pw = new_password()
        with self.lock, self.db:
            row = self._by_license(license_key, secret) if license_key else None
            if row is None:
                row = self.db.execute("SELECT id, username FROM machines WHERE hostname = ? AND os_user = ?"
                                      " AND (license_key IS NULL OR license_key = ?)",
                                      (hostname, os_user, license_key)).fetchone()
            if row:
                mid, username = row["id"], row["username"]
                self.db.execute("UPDATE machines SET token_hash = ?, seen_ip = ? WHERE id = ?",
                                (token_hash(token), ip, mid))
                self.db.execute("UPDATE users SET pw_hash = ? WHERE username = ?",
                                (hash_password(pw, self.rounds), username))
                self.db.execute("DELETE FROM sessions WHERE username = ?", (username,))
            else:
                username = self._new_username(os_user or hostname)
                mid = uuid.uuid4().hex
                self.db.execute("INSERT INTO users VALUES (?, ?, 'user', ?)",
                                (username, hash_password(pw, self.rounds), self.now()))
                self.db.execute("INSERT INTO machines (id, token_hash, username, hostname, os_user, seen_ip, created)"
                                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                                (mid, token_hash(token), username, hostname, os_user, ip, self.now()))
            if license_key:
                self.db.execute("UPDATE machines SET license_key = ?, license_hash = ? WHERE id = ? AND license_key IS NULL",
                                (license_key, token_hash(secret), mid))
        return {"machine_id": mid, "token": token, "username": username, "password": pw, "ip": ip}

    def machine_for_token(self, token: str) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute("SELECT * FROM machines WHERE token_hash = ?", (token_hash(token),)).fetchone()

    def save_report(self, machine_id: str, ip: str, report: dict[str, Any]) -> None:
        system = report.get("system") or {}
        now = self.now()
        with self.lock, self.db:
            self.db.execute("UPDATE machines SET report = ?, last_seen = ?, seen_ip = ?, hostname = COALESCE(?, hostname)"
                            " WHERE id = ?", (json.dumps(report), now, ip, system.get("hostname"), machine_id))
            self.db.execute("INSERT INTO samples VALUES (?, ?, ?, ?)",
                            (machine_id, now, system.get("cpu_percent"), system.get("ram_percent")))
            self.db.execute("DELETE FROM samples WHERE machine_id = ? AND ts NOT IN"
                            " (SELECT ts FROM samples WHERE machine_id = ? ORDER BY ts DESC LIMIT ?)",
                            (machine_id, machine_id, SAMPLES_KEPT))
            self._keep_stats(machine_id, report, now)

    def _keep_stats(self, machine_id: str, report: dict[str, Any], now: int) -> None:
        """Add a report's changes, commands and package use to the long-term statistics (caller locks)."""
        for h in report.get("history") or []:
            if not isinstance(h, dict) or not h.get("when") or not h.get("op") or not h.get("package"):
                continue
            self.db.execute("INSERT OR IGNORE INTO changes VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (machine_id, str(h["when"])[:40], str(h["op"])[:20], str(h["package"])[:200],
                             _short(h.get("from")), _short(h.get("to")), _short(h.get("status"))))
        for a in (report.get("activity") or {}).get("recent") or []:
            if not isinstance(a, dict) or not a.get("when"):
                continue
            command = str(a.get("command") or next((w for w in str(a.get("args") or "").split() if not w.startswith("-")), ""))
            if not command:
                continue
            self.db.execute("INSERT OR IGNORE INTO commands VALUES (?, ?, ?, ?, ?)",
                            (machine_id, str(a["when"])[:40], command[:60], str(a.get("args") or "")[:400],
                             _short(a.get("kind"))))
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        for u in (report.get("system") or {}).get("packages") or []:
            if not isinstance(u, dict) or not u.get("package"):
                continue
            try:
                cpu, ram = float(u.get("cpu") or 0), float(u.get("ram_mb") or 0)
            except (TypeError, ValueError):
                continue
            self.db.execute("INSERT INTO usage_days VALUES (?, ?, ?, ?, 1, ?, ?) ON CONFLICT (machine_id, day, package)"
                            " DO UPDATE SET reports = reports + 1, cpu = cpu + excluded.cpu, ram_mb = ram_mb + excluded.ram_mb",
                            (machine_id, day, str(u["package"])[:200], _short(u.get("source")), cpu, ram))
        old = datetime.fromtimestamp(now - STATS_KEPT_DAYS * 86400, timezone.utc).isoformat()
        self.db.execute("DELETE FROM changes WHERE machine_id = ? AND happened < ?", (machine_id, old))
        self.db.execute("DELETE FROM commands WHERE machine_id = ? AND happened < ?", (machine_id, old))
        self.db.execute("DELETE FROM usage_days WHERE machine_id = ? AND day < ?", (machine_id, old[:10]))

    def password_for_machine(self, machine_id: str) -> tuple[str, str]:
        with self.lock:
            row = self.db.execute("SELECT username FROM machines WHERE id = ?", (machine_id,)).fetchone()
        if not row:
            raise FleetError(404, "Unknown machine.")
        return row["username"], self.reset_password(row["username"])

    def machines(self, username: str | None = None) -> list[dict[str, Any]]:
        """Summaries; ``username`` limits them to that user's machines."""
        sql = "SELECT * FROM machines" + (" WHERE username = ?" if username else "") + " ORDER BY hostname"
        with self.lock:
            rows = self.db.execute(sql, (username,) if username else ()).fetchall()
        done = self._resolved()
        return [summary(r, self.clock(), {h for (mid, h) in done if mid == r["id"]}) for r in rows]

    def machine(self, machine_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM machines WHERE id = ?", (machine_id,)).fetchone()
            samples = self.db.execute("SELECT ts, cpu, ram FROM samples WHERE machine_id = ? ORDER BY ts",
                                      (machine_id,)).fetchall()
        if not row:
            return None
        done = self._resolved()
        out = summary(row, self.clock(), {h for (mid, h) in done if mid == machine_id})
        out["report"] = json.loads(row["report"]) if row["report"] else None
        since = datetime.fromtimestamp(self.now() - PROBLEM_DAYS * 86400, timezone.utc).isoformat()
        out["problem_list"] = [{**e, "resolved": done.get((machine_id, e["when"]))}
                               for e in sorted(machine_problems(out["report"] or {}), key=lambda e: e["when"], reverse=True)
                               if e["when"] >= since]
        out["samples"] = [dict(s) for s in samples]
        return out

    def machine_by_ip(self, ip: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM machines ORDER BY last_seen DESC").fetchall()
        out = []
        for r in rows:
            report = json.loads(r["report"]) if r["report"] else {}
            ips = set((report.get("system") or {}).get("ips") or [])
            if r["seen_ip"] == ip or ip in ips:
                out.append(summary(r, self.clock()))
        return out

    def find(self, key: str) -> list[dict[str, Any]]:
        """Machines matching an id, hostname, username or IP address (for the admin's commands)."""
        k = key.strip().lower()
        return [m for m in self.machines() if k in (m["id"], (m["hostname"] or "").lower(), m["username"],
                                                     m["ip"] or "", *(m["ips"] or []))]

    # -- problems and packages across machines ----------------------------------------------

    def _resolved(self) -> dict[tuple[str, str], dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM resolved").fetchall()
        return {(r["machine_id"], r["happened"]): {"by": r["by_user"], "at": r["at"], "note": r["note"]} for r in rows}

    def problems(self, username: str | None = None, days: int = PROBLEM_DAYS,
                 include_resolved: bool = False) -> list[dict[str, Any]]:
        """Errors users hit (failed, blocked or crashed smartpm commands and failed changes), newest first."""
        sql = "SELECT * FROM machines" + (" WHERE username = ?" if username else "")
        with self.lock:
            rows = self.db.execute(sql, (username,) if username else ()).fetchall()
        done = self._resolved()
        since = datetime.fromtimestamp(self.now() - days * 86400, timezone.utc).isoformat()
        out: list[dict[str, Any]] = []
        for r in rows:
            report = json.loads(r["report"]) if r["report"] else {}
            for e in machine_problems(report):
                if (e.get("when") or "") < since:
                    continue
                fixed = done.get((r["id"], e["when"]))
                if fixed and not include_resolved:
                    continue
                out.append({**e, "machine_id": r["id"], "hostname": r["hostname"], "username": r["username"],
                            "ip": r["seen_ip"], "resolved": fixed})
        return sorted(out, key=lambda e: e.get("when") or "", reverse=True)

    def resolve(self, machine_id: str, happened: str, by_user: str, note: str = "", undo: bool = False) -> None:
        with self.lock, self.db:
            if undo:
                self.db.execute("DELETE FROM resolved WHERE machine_id = ? AND happened = ?", (machine_id, happened))
            else:
                self.db.execute("INSERT OR REPLACE INTO resolved VALUES (?, ?, ?, ?, ?)",
                                (machine_id, happened, by_user, self.now(), (note or "")[:300]))

    def packages(self, username: str | None = None) -> dict[str, Any]:
        """Installed packages and resource use across machines (``username``: only that user's)."""
        sql = "SELECT * FROM machines" + (" WHERE username = ?" if username else "") + " ORDER BY hostname"
        with self.lock:
            rows = self.db.execute(sql, (username,) if username else ()).fetchall()
        installed: dict[str, dict[str, Any]] = {}
        using: dict[str, dict[str, Any]] = {}
        for r in rows:
            report = json.loads(r["report"]) if r["report"] else {}
            who = {"id": r["id"], "hostname": r["hostname"], "username": r["username"], "ip": r["seen_ip"]}
            outdated = {(eco, str(o[0]).lower()): o[2] for eco, items in (report.get("outdated") or {}).items()
                        for o in items if len(o) >= 3}
            for eco, items in (report.get("installed") or {}).items():
                for item in items:
                    name, version = (list(item) + [None, None])[:2]
                    key = f"{eco}:{str(name).lower()}"
                    p = installed.setdefault(key, {"ref": f"{eco}:{name}", "ecosystem": eco, "name": name,
                                                   "machines": [], "versions": {}, "outdated": 0})
                    latest = outdated.get((eco, str(name).lower()))
                    p["machines"].append({**who, "version": version, "latest": latest})
                    p["versions"][str(version)] = p["versions"].get(str(version), 0) + 1
                    p["outdated"] += 1 if latest else 0
            for u in (report.get("system") or {}).get("packages") or []:
                label = u.get("package") or "?"
                g = using.setdefault(label.lower(), {"package": label, "source": u.get("source"), "cpu": 0.0,
                                                     "ram_mb": 0.0, "processes": 0, "machines": []})
                g["cpu"] = round(g["cpu"] + float(u.get("cpu") or 0), 1)
                g["ram_mb"] = round(g["ram_mb"] + float(u.get("ram_mb") or 0), 1)
                g["processes"] += int(u.get("processes") or 0)
                g["machines"].append({**who, "cpu": u.get("cpu"), "ram_mb": u.get("ram_mb")})
        for p in installed.values():
            p["count"] = len(p["machines"])
        return {"installed": sorted(installed.values(), key=lambda p: (-p["count"], p["ref"].lower())),
                "using": sorted(using.values(), key=lambda g: (-g["ram_mb"], -g["cpu"])), "machines": len(rows)}

    def stats(self, username: str | None = None, days: int = 30) -> dict[str, Any]:
        """Installs, upgrades and uninstalls over time, the most installed, used and looked-up packages.

        Built from every report a machine sent (kept ``STATS_KEPT_DAYS``); ``username`` limits it to
        that user's machines.
        """
        now = self.now()
        since = datetime.fromtimestamp(now - days * 86400, timezone.utc).isoformat()
        where = " AND m.username = ?" if username else ""
        arg = (username,) if username else ()
        with self.lock:
            changes = self.db.execute(
                "SELECT c.*, m.hostname, m.username, m.seen_ip FROM changes c JOIN machines m ON m.id = c.machine_id"
                " WHERE c.happened >= ?" + where + " ORDER BY c.happened DESC", (since, *arg)).fetchall()
            commands = self.db.execute(
                "SELECT c.*, m.username FROM commands c JOIN machines m ON m.id = c.machine_id"
                " WHERE c.happened >= ?" + where, (since, *arg)).fetchall()
            usage = self.db.execute(
                "SELECT u.*, m.hostname, m.username FROM usage_days u JOIN machines m ON m.id = u.machine_id"
                " WHERE u.day >= ?" + where, (since[:10], *arg)).fetchall()
            machines = self.db.execute("SELECT COUNT(*) FROM machines m WHERE 1 = 1" + where, arg).fetchone()[0]

        day_list = [datetime.fromtimestamp(now - i * 86400, timezone.utc).date().isoformat() for i in range(days - 1, -1, -1)]
        by_day = {d: {"day": d, "install": 0, "upgrade": 0, "uninstall": 0, "failed": 0} for d in day_list}
        totals = {"install": 0, "upgrade": 0, "uninstall": 0, "rollback": 0, "failed": 0}
        top: dict[str, dict[str, Any]] = {}
        people: dict[str, dict[str, Any]] = {}
        for c in changes:
            ok = c["status"] == "ok"
            op = c["op"]
            if ok:
                totals[op] = totals.get(op, 0) + 1
            else:
                totals["failed"] += 1
            d = by_day.get(c["happened"][:10])
            if d is not None:
                key = op if ok and op in d else ("failed" if not ok else None)
                if key:
                    d[key] += 1
            ref = c["package"]
            t = top.setdefault(ref.lower(), {"package": ref, "install": 0, "upgrade": 0, "uninstall": 0, "failed": 0,
                                             "machines": set(), "users": set(), "last": ""})
            if ok and op in t:
                t[op] += 1
            elif not ok:
                t["failed"] += 1
            t["machines"].add(c["machine_id"])
            t["users"].add(c["username"])
            t["last"] = max(t["last"], c["happened"])
            u = people.setdefault(c["username"], {"username": c["username"], "install": 0, "upgrade": 0, "uninstall": 0,
                                                  "failed": 0, "commands": 0, "last": ""})
            if ok and op in u:
                u[op] += 1
            elif not ok:
                u["failed"] += 1
            u["last"] = max(u["last"], c["happened"])

        cmd_count: dict[str, dict[str, Any]] = {}
        looked: dict[str, dict[str, Any]] = {}
        for c in commands:
            g = cmd_count.setdefault(c["command"], {"command": c["command"], "count": 0, "problems": 0})
            g["count"] += 1
            g["problems"] += 0 if c["kind"] == "ok" else 1
            u = people.setdefault(c["username"], {"username": c["username"], "install": 0, "upgrade": 0, "uninstall": 0,
                                                  "failed": 0, "commands": 0, "last": ""})
            u["commands"] += 1
            u["last"] = max(u["last"], c["happened"])
            if c["command"] in LOOKUP_COMMANDS:
                words, skip = [], False
                for w in c["args"].split()[1:]:
                    if skip:
                        skip = False
                    elif w.startswith("-"):
                        skip = w in LOOKUP_VALUE_OPTIONS
                    else:
                        words.append(w)
                for w in words[:5]:
                    lk = looked.setdefault(w.lower(), {"package": w, "count": 0, "users": set(), "last": ""})
                    lk["count"] += 1
                    lk["users"].add(c["username"])
                    lk["last"] = max(lk["last"], c["happened"])

        used: dict[str, dict[str, Any]] = {}
        for r in usage:
            g = used.setdefault(r["package"].lower(), {"package": r["package"], "source": r["source"], "machine_days": 0,
                                                       "machines": set(), "users": set(), "reports": 0,
                                                       "cpu": 0.0, "ram_mb": 0.0, "last": ""})
            g["machine_days"] += 1
            g["machines"].add(r["hostname"] or r["machine_id"])
            g["users"].add(r["username"])
            g["reports"] += r["reports"]
            g["cpu"] += r["cpu"]
            g["ram_mb"] += r["ram_mb"]
            g["last"] = max(g["last"], r["day"])

        def done(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            for x in rows:
                for k in ("machines", "users"):
                    if isinstance(x.get(k), set):
                        x[k] = sorted(str(v) for v in x[k])
            return rows

        most_used = []
        for g in used.values():
            n = g.pop("reports") or 1
            g["avg_cpu"] = round(g.pop("cpu") / n, 1)
            g["avg_ram_mb"] = round(g.pop("ram_mb") / n, 1)
            most_used.append(g)
        return {
            "days": days, "since": since, "machines": machines,
            "totals": {**totals, "packages": len(top), "commands": len(commands),
                       "lookups": sum(x["count"] for x in looked.values())},
            "by_day": list(by_day.values()),
            "top_installed": done(sorted(top.values(), key=lambda t: (-(t["install"] + t["upgrade"]), -t["failed"],
                                                                      t["package"].lower()))[:200]),
            "most_used": done(sorted(most_used, key=lambda g: (-g["machine_days"], -len(g["machines"]), -g["avg_ram_mb"]))[:200]),
            "looked_up": done(sorted(looked.values(), key=lambda x: (-x["count"], x["package"].lower()))[:100]),
            "commands": sorted(cmd_count.values(), key=lambda g: (-g["count"], g["command"])),
            "users": sorted(people.values(), key=lambda u: (-(u["install"] + u["upgrade"] + u["uninstall"]), -u["commands"],
                                                            u["username"])),
            "recent": [{"when": c["happened"], "op": c["op"], "package": c["package"], "from": c["from_v"], "to": c["to_v"],
                        "status": c["status"], "machine_id": c["machine_id"], "hostname": c["hostname"],
                        "username": c["username"], "ip": c["seen_ip"]} for c in changes[:300]],
        }

    def remove_machine(self, machine_id: str) -> bool:
        """Forget a machine: its reports, load history, its user and that user's sessions."""
        with self.lock, self.db:
            row = self.db.execute("SELECT username FROM machines WHERE id = ?", (machine_id,)).fetchone()
            if not row:
                return False
            self.db.execute("DELETE FROM machines WHERE id = ?", (machine_id,))
            self.db.execute("DELETE FROM samples WHERE machine_id = ?", (machine_id,))
            self.db.execute("DELETE FROM resolved WHERE machine_id = ?", (machine_id,))
            for table in ("changes", "commands", "usage_days"):
                self.db.execute(f"DELETE FROM {table} WHERE machine_id = ?", (machine_id,))
            others = self.db.execute("SELECT 1 FROM machines WHERE username = ?", (row["username"],)).fetchone()
            if not others:
                self.db.execute("DELETE FROM users WHERE username = ? AND role = 'user'", (row["username"],))
                self.db.execute("DELETE FROM sessions WHERE username = ?", (row["username"],))
        return True

    def owner_of(self, machine_id: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT username FROM machines WHERE id = ?", (machine_id,)).fetchone()
        return row["username"] if row else None

    # -- sessions -----------------------------------------------------------------------------

    def login(self, username: str, password: str) -> tuple[str, str] | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        stored = row["pw_hash"] if row else self._dummy
        if not verify_password(password, stored) or not row:
            return None
        token = secrets.token_urlsafe(32)
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE expires < ?", (self.now(),))
            self.db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                            (token_hash(token), username, self.now() + SESSION_SECONDS))
        return token, row["role"]

    def session(self, token: str) -> tuple[str, str] | None:
        if not token:
            return None
        with self.lock:
            row = self.db.execute("SELECT s.username, s.expires, u.role FROM sessions s JOIN users u"
                                  " ON u.username = s.username WHERE s.token_hash = ?", (token_hash(token),)).fetchone()
        if not row or row["expires"] < self.now():
            return None
        return row["username"], row["role"]

    def logout(self, token: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))


def _short(v: Any, size: int = 80) -> str | None:
    return None if v is None else str(v)[:size]


def machine_problems(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Problems in one machine's report: failed smartpm commands and failed changes."""
    out = []
    for e in ((report.get("activity") or {}).get("recent") or []):
        if e.get("kind") in ("ok", None) or not e.get("when"):
            continue
        out.append({"when": e["when"], "kind": e["kind"], "command": "smartpm " + (e.get("args") or ""),
                    "error": e.get("error"), "hint": e.get("hint"), "where": e.get("where"),
                    "version": e.get("version")})
    logged = {(o["when"][:16]) for o in out}
    for h in report.get("history") or []:
        if h.get("status") in ("ok", None) or not h.get("when"):
            continue
        if h["when"][:16] in logged:  # the failed command already says it
            continue
        out.append({"when": h["when"], "kind": "failed", "command": f"{h.get('op')} {h.get('package')}",
                    "error": h.get("detail") or f"{h.get('op')} of {h.get('package')} {h.get('status')}",
                    "hint": None, "where": None, "version": None})
    return out


def summary(row: sqlite3.Row, now: float | None = None, resolved: set[str] | None = None) -> dict[str, Any]:
    report = json.loads(row["report"]) if row["report"] else {}
    system = report.get("system") or {}
    installed = report.get("installed") or {}
    outdated = report.get("outdated") or {}
    return {
        "id": row["id"], "username": row["username"], "hostname": row["hostname"], "os_user": row["os_user"],
        "license": row["license_key"] if "license_key" in row.keys() else None,
        "ip": row["seen_ip"], "ips": system.get("ips") or [], "last_seen": row["last_seen"],
        "os": system.get("os"), "cpu_percent": system.get("cpu_percent"), "ram_percent": system.get("ram_percent"),
        "installed": sum(len(v) for v in installed.values()), "outdated": sum(len(v) for v in outdated.values()),
        "top": [p["package"] for p in (system.get("packages") or [])[:3]],
        "smartpm": (report.get("smartpm") or {}).get("version"),
        "issues": int((report.get("updates") or {}).get("issues") or 0),
        "vulnerable": int((((report.get("updates") or {}).get("scan")) or {}).get("vulnerable") or 0),
        "vulnerable_worst": next((lv for lv, n in ((((report.get("updates") or {}).get("scan")) or {}).get("by_worst") or {}).items()
                                  if n), None),
        "smartpm_update": ((report.get("updates") or {}).get("smartpm") or {}).get("latest")
        if ((report.get("updates") or {}).get("smartpm") or {}).get("newer") else None,
        "offline": row["last_seen"] is None or (now or time.time()) - row["last_seen"] > OFFLINE_DAYS * 86400,
        "problems": _open_problems(report, now, resolved),
    }


def _open_problems(report: dict[str, Any], now: float | None, resolved: set[str] | None) -> int:
    since = datetime.fromtimestamp((now or time.time()) - PROBLEM_DAYS * 86400, timezone.utc).isoformat()
    return sum(1 for e in machine_problems(report) if e["when"] >= since and e["when"] not in (resolved or set()))


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    body: dict[str, Any] | None
    ip: str
    session: str = ""
    bearer: str = ""


@dataclass
class Reply:
    status: int
    payload: dict[str, Any]
    cookie: str | None = None


@dataclass
class Limiter:
    clock: Callable[[], float] = time.time
    hits: dict[str, list[float]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def blocked(self, key: str) -> bool:
        with self.lock:
            now = self.clock()
            recent = [t for t in self.hits.get(key, []) if now - t < FAIL_WINDOW]
            self.hits[key] = recent
            return len(recent) >= FAIL_LIMIT

    def fail(self, key: str) -> None:
        with self.lock:
            self.hits.setdefault(key, []).append(self.clock())


LICENSE_KEY_RE = re.compile(r"^SPM(-[A-Z0-9]{4}){4}$")


def _license_of(body: dict[str, Any]) -> tuple[str, str]:
    """(key, secret) of the license a machine sent, or ("", "") when it sent none or a malformed one."""
    lic = body.get("license")
    if not isinstance(lic, dict):
        return "", ""
    key, secret = str(lic.get("key") or "").strip().upper(), str(lic.get("secret") or "").strip()
    if not LICENSE_KEY_RE.match(key) or not 32 <= len(secret) <= 200:
        return "", ""
    return key, secret


class FleetApi:
    def __init__(self, store: Store, secure_cookie: bool = False, license_signup: bool = True) -> None:
        self.store = store
        self.secure = secure_cookie
        #: machines may join with their smartpm license alone (no join code)
        self.license_signup = license_signup
        self.limiter = Limiter(store.clock)

    def handle(self, req: Request) -> Reply:
        try:
            return self._route(req)
        except FleetError as exc:
            return Reply(exc.status, {"ok": False, "error": exc.message})

    def _cookie(self, value: str, max_age: int) -> str:
        c = f"{COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"
        return c + "; Secure" if self.secure else c

    def _user(self, req: Request) -> tuple[str, str]:
        who = self.store.session(req.session)
        if not who:
            raise FleetError(401, "Sign in first.")
        return who

    def _machine_access(self, req: Request, machine_id: str) -> None:
        username, role = self._user(req)
        owner = self.store.owner_of(machine_id)
        if owner is None:
            raise FleetError(404, "Unknown machine.")
        if role != "admin" and owner != username:
            raise FleetError(403, "This machine is not yours.")

    def _route(self, req: Request) -> Reply:
        m, p = req.method, req.path
        if (m, p) == ("GET", "/api/health"):
            return Reply(200, {"ok": True, "version": __version__})
        if (m, p) == ("POST", "/api/login"):
            return self._login(req)
        if (m, p) == ("POST", "/api/logout"):
            self.store.logout(req.session)
            return Reply(200, {"ok": True}, cookie=self._cookie("", 0))
        if (m, p) == ("GET", "/api/me"):
            username, role = self._user(req)
            mine = self.store.machines(None if role == "admin" else username)
            return Reply(200, {"ok": True, "username": username, "role": role,
                               "machines": [{"id": x["id"], "ip": x["ip"], "hostname": x["hostname"]} for x in mine]})
        if (m, p) == ("GET", "/api/machines"):
            username, role = self._user(req)
            return Reply(200, {"ok": True, "machines": self.store.machines(None if role == "admin" else username)})
        if m == "GET" and p.startswith("/api/machines/"):
            mid = p.rsplit("/", 1)[1]
            self._machine_access(req, mid)
            return Reply(200, {"ok": True, "machine": self.store.machine(mid)})
        if (m, p) == ("GET", "/api/problems"):
            username, role = self._user(req)
            q = req.query
            days = int((q.get("days") or [str(PROBLEM_DAYS)])[0] or PROBLEM_DAYS)
            return Reply(200, {"ok": True, "problems": self.store.problems(
                None if role == "admin" else username, max(1, min(days, 90)), (q.get("all") or ["0"])[0] == "1")})
        if (m, p) == ("POST", "/api/problems/resolve"):
            username, role = self._user(req)
            if role != "admin":
                raise FleetError(403, "Only the admin can mark problems as resolved.")
            body = req.body or {}
            mid, happened = str(body.get("machine_id") or ""), str(body.get("when") or "")
            if not mid or not happened or self.store.owner_of(mid) is None:
                raise FleetError(400, "Send {\"machine_id\": ..., \"when\": ...} of a problem.")
            self.store.resolve(mid, happened, username, str(body.get("note") or ""), bool(body.get("undo")))
            return Reply(200, {"ok": True})
        if (m, p) == ("GET", "/api/packages"):
            username, role = self._user(req)
            return Reply(200, {"ok": True, **self.store.packages(None if role == "admin" else username)})
        if (m, p) == ("GET", "/api/stats"):
            username, role = self._user(req)
            try:
                days = int((req.query.get("days") or ["30"])[0] or 30)
            except ValueError:
                days = 30
            return Reply(200, {"ok": True, **self.store.stats(None if role == "admin" else username,
                                                             max(1, min(days, STATS_KEPT_DAYS)))})
        if (m, p) == ("GET", "/api/lookup"):
            username, role = self._user(req)
            ip = (req.query.get("ip") or [""])[0]
            found = [x for x in self.store.machine_by_ip(ip) if role == "admin" or x["username"] == username]
            if not found:
                raise FleetError(404, f"No machine of yours has the address {ip}.")
            return Reply(200, {"ok": True, "id": found[0]["id"]})
        if (m, p) == ("POST", "/api/agent/join"):
            return self._join(req)
        if (m, p) == ("POST", "/api/agent/register"):
            return self._register(req)
        if (m, p) == ("POST", "/api/agent/report"):
            machine = self._agent(req)
            report = (req.body or {}).get("report")
            if not isinstance(report, dict):
                raise FleetError(400, "Send {\"report\": {...}}.")
            self.store.save_report(machine["id"], req.ip, report)
            lic, secret = _license_of(req.body or {})
            if lic and not machine["license_key"]:
                self.store.attach_license(machine["id"], lic, secret)
            return Reply(200, {"ok": True, "ip": req.ip, "username": machine["username"]})
        if (m, p) == ("POST", "/api/agent/leave"):
            machine = self._agent(req)
            self.store.remove_machine(machine["id"])
            return Reply(200, {"ok": True})
        if (m, p) == ("POST", "/api/agent/password"):
            machine = self._agent(req)
            username, pw = self.store.password_for_machine(machine["id"])
            return Reply(200, {"ok": True, "username": username, "password": pw, "ip": req.ip})
        raise FleetError(404, "Not found.")

    def _login(self, req: Request) -> Reply:
        key = "login:" + req.ip
        if self.limiter.blocked(key):
            raise FleetError(429, "Too many failed sign-ins. Wait 5 minutes.")
        body = req.body or {}
        got = self.store.login(str(body.get("username") or "").strip().lower(), str(body.get("password") or ""))
        if not got:
            self.limiter.fail(key)
            raise FleetError(401, "Wrong username or password.")
        token, role = got
        return Reply(200, {"ok": True, "role": role}, cookie=self._cookie(token, SESSION_SECONDS))

    def _join(self, req: Request) -> Reply:
        key = "join:" + req.ip
        if self.limiter.blocked(key):
            raise FleetError(429, "Too many wrong join codes. Wait 5 minutes.")
        body = req.body or {}
        if not self.store.check_join_code(str(body.get("code") or "")):
            self.limiter.fail(key)
            raise FleetError(403, "Wrong join code. The admin gets it with: smartpm server join-code")
        hostname = str(body.get("hostname") or "").strip()[:100] or req.ip
        os_user = str(body.get("user") or "").strip()[:100]
        key, secret = _license_of(body)
        return Reply(200, {"ok": True, **self.store.join(hostname, os_user, req.ip, key, secret)})

    def _register(self, req: Request) -> Reply:
        """Join without a code, by this machine's smartpm license (``smartpm.licp``)."""
        if not self.license_signup:
            raise FleetError(403, "This server needs a join code: smartpm join <server> --code <code>")
        key = "register:" + req.ip
        if self.limiter.blocked(key):
            raise FleetError(429, "Too many failed registrations. Wait 5 minutes.")
        body = req.body or {}
        lic, secret = _license_of(body)
        if not lic:
            self.limiter.fail(key)
            raise FleetError(400, "Send the license: {\"license\": {\"key\": ..., \"secret\": ...}}.")
        hostname = str(body.get("hostname") or "").strip()[:100] or req.ip
        os_user = str(body.get("user") or "").strip()[:100]
        try:
            got = self.store.register(lic, secret, hostname, os_user, req.ip)
        except FleetError:
            self.limiter.fail(key)
            raise
        return Reply(200, {"ok": True, **got})

    def _agent(self, req: Request) -> sqlite3.Row:
        machine = self.store.machine_for_token(req.bearer) if req.bearer else None
        if machine is None:
            raise FleetError(401, "Unknown machine token. Join again: smartpm join <server> --code <code>")
        return machine


PAGE_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
            "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def fleet_page() -> bytes:
    from importlib import resources

    return resources.files("smartpm").joinpath("data/fleet.html").read_bytes()


def allowed_hosts(extra: list[str] | None = None) -> set[str]:
    names = {"localhost", socket.gethostname().lower()}
    try:
        names.add(socket.getfqdn().lower())
    except OSError:
        pass
    names.update(h.lower() for h in (extra or []))
    return names


def host_ok(host_header: str, names: set[str]) -> bool:
    host = (host_header or "").strip().lower()
    if host.startswith("["):  # [IPv6]:port
        host = host[1:host.find("]")] if "]" in host else host
    elif host.count(":") == 1:
        host = host.split(":")[0]
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True  # an IP literal cannot be a rebinding attacker's name
    except ValueError:
        return host in names


def make_handler(api: FleetApi, page: bytes, names: set[str]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"smartpm/{__version__}"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:
            if os.environ.get("SMARTPM_SERVE_LOG"):
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _headers(self, ctype: str, length: int) -> None:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")

        def _send(self, reply: Reply) -> None:
            self._drain()
            data = json.dumps(reply.payload, default=str).encode("utf-8")
            self.send_response(reply.status)
            self._headers("application/json; charset=utf-8", len(data))
            if reply.cookie is not None:
                self.send_header("Set-Cookie", reply.cookie)
            self.end_headers()
            self.wfile.write(data)

        def _drain(self) -> None:
            if getattr(self, "_body_read", False):
                return
            self._body_read = True
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                return
            if 0 < length <= MAX_REPORT:
                self.rfile.read(length)

        def _request(self, body: dict[str, Any] | None) -> Request:
            url = urlparse(self.path)
            cookies = {}
            for part in (self.headers.get("Cookie") or "").split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    cookies[k] = v
            auth = self.headers.get("Authorization") or ""
            return Request(self.command, url.path, parse_qs(url.query), body, self.client_address[0],
                           cookies.get(COOKIE, ""), auth[7:].strip() if auth.lower().startswith("bearer ") else "")

        def _guard(self) -> bool:
            if not host_ok(self.headers.get("Host") or "", names):
                self._send(Reply(403, {"ok": False, "error": "Host not allowed. Open the server by its IP address."}))
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._guard():
                return
            path = urlparse(self.path).path
            if path in ("/", "/login") or path.startswith("/machine/"):
                self.send_response(200)
                self._headers("text/html; charset=utf-8", len(page))
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", PAGE_CSP)
                self.end_headers()
                self.wfile.write(page)
                return
            self._send(api.handle(self._request(None)))

        def do_POST(self) -> None:  # noqa: N802
            if not self._guard():
                return
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                self._send(Reply(415, {"ok": False, "error": "Send JSON (Content-Type: application/json)."}))
                return
            limit = MAX_REPORT if urlparse(self.path).path == "/api/agent/report" else MAX_BODY
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > limit:
                self.close_connection = True
                self._send(Reply(413, {"ok": False, "error": f"Body must be at most {limit} bytes."}))
                return
            self._body_read = True
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._send(Reply(400, {"ok": False, "error": "Body is not valid JSON."}))
                return
            if not isinstance(body, dict):
                self._send(Reply(400, {"ok": False, "error": "Body must be a JSON object."}))
                return
            self._send(api.handle(self._request(body)))

        def do_PUT(self) -> None:  # noqa: N802
            self._send(Reply(405, {"ok": False, "error": "Method not allowed."}))

        do_DELETE = do_PATCH = do_OPTIONS = do_PUT  # noqa: N815

    return Handler


def make_server(store: Store, host: str = "0.0.0.0", port: int = DEFAULT_PORT, tls: tuple[str, str] | None = None,
                extra_hosts: list[str] | None = None, page: bytes | None = None,
                license_signup: bool = True) -> ThreadingHTTPServer:
    api = FleetApi(store, secure_cookie=tls is not None, license_signup=license_signup)
    server = ThreadingHTTPServer((host, port), make_handler(api, page if page is not None else fleet_page(),
                                                            allowed_hosts(extra_hosts)))
    server.daemon_threads = True
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls[0], tls[1])
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server


def lan_urls(port: int, scheme: str = "http") -> list[str]:
    """Addresses other machines can try to reach this server on."""
    try:
        from smartpm.usage import local_ips

        ips = local_ips()
    except Exception:
        ips = []
    return [f"{scheme}://{ip}:{port}" for ip in ips] or [f"{scheme}://{socket.gethostname()}:{port}"]
