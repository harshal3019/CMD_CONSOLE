"""RubyGems backend. Registry data from the rubygems.org API, actions via ``gem``.

Gems are installed side by side. smartpm treats the highest installed version
as "the" version, and a version install leaves only the requested version.
"""

from __future__ import annotations

import glob
import re
import sys
from urllib.parse import quote

from smartpm.backends.base import Backend
from smartpm.models import (
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.versions import compare_versions

API = "https://rubygems.org/api/v1"
LIST_RE = re.compile(r"^(\S+) \((.*)\)\s*$")
OUTDATED_RE = re.compile(r"^(\S+) \((\S+) < (\S+)\)\s*$")


def _highest(versions: list[str]) -> str | None:
    best = None
    for v in versions:
        if best is None or compare_versions(v, best) > 0:
            best = v
    return best


def parse_list(text: str) -> dict[str, list[str]]:
    """Parse ``gem list --local``: ``rake (13.4.2, default: 13.1.0)``, platform suffixes allowed."""
    result: dict[str, list[str]] = {}
    for line in text.splitlines():
        m = LIST_RE.match(line.strip())
        if not m:
            continue
        versions = []
        for part in m.group(2).split(","):
            part = part.strip().removeprefix("default:").strip()
            if part:
                versions.append(part.split()[0])  # drop platform, e.g. "x64-mingw-ucrt"
        if versions:
            result[m.group(1)] = versions
    return result


def parse_outdated(text: str) -> list[OutdatedPackage]:
    """Parse ``gem outdated``: ``rake (13.0.6 < 13.4.2)``."""
    out = []
    for line in text.splitlines():
        m = OUTDATED_RE.match(line.strip())
        if m:
            out.append(OutdatedPackage("gem", m.group(1), m.group(2), m.group(3)))
    return out


def info_from_json(gem: dict, versions: list | None) -> PackageInfo:
    """PackageInfo from ``/gems/{name}.json`` (+ ``/versions/{name}.json``)."""
    return PackageInfo(
        ecosystem="gem",
        name=gem.get("name") or "",
        version=gem.get("version"),
        publisher=gem.get("authors"),
        description=gem.get("info"),
        homepage=gem.get("homepage_uri") or gem.get("project_uri"),
        license=", ".join(gem.get("licenses") or []) or None,
        versions=[v["number"] for v in versions or [] if v.get("number") and not v.get("prerelease")] or None,
        repository=gem.get("source_code_uri") or (gem.get("homepage_uri") if "github.com/" in (gem.get("homepage_uri") or "") else None),
    )


def facts_from_json(gem: dict, versions: list | None) -> PackageFacts:
    """Safety facts. ``downloads`` is the all-time total (RubyGems has no weekly figure)."""
    dates = sorted((v.get("created_at") or "")[:10] for v in versions or [] if v.get("created_at"))
    return PackageFacts(
        exists=True,
        latest_version=gem.get("version"),
        publisher=gem.get("authors"),
        first_release=dates[0] if dates else None,
        latest_release=dates[-1] if dates else None,
        downloads=gem.get("downloads"),
        deprecated=bool(gem.get("yanked")) or None,
        license=" OR ".join(gem.get("licenses") or []) or None,
        release_dates={v["number"]: v["created_at"][:10] for v in versions or [] if v.get("number") and v.get("created_at")} or None,
    )


USED_BY_RE = re.compile(r"^\s{4}(?P<gem>\S+?)-\d[^\s]*\s")


def parse_used_by(text: str) -> list[str]:
    """Gem names under "Used by" in ``gem dependency NAME --reverse-dependencies``."""
    out: list[str] = []
    section = False
    for line in text.splitlines():
        if line.strip().lower() == "used by":
            section = True
            continue
        if line.startswith("Gem "):
            section = False
        m = USED_BY_RE.match(line + " ") if section else None
        if m and m.group("gem") not in out:
            out.append(m.group("gem"))
    return out


class GemBackend(Backend):
    """Ruby gems (rubygems.org)."""

    name = "gem"
    display = "RubyGems"
    tool = "gem"
    kind = "library"
    osv_ecosystem = "RubyGems"
    publishes_dates = True

    @property
    def install_hint(self) -> str:  # type: ignore[override]
        if sys.platform == "win32":
            return "winget install RubyInstallerTeam.RubyWithDevKit.3.3"
        return "Install Ruby from your package manager (apt install ruby-full / brew install ruby)"

    def fallback_locations(self) -> list[str]:
        if sys.platform == "win32":
            # Any installed RubyInstaller (newest first), then its default location for 3.3.
            found = sorted(glob.glob(r"C:\Ruby*\bin\gem.cmd"), reverse=True)
            default = r"C:\Ruby33-x64\bin\gem.cmd"
            return found + ([default] if default not in found else [])
        return ["/usr/bin/gem", "/opt/homebrew/opt/ruby/bin/gem"]

    def _gem(self, name: str):
        return self.http.get_json(f"{API}/gems/{quote(name)}.json")

    def _versions_doc(self, name: str) -> list | None:
        res = self.http.get_json(f"{API}/versions/{quote(name)}.json")
        return res.data if res.ok and isinstance(res.data, list) else None

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.http.get_json(f"{API}/search.json?query={quote(query)}")
        if not res.ok or not isinstance(res.data, list):
            return []
        return [SearchResult("gem", g["name"], g.get("version"), description=g.get("info"))
                for g in res.data if g.get("name")][:limit]

    def info(self, name: str) -> PackageInfo | None:
        res = self._gem(name)
        if not res.ok or not isinstance(res.data, dict):
            return None
        return info_from_json(res.data, self._versions_doc(name))

    def facts(self, name: str) -> PackageFacts:
        res = self._gem(name)
        if res.not_found:
            return PackageFacts(exists=False)
        if not res.ok or not isinstance(res.data, dict):
            return PackageFacts()
        return facts_from_json(res.data, self._versions_doc(name))

    def installed_versions(self) -> dict[str, list[str]]:
        """name -> every installed version."""
        return parse_list(self.run(["list", "--local"], timeout=120).stdout)

    def installed(self) -> list[InstalledPackage]:
        return [InstalledPackage("gem", n, _highest(v)) for n, v in self.installed_versions().items()]

    def installed_version(self, name: str) -> str | None:
        return _highest(self.installed_versions().get(name, []))

    def dependents(self, name: str) -> list[str] | None:
        res = self.run(["dependency", f"^{re.escape(name)}$", "--reverse-dependencies"], timeout=300)
        return parse_used_by(res.stdout) if res.ok else None

    def outdated(self) -> list[OutdatedPackage]:
        return parse_outdated(self.run(["outdated"], timeout=300).stdout)

    def install(self, name: str, version: str | None = None) -> OpResult:
        args = ["install", name, "--no-document"] + (["-v", version] if version else [])
        result = self.op_result(self.run(args))
        if not result.ok or not version:
            return result
        # Leave only the requested version so it is the one in use.
        for other in self.installed_versions().get(name, []):
            if other != version:
                cleanup = self.op_result(self.run(["uninstall", name, "-v", other, "-x"]))
                if not cleanup.ok:
                    return OpResult(False, cleanup.exit_code,
                                    f"Installed {name} {version} but could not remove {other}: {cleanup.message}",
                                    hint=f"gem uninstall {name} -v {other} -x  (default gems cannot be removed)")
        return result

    def uninstall(self, name: str) -> OpResult:
        # -a: all versions, -x: remove executables without prompting.
        return self.op_result(self.run(["uninstall", name, "-a", "-x"]))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self.run(["update", name, "--no-document"]))
