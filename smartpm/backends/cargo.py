"""cargo backend: binaries installed with ``cargo install`` from crates.io.

Registry data comes from the crates.io API. The installed list is read from
``$CARGO_HOME/.crates2.json`` (machine-readable, written by cargo) with
``cargo install --list`` as fallback.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

from smartpm.backends.base import Backend, normalize_software
from smartpm.models import (
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.versions import compare_versions

CRATES_API = "https://crates.io/api/v1/crates"
LIST_LINE_RE = re.compile(r"^(\S+) v(\S+?)(?: \([^)]*\))?:\s*$")


def cargo_home() -> Path:
    """``$CARGO_HOME`` or ``~/.cargo``."""
    return Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")


def parse_crates2(text: str) -> list[InstalledPackage]:
    """Parse ``.crates2.json``: keys look like ``"ripgrep 16.0.0 (registry+https://...)"``."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    out = []
    for key in (data.get("installs") or {}) if isinstance(data, dict) else {}:
        parts = key.split(" ")
        if len(parts) >= 2:
            out.append(InstalledPackage("cargo", parts[0], parts[1], source=" ".join(parts[2:]).strip("()") or None))
    return out


def parse_install_list(text: str) -> list[InstalledPackage]:
    """Parse ``cargo install --list`` (``name vX.Y.Z:`` lines, binaries indented below)."""
    out = []
    for line in text.splitlines():
        m = LIST_LINE_RE.match(line)
        if m:
            out.append(InstalledPackage("cargo", m.group(1), m.group(2)))
    return out


def parse_search(data: dict) -> list[SearchResult]:
    """Parse ``GET /api/v1/crates?q=``."""
    return [
        SearchResult("cargo", c["name"], c.get("max_stable_version") or c.get("max_version"), description=c.get("description"))
        for c in data.get("crates") or []
        if c.get("name")
    ]


def info_from_json(data: dict) -> PackageInfo:
    """PackageInfo from ``GET /api/v1/crates/{name}``."""
    crate = data.get("crate") or {}
    versions = [v for v in data.get("versions") or [] if not v.get("yanked")]
    return PackageInfo(
        ecosystem="cargo",
        name=crate.get("name") or "",
        version=crate.get("max_stable_version") or crate.get("max_version"),
        description=crate.get("description"),
        homepage=crate.get("homepage") or crate.get("repository"),
        license=versions[0].get("license") if versions else None,
        publisher=(versions[0].get("published_by") or {}).get("login") if versions else None,
        versions=[v["num"] for v in versions if v.get("num")] or None,
        repository=crate.get("repository"),
    )


def facts_from_json(data: dict) -> PackageFacts:
    """Safety facts from the crate document (recent_downloads = last 90 days)."""
    crate = data.get("crate") or {}
    info = info_from_json(data)
    return PackageFacts(
        exists=True,
        latest_version=info.version,
        publisher=info.publisher,
        first_release=(crate.get("created_at") or "")[:10] or None,
        latest_release=(crate.get("updated_at") or "")[:10] or None,
        downloads=crate.get("recent_downloads", crate.get("downloads")),
        deprecated=None,
        license=info.license,
        release_dates={v["num"]: v["created_at"][:10] for v in data.get("versions") or []
                       if v.get("num") and v.get("created_at") and not v.get("yanked")} or None,
    )


class CargoBackend(Backend):
    """Rust binaries via ``cargo install`` (crates.io)."""

    name = "cargo"
    display = "cargo (crates.io)"
    tool = "cargo"
    kind = "library"
    osv_ecosystem = "crates.io"
    publishes_dates = True

    @property
    def install_hint(self) -> str:  # type: ignore[override]
        if sys.platform == "win32":
            return ("winget install Rustlang.Rustup  (then open a new terminal; `cargo install` also needs "
                    "the Visual Studio C++ Build Tools: winget install Microsoft.VisualStudio.2022.BuildTools)")
        return "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh"

    def fallback_locations(self) -> list[str]:
        exe = "cargo.exe" if sys.platform == "win32" else "cargo"
        return [str(cargo_home() / "bin" / exe), str(Path.home() / ".cargo" / "bin" / exe)]

    def _crate(self, name: str):
        return self.http.get_json(f"{CRATES_API}/{quote(name)}")

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.http.get_json(f"{CRATES_API}?q={quote(query)}&per_page={limit}")
        return parse_search(res.data)[:limit] if res.ok and isinstance(res.data, dict) else []

    def info(self, name: str) -> PackageInfo | None:
        res = self._crate(name)
        return info_from_json(res.data) if res.ok and isinstance(res.data, dict) else None

    def facts(self, name: str) -> PackageFacts:
        res = self._crate(name)
        if res.not_found:
            return PackageFacts(exists=False)
        if not res.ok or not isinstance(res.data, dict):
            return PackageFacts()
        return facts_from_json(res.data)

    def installed(self) -> list[InstalledPackage]:
        path = cargo_home() / ".crates2.json"
        if path.is_file():
            try:
                return parse_crates2(path.read_text(encoding="utf-8"))
            except OSError:
                pass
        return parse_install_list(self.run(["install", "--list"], timeout=120).stdout)

    def software_key(self, name: str) -> str | None:
        return normalize_software(name)  # crates installed with cargo install are commands

    def dependents(self, name: str) -> list[str] | None:
        return []  # installed commands are standalone: nothing in this ecosystem depends on them

    def outdated(self) -> list[OutdatedPackage]:
        out = []
        for pkg in self.installed():
            info = self.info(pkg.name)
            if info and info.version and pkg.version and compare_versions(pkg.version, info.version) < 0:
                out.append(OutdatedPackage("cargo", pkg.name, pkg.version, info.version))
        return out

    def install(self, name: str, version: str | None = None) -> OpResult:
        args = ["install", name]
        if version:
            # --force replaces an installed (newer) build, which a downgrade needs.
            args += ["--version", version.lstrip("v"), "--force"]
        return self.op_result(self.run(args))

    def uninstall(self, name: str) -> OpResult:
        return self.op_result(self.run(["uninstall", name]))

    def upgrade(self, name: str) -> OpResult:
        # `cargo install` replaces the binary when a newer version exists.
        return self.op_result(self.run(["install", name]))
