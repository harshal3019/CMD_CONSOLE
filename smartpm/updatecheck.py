"""The daily update check behind the "updates available" line and the dashboard badges.

Once a day (in the background, so no command waits for it) smartpm looks for newer versions in
every available package manager, checks whether the newest version of each Python and Node.js
package would run on this machine (the same readiness check ``install`` uses), and looks for a
newer smartpm. The result is kept in ``update-check.json`` in the smartpm data folder:

* every command prints one short line from it (at most every few hours), and
* reports to the central dashboard carry it, so the admin sees "3 updates, 1 issue" per machine.

Nothing here installs anything. ``SMARTPM_NO_UPDATE_CHECK=1`` turns the line and the background
check off.
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from smartpm import __version__
from smartpm.paths import data_dir

if TYPE_CHECKING:
    from smartpm.engine import Engine

CHECK_EVERY = 24 * 3600  # a cached result older than this is refreshed in the background
RETRY_AFTER = 3600  # a background check that just started (or failed, e.g. offline) is not repeated sooner
SHOW_EVERY = 6 * 3600  # the line is printed at most this often
READY_ECOSYSTEMS = ("pypi", "npm")  # their registries say which Python / Node.js / OS a version needs
READY_LIMIT = 40  # readiness checks per run (each asks the registry once)
REPORTED_ISSUES = 25


def cache_path() -> Path:
    return data_dir() / "update-check.json"


def _marker(name: str) -> Path:
    return data_dir() / name


def disabled() -> bool:
    return bool(os.environ.get("SMARTPM_NO_UPDATE_CHECK"))


def load() -> dict[str, Any] | None:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("items"), list) else None


def _save(data: dict[str, Any]) -> None:
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def invalidate() -> None:
    """Forget the result entirely."""
    cache_path().unlink(missing_ok=True)
    _marker("update-check-started").unlink(missing_ok=True)


def forget(refs: set[str]) -> None:
    """Drop packages that were just upgraded or removed from the saved result (keeps the counts true)."""
    data = load()
    if not data or not refs:
        return
    wanted = {r.lower() for r in refs}
    items = [i for i in data["items"] if i["ref"].lower() not in wanted]
    if len(items) == len(data["items"]):
        return
    data["items"] = items
    data["updates"] = sum(1 for i in items if not i["pinned"])
    data["issues"] = sum(1 for i in items if i["issue"])
    data["pinned"] = sum(1 for i in items if i["pinned"])
    _save(data)


def _age(path: Path) -> float | None:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def check(engine: Engine, http: Any = None) -> dict[str, Any]:
    """Look for updates now (takes as long as the slowest package manager) and save the result."""
    from smartpm import selfupdate

    backends = [b for b in engine.registry.available()]
    found: dict[str, list] = {}
    errors: dict[str, str] = {}

    def one(b) -> None:
        try:
            found[b.name] = b.outdated()
        except Exception as exc:  # one broken manager must not hide the others
            errors[b.name] = str(exc)

    by_tool: dict[str, list] = {}
    for b in backends:  # managers sharing a tool (winget, msstore) take turns
        by_tool.setdefault(b.tool or b.name, []).append(b)
    with ThreadPoolExecutor(max_workers=max(1, min(6, len(by_tool)))) as pool:
        list(pool.map(lambda bs: [one(b) for b in bs], by_tool.values()))

    items: list[dict[str, Any]] = []
    checked = 0
    for b in backends:
        for p in found.get(b.name, []):
            pinned = bool(p.pinned or engine.db.get_pin(b.name, p.name))
            item: dict[str, Any] = {"ref": f"{b.name}:{p.name}", "current": p.current, "latest": p.latest,
                                    "pinned": pinned, "checked": False, "issue": None, "fix": None}
            if b.name in READY_ECOSYSTEMS and not pinned and p.latest and checked < READY_LIMIT:
                checked += 1
                try:
                    facts = b.facts(p.name)
                    ready = engine.readiness(b, p.name, p.latest, facts, explicit=True)
                    item["checked"] = True
                    if ready.blocked:
                        item["issue"], item["fix"] = ready.block_message()
                except Exception:  # offline or a registry hiccup: just not checked
                    pass
            items.append(item)
    latest = None
    try:
        latest = selfupdate.latest_version(http or engine.registry.http)
    except Exception:
        pass
    scan_part = None
    try:
        from smartpm import vulnscan

        scan_part = vulnscan.summary(vulnscan.scan(engine))
    except Exception:  # offline, or OSV unreachable: keep the last scan
        scan_part = (load() or {}).get("scan")
    data = {
        "scan": scan_part,
        "checked": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "updates": sum(1 for i in items if not i["pinned"]),
        "issues": sum(1 for i in items if i["issue"]),
        "pinned": sum(1 for i in items if i["pinned"]),
        "smartpm": {"current": __version__, "latest": latest,
                    "newer": bool(latest and selfupdate.is_newer(latest, __version__))},
        "items": items, "errors": errors,
    }
    _save(data)
    _marker("update-check-started").unlink(missing_ok=True)
    return data


def remember_scan(result: dict[str, Any]) -> None:
    """Keep a fresh ``smartpm scan`` result with the daily check (the line and the dashboard use it)."""
    from smartpm import vulnscan

    data = load()
    if data is None:
        return
    data["scan"] = vulnscan.summary(result)
    _save(data)


def refresh_in_background() -> bool:
    """Start ``smartpm updates --refresh --quiet`` detached when the result is missing or a day old."""
    if disabled():
        return False
    age = _age(cache_path())
    if age is not None and age < CHECK_EVERY:
        return False
    started = _marker("update-check-started")
    since = _age(started)
    if since is not None and since < RETRY_AFTER:
        return False  # one is running, or it just failed (offline): not again for an hour
    from smartpm import agent

    started.parent.mkdir(parents=True, exist_ok=True)
    started.touch()
    return agent.spawn(["updates", "--refresh", "--quiet"])


def line(data: dict[str, Any] | None) -> str | None:
    """The one-line notice, or None when there is nothing to say."""
    if not data:
        return None
    parts = []
    n, k = data.get("updates") or 0, data.get("issues") or 0
    if n:
        parts.append(f"{n} update{'s' if n != 1 else ''} available"
                     + (f", {k} of them won't run on this machine" if k else ""))
    scan = data.get("scan") or {}
    if scan.get("vulnerable"):
        bad = ", ".join(f"{n} {lv}" for lv, n in (scan.get("by_worst") or {}).items() if n and lv in ("critical", "high"))
        parts.append(f"{scan['vulnerable']} installed package{'s have' if scan['vulnerable'] != 1 else ' has'} "
                     f"known vulnerabilities{' (' + bad + ')' if bad else ''} - smartpm scan")
    me = data.get("smartpm") or {}
    if me.get("newer") and me.get("latest") and me["latest"] != __version__:
        parts.append(f"smartpm {me['latest']} is out (smartpm self-update)")
    if not parts:
        return None
    return "smartpm: " + "; ".join(parts) + ". Details: smartpm updates"


def notice() -> str | None:
    """The line to print now (at most every SHOW_EVERY), starting a background check when due."""
    if disabled():
        return None
    refresh_in_background()
    text = line(load())
    if not text:
        return None
    shown = _marker("update-check-shown")
    since = _age(shown)
    if since is not None and since < SHOW_EVERY:
        return None
    try:
        shown.touch()
    except OSError:
        pass
    return text


def for_report() -> dict[str, Any] | None:
    """What the central dashboard shows about this machine's updates (from the last check)."""
    data = load()
    if not data:
        return None
    return {"checked": data.get("checked"), "updates": data.get("updates", 0), "issues": data.get("issues", 0),
            "smartpm": data.get("smartpm"), "scan": data.get("scan"),
            "problems": [{k: i[k] for k in ("ref", "current", "latest", "issue", "fix")}
                         for i in data["items"] if i.get("issue")][:REPORTED_ISSUES]}
