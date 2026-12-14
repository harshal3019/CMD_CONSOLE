"""Offline / LAN installs: ``smartpm bundle create`` and ``smartpm bundle install``.

``create`` reads a setup file, safety-checks each package (online), and downloads everything an
install needs into one folder:

* PyPI      - the package and every dependency (``pip download``), for this OS and Python
* npm       - an npm cache holding the package's whole dependency tree
* gh: / url - the release asset (and GPU runtime companions), SHA256-verified

``bundle.json`` lists every file with its SHA256. ``install`` (no network needed) refuses a bundle
whose files do not match, or that was made for another OS/CPU, then installs each package through
the engine, so policy, pins, history and the audit log work as usual. Managers that cannot install
from local files (winget, Scoop, apt, ...) are listed as skipped when the bundle is made.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from smartpm import __version__
from smartpm.direct.assets import current_arch, current_os
from smartpm.errors import SmartpmError
from smartpm.models import OpResult, PackageRef, Verdict

if TYPE_CHECKING:
    from smartpm.engine import ActionOutcome, Engine
    from smartpm.setupfile import Setup

FORMAT = 1
MANIFEST = "bundle.json"
BUNDLEABLE = ("pypi", "npm", "github", "url")


@dataclass
class BundleItem:
    ref: str
    ecosystem: str
    name: str
    version: str | None
    folder: str
    pin: bool = False
    record: dict[str, Any] = field(default_factory=dict)
    verdict: str | None = None


@dataclass
class CreateResult:
    folder: Path
    items: list[BundleItem]
    skipped: list[dict[str, str]]
    files: int
    size: int


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_index(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): _sha256(p) for p in sorted(folder.rglob("*"))
            if p.is_file() and p.name != MANIFEST and not p.name.endswith((".part", ".tmp"))}


def _safe_dir(name: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "-" for c in name)[:80] or "pkg"


def create(engine: Engine, setup: Setup, folder: Path, force: bool = False,
           notify: Callable[[str], None] | None = None) -> CreateResult:
    """Download everything ``setup`` needs on this OS into ``folder`` and write ``bundle.json``."""
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise SmartpmError(f"{folder} is not empty.", hint="Use a new, empty folder for the bundle.")
    items: list[BundleItem] = []
    skipped: list[dict[str, str]] = []
    for entry in setup.entries:
        ref = entry.ref
        try:
            backend, name, report = engine.check(ref)
        except SmartpmError as exc:
            skipped.append({"ref": entry.text or str(ref), "reason": exc.message})
            continue
        label = f"{backend.name}:{name}"
        if backend.name not in BUNDLEABLE:
            skipped.append({"ref": label, "reason": f"{backend.display} cannot install from local files; install it online."})
            continue
        if report.policy or (report.verdict is Verdict.BLOCK and not force):
            skipped.append({"ref": label, "reason": "blocked: " + " ".join(report.policy or report.reasons)})
            continue
        version = ref.version
        if version is None and backend.name not in ("github", "url"):
            pick = engine.cooldown(backend, report.facts)
            info = None if (pick.version or report.facts.latest_version) else backend.info(name)
            version = pick.version or report.facts.latest_version or (info.version if info else None)
            if pick.blocked or version is None:
                skipped.append({"ref": label, "reason": pick.note or "latest version unknown"})
                continue
        sub = f"{backend.name}/{_safe_dir(name)}" if backend.name in ("github", "url") else ("pypi" if backend.name == "pypi" else "npm-cache")
        if notify:
            notify(f"Downloading {label}{'@' + version if version else ''}...")
        fetched = backend.bundle_fetch(name, version, folder / sub)  # type: ignore[attr-defined]
        if isinstance(fetched, OpResult):
            skipped.append({"ref": label, "reason": fetched.message})
            continue
        if backend.name in ("github", "url"):
            version = fetched.get("version")
        items.append(BundleItem(entry.text or label, backend.name, name, version, sub, entry.pin, fetched, report.verdict.value))
    files = _file_index(folder)
    manifest = {
        "format": FORMAT,
        "created": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "smartpm": __version__,
        "os": current_os(),
        "arch": current_arch(),
        "items": [item.__dict__ for item in items],
        "skipped": skipped,
        "files": files,
    }
    tmp = folder / (MANIFEST + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, indent=2)
    os.replace(tmp, folder / MANIFEST)
    size = sum((folder / rel).stat().st_size for rel in files)
    return CreateResult(folder, items, skipped, len(files), size)


def load(folder: Path) -> dict[str, Any]:
    """Read ``bundle.json`` and check it is a bundle smartpm understands."""
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SmartpmError(f"{folder} has no {MANIFEST}; it is not a smartpm bundle.",
                           hint="Make one with: smartpm bundle create setup.yaml <folder>") from None
    except ValueError as exc:
        raise SmartpmError(f"{folder / MANIFEST} is not valid JSON ({exc}).") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise SmartpmError(f"{folder} was made by an incompatible smartpm (bundle format {data.get('format') if isinstance(data, dict) else '?'}).")
    return data


def verify(folder: Path, data: dict[str, Any]) -> list[str]:
    """Problems with the bundle's files (missing, changed, extra executable payload)."""
    problems = []
    listed: dict[str, str] = data.get("files") or {}
    for rel, sha in listed.items():
        p = folder / rel
        if not p.is_file():
            problems.append(f"missing: {rel}")
        elif _sha256(p) != sha:
            problems.append(f"changed since the bundle was made: {rel}")
    extra = set(_file_index(folder)) - set(listed)
    problems += [f"not part of the bundle: {rel}" for rel in sorted(extra)]
    return problems


def install(engine: Engine, folder: Path, force_platform: bool = False,
            notify: Callable[[str], None] | None = None) -> list[ActionOutcome]:
    """Install every package of the bundle in ``folder`` (no network)."""
    from smartpm.engine import ActionOutcome

    data = load(folder)
    if not force_platform and (data.get("os"), data.get("arch")) != (current_os(), current_arch()):
        raise SmartpmError(f"This bundle was made for {data.get('os')}/{data.get('arch')}; this machine is {current_os()}/{current_arch()}.",
                           hint="Make the bundle on a machine like this one.")
    problems = verify(folder, data)
    if problems:
        raise SmartpmError("The bundle does not match its bundle.json, so nothing was installed: " + "; ".join(problems[:5]) +
                           (f" (+{len(problems) - 5} more)" if len(problems) > 5 else ""),
                           hint="Copy the bundle again, or make a new one.")
    outcomes: list[ActionOutcome] = []
    for raw in data.get("items") or []:
        item = BundleItem(**raw)
        backend = engine.backend_for(item.ecosystem)
        if notify:
            notify(f"Installing {item.ecosystem}:{item.name}{'@' + item.version if item.version else ''}...")
        if not backend.available():
            outcomes.append(ActionOutcome(item.ecosystem, item.name, "install", False, message=f"{backend.display} is not available here.",
                                          hint=backend.install_hint))
            continue
        sub = folder / item.folder
        if item.ecosystem in ("github", "url"):
            action = lambda b=backend, it=item, d=sub: b.install_bundled(it.record, d)  # noqa: E731
        else:
            action = lambda b=backend, it=item, d=sub: b.install_bundled(it.record, d, it.name, it.version)  # noqa: E731
        try:
            outcome = engine.install_prepared(backend, item.name, item.version, action, f"bundle {folder.name}")
        except SmartpmError as exc:
            outcomes.append(ActionOutcome(item.ecosystem, item.name, "install", False, message=exc.message, hint=exc.hint,
                                          blocked=getattr(exc, "exit_code", 1) == 2))
            continue
        outcomes.append(outcome)
        if outcome.ok and item.pin:
            try:
                engine.pin(PackageRef(item.ecosystem, item.name, outcome.to_version))
            except SmartpmError as exc:
                outcome.notes.append(f"pin failed: {exc.message}")
    return outcomes
