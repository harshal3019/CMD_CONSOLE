"""Composer (PHP) backend: global (``composer global``) and project (current directory) scopes.

Registry data comes from the Packagist JSON API; installs delegate to Composer.
Composer "pins" natively through exact version constraints in composer.json.
"""

from __future__ import annotations

import json
import os
from urllib.parse import quote

from smartpm.backends.base import Backend
from smartpm.disk import dir_size
from smartpm.models import (
    CacheInfo,
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.runner import RunResult
from smartpm.versions import compare_versions

PACKAGE_URL = "https://packagist.org/packages/{name}.json"
SEARCH_URL = "https://packagist.org/search.json?q={q}&per_page={n}"
FLAGS = ["--no-ansi", "--no-interaction"]
NO_MANIFEST_MARKER = "could not find a composer.json"
UNSTABLE_MARKERS = ("dev", "alpha", "beta", "rc")


def _load_json(text: str):
    """JSON after any warnings; None if there is none."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return None
    try:
        return json.loads(text[min(starts):])
    except json.JSONDecodeError:
        return None


def parse_show(text: str) -> list[InstalledPackage]:
    """Parse ``composer [global] show --direct --format=json``.

    Composer prints ``{"installed": [...]}`` normally and ``[]`` when nothing is required.
    """
    data = _load_json(text)
    items = data.get("installed", []) if isinstance(data, dict) else []
    return [
        InstalledPackage("composer", p["name"], p.get("version") or None)
        for p in items
        if isinstance(p, dict) and p.get("name")
    ]


def parse_outdated(text: str) -> list[OutdatedPackage]:
    """Parse ``composer [global] outdated --direct --format=json`` (skips up-to-date rows)."""
    data = _load_json(text)
    items = data.get("installed", []) if isinstance(data, dict) else []
    return [
        OutdatedPackage("composer", p["name"], p.get("version"), p.get("latest"))
        for p in items
        if isinstance(p, dict) and p.get("name") and p.get("latest-status") != "up-to-date"
    ]


def stable_versions(versions: dict) -> list[str]:
    """Release versions, newest first (dev branches and pre-releases dropped)."""
    stable = [v for v in versions if not any(m in v.lower() for m in UNSTABLE_MARKERS)]
    return sorted(stable, key=_SortKey, reverse=True)


class _SortKey:
    def __init__(self, v: str) -> None:
        self.v = v

    def __lt__(self, other: "_SortKey") -> bool:
        return compare_versions(self.v, other.v) < 0


def info_from_package(pkg: dict) -> PackageInfo:
    """Build PackageInfo from Packagist's ``{"package": ...}`` document."""
    versions = stable_versions(pkg.get("versions") or {})
    latest = (pkg.get("versions") or {}).get(versions[0], {}) if versions else {}
    licenses = latest.get("license") or []
    maint = pkg.get("maintainers") or []
    return PackageInfo(
        ecosystem="composer",
        name=pkg.get("name") or "",
        version=versions[0] if versions else None,
        publisher=(maint[0].get("name") if maint and isinstance(maint[0], dict) else None),
        description=pkg.get("description") or None,
        homepage=latest.get("homepage") or pkg.get("repository") or None,
        license=", ".join(licenses) if licenses else None,
        versions=versions or None,
        repository=pkg.get("repository") or None,
    )


def facts_from_package(pkg: dict) -> PackageFacts:
    """Safety facts from Packagist (weekly downloads approximated as monthly / 4)."""
    versions = pkg.get("versions") or {}
    stable = stable_versions(versions)
    monthly = (pkg.get("downloads") or {}).get("monthly")
    latest_time = (versions.get(stable[0], {}).get("time") or "")[:10] if stable else ""
    return PackageFacts(
        exists=True,
        latest_version=stable[0] if stable else None,
        publisher=info_from_package(pkg).publisher,
        first_release=(pkg.get("time") or "")[:10] or None,
        latest_release=latest_time or None,
        downloads=monthly // 4 if isinstance(monthly, int) else None,
        deprecated=bool(pkg.get("abandoned")) or None,
        # Composer license arrays mean "any of these" (disjunctive).
        license=" OR ".join(versions.get(stable[0], {}).get("license") or []) or None if stable else None,
        release_dates={v: str(m.get("time"))[:10] for v, m in versions.items() if isinstance(m, dict) and m.get("time")} or None,
    )


def parse_depends(text: str) -> list[str]:
    """Packages from ``composer depends <pkg>`` lines ("vendor/pkg v1.0 requires x (^1)").

    The root project (``__root__`` or version ``-``) requires it directly; that is not a dependent.
    """
    out: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "requires" and "/" in parts[0] and parts[1] != "-" and parts[0] not in out:
            out.append(parts[0])
    return out


class ComposerBackend(Backend):
    """PHP packages via Composer (global or the project in the current directory)."""

    name = "composer"
    display = "Composer (PHP)"
    tool = "composer"
    kind = "library"
    scopes = ("global", "project")
    osv_ecosystem = "Packagist"
    publishes_dates = True
    install_hint = "scoop install php composer   (or https://getcomposer.org/download/)"

    def fallback_locations(self) -> list[str]:
        program_data = os.environ.get("ProgramData", r"C:\ProgramData")
        return [
            os.path.join(program_data, "ComposerSetup", "bin", "composer.bat"),
            "/usr/local/bin/composer",
            "/usr/bin/composer",
        ]

    def _cmd(self, *args: str) -> list[str]:
        return (["global"] if not self.project else []) + list(args) + FLAGS

    def _run(self, *args: str, timeout: float | None = 1800) -> RunResult:
        return self.run(self._cmd(*args), timeout=timeout)

    # ----- registry ----------------------------------------------------------
    def _package(self, name: str):
        return self.http.get_json(PACKAGE_URL.format(name=quote(name.lower(), safe="/")))

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.http.get_json(SEARCH_URL.format(q=quote(query), n=limit))
        if not res.ok or not isinstance(res.data, dict):
            return []
        return [
            SearchResult("composer", r["name"], description=r.get("description") or None)
            for r in res.data.get("results") or []
            if r.get("name")
        ][:limit]

    def info(self, name: str) -> PackageInfo | None:
        res = self._package(name)
        if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("package"), dict):
            return info_from_package(res.data["package"])
        return None

    def facts(self, name: str) -> PackageFacts:
        res = self._package(name)
        if res.not_found:
            return PackageFacts(exists=False)
        if not res.ok or not isinstance(res.data, dict) or not isinstance(res.data.get("package"), dict):
            return PackageFacts()
        return facts_from_package(res.data["package"])

    # ----- local state -------------------------------------------------------
    def installed(self) -> list[InstalledPackage]:
        res = self._run("show", "--direct", "--format=json", timeout=300)
        if NO_MANIFEST_MARKER in res.output.lower():
            return []  # no composer.json yet: nothing required
        return parse_show(res.stdout)

    def dependents(self, name: str) -> list[str] | None:
        res = self._run("depends", name, timeout=300)
        if NO_MANIFEST_MARKER in res.output.lower():
            return None
        return parse_depends(res.stdout + "\n" + res.stderr)

    def outdated(self) -> list[OutdatedPackage]:
        res = self._run("outdated", "--direct", "--format=json", timeout=300)
        if NO_MANIFEST_MARKER in res.output.lower():
            return []
        return parse_outdated(res.stdout)

    # ----- actions -----------------------------------------------------------
    def install(self, name: str, version: str | None = None) -> OpResult:
        # An exact constraint installs (or downgrades to) that version.
        return self.op_result(self._run("require", f"{name}:{version}" if version else name))

    def uninstall(self, name: str) -> OpResult:
        return self.op_result(self._run("remove", name))

    def upgrade(self, name: str) -> OpResult:
        # 'require' without a constraint moves to the latest stable and rewrites it as ^x.y.
        return self.op_result(self._run("require", name))

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        version = version or self.installed_version(name)
        if not version:
            return OpResult(False, 1, f"{name} is not installed.")
        return self.op_result(self._run("require", f"{name}:{version}"))

    def native_unpin(self, name: str) -> OpResult | None:
        current = self.installed_version(name)
        if not current:
            return None
        major_minor = ".".join(current.lstrip("v").split(".")[:2])
        return self.op_result(self._run("require", f"{name}:^{major_minor}"))

    def cache_info(self) -> CacheInfo | None:
        res = self.run(["config", "--global", "cache-dir", "--no-ansi"], timeout=60)
        path = res.stdout.strip().splitlines()[-1].strip() if res.ok and res.stdout.strip() else None
        return CacheInfo(self.name, path, dir_size(path), "composer clear-cache")

    def clean_cache(self) -> OpResult:
        return self.op_result(self.run(["clear-cache", "--no-ansi"], timeout=1800))

