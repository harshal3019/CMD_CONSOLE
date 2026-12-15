"""``smartpm scan``: known vulnerabilities in what is already installed.

Every installed package of a manager that OSV covers (PyPI, npm, crates.io, RubyGems, Packagist,
Go, NuGet) is looked up in one batch request per 500 packages; only the packages with a hit are
then asked for their full advisories. App managers (winget, Scoop, Chocolatey, Store) have no
vulnerability database to ask, so they are listed as not scanned.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable

from smartpm import vulns
from smartpm.errors import SmartpmError

if TYPE_CHECKING:
    from smartpm.engine import Engine


def scan(engine: Engine, ecosystems: list[str] | None = None,
         notify: Callable[[str], None] | None = None) -> dict[str, Any]:
    from smartpm.safety import SafetyChecker

    http = engine.registry.http
    covered = [b for b in engine.registry.available() if b.osv_ecosystem and (not ecosystems or b.name in ecosystems)]
    skipped = sorted(b.name for b in engine.registry.available()
                     if not b.osv_ecosystem and (not ecosystems or b.name in ecosystems))
    pkgs: list[tuple[Any, str, str]] = []
    errors: dict[str, str] = {}
    for b in covered:
        try:
            pkgs += [(b, p.name, p.version) for p in b.installed() if p.version]
        except Exception as exc:
            errors[b.name] = f"list failed: {exc}"
    if notify:
        notify(f"Looking up {len(pkgs)} installed packages in the OSV vulnerability database...")
    hits = vulns.query_batch(http, [(b.osv_ecosystem, n, v) for b, n, v in pkgs]) if pkgs else []
    if hits is None:
        raise SmartpmError("Could not reach the OSV vulnerability database (api.osv.dev).",
                           hint="Check the internet connection and try again.")
    flagged = [p for p, hit in zip(pkgs, hits) if hit]

    def details(p: tuple[Any, str, str]) -> dict[str, Any] | None:
        b, name, version = p
        advs = vulns.query(http, b.osv_ecosystem, name, version)
        if not advs:
            return None
        ctx = SafetyChecker.context(b)
        fix, unfixed = vulns.fix_for_all(advs)
        ref = f"{b.name}:{name}"
        return {"ref": ref, "version": version, "worst": vulns.worst(advs), "count": len(advs),
                "counts": vulns.counts(advs), "fixed": fix, "unfixed": unfixed,
                "fix_command": f"smartpm install {ref}@{fix}" if fix else None,
                "malicious": any(a.malicious for a in advs), "risk": vulns.risk_score(advs),
                "impact": vulns.impact(advs, ctx["kind"], ctx["scope"], ctx["admin"]), "advisories": advs}

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = [i for i in pool.map(details, flagged) if i]
    items.sort(key=lambda i: (-vulns.LEVELS.index(i["worst"]), -i["risk"], i["ref"].lower()))
    return {"checked": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "scanned": len(pkgs),
            "vulnerable": len(items), "by_worst": _by_level(items), "items": items, "not_scanned": skipped, "errors": errors}


def _by_level(items: list[dict[str, Any]]) -> dict[str, int]:
    return {lv.lower(): sum(1 for i in items if i["worst"] == lv) for lv in reversed(vulns.LEVELS) if lv != "UNKNOWN"}


def without(result: dict[str, Any], refs: set[str]) -> dict[str, Any]:
    """The scan result after ``refs`` were fixed."""
    items = [i for i in result["items"] if i["ref"] not in refs]
    return {**result, "items": items, "vulnerable": len(items), "by_worst": _by_level(items)}


def summary(result: dict[str, Any], limit: int = 25) -> dict[str, Any]:
    """The part the daily check keeps and the central dashboard shows."""
    return {"checked": result["checked"], "scanned": result["scanned"], "vulnerable": result["vulnerable"],
            "by_worst": result["by_worst"],
            "items": [{k: i[k] for k in ("ref", "version", "worst", "count", "counts", "fixed", "fix_command", "malicious")}
                      | {"impact": i["impact"]["level"]} for i in result["items"][:limit]]}
