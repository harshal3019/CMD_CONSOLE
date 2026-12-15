"""Plain data types shared by backends, engine and CLI.

Convention: any field we could not determine is ``None`` ("unknown"),
never a guessed value.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Verdict(str, Enum):
    """Outcome of a safety check."""

    ALLOW = "ALLOW"
    CAUTION = "CAUTION"
    BLOCK = "BLOCK"


@dataclass(frozen=True)
class PackageRef:
    """A parsed package reference such as ``npm:left-pad@1.3.0``."""

    ecosystem: str | None
    name: str
    version: str | None = None
    #: None/"global" = user or machine wide; "project" = the project in the current directory.
    scope: str | None = None

    def __str__(self) -> str:
        eco = f"{self.ecosystem}:" if self.ecosystem else ""
        ver = f"@{self.version}" if self.version else ""
        return f"{eco}{self.name}{ver}"


@dataclass
class SearchResult:
    """One hit from a backend search."""

    ecosystem: str
    name: str
    version: str | None = None
    display_name: str | None = None
    source: str | None = None
    description: str | None = None


@dataclass
class PackageInfo:
    """Details about a package in its registry."""

    ecosystem: str
    name: str
    version: str | None = None
    display_name: str | None = None
    publisher: str | None = None
    description: str | None = None
    homepage: str | None = None
    license: str | None = None
    versions: list[str] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    #: Source repository URL (used to find release notes), if the registry names one.
    repository: str | None = None


@dataclass
class InstalledPackage:
    """A package currently installed through a backend."""

    ecosystem: str
    name: str
    version: str | None
    display_name: str | None = None
    source: str | None = None


@dataclass
class OutdatedPackage:
    """An installed package with a newer version available."""

    ecosystem: str
    name: str
    current: str | None
    latest: str | None
    pinned: bool = False


@dataclass
class PackageFacts:
    """Registry facts used by the safety check. Every field may be unknown."""

    exists: bool | None = None
    latest_version: str | None = None
    publisher: str | None = None
    first_release: str | None = None  # ISO date
    latest_release: str | None = None  # ISO date
    downloads: int | None = None
    vulnerabilities: list[str] | None = None  # advisory ids; [] = checked, none found
    deprecated: bool | None = None
    #: License of the latest version as the registry states it (SPDX where the registry uses it).
    license: str | None = None
    #: version -> ISO date it was published (drives the update cooldown); None = unknown.
    release_dates: dict[str, str] | None = None
    #: The latest version runs install scripts (npm preinstall/install/postinstall); None = unknown.
    install_scripts: bool | None = None
    #: version -> runtime it needs, e.g. ``{"2.5.5": ">=3.12"}`` (PyPI requires_python, npm engines.node).
    runtime_requirements: dict[str, str] | None = None
    #: version -> download size in bytes (largest file for PyPI, unpacked size for npm).
    sizes: dict[str, int] | None = None
    #: version -> file names (PyPI wheels and sdists: which OS/Python builds exist).
    files: dict[str, list[str]] | None = None
    #: version -> {"os": [...], "cpu": [...]} an npm package is limited to (npm os/cpu fields).
    platforms: dict[str, dict[str, list[str]]] | None = None
    #: version -> who published it (npm records the account per version).
    publishers: dict[str, str] | None = None
    #: version -> its maintainer list (npm).
    version_maintainers: dict[str, list[str]] | None = None
    #: Current maintainers (npm).
    maintainers: list[str] | None = None
    #: Source repository URL.
    repository: str | None = None


@dataclass
class Plan:
    """What an install/upgrade would do, computed before acting."""

    ecosystem: str
    name: str
    action: str  # install | upgrade | downgrade | reinstall | noop | uninstall
    from_version: str | None
    to_version: str | None
    command: list[str] | None = None
    #: Hardware notes and warnings (which GPU build was chosen and why).
    notes: list[str] = field(default_factory=list)


@dataclass
class CacheInfo:
    """A package manager's download cache."""

    ecosystem: str
    path: str | None
    #: Bytes on disk; None = could not be measured.
    size: int | None = None
    #: The native command that empties it (shown in the plan); None = smartpm cannot clean it.
    command: str | None = None


@dataclass
class OpResult:
    """Result of running a native install/uninstall/upgrade."""

    ok: bool
    exit_code: int
    message: str = ""
    needs_admin: bool = False
    #: Exact command or action that fixes the failure, if known.
    hint: str | None = None


def to_dict(obj: Any) -> Any:
    """Convert dataclasses (and lists of them) to JSON-safe structures."""
    if isinstance(obj, (list, tuple)):
        return [to_dict(o) for o in obj]
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if hasattr(obj, "__dataclass_fields__"):
        return to_dict(asdict(obj))
    if isinstance(obj, Enum):
        return obj.value
    return obj
