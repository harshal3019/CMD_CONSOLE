"""The Backend contract every ecosystem implements.

Backends never re-implement an installer or resolver; they translate smartpm
operations into calls to the native tool and parse its output.
"""

from __future__ import annotations

import os
import re
import sys
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from smartpm.http import Http
from smartpm.models import (
    CacheInfo,
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    Plan,
    SearchResult,
)
from smartpm.runner import RunResult, Runner
from smartpm.versions import compare_versions

if TYPE_CHECKING:
    from smartpm import hardware


def normalize_software(name: str) -> str | None:
    """Lower-case alphanumerics only ("Git" -> "git", "fd-find" -> "fdfind"); None if empty."""
    key = re.sub(r"[^a-z0-9]", "", name.lower())
    return key or None


class Backend(ABC):
    """Base class for an ecosystem backend.

    Subclasses set the class attributes and implement the abstract methods.
    Optional capabilities (``native_pin``) return ``None`` when unsupported.
    """

    #: Ecosystem key used in refs, e.g. ``winget`` in ``winget:Git.Git``.
    name: str = ""
    #: Human-readable name.
    display: str = ""
    #: Executable that must be on PATH.
    tool: str = ""
    #: ``sys.platform`` prefixes this backend runs on (empty = everywhere).
    platforms: tuple[str, ...] = ()
    #: ``app`` (system software) or ``library`` (language packages).
    kind: str = "app"
    #: Command the user should run to get the tool.
    install_hint: str = ""
    #: Ecosystem name in the OSV vulnerability database, if covered.
    osv_ecosystem: str | None = None
    #: True if installs need an elevated (admin) terminal.
    needs_admin: bool = False
    #: True if state changes must run as root on POSIX (apt, dnf, pacman); see run_privileged().
    needs_root: bool = False
    #: Scopes this backend supports: ``global`` (user/machine) and ``project`` (current directory).
    scopes: tuple[str, ...] = ("global",)
    #: False if the native tool cannot install an arbitrary older version.
    supports_version_install: bool = True
    #: Why version installs are unsupported, with the alternative (shown to the user).
    version_install_hint: str = ""

    def __init__(self, runner: Runner | None = None, http: Http | None = None, scope: str = "global") -> None:
        self.runner = runner or Runner()
        self.http = http or Http()
        self.scope = scope

    #: The registry publishes a date per version (the update cooldown applies).
    publishes_dates = False
    #: Set by the engine per action: may this package run install scripts (npm)?
    allow_scripts = False

    def _hardware(self) -> "hardware.Hardware":
        """This machine's GPUs, detected once per backend and only when a package needs them."""
        if getattr(self, "_hw", None) is None:
            from smartpm import hardware

            self._hw = hardware.detect(self.runner)
        return self._hw

    # ----- install readiness (smartpm.readiness) -------------------------------
    def runtime(self) -> tuple[str, str] | None:
        """(runtime name, version) packages of this ecosystem run on, e.g. ("Python", "3.13.0"); None = n/a or unknown."""
        return None

    def build_target(self) -> tuple[str, str] | None:
        """(python tag, platform) the native tool installs builds for, e.g. ("cp313", "win-amd64"); PyPI only."""
        return None

    def install_root(self) -> str | None:
        """A folder on the drive packages are written to (for the free-space check); None = the home folder."""
        return None

    def admin_problem(self) -> tuple[str, str, bool] | None:
        """(problem, fix, blocks) when installing needs rights this session lacks; None = fine."""
        if not self.needs_root or sys.platform == "win32":
            return None
        from smartpm.platform import is_admin

        if is_admin():
            return None
        return ("Needs root: smartpm runs the tool through `sudo -n`, which fails if sudo asks for a password.",
                "Run `sudo -v` first (then smartpm can use sudo), or: sudo smartpm ...", False)

    def hardware_notes(self, name: str) -> list[str]:
        """Notes about GPU support for ``name`` on this machine (empty for most packages)."""
        from smartpm import accel

        if f"{self.name}:{name}".lower() not in accel.NOTES:
            return []
        choice = accel.notes_for(self.name, name, self._hardware())
        return [("WARNING: " if choice.warning else "") + n for n in choice.notes] if choice else []

    @property
    def project(self) -> bool:
        """True when operating on the project in the current directory."""
        return self.scope == "project"

    # ----- environment -------------------------------------------------
    def supported_platform(self) -> bool:
        """True if this backend can work on the current OS."""
        return not self.platforms or sys.platform.startswith(self.platforms)

    def fallback_locations(self) -> list[str]:
        """Standard install paths of the tool, used when PATH is stale.

        Installers update PATH only for *new* terminals, so a tool installed a
        minute ago is often missing from the current session's PATH.
        """
        return []

    def tool_command(self) -> str | None:
        """What to pass to the runner: the tool name if on PATH, else a known full path."""
        if self.runner.which(self.tool) is not None:
            return self.tool
        for path in self.fallback_locations():
            if path and os.path.isfile(path):
                return path
        return None

    def on_path(self) -> bool:
        """True if the tool is found via PATH (False if only via a fallback location)."""
        return self.runner.which(self.tool) is not None

    def available(self) -> bool:
        """True if the platform is supported and the native tool is installed."""
        return self.supported_platform() and self.tool_command() is not None

    def unavailable_reason(self) -> tuple[str, str] | None:
        """(problem, exact fix) if this backend cannot be used here; None if it can.

        Subclasses override when "the tool exists" is not enough (e.g. dotnet
        without an SDK).
        """
        if not self.supported_platform():
            return (f"{self.display} is not available on this operating system.", "")
        if not self.available():
            return (f"{self.display} ('{self.tool}') is not installed.", self.install_hint)
        return None

    def run_privileged(self, args: list[str], timeout: float | None = 1800) -> RunResult:
        """Run the tool as root on POSIX via ``sudo -n`` (never prompts; fails with a hint instead)."""
        from smartpm.platform import is_admin

        if not self.needs_root or sys.platform == "win32" or is_admin():
            return self.run(args, timeout=timeout)
        tool = self.tool_command() or self.tool
        resolved = self.runner.which(tool)
        return self.runner.run("sudo", ["-n", resolved[0] if resolved else tool, *args], timeout=timeout)

    def privileged_result(self, res: RunResult, ok_codes: tuple[int, ...] = (0,)) -> OpResult:
        """OpResult for run_privileged(), turning a sudo password prompt into a fix hint."""
        result = self.op_result(res, ok_codes)
        text = res.output.lower()
        if not result.ok and "sudo" in text and ("password" in text or "a terminal is required" in text):
            result.message = "Root privileges are required and sudo needs a password."
            result.hint = "Re-run with sudo, e.g.: sudo smartpm ..."
            result.needs_admin = True
        return result

    def tool_version(self) -> str | None:
        """Version string of the native tool (None if unknown)."""
        res = self.run(["--version"], timeout=30)
        if not res.ok:
            return None
        first = res.stdout.strip().splitlines()
        return first[0].strip() if first else None

    # ----- clean ---------------------------------------------------------------
    def cache_info(self) -> "CacheInfo | None":
        """Where the download cache is and how to empty it; None = this manager has none smartpm knows."""
        return None

    def clean_cache(self) -> OpResult:
        return OpResult(False, 1, f"smartpm cannot clean the {self.display} cache.")

    def orphans(self) -> list[str] | None:
        """Packages installed only as dependencies that nothing needs any more; None = unknown for this manager."""
        return None

    def run(self, args: list[str], timeout: float | None = 1800) -> RunResult:
        """Run the native tool."""
        return self.runner.run(self.tool_command() or self.tool, args, timeout=timeout)

    def op_result(self, res: RunResult, ok_codes: tuple[int, ...] = (0,)) -> OpResult:
        """Convert a RunResult into an OpResult."""
        return OpResult(res.returncode in ok_codes, res.returncode, res.output)

    # ----- queries -----------------------------------------------------
    @abstractmethod
    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        """Search the registry."""

    @abstractmethod
    def info(self, name: str) -> PackageInfo | None:
        """Registry details for ``name`` (None if it does not exist)."""

    def resolve(self, name: str) -> str | None:
        """Canonical id for ``name`` in this ecosystem (None if not found)."""
        info = self.info(name)
        return info.name if info else None

    def facts(self, name: str) -> PackageFacts:
        """Facts for the safety check. Default: existence only."""
        info = self.info(name)
        return PackageFacts(exists=info is not None, publisher=info.publisher if info else None)

    @abstractmethod
    def installed(self) -> list[InstalledPackage]:
        """Everything installed through this backend."""

    def installed_version(self, name: str) -> str | None:
        """Installed version of ``name`` (None if not installed)."""
        key = name.lower()
        for pkg in self.installed():
            if pkg.name.lower() == key:
                return pkg.version
        return None

    def software_key(self, name: str) -> str | None:
        """Ecosystem-neutral key used to spot the same software installed by two managers.

        Apps: the lower-cased name without punctuation. Language libraries: None (a PyPI and an
        npm package with the same name are usually different things); data/equivalents.json
        links the exceptions.
        """
        return normalize_software(name) if self.kind == "app" else None

    def dependents(self, name: str) -> list[str] | None:
        """Installed packages in this ecosystem that depend on ``name``.

        ``[]`` = checked, nothing depends on it. ``None`` = this ecosystem cannot tell (never
        assume "safe to remove" from it).
        """
        return None

    @abstractmethod
    def outdated(self) -> list[OutdatedPackage]:
        """Installed packages that have a newer version."""

    def plan(self, name: str, version: str | None = None) -> Plan:
        """Decide what installing ``name`` (at ``version``) would do."""
        current = self.installed_version(name)
        target = version
        if target is None:
            info = self.info(name)
            target = info.version if info else None
        if current is None:
            action = "install"
        elif target is None or current == target:
            action = "noop" if version is None or current == target else "reinstall"
        else:
            cmp = compare_versions(current, target)
            action = "upgrade" if cmp < 0 else "downgrade" if cmp > 0 else "noop"
        return Plan(self.name, name, action, current, target, notes=self.hardware_notes(name))

    # ----- actions -----------------------------------------------------
    @abstractmethod
    def install(self, name: str, version: str | None = None) -> OpResult:
        """Install ``name``; a specific ``version`` may be a downgrade."""

    @abstractmethod
    def uninstall(self, name: str) -> OpResult:
        """Remove ``name``."""

    @abstractmethod
    def upgrade(self, name: str) -> OpResult:
        """Upgrade ``name`` to the latest version."""

    def use(self, name: str, version: str) -> OpResult | None:
        """Switch to an installed side-by-side version. None = not supported (most native tools)."""
        return None

    def canonical_version(self, version: str) -> str:
        """The form ``installed_version()`` reports for a user-typed version (``v1.2`` -> ``1.2`` for GitHub tags)."""
        return version

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        """Pin in the native tool. None = the tool has no pin feature."""
        return None

    def native_unpin(self, name: str) -> OpResult | None:
        """Unpin in the native tool. None = the tool has no pin feature."""
        return None
