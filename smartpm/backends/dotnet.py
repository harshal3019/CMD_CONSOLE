"""``dotnet tool`` backend: global tools and local (project manifest) tools.

Registry data comes from the NuGet search and flat-container APIs; installs
delegate to the .NET SDK. Needs the SDK, not just the runtime.
"""

from __future__ import annotations

import os
from urllib.parse import quote

from smartpm.backends.base import Backend
from smartpm.backends.tables import clean_version, parse_tables
from smartpm.models import (
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.runner import RunResult
from smartpm.versions import compare_versions

QUERY_URL = "https://azuresearch-usnc.nuget.org/query?q={q}&packageType=DotnetTool&prerelease=false&take={n}"
FLAT_URL = "https://api.nuget.org/v3-flatcontainer/{id}/index.json"
ALREADY_INSTALLED_MARKER = "is already installed"
NO_SDK_HINT = "winget install Microsoft.DotNet.SDK.8   (or: scoop install dotnet-sdk)"


def parse_tool_list(text: str) -> list[InstalledPackage]:
    """Parse ``dotnet tool list [-g]`` (columns: Package Id, Version, Commands[, Manifest]).

    "Package Id" is two words; it is joined first so column detection sees one header.
    """
    tables = parse_tables(text.replace("Package Id", "Package-Id"))
    if not tables:
        return []
    return [
        InstalledPackage("dotnet", row[0], clean_version(row[1]) if len(row) > 1 else None)
        for row in tables[0].rows
        if row and row[0]
    ]


def latest_stable(versions: list[str]) -> str | None:
    """Highest version without a pre-release tag."""
    stable = [v for v in versions if "-" not in v]
    best: str | None = None
    for v in stable:
        if best is None or compare_versions(v, best) > 0:
            best = v
    return best


def info_from_query(item: dict) -> PackageInfo:
    """PackageInfo from one NuGet search ``data`` item."""
    authors = item.get("authors")
    return PackageInfo(
        ecosystem="dotnet",
        name=item.get("id") or "",
        version=item.get("version"),
        display_name=item.get("title") or None,
        publisher=", ".join(authors) if isinstance(authors, list) else authors or None,
        description=item.get("description") or None,
        homepage=item.get("projectUrl") or None,
        license=item.get("licenseUrl") or None,
        versions=[v["version"] for v in item.get("versions") or [] if v.get("version")] or None,
        extra={"verified": item.get("verified"), "total_downloads": item.get("totalDownloads")},
    )


def facts_from_query(item: dict) -> PackageFacts:
    """Safety facts from a NuGet search item (NuGet gives total, not weekly, downloads)."""
    vulns = item.get("vulnerabilities")
    return PackageFacts(
        exists=True,
        latest_version=item.get("version"),
        publisher=info_from_query(item).publisher,
        vulnerabilities=None if vulns is None else [v.get("advisoryUrl") or "NuGet advisory" for v in vulns],
    )


class DotnetToolBackend(Backend):
    """.NET tools (``dotnet tool``), global or local to the current project."""

    name = "dotnet"
    display = ".NET tools"
    tool = "dotnet"
    kind = "library"
    scopes = ("global", "project")
    osv_ecosystem = "NuGet"
    install_hint = NO_SDK_HINT

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._has_sdk: bool | None = None

    def fallback_locations(self) -> list[str]:
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        return [os.path.join(pf, "dotnet", "dotnet.exe"), "/usr/share/dotnet/dotnet", "/usr/local/share/dotnet/dotnet"]

    def has_sdk(self) -> bool:
        """True if ``dotnet --list-sdks`` reports at least one SDK (runtime-only installs cannot run tools)."""
        if self._has_sdk is None:
            res = self.run(["--list-sdks"], timeout=60)
            self._has_sdk = res.ok and any(line.strip() for line in res.stdout.splitlines())
        return self._has_sdk

    def available(self) -> bool:
        return super().available() and self.has_sdk()

    def unavailable_reason(self) -> tuple[str, str] | None:
        if self.supported_platform() and self.tool_command() is not None and not self.has_sdk():
            return ("dotnet is installed, but only the runtime: 'dotnet tool' needs a .NET SDK.", NO_SDK_HINT)
        return super().unavailable_reason()

    def tool_version(self) -> str | None:
        res = self.run(["--version"], timeout=60)
        return res.stdout.strip().splitlines()[0] if res.ok and res.stdout.strip() else None

    def _scope_flag(self) -> list[str]:
        return [] if self.project else ["-g"]

    def _tool(self, *args: str, timeout: float | None = 1800) -> RunResult:
        return self.run(["tool", *args], timeout=timeout)

    # ----- registry ----------------------------------------------------------
    def _query(self, q: str, n: int = 1):
        return self.http.get_json(QUERY_URL.format(q=quote(q), n=n))

    def _exact(self, name: str) -> tuple[dict | None, bool | None]:
        """(item, exists): exists None when the registry was unreachable."""
        res = self._query(f"packageid:{name}")
        if not res.ok or not isinstance(res.data, dict):
            return None, None
        for item in res.data.get("data") or []:
            if (item.get("id") or "").lower() == name.lower():
                return item, True
        return None, False

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self._query(query, limit)
        if not res.ok or not isinstance(res.data, dict):
            return []
        return [
            SearchResult("dotnet", i["id"], i.get("version"), description=i.get("description") or None)
            for i in res.data.get("data") or []
            if i.get("id")
        ]

    def info(self, name: str) -> PackageInfo | None:
        item, _ = self._exact(name)
        return info_from_query(item) if item else None

    def resolve(self, name: str) -> str | None:
        info = self.info(name)
        return info.name if info else None

    def facts(self, name: str) -> PackageFacts:
        item, exists = self._exact(name)
        if exists is None:
            return PackageFacts()
        return facts_from_query(item) if item else PackageFacts(exists=False)

    # ----- local state -------------------------------------------------------
    def installed(self) -> list[InstalledPackage]:
        return parse_tool_list(self._tool("list", *self._scope_flag(), timeout=120).stdout)

    def dependents(self, name: str) -> list[str] | None:
        return []  # installed commands are standalone: nothing in this ecosystem depends on them

    def outdated(self) -> list[OutdatedPackage]:
        result = []
        for pkg in self.installed():
            res = self.http.get_json(FLAT_URL.format(id=quote(pkg.name.lower())))
            versions = res.data.get("versions") if res.ok and isinstance(res.data, dict) else None
            latest = latest_stable(versions or [])
            if latest and pkg.version and compare_versions(latest, pkg.version) > 0:
                result.append(OutdatedPackage("dotnet", pkg.name, pkg.version, latest))
        return result

    # ----- actions -----------------------------------------------------------
    def install(self, name: str, version: str | None = None) -> OpResult:
        if version and self.installed_version(name) is not None:
            # Changing the version of an installed tool (incl. downgrade) is an update.
            return self.op_result(self._tool("update", *self._scope_flag(), name, "--version", version, "--allow-downgrade"))
        args = ["install", *self._scope_flag(), name] + (["--version", version] if version else [])
        if self.project:
            args.append("--create-manifest-if-needed")
        res = self.op_result(self._tool(*args))
        if not res.ok and ALREADY_INSTALLED_MARKER in res.message.lower():
            return OpResult(True, 0, res.message)
        return res

    def uninstall(self, name: str) -> OpResult:
        return self.op_result(self._tool("uninstall", *self._scope_flag(), name))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self._tool("update", *self._scope_flag(), name))
