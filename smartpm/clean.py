"""``smartpm clean``: package-manager caches, unused dependencies, and duplicate software.

* caches       - each manager's download cache, emptied with the manager's own command
                 (``pip cache purge``, ``npm cache clean --force``, ``sudo apt-get clean``, ...),
                 plus smartpm's own leftover downloads.
* orphans      - packages installed only as dependencies that nothing needs any more (apt, dnf,
                 pacman, Homebrew); removed one by one through the engine, so history and
                 ``rollback`` cover them.
* duplicates   - software installed through two managers; removed only with ``--keep <manager>``,
                 which says which copy stays.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from smartpm import insight
from smartpm.disk import dir_size
from smartpm.errors import SmartpmError
from smartpm.models import CacheInfo, PackageRef
from smartpm.paths import data_dir

if TYPE_CHECKING:
    from smartpm.backends import Backend
    from smartpm.engine import ActionOutcome, Engine

KINDS = ("caches", "orphans", "duplicates")


@dataclass
class Orphan:
    ecosystem: str
    name: str


@dataclass
class DuplicateCopy:
    software: str
    ecosystem: str
    name: str
    version: str | None
    #: True when ``--keep`` names another manager that has this software: this copy would be removed.
    remove: bool = False


@dataclass
class CleanReport:
    caches: list[CacheInfo] = field(default_factory=list)
    orphans: list[Orphan] = field(default_factory=list)
    #: Managers whose unused dependencies smartpm cannot list.
    orphans_unknown: list[str] = field(default_factory=list)
    duplicates: list[DuplicateCopy] = field(default_factory=list)

    @property
    def reclaimable(self) -> int:
        return sum(c.size or 0 for c in self.caches if c.command)


def smartpm_cache() -> CacheInfo:
    path = data_dir() / "cache"
    return CacheInfo("smartpm", str(path), dir_size(path), "remove leftover downloads")


def scan(engine: Engine, kinds: tuple[str, ...] = KINDS, ecosystems: list[str] | None = None, keep: str | None = None,
         notify: Callable[[str], None] | None = None) -> CleanReport:
    """What ``clean`` would do (reads only)."""
    report = CleanReport()
    backends: list[Backend] = [b for b in engine.registry.available() if not ecosystems or b.name in ecosystems]
    if "caches" in kinds:
        for b in backends:
            if notify:
                notify(f"Measuring the {b.display} cache...")
            info = b.cache_info()
            if info is not None and info.path:
                report.caches.append(info)
        if not ecosystems or "smartpm" in ecosystems:
            report.caches.append(smartpm_cache())
    if "orphans" in kinds:
        for b in backends:
            names = b.orphans()
            if names is None:
                report.orphans_unknown.append(b.name)
            else:
                report.orphans += [Orphan(b.name, n) for n in names]
    if "duplicates" in kinds:
        installed = {b.name: b.installed() for b in backends}
        for group in insight.find_duplicates(engine.registry, installed):
            has_keep = keep is not None and keep in group.ecosystems
            for p in group.packages:
                report.duplicates.append(DuplicateCopy(group.software, p.ecosystem, p.name, p.version,
                                                       remove=has_keep and p.ecosystem != keep))
    return report


def run(engine: Engine, report: CleanReport, kinds: tuple[str, ...] = KINDS,
        notify: Callable[[str], None] | None = None) -> list[ActionOutcome]:
    """Do what ``report`` lists: empty caches, remove orphans, remove duplicate copies marked ``remove``."""
    from smartpm.engine import ActionOutcome

    out: list[ActionOutcome] = []
    if "caches" in kinds:
        for c in report.caches:
            if not c.command or not c.size:
                continue
            if notify:
                notify(f"Cleaning the {c.ecosystem} cache ({c.command})...")
            if c.ecosystem == "smartpm":
                shutil.rmtree(c.path, ignore_errors=True)  # type: ignore[arg-type]
                ok, msg = True, f"removed {c.path}"
            else:
                res = engine.backend_for(c.ecosystem).clean_cache()
                tail = res.message.strip().splitlines()
                ok, msg = res.ok, res.hint or (tail[-1] if tail else "failed")
            after = dir_size(c.path)
            freed = (c.size or 0) - (after or 0)
            engine.record("clean", c.ecosystem, "cache", None, None, ok, f"{c.command}: {freed} bytes freed")
            out.append(ActionOutcome(c.ecosystem, "cache", "clean", ok, message=(f"freed {freed} bytes" if ok else msg)))
    if "orphans" in kinds:
        for o in report.orphans:
            out.append(_uninstall(engine, o.ecosystem, o.name, notify))
    if "duplicates" in kinds:
        for d in report.duplicates:
            if d.remove:
                out.append(_uninstall(engine, d.ecosystem, d.name, notify))
    return out


def _uninstall(engine: Engine, ecosystem: str, name: str, notify: Callable[[str], None] | None) -> ActionOutcome:
    from smartpm.engine import ActionOutcome

    if notify:
        notify(f"Removing {ecosystem}:{name}...")
    try:
        return engine.uninstall(PackageRef(ecosystem, name))
    except SmartpmError as exc:
        return ActionOutcome(ecosystem, name, "uninstall", False, message=exc.message, hint=exc.hint)
