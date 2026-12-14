"""Declarative machine setup: ``smartpm apply setup.yaml`` and ``smartpm export``.

File format (YAML or JSON)::

    version: 1
    strict: false            # true: remove unlisted packages in the ecosystems this file uses;
                             # or a list, e.g. [pypi, npm]. Never machine-wide.
    packages:                # every OS
      - pip:requests@2.31.0
      - ref: gh:junegunn/fzf
        version: 0.74.5
        pin: true            # also pin it (smartpm + native tool)
    os:                      # extra packages per OS: windows, linux, darwin (alias macos)
      windows:
        packages: [winget:Git.Git, scoop:fd]
      linux:
        packages: [apt:git]

``apply`` is idempotent: an installed package without a version is left as it
is; one with a version is moved to exactly that version (upgrade or
downgrade); a re-run on an unchanged machine plans nothing.
"""

from __future__ import annotations

import socket
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from smartpm.engine import ActionOutcome, Engine
from smartpm.errors import BlockedError, SmartpmError
from smartpm.models import PackageRef
from smartpm.spec import canonical_ecosystem, parse_ref
from smartpm.versions import compare_versions

TOP_KEYS = {"version", "strict", "packages", "os", "description"}
ENTRY_KEYS = {"ref", "version", "pin"}
OS_ALIASES = {"windows": "windows", "win": "windows", "win32": "windows", "linux": "linux",
              "darwin": "darwin", "macos": "darwin", "mac": "darwin", "osx": "darwin"}


def current_os() -> str:
    return "windows" if sys.platform == "win32" else "darwin" if sys.platform == "darwin" else "linux"


@dataclass
class Entry:
    """One wanted package."""

    ref: PackageRef
    pin: bool = False
    text: str = ""


@dataclass
class Setup:
    """A parsed setup file, already narrowed to this OS."""

    entries: list[Entry]
    strict: bool | list[str] = False


@dataclass
class PlanItem:
    """One step of an apply plan."""

    action: str  # install | upgrade | downgrade | pin | remove | noop | blocked | error
    ref: str
    ecosystem: str | None = None
    name: str | None = None
    from_version: str | None = None
    to_version: str | None = None
    reason: str = ""

    @property
    def changes(self) -> bool:
        return self.action in ("install", "upgrade", "downgrade", "pin", "remove")


@dataclass
class ApplyResult:
    plan: list[PlanItem]
    outcomes: list[ActionOutcome] = field(default_factory=list)


# ----- parsing ---------------------------------------------------------------------------
def _entry(item: Any, where: str) -> Entry:
    if isinstance(item, str):
        return Entry(parse_ref(item), False, item)
    if isinstance(item, dict):
        unknown = set(item) - ENTRY_KEYS
        if unknown or "ref" not in item:
            raise SmartpmError(f"{where}: each package needs 'ref' (optional 'version', 'pin'); got {sorted(item)}.")
        ref = parse_ref(str(item["ref"]))
        version = item.get("version")
        if version is not None:
            if ref.version and str(version) != ref.version:
                raise SmartpmError(f"{where}: {item['ref']} gives two different versions.")
            ref = PackageRef(ref.ecosystem, ref.name, str(version), ref.scope)
        if not isinstance(item.get("pin", False), bool):
            raise SmartpmError(f"{where}: 'pin' must be true or false.")
        return Entry(ref, bool(item.get("pin", False)), str(item["ref"]))
    raise SmartpmError(f"{where}: a package is a ref string or a mapping, not {type(item).__name__}.")


def _packages(value: Any, where: str) -> list[Entry]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SmartpmError(f"{where}: 'packages' must be a list.")
    return [_entry(item, f"{where}[{i}]") for i, item in enumerate(value)]


def parse_setup(data: Any, os_name: str | None = None) -> Setup:
    """Validate a setup document and keep the packages for ``os_name`` (default: this OS)."""
    os_name = os_name or current_os()
    if not isinstance(data, dict):
        raise SmartpmError("A setup file must be a mapping with a 'packages' list.")
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise SmartpmError(f"Unknown keys in setup file: {', '.join(sorted(unknown))}.", hint=f"Allowed: {', '.join(sorted(TOP_KEYS))}")
    entries = _packages(data.get("packages"), "packages")
    sections = data.get("os") or {}
    if not isinstance(sections, dict):
        raise SmartpmError("'os' maps an OS name (windows, linux, darwin) to {packages: [...]}.")
    for key, section in sections.items():
        osk = OS_ALIASES.get(str(key).lower())
        if osk is None:
            raise SmartpmError(f"Unknown OS section '{key}'.", hint="Use windows, linux or darwin (macos).")
        if not isinstance(section, dict) or set(section) - {"packages"}:
            raise SmartpmError(f"os.{key} takes only a 'packages' list.")
        found = _packages(section.get("packages"), f"os.{key}.packages")  # validate every OS, apply ours
        if osk == os_name:
            entries += found
    strict = data.get("strict", False)
    if isinstance(strict, list):
        strict = [canonical_ecosystem(str(e)) for e in strict]
    elif not isinstance(strict, bool):
        raise SmartpmError("'strict' is true, false or a list of ecosystems.")
    return Setup(entries, strict)


# ----- planning ---------------------------------------------------------------------------
def plan_setup(engine: Engine, setup: Setup) -> list[PlanItem]:
    """What apply would do, computed without changing anything."""
    items: list[PlanItem] = []
    declared: dict[str, set[str]] = {}
    used_ecosystems: set[str] = set()
    for entry in setup.entries:
        ref = entry.ref
        label = str(ref)
        try:
            backend, name = _locate(engine, ref)
        except SmartpmError as exc:
            items.append(PlanItem("error", label, ref.ecosystem, ref.name, reason=exc.message + (f" Fix: {exc.hint}" if exc.hint else "")))
            continue
        eco = backend.name
        declared.setdefault(eco, set()).add(name.lower())
        if ref.ecosystem:
            used_ecosystems.add(eco)
        current = backend.installed_version(name)
        want = backend.canonical_version(ref.version) if ref.version else None
        denied = engine.policy.check_ref(eco, name, want)
        if denied and (current is None or (want and current != want)):
            items.append(PlanItem("blocked", label, eco, name, current, want, " ".join(denied)))
            continue
        if current is None:
            items.append(PlanItem("install", label, eco, name, None, want, "not installed"))
        elif want and current != want:
            action = "upgrade" if compare_versions(current, want) < 0 else "downgrade"
            items.append(PlanItem(action, label, eco, name, current, want, f"installed {current}, wanted {want}"))
        else:
            items.append(PlanItem("noop", label, eco, name, current, current, "already as wanted"))
        if entry.pin:
            pin = engine.db.get_pin(eco, name)
            target = want or current
            if pin is None or (target is not None and pin["version"] not in (None, target)):
                items.append(PlanItem("pin", label, eco, name, pin["version"] if pin else None, target or "installed version",
                                      "pin requested"))
    strict_ecos = _strict_ecosystems(setup.strict, used_ecosystems)
    for eco in sorted(strict_ecos):
        try:
            backend = engine.backend_for(eco)
        except SmartpmError as exc:
            items.append(PlanItem("error", f"{eco}:*", eco, None, reason=f"strict: {exc.message}"))
            continue
        for pkg in backend.installed():
            if pkg.name.lower() not in declared.get(eco, set()):
                items.append(PlanItem("remove", f"{eco}:{pkg.name}", eco, pkg.name, pkg.version, None, "not in the setup file (strict)"))
    return items


def _strict_ecosystems(strict: bool | list[str], used: set[str]) -> set[str]:
    if strict is True:
        return used  # only ecosystems the file names explicitly
    if isinstance(strict, list):
        return set(strict)
    return set()


def _locate(engine: Engine, ref: PackageRef):
    """Backend and canonical name; a bare name prefers the manager that already has it."""
    if ref.ecosystem is None:
        try:
            return engine.resolve_installed(ref)
        except SmartpmError:
            pass
    return engine.resolve(ref)


# ----- applying ---------------------------------------------------------------------------
def apply_plan(engine: Engine, plan: list[PlanItem], notify=None) -> list[ActionOutcome]:
    """Carry out the changing steps of a plan, in order. Never raises for one package."""
    outcomes: list[ActionOutcome] = []
    failed: set[tuple[str, str]] = set()  # packages whose install step failed: their pin step is skipped
    for item in plan:
        if item.action in ("noop",):
            continue
        if item.action == "pin" and (item.ecosystem, item.name) in failed:
            outcomes.append(ActionOutcome(item.ecosystem, item.name, "pin", False, item.from_version, item.from_version,
                                          "not pinned, because installing it failed (see above)"))
            continue
        if item.action in ("blocked", "error"):
            if item.action == "blocked" and item.ecosystem and item.name:  # refusals belong in history and the audit log
                engine._history("install", item.ecosystem, item.name, item.from_version, item.from_version, "blocked",
                                "apply: " + item.reason)
            outcomes.append(ActionOutcome(item.ecosystem or "?", item.name or item.ref, "apply", False,
                                          item.from_version, item.from_version, item.reason, blocked=item.action == "blocked"))
            failed.add((item.ecosystem or "?", item.name or item.ref))
            continue
        if notify:
            notify(f"{item.action} {item.ecosystem}:{item.name} {item.from_version or '-'} -> {item.to_version or 'latest'}")
        try:
            if item.action in ("install", "upgrade", "downgrade"):
                outcomes.append(engine.install(PackageRef(item.ecosystem, item.name, item.to_version)))
            elif item.action == "remove":
                outcomes.append(engine.uninstall(PackageRef(item.ecosystem, item.name)))
            elif item.action == "pin":
                pin_version = item.to_version if item.to_version != "installed version" else None
                version, native = engine.pin(PackageRef(item.ecosystem, item.name, pin_version))
                outcomes.append(ActionOutcome(item.ecosystem, item.name, "pin", True, item.from_version, version,
                                              "pinned (smartpm + native tool)" if native and native.ok else "pinned (smartpm only)"))
        except BlockedError as exc:
            outcomes.append(ActionOutcome(item.ecosystem, item.name, item.action, False, item.from_version, item.from_version,
                                          exc.message, hint=exc.hint, blocked=True))
        except SmartpmError as exc:
            outcomes.append(ActionOutcome(item.ecosystem, item.name, item.action, False, item.from_version, item.from_version,
                                          exc.message, hint=exc.hint))
        if item.action != "pin" and outcomes and not outcomes[-1].ok:
            failed.add((item.ecosystem, item.name))
    return outcomes


# ----- exporting ---------------------------------------------------------------------------
def export_machine(engine: Engine, ecosystems: list[str] | None = None, versions: bool = True) -> dict[str, Any]:
    """The installed packages of this machine as a setup document (under this OS's section)."""
    pins = {(p["ecosystem"], p["name"]) for p in engine.db.pins()}
    packages: list[Any] = []
    for backend in engine.registry.available():
        if ecosystems and backend.name not in ecosystems:
            continue
        for pkg in sorted(backend.installed(), key=lambda p: p.name.lower()):
            # url: installs are re-created from their URL, not from the app name.
            name = pkg.source if backend.name == "url" and pkg.source else pkg.name
            ref = f"{backend.name}:{name}"
            if versions and pkg.version and backend.supports_version_install:
                ref += f"@{pkg.version}"
            if (backend.name, pkg.name.lower()) in pins:
                packages.append({"ref": ref, "pin": True})
            else:
                packages.append(ref)
    return {"version": 1, "os": {current_os(): {"packages": packages}}}


def export_header() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"smartpm setup file exported from {socket.gethostname()} ({current_os()}) on {ts}.\nApply with: smartpm apply <this file> --yes"
