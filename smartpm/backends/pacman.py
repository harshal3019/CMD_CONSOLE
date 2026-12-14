"""pacman backend (Arch Linux, Manjaro, EndeavourOS).

Arch is rolling: repositories carry only the current version. A specific
(older) version can only be installed from the local package cache
(``/var/cache/pacman/pkg``) via ``pacman -U``. pacman has no per-package pin
command (``IgnorePkg`` lives in pacman.conf), so pins are smartpm-only.
"""

from __future__ import annotations

import glob
import os
import re

from smartpm.backends.apt import sudo_run
from smartpm.backends.base import Backend
from smartpm.backends.tables import clean_version
from smartpm.disk import dir_size
from smartpm.models import CacheInfo, InstalledPackage, OpResult, OutdatedPackage, PackageInfo, SearchResult

SEARCH_HEAD_RE = re.compile(r"^([\w.+\-]+)/(\S+)\s+(\S+)(.*)$")
QU_RE = re.compile(r"^(\S+)\s+(\S+)\s+->\s+(\S+)(.*)$")
VERSION_RE = re.compile(r"Pacman v(\S+)")
CACHE_DIR = "/var/cache/pacman/pkg"
ARCHIVE_HINT = (
    "pacman can only install older versions that are still in its cache ({cache}). "
    "Get the package from the Arch Linux Archive (https://wiki.archlinux.org/title/Arch_Linux_Archive), "
    "then: sudo pacman -U <file>"
)


def parse_search(text: str) -> list[SearchResult]:
    """Parse ``pacman -Ss`` (``repo/name version [installed]`` + indented description)."""
    out: list[SearchResult] = []
    for line in text.splitlines():
        if line[:1].isspace():
            if out and out[-1].description is None:
                out[-1].description = line.strip() or None
            continue
        m = SEARCH_HEAD_RE.match(line.strip())
        if m:
            out.append(SearchResult("pacman", m.group(2), clean_version(m.group(3)), source=m.group(1)))
    return out


def parse_info(text: str) -> PackageInfo | None:
    """Parse ``pacman -Si`` / ``-Qi`` (``Key   : value``; indented continuations)."""
    kv: dict[str, str] = {}
    last: str | None = None
    for line in text.splitlines():
        if not line.strip():
            if "name" in kv:
                break  # first stanza only (several repos may carry the package)
            continue
        key, sep, value = line.partition(" : ")
        if sep and key.strip():
            last = key.strip().lower()
            kv[last] = value.strip()
        elif last and line[:1].isspace():
            kv[last] += " " + line.strip()
    if "name" not in kv:
        return None
    none = lambda v: None if not v or v == "None" else v  # noqa: E731
    return PackageInfo(
        ecosystem="pacman",
        name=kv["name"],
        version=clean_version(kv.get("version")),
        publisher=none(kv.get("packager")),
        description=none(kv.get("description")),
        homepage=none(kv.get("url")),
        license=none(kv.get("licenses")),
        extra={"repository": kv["repository"]} if kv.get("repository") else {},
    )


def parse_query(text: str) -> list[InstalledPackage]:
    """Parse ``pacman -Q`` (``name version``)."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and not line.startswith(("error:", "warning:")):
            out.append(InstalledPackage("pacman", parts[0], clean_version(parts[1])))
    return out


def parse_outdated(text: str) -> list[OutdatedPackage]:
    """Parse ``pacman -Qu`` (``name old -> new [ignored]``)."""
    out = []
    for line in text.splitlines():
        m = QU_RE.match(line.strip())
        if m:
            out.append(
                OutdatedPackage("pacman", m.group(1), clean_version(m.group(2)), clean_version(m.group(3)),
                                pinned="[ignored]" in m.group(4))
            )
    return out


def parse_version(text: str) -> str | None:
    """pacman's own version from the ``--version`` banner."""
    m = VERSION_RE.search(text)
    return m.group(1) if m else None


def parse_required_by(text: str) -> list[str] | None:
    """The "Required By" field of ``pacman -Qi`` ("None" = nothing)."""
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == "Required By":
            names = value.split()
            return [] if names == ["None"] else names
    return None


class PacmanBackend(Backend):
    """pacman (Arch Linux family)."""

    name = "pacman"
    display = "pacman"
    tool = "pacman"
    platforms = ("linux",)
    kind = "app"
    needs_root = True
    install_hint = "pacman ships with Arch Linux and derivatives (Manjaro, EndeavourOS)."
    cache_dir = CACHE_DIR

    def _priv(self, args: list[str]) -> OpResult:
        return self.privileged_result(sudo_run(self, self.tool_command() or self.tool, args))

    def tool_version(self) -> str | None:
        return parse_version(self.run(["--version"], timeout=30).stdout)

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        return parse_search(self.run(["-Ss", query], timeout=120).stdout)[:limit]

    def info(self, name: str) -> PackageInfo | None:
        return parse_info(self.run(["-Si", name], timeout=120).stdout)

    def installed(self) -> list[InstalledPackage]:
        return parse_query(self.run(["-Q"], timeout=120).stdout)

    def installed_version(self, name: str) -> str | None:
        for pkg in parse_query(self.run(["-Q", name], timeout=60).stdout):
            if pkg.name == name:
                return pkg.version
        return None

    def dependents(self, name: str) -> list[str] | None:
        res = self.run(["-Qi", name], timeout=60)
        return parse_required_by(res.stdout) if res.ok else None

    def outdated(self) -> list[OutdatedPackage]:
        # Exit 1 simply means "nothing to upgrade".
        return parse_outdated(self.run(["-Qu"], timeout=300).stdout)

    def cached_packages(self, name: str, version: str) -> list[str]:
        """Package files in the cache for ``name`` at ``version`` (with or without pkgrel)."""
        pattern = os.path.join(self.cache_dir, f"{glob.escape(name)}-{glob.escape(version)}-*.pkg.tar*")
        return sorted(p for p in glob.glob(pattern) if not p.endswith(".sig"))

    def install(self, name: str, version: str | None = None) -> OpResult:
        if not version:
            return self._priv(["-S", "--noconfirm", "--needed", name])
        files = self.cached_packages(name, version)
        if not files:
            return OpResult(
                False, 1, f"{name} {version} is not in the pacman package cache.",
                hint=ARCHIVE_HINT.format(cache=self.cache_dir),
            )
        return self._priv(["-U", "--noconfirm", files[-1]])

    def uninstall(self, name: str) -> OpResult:
        return self._priv(["-R", "--noconfirm", name])

    def upgrade(self, name: str) -> OpResult:
        # Installs the version in the synced database (no -y: avoids partial upgrades).
        return self._priv(["-S", "--noconfirm", name])

    def cache_info(self) -> CacheInfo | None:
        path = "/var/cache/pacman/pkg"
        return CacheInfo(self.name, path, dir_size(path), "sudo pacman -Sc --noconfirm")

    def clean_cache(self) -> OpResult:
        return self.privileged_result(self.run_privileged(["-Sc", "--noconfirm"], timeout=600))

    def orphans(self) -> list[str] | None:
        res = self.run(["-Qdtq"], timeout=120)
        if res.returncode == 1 and not res.stdout.strip():
            return []  # pacman exits 1 when there are no orphans
        return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()] if res.ok else None

