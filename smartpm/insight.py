"""Read-only analysis of what is installed: ``why <pkg>`` and duplicate detection.

Nothing here changes the machine, so it does not go through the Engine's history.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib import resources

from smartpm.backends import Registry
from smartpm.backends.base import Backend
from smartpm.db import StateDB
from smartpm.errors import SmartpmError
from smartpm.models import InstalledPackage, PackageRef


def load_equivalents() -> dict[str, dict[str, list[str]]]:
    """software -> {ecosystem: [ids]} (bundled, every id verified)."""
    text = resources.files("smartpm").joinpath("data/equivalents.json").read_text(encoding="utf-8")
    return json.loads(text)["software"]


def _equivalent_index(equivalents: dict[str, dict[str, list[str]]]) -> dict[tuple[str, str], str]:
    return {(eco, pid.lower()): software for software, group in equivalents.items()
            for eco, ids in group.items() for pid in ids}


@dataclass
class DuplicateGroup:
    """One piece of software installed through more than one package manager."""

    software: str
    packages: list[InstalledPackage]

    @property
    def ecosystems(self) -> list[str]:
        return sorted({p.ecosystem for p in self.packages})


def software_of(backend: Backend, name: str, index: dict[tuple[str, str], str]) -> str | None:
    """The software a package is, if smartpm can tell (equivalents data first, then the backend)."""
    return index.get((backend.name, name.lower())) or backend.software_key(name)


def find_duplicates(registry: Registry, installed: dict[str, list[InstalledPackage]] | None = None,
                    equivalents: dict[str, dict[str, list[str]]] | None = None) -> list[DuplicateGroup]:
    """Software installed via two or more different managers (e.g. git via winget and scoop).

    ``installed`` maps ecosystem -> packages; when None, every available manager is listed.
    """
    index = _equivalent_index(equivalents if equivalents is not None else load_equivalents())
    if installed is None:
        installed = {}
        for b in registry.available():
            try:
                installed[b.name] = b.installed()
            except Exception:  # noqa: BLE001 - one broken manager must not hide the rest
                continue
    groups: dict[str, list[InstalledPackage]] = {}
    for eco, pkgs in installed.items():
        backend = registry.get(eco)
        for p in pkgs:
            key = software_of(backend, p.name, index)
            if key:
                groups.setdefault(key, []).append(p)
    dups = [DuplicateGroup(k, sorted(v, key=lambda p: (p.ecosystem, p.name.lower())))
            for k, v in groups.items() if len({p.ecosystem for p in v}) > 1]
    return sorted(dups, key=lambda g: g.software)


@dataclass
class WhyReport:
    """Who depends on one installed package, and whether removing it is safe."""

    ecosystem: str
    name: str
    installed_version: str | None
    #: Installed packages in the same ecosystem that depend on it; None = the ecosystem cannot tell.
    dependents: list[str] | None
    #: safe | not_safe | unknown
    removal: str
    reasons: list[str] = field(default_factory=list)
    pinned: str | None = None
    #: The same software installed through other managers ("scoop:git 2.47.0").
    also_installed: list[str] = field(default_factory=list)


def _verdict(eco: str, name: str, dependents: list[str] | None) -> tuple[str, list[str]]:
    if dependents is None:
        return "unknown", [f"{eco} cannot report what depends on {name}; check before removing it."]
    if dependents:
        shown = ", ".join(dependents[:10]) + (f" and {len(dependents) - 10} more" if len(dependents) > 10 else "")
        return "not_safe", [f"{len(dependents)} installed {eco} package(s) depend on it: {shown}. Removing it may break them."]
    return "safe", [f"Nothing installed with {eco} depends on it."]


def why(registry: Registry, db: StateDB, ref: PackageRef) -> list[WhyReport]:
    """Reports for ``ref`` (one per ecosystem where it is installed when no ecosystem is given)."""
    if ref.ecosystem:
        backends = [registry.get(ref.ecosystem, ref.scope or "global")]
        if not backends[0].available():
            reason = backends[0].unavailable_reason()
            raise SmartpmError(reason[0] if reason else f"{ref.ecosystem} is not available.", hint=reason[1] if reason else None)
    else:
        backends = registry.available()
    found: list[tuple[Backend, str]] = []
    for b in backends:
        try:
            version = b.installed_version(ref.name)
        except Exception:  # noqa: BLE001
            version = None
        if version is not None:
            found.append((b, version))
    if not found:
        where = ref.ecosystem or "any available package manager"
        raise SmartpmError(f"{ref.name} is not installed via {where}.", hint=f"See what is installed: smartpm list{' -e ' + ref.ecosystem if ref.ecosystem else ''}")
    index = _equivalent_index(load_equivalents())
    reports = []
    for b, version in found:
        try:
            deps = b.dependents(ref.name)
        except Exception:  # noqa: BLE001 - a failing tool means we cannot tell
            deps = None
        removal, reasons = _verdict(b.name, ref.name, deps)
        pin = db.get_pin(b.name, ref.name)
        if pin:
            reasons.append(f"Pinned at {pin.get('version') or 'its current version'} (smartpm unpin {b.name}:{ref.name} before removing).")
        report = WhyReport(b.name, ref.name, version, deps, removal, reasons, pin.get("version") if pin else None)
        key = software_of(b, ref.name, index)
        if key:
            others = _installed_elsewhere(registry, b.name)
            for dup in find_duplicates(registry, {**others, b.name: [InstalledPackage(b.name, ref.name, version)]}):
                if dup.software == key:
                    report.also_installed = [f"{p.ecosystem}:{p.name} {p.version or ''}".strip()
                                             for p in dup.packages if p.ecosystem != b.name]
        if report.also_installed:
            report.reasons.append("Also installed via " + ", ".join(report.also_installed) + "; removing this copy keeps that one.")
        reports.append(report)
    return reports


def _installed_elsewhere(registry: Registry, skip: str) -> dict[str, list[InstalledPackage]]:
    """Installed apps of the other available managers (where duplicates of an app can live)."""
    out: dict[str, list[InstalledPackage]] = {}
    for b in registry.available():
        if b.name == skip:
            continue
        try:
            out[b.name] = b.installed()
        except Exception:  # noqa: BLE001
            continue
    return out
