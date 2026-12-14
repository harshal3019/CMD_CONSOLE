"""PowerShell Gallery modules.

Registry data comes from the Gallery's NuGet v2 OData API (Atom XML), so
search, info and the safety check work without touching PowerShellGet.
Actions run in PowerShell: ``pwsh`` if installed, else Windows PowerShell 5.1.
Inside that one process smartpm uses PSResourceGet (``Install-PSResource``)
when it exists, otherwise PowerShellGet (``Install-Module``). Everything is
installed for the current user, so no admin rights are needed.

Modules are installed side by side. smartpm treats the highest installed
version as "the" version; a version install removes the other versions so
the requested one is the one PowerShell loads.
"""

from __future__ import annotations

import json
import os
import re
import sys
import xml.etree.ElementTree as ET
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
from smartpm.runner import RunResult
from smartpm.versions import compare_versions

API = "https://www.powershellgallery.com/api/v2"
NS = {
    "a": "http://www.w3.org/2005/Atom",
    "d": "http://schemas.microsoft.com/ado/2007/08/dataservices",
    "m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
}
#: Gallery ids: stricter than spec.NAME_RE because names are embedded in a PowerShell script.
MODULE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
NUGET_HINT = (
    "PowerShellGet needs the NuGet provider. Run once in PowerShell: "
    "Install-PackageProvider -Name NuGet -MinimumVersion 2.8.5.201 -Force -Scope CurrentUser"
)
#: Installed-module queries chunked into one OData request each.
BATCH = 15

# Shared script prologue: fail fast, no progress bars, TLS 1.2 for old
# Windows PowerShell, and V() = full version string incl. prerelease label.
PROLOGUE = (
    "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
    "try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072 } catch {}; "
    "$psrg = [bool](Get-Command Install-PSResource -ErrorAction SilentlyContinue); "
    "function V($m) { $v = [string]$m.Version; "
    "if ($m.PSObject.Properties['Prerelease'] -and $m.Prerelease -and $v -notmatch '-') { $v += '-' + $m.Prerelease }; $v }; "
)


# ----- feed parsing ------------------------------------------------------------
def parse_feed(text: str) -> list[dict[str, str | None]]:
    """Atom feed -> one dict of ``d:`` properties per entry (null -> None)."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    entries = []
    for entry in root.findall("a:entry", NS):
        props = entry.find("m:properties", NS)
        if props is None:
            continue
        row: dict[str, str | None] = {}
        for el in props:
            key = el.tag.split("}", 1)[-1]
            null = el.get(f"{{{NS['m']}}}null") == "true"
            row[key] = None if null else (el.text or "")
        entries.append(row)
    return entries


def _true(value: str | None) -> bool:
    return (value or "").lower() == "true"


def _date(value: str | None) -> str | None:
    """ISO date; NuGet uses 1900-01-01 for unlisted versions, which means unknown."""
    if not value or value[:4] < "1990":
        return None
    return value[:10]


def latest_entry(entries: list[dict]) -> dict | None:
    """The entry the Gallery marks as latest stable; else the highest stable version."""
    for e in entries:
        if _true(e.get("IsLatestVersion")):
            return e
    stable = [e for e in entries if not _true(e.get("IsPrerelease")) and e.get("Version")]
    pool = stable or [e for e in entries if e.get("Version")]
    best = None
    for e in pool:
        if best is None or compare_versions(e["Version"], best["Version"]) > 0:
            best = e
    return best


def _sorted_versions(entries: list[dict]) -> list[str]:
    from functools import cmp_to_key

    versions = [e["Version"] for e in entries if e.get("Version")]
    return sorted(set(versions), key=cmp_to_key(compare_versions), reverse=True)


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def info_from_entries(entries: list[dict]) -> PackageInfo | None:
    """PackageInfo from every version entry of one module."""
    latest = latest_entry(entries)
    if latest is None:
        return None
    return PackageInfo(
        "psgallery",
        latest.get("Id") or "",
        latest.get("Version"),
        display_name=latest.get("Title") or None,
        publisher=latest.get("CompanyName") or latest.get("Authors") or None,
        description=latest.get("Description") or latest.get("Summary") or None,
        homepage=latest.get("ProjectUrl") or None,
        license=latest.get("LicenseUrl") or latest.get("LicenseNames") or None,
        versions=_sorted_versions(entries),
        extra={
            "item_type": latest.get("ItemType"),
            "owners": latest.get("Owners"),
            "total_downloads": _int(latest.get("DownloadCount")),
        },
    )


def facts_from_entries(entries: list[dict]) -> PackageFacts:
    """Safety facts. ``downloads`` is the all-time total (the Gallery has no weekly figure)."""
    latest = latest_entry(entries)
    if latest is None:
        return PackageFacts(exists=False)
    created = sorted(d for d in (_date(e.get("Created")) for e in entries) if d)
    return PackageFacts(
        exists=True,
        latest_version=latest.get("Version"),
        publisher=latest.get("CompanyName") or latest.get("Owners") or latest.get("Authors") or None,
        first_release=created[0] if created else None,
        latest_release=_date(latest.get("Published")) or _date(latest.get("Created")),
        downloads=_int(latest.get("DownloadCount")),
    )


def parse_installed_json(text: str) -> list[InstalledPackage]:
    """Output of the installed-modules script: a JSON array of {Name, Version, Repository}."""
    line = next((ln for ln in reversed(text.strip().splitlines()) if ln.strip().startswith(("[", "{"))), "")
    try:
        data = json.loads(line) if line else []
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    best: dict[str, InstalledPackage] = {}
    for row in data if isinstance(data, list) else []:
        name, version = row.get("Name"), row.get("Version") or None
        if not name:
            continue
        cur = best.get(name.lower())
        if cur is None or (version and (cur.version is None or compare_versions(version, cur.version) > 0)):
            best[name.lower()] = InstalledPackage("psgallery", name, version, source=row.get("Repository") or None)
    return sorted(best.values(), key=lambda p: p.name.lower())


def _q(value: str) -> str:
    """PowerShell single-quoted literal."""
    return "'" + value.replace("'", "''") + "'"


# ----- backend -------------------------------------------------------------------
class PsGalleryBackend(Backend):
    """PowerShell modules from the PowerShell Gallery (current-user scope)."""

    name = "psgallery"
    display = "PowerShell Gallery"
    tool = "powershell"
    kind = "library"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # PowerShell 7 if present (modules go to its module path), else Windows PowerShell.
        if sys.platform != "win32" or self.runner.which("pwsh") is not None:
            self.tool = "pwsh"

    @property
    def install_hint(self) -> str:  # type: ignore[override]
        if sys.platform == "win32":
            return "winget install Microsoft.PowerShell"
        if sys.platform == "darwin":
            return "brew install powershell/tap/powershell"
        return "Install PowerShell 7: https://aka.ms/install-powershell"

    def fallback_locations(self) -> list[str]:
        if sys.platform == "win32":
            if self.tool == "pwsh":
                return [os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "PowerShell", "7", "pwsh.exe")]
            root = os.environ.get("SystemRoot", r"C:\Windows")
            return [os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")]
        return ["/usr/bin/pwsh", "/usr/local/bin/pwsh", "/opt/microsoft/powershell/7/pwsh", "/opt/homebrew/bin/pwsh"]

    # ----- PowerShell ------------------------------------------------------
    def ps(self, body: str, timeout: float | None = 1800) -> RunResult:
        """Run a script (prologue + body) non-interactively."""
        args = ["-NoProfile", "-NonInteractive"]
        if sys.platform == "win32":
            args += ["-ExecutionPolicy", "Bypass"]
        return self.run([*args, "-Command", PROLOGUE + body], timeout=timeout)

    def ps_result(self, res: RunResult) -> OpResult:
        """OpResult with a fix hint for the usual PowerShellGet bootstrap failures."""
        result = self.op_result(res)
        text = res.output
        if not result.ok and re.search(r"NuGet provider|NonInteractive mode|ShouldContinue", text, re.I):
            result.hint = NUGET_HINT
        return result

    def tool_version(self) -> str | None:
        res = self.ps(
            "$g = if ($psrg) { 'PSResourceGet ' + (Get-Module -ListAvailable Microsoft.PowerShell.PSResourceGet | "
            "Sort-Object Version -Descending | Select-Object -First 1).Version } else { 'PowerShellGet ' + "
            "(Get-Module -ListAvailable PowerShellGet | Sort-Object Version -Descending | Select-Object -First 1).Version }; "
            "'PowerShell ' + $PSVersionTable.PSVersion.ToString() + ' (' + $g + ')'",
            timeout=60,
        )
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        return lines[-1] if res.ok and lines else None

    @staticmethod
    def _invalid(name: str) -> OpResult | None:
        if MODULE_RE.match(name):
            return None
        return OpResult(False, 2, f"'{name}' is not a valid PowerShell Gallery module name.")

    # ----- registry --------------------------------------------------------
    def _entries(self, name: str) -> tuple[list[dict], bool]:
        """(entries, reachable) for every version of ``name``."""
        if not MODULE_RE.match(name):
            return [], True
        res = self.http.get_text(f"{API}/FindPackagesById()?id={quote(_q(name))}")
        if not res.ok or not isinstance(res.data, str):
            return [], res.not_found
        return parse_feed(res.data), True

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        url = (f"{API}/Search()?searchTerm={quote(_q(query))}&targetFramework=%27%27"
               f"&includePrerelease=false&$filter=IsLatestVersion&$top={limit}")
        res = self.http.get_text(url)
        if not res.ok or not isinstance(res.data, str):
            return []
        out = []
        for e in parse_feed(res.data)[:limit]:
            desc = e.get("Summary") or e.get("Description") or ""
            out.append(SearchResult("psgallery", e.get("Id") or "", e.get("Version"),
                                    description=desc.strip().splitlines()[0] if desc.strip() else None))
        return out

    def info(self, name: str) -> PackageInfo | None:
        entries, _ = self._entries(name)
        return info_from_entries(entries) if entries else None

    def facts(self, name: str) -> PackageFacts:
        entries, reachable = self._entries(name)
        if not entries:
            return PackageFacts(exists=False) if reachable else PackageFacts()
        return facts_from_entries(entries)

    # ----- local state -----------------------------------------------------
    def installed(self) -> list[InstalledPackage]:
        res = self.ps(
            "$items = if ($psrg) { Get-InstalledPSResource -ErrorAction SilentlyContinue | "
            "Where-Object { [string]$_.Type -eq 'Module' } } else { Get-InstalledModule -AllVersions -ErrorAction SilentlyContinue }; "
            "ConvertTo-Json -Compress -InputObject @($items | ForEach-Object { "
            "[pscustomobject]@{ Name = $_.Name; Version = (V $_); Repository = [string]$_.Repository } })",
            timeout=300,
        )
        return parse_installed_json(res.stdout) if res.ok else []

    def outdated(self) -> list[OutdatedPackage]:
        installed = [p for p in self.installed() if MODULE_RE.match(p.name)]
        latest: dict[str, str] = {}
        for i in range(0, len(installed), BATCH):
            chunk = installed[i : i + BATCH]
            ids = " or ".join(f"Id eq {_q(p.name)}" for p in chunk)
            res = self.http.get_text(f"{API}/Packages()?$filter={quote(f'IsLatestVersion and ({ids})')}")
            if res.ok and isinstance(res.data, str):
                for e in parse_feed(res.data):
                    if e.get("Id") and e.get("Version"):
                        latest[e["Id"].lower()] = e["Version"]
        out = []
        for p in installed:
            new = latest.get(p.name.lower())
            if new and p.version and compare_versions(p.version, new) < 0:
                out.append(OutdatedPackage("psgallery", p.name, p.version, new))
        return out

    # ----- actions ---------------------------------------------------------
    def install(self, name: str, version: str | None = None) -> OpResult:
        if (bad := self._invalid(name)) is not None:
            return bad
        n = _q(name)
        pre = bool(version and "-" in version)
        psrg = f"Install-PSResource -Name {n} -Scope CurrentUser -TrustRepository -Reinstall -Quiet"
        psget = f"Install-Module -Name {n} -Scope CurrentUser -Repository PSGallery -Force -AllowClobber"
        if version:
            v = _q(version)
            psrg += f" -Version {v}" + (" -Prerelease" if pre else "")
            psget += f" -RequiredVersion {v}" + (" -AllowPrerelease" if pre else "")
        body = f"if ($psrg) {{ {psrg} }} else {{ {psget} }}"
        if version:
            # Leave only the requested version so it is the one PowerShell loads.
            body += (
                f"; if ($psrg) {{ Get-InstalledPSResource -Name {n} | Where-Object {{ (V $_) -ne {v} }} | "
                f"Uninstall-PSResource -SkipDependencyCheck }} else {{ Get-InstalledModule -Name {n} -AllVersions | "
                f"Where-Object {{ (V $_) -ne {v} }} | ForEach-Object {{ Uninstall-Module -Name $_.Name "
                f"-RequiredVersion $_.Version -Force }} }}"
            )
        return self.ps_result(self.ps(body))

    def uninstall(self, name: str) -> OpResult:
        if (bad := self._invalid(name)) is not None:
            return bad
        n = _q(name)
        return self.ps_result(self.ps(
            f"if ($psrg) {{ Get-InstalledPSResource -Name {n} | Uninstall-PSResource -SkipDependencyCheck }} "
            f"else {{ Uninstall-Module -Name {n} -AllVersions -Force }}"
        ))

    def upgrade(self, name: str) -> OpResult:
        if (bad := self._invalid(name)) is not None:
            return bad
        n = _q(name)
        return self.ps_result(self.ps(
            f"if ($psrg) {{ Update-PSResource -Name {n} -Scope CurrentUser -TrustRepository -Quiet }} "
            f"else {{ Update-Module -Name {n} -Force }}"
        ))
