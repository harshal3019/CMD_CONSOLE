"""dnf backend (Fedora, RHEL, Rocky, Alma; dnf4 and dnf5 output).

Installed packages come from ``rpm -qa --qf`` (machine-readable). Versions are
shown as ``VERSION-RELEASE``, with ``EPOCH:`` prepended only when the epoch is
non-zero, which is exactly the form dnf accepts in ``name-[epoch:]ver-rel``.
"""

from __future__ import annotations

import os
import re

from smartpm.backends.apt import sudo_run
from smartpm.backends.base import Backend
from smartpm.backends.tables import clean_version
from smartpm.disk import dir_size
from smartpm.models import CacheInfo, InstalledPackage, OpResult, OutdatedPackage, PackageInfo, SearchResult
from smartpm.versions import compare_versions

RPM_FORMAT = "%{NAME}\\t%{EPOCHNUM}\\t%{VERSION}-%{RELEASE}\\n"
# "name.arch : summary" (dnf4) or " name.arch\tsummary" (dnf5)
SEARCH_RE = re.compile(r"^\s*([A-Za-z0-9][\w.+\-]*)\.([A-Za-z0-9_]+)\s*(?::\s|\t)\s*(.*)$")
# "name.arch   version   repo" (list / check-update)
NVR_LINE_RE = re.compile(r"^([A-Za-z0-9][\w.+\-]*)\.([A-Za-z0-9_]+)\s+(\S+)\s+(\S+)\s*$")
CHECK_UPDATE_STOP = ("obsoleting packages", "security:")
VERSIONLOCK_MISSING = ("no such command", "unknown argument", "is not installed")
VERSIONLOCK_HINT = "Install the versionlock plugin: sudo dnf install -y python3-dnf-plugin-versionlock"
UPDATES_AVAILABLE = 100  # dnf check-update exit code when updates exist


def format_evr(epoch: str | None, version_release: str) -> str:
    """``1:2.3-4`` when the epoch is non-zero, else ``2.3-4``."""
    epoch = (epoch or "").strip()
    return f"{epoch}:{version_release}" if epoch and epoch not in ("0", "(none)") else version_release


def parse_rpm_qa(text: str) -> list[InstalledPackage]:
    """Parse ``rpm -qa --qf '%{NAME}\\t%{EPOCHNUM}\\t%{VERSION}-%{RELEASE}\\n'``."""
    out = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0] or parts[0] == "gpg-pubkey":
            continue
        out.append(InstalledPackage("dnf", parts[0], clean_version(format_evr(parts[1], parts[2]))))
    return out


def parse_search(text: str) -> list[SearchResult]:
    """Parse ``dnf search -q`` (dnf4 ``name.arch : summary`` and dnf5 ``name.arch<TAB>summary``)."""
    out: list[SearchResult] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if line.startswith(("=", "Matched", "Last metadata")):
            continue
        m = SEARCH_RE.match(line)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append(SearchResult("dnf", m.group(1), description=m.group(3).strip() or None))
    return out


def parse_info_stanzas(text: str) -> list[dict[str, str]]:
    """``dnf info`` key/value stanzas; a line with an empty key continues the previous value."""
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last: str | None = None
    for line in text.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep:  # section header ("Available Packages") starts a new stanza
            if current:
                stanzas.append(current)
            current, last = {}, None
            continue
        key = key.strip().lower()
        if not key and last:
            current[last] += " " + value.strip()
            continue
        if key == "name" and "name" in current:
            stanzas.append(current)
            current = {}
        current[key] = value.strip()
        last = key
    if current:
        stanzas.append(current)
    return [s for s in stanzas if "name" in s]


def info_from_stanzas(stanzas: list[dict[str, str]]) -> PackageInfo | None:
    """Prefer the available (repository) stanza over the installed one."""
    if not stanzas:
        return None
    chosen = next((s for s in stanzas if s.get("repository", s.get("repo", "")) not in ("@System", "")), stanzas[0])
    ver = chosen.get("version")
    if ver and chosen.get("release"):
        ver = format_evr(chosen.get("epoch"), f"{ver}-{chosen['release']}")
    return PackageInfo(
        ecosystem="dnf",
        name=chosen["name"],
        version=ver,
        description=chosen.get("summary") or None,
        homepage=chosen.get("url") or None,
        license=chosen.get("license") or None,
        extra={"repository": chosen.get("repository") or chosen.get("repo") or ""},
    )


def parse_nvr_lines(text: str, stop_markers: tuple[str, ...] = ()) -> list[tuple[str, str, str]]:
    """(name, version, repo) rows from ``dnf list`` / ``dnf check-update`` output."""
    rows = []
    for line in text.splitlines():
        if stop_markers and line.strip().lower().startswith(stop_markers):
            break
        m = NVR_LINE_RE.match(line.strip())
        if m:
            rows.append((m.group(1), m.group(3), m.group(4)))
    return rows


NEVRA_RE = re.compile(r"^(?P<name>.+)-(?:\d+:)?[^-]+-[^-]+\.[^.]+$")


def parse_nevra_names(text: str, name: str) -> list[str]:
    """Package names from NEVRA lines ("git-0:2.43.0-1.fc39.x86_64")."""
    out: list[str] = []
    for line in text.splitlines():
        m = NEVRA_RE.match(line.strip())
        if m and m.group("name") != name and m.group("name") not in out:
            out.append(m.group("name"))
    return out


class DnfBackend(Backend):
    """dnf / rpm (Fedora, RHEL family)."""

    name = "dnf"
    display = "dnf"
    tool = "dnf"
    platforms = ("linux",)
    kind = "app"
    needs_root = True
    install_hint = "dnf ships with Fedora/RHEL; on RHEL 7 / CentOS 7 only yum exists (not supported)."

    def _priv(self, args: list[str]) -> OpResult:
        return self.privileged_result(sudo_run(self, self.tool_command() or self.tool, args))

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        return parse_search(self.run(["search", "-q", query], timeout=300).stdout)[:limit]

    def info(self, name: str) -> PackageInfo | None:
        res = self.run(["info", "-q", name], timeout=300)
        info = info_from_stanzas(parse_info_stanzas(res.stdout)) if res.ok else None
        if info is not None:
            versions = [v for n, v, _ in parse_nvr_lines(self.run(["list", "--showduplicates", "-q", name], timeout=300).stdout) if n == name]
            info.versions = list(dict.fromkeys(versions)) or None
        return info

    def installed(self) -> list[InstalledPackage]:
        return parse_rpm_qa(self.runner.run("rpm", ["-qa", "--qf", RPM_FORMAT], timeout=120).stdout)

    def installed_version(self, name: str) -> str | None:
        res = self.runner.run("rpm", ["-q", "--qf", RPM_FORMAT, name], timeout=60)
        for pkg in parse_rpm_qa(res.stdout):
            if pkg.name == name:
                return pkg.version
        return None

    def dependents(self, name: str) -> list[str] | None:
        res = self.run(["repoquery", "--installed", "--whatrequires", name, "-q"], timeout=300)
        return parse_nevra_names(res.stdout, name) if res.ok else None

    def outdated(self) -> list[OutdatedPackage]:
        res = self.run(["check-update", "-q"], timeout=600)
        if res.returncode not in (0, UPDATES_AVAILABLE):
            return []
        current = {p.name: p.version for p in self.installed()}
        return [
            OutdatedPackage("dnf", name, current.get(name), clean_version(ver))
            for name, ver, _ in parse_nvr_lines(res.stdout, CHECK_UPDATE_STOP)
        ]

    def install(self, name: str, version: str | None = None) -> OpResult:
        if not version:
            return self._priv(["install", "-y", name])
        current = self.installed_version(name)
        verb = "downgrade" if current and compare_versions(version, current) < 0 else "install"
        return self._priv([verb, "-y", f"{name}-{version}"])

    def uninstall(self, name: str) -> OpResult:
        return self._priv(["remove", "-y", name])

    def upgrade(self, name: str) -> OpResult:
        return self._priv(["upgrade", "-y", name])

    def _versionlock(self, args: list[str]) -> OpResult:
        result = self._priv(["versionlock", *args])
        if not result.ok and any(m in result.message.lower() for m in VERSIONLOCK_MISSING):
            result.hint = VERSIONLOCK_HINT
        return result

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        return self._versionlock(["add", f"{name}-{version}" if version else name])

    def native_unpin(self, name: str) -> OpResult | None:
        return self._versionlock(["delete", name])

    def cache_info(self) -> CacheInfo | None:
        path = next((p for p in ("/var/cache/libdnf5", "/var/cache/dnf") if os.path.isdir(p)), "/var/cache/dnf")
        return CacheInfo(self.name, path, dir_size(path), "sudo dnf clean all")

    def clean_cache(self) -> OpResult:
        return self.privileged_result(self.run_privileged(["clean", "all"], timeout=600))

    def orphans(self) -> list[str] | None:
        res = self.run(["-q", "repoquery", "--unneeded", "--qf", "%{name}\n"], timeout=300)
        return sorted({ln.strip() for ln in res.stdout.splitlines() if ln.strip()}) if res.ok else None

