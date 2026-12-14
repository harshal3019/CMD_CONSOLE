"""Homebrew backend (macOS, and Linuxbrew). Formulae and casks.

JSON is used everywhere it exists (``brew info --json=v2``, ``brew outdated
--json=v2``). Homebrew only installs the current version of a formula;
older lines exist only as separate *versioned formulae* (``python@3.12``),
which are distinct packages rather than versions, so ``@version`` installs
are refused with a hint. Read-only queries set ``HOMEBREW_NO_AUTO_UPDATE`` so
they do not trigger a slow ``brew update``.
"""

from __future__ import annotations

import json
import re

from smartpm.backends.base import Backend
from smartpm.backends.tables import clean_version
from smartpm.disk import dir_size
from smartpm.models import CacheInfo, InstalledPackage, OpResult, OutdatedPackage, PackageInfo, SearchResult
from smartpm.runner import RunResult

QUIET_ENV = {"HOMEBREW_NO_ENV_HINTS": "1", "HOMEBREW_NO_COLOR": "1", "HOMEBREW_NO_EMOJI": "1"}
READONLY_ENV = {**QUIET_ENV, "HOMEBREW_NO_AUTO_UPDATE": "1"}
CASK_PIN_MARKERS = ("no available formula", "cask")


def _load(text: str) -> dict:
    start = text.find("{")
    if start < 0:
        return {}
    try:
        data = json.loads(text[start:])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _formula_installed_version(f: dict) -> str | None:
    installed = f.get("installed") or []
    if installed and isinstance(installed, list):
        return clean_version(installed[-1].get("version"))
    return None


def parse_info_json(text: str) -> list[PackageInfo]:
    """Parse ``brew info --json=v2`` into PackageInfo for each formula and cask."""
    data = _load(text)
    out: list[PackageInfo] = []
    for f in data.get("formulae") or []:
        out.append(PackageInfo(
            ecosystem="brew",
            name=f.get("name") or "",
            version=clean_version((f.get("versions") or {}).get("stable")),
            description=f.get("desc") or None,
            homepage=f.get("homepage") or None,
            license=f.get("license") or None,
            extra={
                "kind": "formula",
                "tap": f.get("tap") or "",
                "installed": _formula_installed_version(f) or "",
                "pinned": bool(f.get("pinned")),
                "versioned_formulae": f.get("versioned_formulae") or [],
            },
        ))
    for c in data.get("casks") or []:
        names = c.get("name") or []
        out.append(PackageInfo(
            ecosystem="brew",
            name=c.get("token") or "",
            version=clean_version(c.get("version")),
            display_name=names[0] if names else None,
            description=c.get("desc") or None,
            homepage=c.get("homepage") or None,
            extra={"kind": "cask", "tap": c.get("tap") or "", "installed": c.get("installed") or ""},
        ))
    return [i for i in out if i.name]


def parse_installed_json(text: str) -> list[InstalledPackage]:
    """Installed formulae and casks from ``brew info --json=v2 --installed``."""
    data = _load(text)
    out = []
    for f in data.get("formulae") or []:
        ver = _formula_installed_version(f)
        if f.get("name") and ver:
            out.append(InstalledPackage("brew", f["name"], ver, source=f.get("tap") or None))
    for c in data.get("casks") or []:
        if c.get("token") and c.get("installed"):
            out.append(InstalledPackage("brew", c["token"], clean_version(c["installed"]), source="cask"))
    return out


def _first(value) -> str | None:
    if isinstance(value, list):
        return clean_version(value[-1]) if value else None
    return clean_version(value) if isinstance(value, str) else None


def parse_outdated_json(text: str) -> list[OutdatedPackage]:
    """Parse ``brew outdated --json=v2`` (formulae and casks)."""
    data = _load(text)
    out = []
    for item in [*(data.get("formulae") or []), *(data.get("casks") or [])]:
        if item.get("name"):
            out.append(OutdatedPackage(
                "brew", item["name"], _first(item.get("installed_versions")),
                clean_version(item.get("current_version")), pinned=bool(item.get("pinned")),
            ))
    return out


def parse_search(text: str) -> list[SearchResult]:
    """Parse ``brew search`` text: optional ``==> Formulae`` / ``==> Casks`` headers, names in columns."""
    out: list[SearchResult] = []
    kind = "formula"
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("Warning:", "If you meant", "To install")):
            continue
        if stripped.startswith("==>"):
            kind = "cask" if "cask" in stripped.lower() else "formula"
            continue
        for token in stripped.split():
            token = token.rstrip("✔").strip()
            if re.match(r"^[A-Za-z0-9][\w.+@\-/]*$", token):
                out.append(SearchResult("brew", token, source=kind))
    return out


def parse_version(text: str) -> str | None:
    """``Homebrew 4.4.0`` -> ``4.4.0``."""
    m = re.search(r"Homebrew\s+(\S+)", text)
    return m.group(1) if m else None



def parse_brew_autoremove(text: str) -> list[str]:
    """Formula names after "==> Would autoremove N unneeded formulae:" in ``brew autoremove --dry-run``."""
    out: list[str] = []
    listing = False
    for line in text.splitlines():
        if line.startswith("==>"):
            listing = "autoremove" in line.lower()
            continue
        if listing and line.strip():
            out += line.split()
    return sorted(set(out))


class BrewBackend(Backend):
    """Homebrew formulae and casks."""

    name = "brew"
    display = "Homebrew"
    tool = "brew"
    platforms = ("darwin", "linux")
    kind = "app"
    supports_version_install = False
    version_install_hint = (
        "Homebrew installs only the current version. Older lines are separate versioned formulae "
        "(e.g. python@3.12): search for them with smartpm search -e brew <name>."
    )
    install_hint = '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'

    def fallback_locations(self) -> list[str]:
        return ["/opt/homebrew/bin/brew", "/usr/local/bin/brew", "/home/linuxbrew/.linuxbrew/bin/brew"]

    def _brew(self, args: list[str], readonly: bool = True, timeout: float | None = 1800) -> RunResult:
        return self.runner.run(self.tool_command() or self.tool, args, timeout=timeout, env=READONLY_ENV if readonly else QUIET_ENV)

    def tool_version(self) -> str | None:
        return parse_version(self._brew(["--version"], timeout=60).stdout)

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        return parse_search(self._brew(["search", query], timeout=120).stdout)[:limit]

    def info(self, name: str) -> PackageInfo | None:
        res = self._brew(["info", "--json=v2", name], timeout=120)
        infos = parse_info_json(res.stdout) if res.ok else []
        return next((i for i in infos if i.name == name), infos[0] if infos else None)

    def installed(self) -> list[InstalledPackage]:
        return parse_installed_json(self._brew(["info", "--json=v2", "--installed"], timeout=300).stdout)

    def installed_version(self, name: str) -> str | None:
        info = self.info(name)
        return (info.extra.get("installed") or None) if info else None

    def dependents(self, name: str) -> list[str] | None:
        res = self._brew(["uses", "--installed", name], timeout=300)
        return sorted({ln.strip() for ln in res.stdout.splitlines() if ln.strip()}) if res.ok else None

    def outdated(self) -> list[OutdatedPackage]:
        return parse_outdated_json(self._brew(["outdated", "--json=v2"], timeout=300).stdout)

    def install(self, name: str, version: str | None = None) -> OpResult:
        if version:
            return OpResult(False, 1, f"Homebrew cannot install {name} {version}.", hint=self.version_install_hint)
        return self.op_result(self._brew(["install", name], readonly=False))

    def uninstall(self, name: str) -> OpResult:
        return self.op_result(self._brew(["uninstall", name], readonly=False))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self._brew(["upgrade", name], readonly=False))

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        res = self._brew(["pin", name], timeout=120)
        if not res.ok and any(m in res.output.lower() for m in CASK_PIN_MARKERS):
            return None  # casks cannot be pinned by brew; smartpm still tracks the pin
        return self.op_result(res)

    def native_unpin(self, name: str) -> OpResult | None:
        res = self._brew(["unpin", name], timeout=120)
        if not res.ok and any(m in res.output.lower() for m in CASK_PIN_MARKERS):
            return None
        return self.op_result(res)

    def cache_info(self) -> CacheInfo | None:
        res = self.run(["--cache"], timeout=60)
        path = res.stdout.strip() if res.ok and res.stdout.strip() else None
        return CacheInfo(self.name, path, dir_size(path), "brew cleanup --prune=all")

    def clean_cache(self) -> OpResult:
        return self.op_result(self.run(["cleanup", "--prune=all"], timeout=1800))

    def orphans(self) -> list[str] | None:
        res = self.run(["autoremove", "--dry-run"], timeout=300)
        return parse_brew_autoremove(res.stdout) if res.ok else None

