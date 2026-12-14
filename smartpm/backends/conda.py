"""conda / mamba backend (active environment). Every command uses ``--json``.

``mamba`` is preferred when on PATH (same CLI, faster solver). Safety facts
come from api.anaconda.org (conda-forge, then the anaconda channel).
"""

from __future__ import annotations

import json
import re
import sys
from functools import cmp_to_key
from pathlib import Path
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
from smartpm.versions import compare_versions

ANACONDA_API = "https://api.anaconda.org/package/{owner}/{name}"
FACT_CHANNELS = ("conda-forge", "anaconda")


def load_json(text: str):
    """JSON from conda output, skipping any warnings printed before it."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return None
    try:
        return json.loads(text[min(starts):])
    except json.JSONDecodeError:
        return None


def _max(versions: list[str]) -> str | None:
    best = None
    for v in versions:
        if best is None or compare_versions(v, best) > 0:
            best = v
    return best


def parse_search(text: str) -> dict[str, list[str]]:
    """``conda search --json``: {name: [{version, ...}, ...]} -> {name: versions}. Errors -> {}."""
    data = load_json(text)
    if not isinstance(data, dict) or "error" in data or "exception_name" in data:
        return {}
    out: dict[str, list[str]] = {}
    for name, entries in data.items():
        if isinstance(entries, list):
            versions = sorted({e["version"] for e in entries if isinstance(e, dict) and e.get("version")},
                              key=cmp_to_key(compare_versions))
            if versions:
                out[name] = versions
    return out


def parse_list(text: str) -> list[InstalledPackage]:
    """``conda list --json``: [{name, version, channel, ...}]."""
    data = load_json(text)
    if not isinstance(data, list):
        return []
    return [InstalledPackage("conda", p["name"], p.get("version"), source=p.get("channel"))
            for p in data if isinstance(p, dict) and p.get("name")]


def parse_dry_run(text: str) -> list[OutdatedPackage]:
    """``conda update --all --dry-run --json``: packages whose LINK version is newer than UNLINK."""
    data = load_json(text)
    if not isinstance(data, dict):
        return []
    actions = data.get("actions") or {}
    if isinstance(actions, list):  # older conda: [{"LINK": [...], "UNLINK": [...]}]
        merged: dict[str, list] = {"LINK": [], "UNLINK": []}
        for a in actions:
            for key in merged:
                merged[key] += (a or {}).get(key) or []
        actions = merged
    old = {p.get("name"): p.get("version") for p in actions.get("UNLINK") or [] if isinstance(p, dict)}
    out = []
    for p in actions.get("LINK") or []:
        if not isinstance(p, dict):
            continue
        name, new = p.get("name"), p.get("version")
        cur = old.get(name)
        if name and new and cur and compare_versions(cur, new) < 0:
            out.append(OutdatedPackage("conda", name, cur, new))
    return out


def parse_pinned(text: str) -> list[str]:
    """``conda config --show pinned_packages --json`` -> list of match specs."""
    data = load_json(text)
    pins = data.get("pinned_packages") if isinstance(data, dict) else None
    return [p for p in pins or [] if isinstance(p, str)]


def pin_name(spec: str) -> str:
    """Package name of a match spec: ``numpy==2.5.3`` / ``python 3.12.*`` -> name."""
    return re.split(r"[\s=<>!~]", spec.strip(), maxsplit=1)[0]


def facts_from_json(data: dict) -> PackageFacts:
    """Safety facts from api.anaconda.org/package/{owner}/{name}."""
    return PackageFacts(
        exists=True,
        latest_version=data.get("latest_version"),
        publisher=data.get("owner", {}).get("login") if isinstance(data.get("owner"), dict) else None,
        first_release=(data.get("created_at") or "")[:10] or None,
        latest_release=(data.get("modified_at") or "")[:10] or None,
    )


class CondaBackend(Backend):
    """conda / mamba packages in the active environment."""

    name = "conda"
    display = "conda/mamba"
    tool = "conda"
    kind = "library"
    osv_ecosystem = None

    @property
    def install_hint(self) -> str:  # type: ignore[override]
        if sys.platform == "win32":
            return "winget install CondaForge.Miniforge3"
        return "Install Miniforge: https://github.com/conda-forge/miniforge#install"

    def fallback_locations(self) -> list[str]:
        home = Path.home()
        dists = ("miniforge3", "miniconda3", "anaconda3")
        if sys.platform == "win32":
            return [str(home / d / "condabin" / "conda.bat") for d in dists]
        return [str(home / d / "bin" / "conda") for d in dists]

    def tool_command(self) -> str | None:
        if self.runner.which("mamba") is not None:
            return "mamba"
        return super().tool_command()

    def _json(self, args: list[str], timeout: float | None = 600):
        return self.run([*args, "--json"], timeout=timeout)

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        found = parse_search(self._json(["search", f"*{query}*"]).stdout)
        return [SearchResult("conda", n, _max(v)) for n, v in sorted(found.items())][:limit]

    def info(self, name: str) -> PackageInfo | None:
        versions = parse_search(self._json(["search", name]).stdout).get(name)
        if not versions:
            return None
        return PackageInfo("conda", name, _max(versions), versions=versions)

    def facts(self, name: str) -> PackageFacts:
        missing = 0
        for owner in FACT_CHANNELS:
            res = self.http.get_json(ANACONDA_API.format(owner=owner, name=quote(name)))
            if res.ok and isinstance(res.data, dict):
                return facts_from_json(res.data)
            if res.not_found:
                missing += 1
        # Only "does not exist" when every channel answered 404; else unknown.
        return PackageFacts(exists=False) if missing == len(FACT_CHANNELS) else PackageFacts()

    def installed(self) -> list[InstalledPackage]:
        return parse_list(self._json(["list"], timeout=120).stdout)

    def outdated(self) -> list[OutdatedPackage]:
        return parse_dry_run(self._json(["update", "--all", "--dry-run"]).stdout)

    def install(self, name: str, version: str | None = None) -> OpResult:
        # '==' is an exact match ('=' would also accept 1.2.x for 1.2).
        return self.op_result(self.run(["install", "-y", f"{name}=={version}" if version else name]))

    def uninstall(self, name: str) -> OpResult:
        return self.op_result(self.run(["remove", "-y", name]))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self.run(["update", "-y", name]))

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        version = version or self.installed_version(name)
        spec = f"{name}=={version}" if version else name
        self.native_unpin(name)  # replace any existing pin for this package
        return self.op_result(self.run(["config", "--env", "--add", "pinned_packages", spec], timeout=60))

    def native_unpin(self, name: str) -> OpResult | None:
        pins = parse_pinned(self._json(["config", "--env", "--show", "pinned_packages"], timeout=60).stdout)
        result = OpResult(True, 0, "not pinned")
        for spec in pins:
            if pin_name(spec) == name:
                result = self.op_result(self.run(["config", "--env", "--remove", "pinned_packages", spec], timeout=60))
        return result

    def cache_info(self) -> CacheInfo | None:
        res = self.run(["info", "--json"], timeout=120)
        try:
            dirs = json.loads(res.stdout).get("pkgs_dirs") or [] if res.ok else []
        except ValueError:
            dirs = []
        path = dirs[0] if dirs else None
        return CacheInfo(self.name, path, dir_size(path), "conda clean --all --yes")

    def clean_cache(self) -> OpResult:
        return self.op_result(self.run(["clean", "--all", "--yes"], timeout=1800))

