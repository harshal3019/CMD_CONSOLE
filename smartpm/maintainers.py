"""Maintainer risk: who publishes a package, and is anyone still looking after it?

Supply-chain attacks often change the people, not the code you looked at: a package handed to a
stranger (event-stream, 2018), a hijacked account (ua-parser-js, 2021), an abandoned repository
whose name can be taken over. None of these had a CVE when it happened.

Signals (CAUTION changes the verdict; a note is shown by ``smartpm check``):

- CAUTION: the version to install was published by someone who published none of the releases
  before it, when those came from one or two people (npm records the publisher of each version).
  Publishing from CI (npm trusted publishing) is a note, not a new person.
- CAUTION: the source repository is archived (read-only: no more fixes).
- note: new maintainers added in this version; the repository is gone; no release for 2+ years;
  a single maintainer.

PyPI does not say who uploaded each version, so there only the repository and release-age
signals exist. These are hints, not proof: maintainers change for good reasons too.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any

from smartpm.http import Http
from smartpm.models import PackageFacts
from smartpm.paths import data_dir

GITHUB_REPO_API = "https://api.github.com/repos/{owner}/{repo}"
STALE_DAYS = 730
#: How many earlier releases are compared with the version to install.
HISTORY = 20
CI_PUBLISHERS = ("github actions", "gitlab ci", "gitlab-ci", "npm-oidc")


def is_ci(publisher: str) -> bool:
    low = publisher.lower()
    return any(p in low for p in CI_PUBLISHERS)


def _ordered(facts: PackageFacts) -> list[str]:
    dates = facts.release_dates or {}
    return sorted((v for v in dates if v), key=lambda v: dates[v])


def publisher_signals(facts: PackageFacts, target: str | None) -> list[dict[str, str]]:
    pubs = facts.publishers or {}
    if not target or target not in pubs or not facts.release_dates:
        return []
    order = _ordered(facts)
    if target not in order:
        return []
    earlier = order[: order.index(target)][-HISTORY:]
    before = [pubs[v] for v in earlier if pubs.get(v)]
    who = pubs[target]
    out: list[dict[str, str]] = []
    if before and who not in before:
        names = sorted(set(before), key=before.count, reverse=True)
        if is_ci(who):
            out.append({"level": "note", "key": "ci-publisher",
                        "text": f"{target} was published from CI ({who}); earlier releases by {', '.join(names[:3])}."})
        elif len(names) <= 2:
            out.append({"level": "caution", "key": "new-publisher",
                        "text": f"{target} was published by '{who}', but the {len(before)} release(s) before it by "
                                f"{' and '.join(repr(n) for n in names)}: a new publisher. Check that the hand-over "
                                f"is genuine (event-stream was taken over like this in 2018)."})
        else:
            out.append({"level": "note", "key": "new-publisher",
                        "text": f"{target} was published by '{who}', who published none of the {len(before)} "
                                f"releases before it (they came from {len(names)} different people)."})
    vm = facts.version_maintainers or {}
    if earlier and target in vm and earlier[-1] in vm:
        added = sorted(set(vm[target]) - set(vm[earlier[-1]]))
        if added:
            out.append({"level": "note", "key": "new-maintainer",
                        "text": f"New maintainer(s) in {target}: {', '.join(added)}."})
    return out


def stale_signal(facts: PackageFacts, today: date) -> list[dict[str, str]]:
    try:
        last = date.fromisoformat((facts.latest_release or "")[:10])
    except ValueError:
        return []
    days = (today - last).days
    if days >= STALE_DAYS:
        return [{"level": "note", "key": "stale", "text": f"No release for {days // 365} years (last: {last})."}]
    return []


def github_repo(url: str | None) -> tuple[str, str] | None:
    m = re.search(r"github\.com[/:]([^/\s]+)/([^/\s#?]+)", url or "")
    if not m:
        return None
    repo = m.group(2)
    repo = repo[:-4] if repo.endswith(".git") else repo
    return m.group(1), repo


def _cache_file():
    return data_dir() / "cache" / "github_repos.json"


def cached(url: str | None, now: datetime | None = None) -> bool:
    """Is this repository's status in the day-old cache (no GitHub request needed)?"""
    gh = github_repo(url)
    if gh is None:
        return False
    try:
        hit = json.loads(_cache_file().read_text(encoding="utf-8")).get(f"{gh[0]}/{gh[1]}".lower())
        return bool(hit) and (now or datetime.now(timezone.utc)) - datetime.fromisoformat(hit["checked"]) < timedelta(days=1)
    except (OSError, ValueError, KeyError):
        return False


def repo_status(http: Http, url: str | None, now: datetime | None = None) -> dict[str, Any] | None:
    """{"repo", "archived", "missing"} from the GitHub API (cached a day); None = unknown or not GitHub."""
    gh = github_repo(url)
    if gh is None:
        return None
    key = f"{gh[0]}/{gh[1]}".lower()
    now = now or datetime.now(timezone.utc)
    try:
        cache = json.loads(_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    hit = cache.get(key)
    if hit and now - datetime.fromisoformat(hit["checked"]) < timedelta(days=1):
        return hit["status"]
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})}
    res = http.get_json(GITHUB_REPO_API.format(owner=gh[0], repo=gh[1]), headers=headers)
    if res.not_found:
        status: dict[str, Any] | None = {"repo": key, "archived": False, "missing": True}
    elif res.ok and isinstance(res.data, dict):
        status = {"repo": res.data.get("full_name") or key, "archived": bool(res.data.get("archived")),
                  "missing": False}
    else:
        return None  # rate limit or offline: unknown, never a signal
    cache[key] = {"checked": now.isoformat(), "status": status}
    try:
        _cache_file().parent.mkdir(parents=True, exist_ok=True)
        _cache_file().write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass
    return status


def repo_signals(status: dict[str, Any] | None) -> list[dict[str, str]]:
    if not status:
        return []
    if status.get("archived"):
        return [{"level": "caution", "key": "archived",
                 "text": f"Its source repository github.com/{status['repo']} is archived (read-only): nobody fixes it any more."}]
    if status.get("missing"):
        return [{"level": "note", "key": "repo-missing",
                 "text": f"Its source repository github.com/{status['repo']} no longer exists (deleted, renamed or private)."}]
    return []


def assess(http: Http, facts: PackageFacts, target: str | None, today: date | None = None,
           github: bool = True) -> dict[str, Any]:
    """All maintainer signals for the version to install."""
    today = today or date.today()
    signals = publisher_signals(facts, target) + stale_signal(facts, today)
    status = repo_status(http, facts.repository) if github and facts.repository else None
    signals += repo_signals(status)
    if facts.maintainers is not None and len(facts.maintainers) == 1:
        signals.append({"level": "note", "key": "single-maintainer",
                        "text": f"A single maintainer ({facts.maintainers[0]}): if that account is lost, so is the package."})
    pubs = facts.publishers or {}
    return {"publisher": pubs.get(target or ""), "maintainers": facts.maintainers, "repository": facts.repository,
            "repo": status, "signals": signals}


def cautions(result: dict[str, Any] | None) -> list[dict[str, str]]:
    return [s for s in (result or {}).get("signals", []) if s["level"] == "caution"]


def scan(engine: Any, ecosystems: list[str] | None = None, notify: Any = None,
         github_limit: int | None = None) -> dict[str, Any]:
    """Maintainer signals for installed npm and PyPI packages (the installed version of each)."""
    from concurrent.futures import ThreadPoolExecutor

    if github_limit is None:
        github_limit = 1000 if (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")) else 40
    covered = [b for b in engine.registry.available() if b.name in ("npm", "pypi")
               and (not ecosystems or b.name in ecosystems)]
    pkgs: list[tuple[Any, str, str]] = []
    errors: dict[str, str] = {}
    for b in covered:
        try:
            pkgs += [(b, p.name, p.version) for p in b.installed() if p.version]
        except Exception as exc:
            errors[b.name] = f"list failed: {exc}"
    if notify:
        notify(f"Checking who publishes {len(pkgs)} installed packages...")
    budget = {"left": github_limit, "skipped": 0}
    lock = threading.Lock()

    def one(p: tuple[Any, str, str]) -> dict[str, Any] | None:
        b, name, version = p
        try:
            facts = b.facts(name)
        except Exception:
            return None
        if not facts.exists:
            return None
        with lock:
            use_github = budget["left"] > 0 or cached(facts.repository)
            if cached(facts.repository):
                pass
            elif use_github and github_repo(facts.repository):
                budget["left"] -= 1
            elif github_repo(facts.repository):
                budget["skipped"] += 1
        result = assess(engine.registry.http, facts, version, github=use_github)
        hits = cautions(result)
        if not hits:
            return None
        return {"ref": f"{b.name}:{name}", "version": version, "signals": hits, "publisher": result["publisher"],
                "repository": facts.repository}

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = [i for i in pool.map(one, pkgs) if i]
    items.sort(key=lambda i: (not any(s["key"] == "new-publisher" for s in i["signals"]), i["ref"].lower()))
    return {"scanned": len(pkgs), "flagged": len(items), "items": items, "errors": errors,
            "github_skipped": budget["skipped"]}
