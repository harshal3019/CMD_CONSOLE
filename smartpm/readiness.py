"""Will this package install on this machine? Checked before every install and in ``--dry-run``.

The safety check asks "is the package trustworthy?"; this asks "does it fit here?":

* **Runtime:** the Python / Node.js version the package needs (PyPI ``requires_python``, npm
  ``engines.node``) against the one installed. When "the latest" doesn't fit, the newest version
  that does is picked instead (like the update cooldown); an exact version that doesn't fit is
  refused with the fix.
* **Builds:** PyPI has a ready-made build (wheel) for this Python and OS, or only source code pip
  must compile (needs a C/C++ compiler), or nothing at all; npm packages limited to other OSes/CPUs.
* **Disk space** on the drive the package is written to.
* **Rights:** Chocolatey needs an elevated terminal; apt/dnf/pacman need sudo.

Findings are ``block`` (it would fail: stop unless ``--force``) or ``warn`` (it may fail or need
something extra). Anything unknown is skipped: a check never blocks on a guess.
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from smartpm.direct.assets import current_arch
from smartpm.disk import human
from smartpm.requirements import newest_matching, node_satisfies, pypi_build, python_satisfies

if TYPE_CHECKING:
    from smartpm.backends.base import Backend
    from smartpm.models import PackageFacts

#: Installed size is usually a few times the download (wheels and tarballs are compressed).
EXPANSION = 4
#: Below this much free space every install gets a warning.
LOW_SPACE = 500 * 1024 * 1024

NPM_OS = {"win32": "win32", "linux": "linux", "darwin": "darwin"}
NPM_CPU = {"x64": "x64", "arm64": "arm64", "x86": "ia32"}
PRETTY = {"darwin": "macOS", "win32": "Windows", "linux": "Linux", "x64": "x64", "arm64": "ARM64", "ia32": "32-bit x86"}


@dataclass
class Finding:
    level: str  # "block" | "warn"
    check: str  # runtime | build | platform | disk | rights
    message: str
    fix: Optional[str] = None

    def as_note(self) -> str:
        prefix = "BLOCKED: " if self.level == "block" else "WARNING: "
        return prefix + self.message + (f" Fix: {self.fix}" if self.fix else "")


@dataclass
class Readiness:
    """What the checks found, and the version to install (may differ from the one asked for)."""

    version: Optional[str]
    findings: list[Finding] = field(default_factory=list)
    #: Set when a different (older) version was picked because the newest one does not fit.
    picked_note: Optional[str] = None

    @property
    def blocked(self) -> bool:
        return any(f.level == "block" for f in self.findings)

    def notes(self) -> list[str]:
        return ([self.picked_note] if self.picked_note else []) + [f.as_note() for f in self.findings]

    def block_message(self) -> tuple[str, Optional[str]]:
        blocks = [f for f in self.findings if f.level == "block"]
        return " ".join(f.message for f in blocks), next((f.fix for f in blocks if f.fix), None)


def _free_bytes(path: Optional[str]) -> Optional[int]:
    target = Path(path) if path else Path.home()
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        return shutil.disk_usage(target).free
    except OSError:
        return None


def _runtime_check(backend: "Backend", runtime: tuple[str, str], spec: str) -> Optional[bool]:
    name, have = runtime
    if name == "Python":
        return python_satisfies(have, spec)
    if name == "Node.js":
        return node_satisfies(have, spec)
    return None


def _runtime_fix(backend: "Backend", runtime: tuple[str, str], spec: str, ref: str) -> str:
    name = runtime[0]
    if name == "Python":
        return (f"install a Python that matches {spec} (e.g. `uv python install 3.13`, or "
                f"`smartpm install winget:Python.Python.3.13` on Windows) and point smartpm at it with "
                f"SMARTPM_PYTHON, or pick an older version: smartpm info {ref}")
    return (f"install a Node.js that matches {spec} (e.g. `fnm install --lts`), or pick an older version: "
            f"smartpm info {ref}")


def assess(
    backend: "Backend",
    name: str,
    version: Optional[str],
    facts: Optional["PackageFacts"],
    explicit: bool,
    free_bytes: Callable[[Optional[str]], Optional[int]] = _free_bytes,
) -> Readiness:
    """Check whether ``name`` at ``version`` (None = latest) fits this machine.

    ``explicit``: the user asked for this exact version, so it is never swapped for another.
    """
    ref = f"{backend.name}:{name}"
    target = version or (facts.latest_version if facts else None)
    result = Readiness(version=version)
    if facts is None or facts.exists is False:
        return result

    # 1. Runtime (Python / Node.js version).
    requirements = facts.runtime_requirements or {}
    runtime = backend.runtime() if requirements else None
    if runtime and target and requirements.get(target):
        spec = requirements[target]
        ok = _runtime_check(backend, runtime, spec)
        if ok is False:
            rt_name, have = runtime
            better = None if explicit else newest_matching(
                list(requirements), lambda v: _runtime_check(backend, runtime, requirements[v]), below=target)
            if better is not None and backend.name == "pypi":
                result.version = better
                result.picked_note = (f"{ref} {target} needs {rt_name} {spec} (you have {have}); "
                                      f"installing {better}, the newest version that supports {rt_name} {have}.")
                target = better
            elif backend.name == "npm":
                # npm installs anyway and only prints EBADENGINE; the package may not run.
                result.findings.append(Finding("warn", "runtime",
                    f"{ref} {target} needs {rt_name} {spec}, you have {have}; it may not run.",
                    _runtime_fix(backend, runtime, spec, ref)))
            else:
                result.findings.append(Finding("block", "runtime",
                    f"{ref} {target} needs {rt_name} {spec}, you have {have}.",
                    _runtime_fix(backend, runtime, spec, ref)))

    # 2. Builds for this OS / CPU.
    if backend.name == "pypi" and target and facts.files and facts.files.get(target):
        build_target = backend.build_target()
        if build_target:
            py_tag, platform = build_target
            kind = pypi_build(facts.files[target], py_tag, platform)
            pretty = f"Python {py_tag[2]}.{py_tag[3:]} on {platform}"
            if kind == "sdist":
                compiler = ("Visual Studio Build Tools (C++ workload)" if sys.platform == "win32"
                            else "Xcode Command Line Tools (xcode-select --install)" if sys.platform == "darwin"
                            else "gcc and the Python headers (e.g. apt install build-essential python3-dev)")
                result.findings.append(Finding("warn", "build",
                    f"No ready-made build of {ref} {target} for {pretty}; pip will compile it from source, "
                    f"which needs a C/C++ compiler and can take a while.",
                    f"install {compiler}, or pick a version with builds for your Python: smartpm info {ref}"))
            elif kind == "none":
                result.findings.append(Finding("block", "build",
                    f"{ref} {target} has no build for {pretty}.",
                    f"use a Python/OS it supports, or pick another version: smartpm info {ref}"))
    if backend.name == "npm" and target and facts.platforms and facts.platforms.get(target):
        limits = facts.platforms[target]
        here_os, here_cpu = NPM_OS.get(sys.platform if sys.platform != "cygwin" else "win32", sys.platform), \
            NPM_CPU.get(current_arch(), current_arch())
        for key, here in (("os", here_os), ("cpu", here_cpu)):
            allowed = limits.get(key) or []
            denied = {a[1:] for a in allowed if a.startswith("!")}
            wanted = [a for a in allowed if not a.startswith("!")]
            if here in denied or (wanted and here not in wanted):
                shown = ", ".join(("not " + PRETTY.get(a[1:], a[1:])) if a.startswith("!") else PRETTY.get(a, a) for a in allowed)
                result.findings.append(Finding("block", "platform",
                    f"{ref} {target} only runs on {shown} (this machine: {PRETTY.get(here, here)}).",
                    "nothing to install here; another package may do the same job: smartpm recommend \"...\""))

    # 3. Disk space.
    free = free_bytes(backend.install_root())
    size = (facts.sizes or {}).get(target) if target else None
    if free is not None:
        if size and free < size:
            result.findings.append(Finding("block", "disk",
                f"Not enough disk space: {ref} needs about {human(size)} to download, {human(free)} is free.",
                "free up space (smartpm clean --caches), then retry."))
        elif size and free < size * EXPANSION + LOW_SPACE:
            result.findings.append(Finding("warn", "disk",
                f"Low disk space: {human(free)} free, {ref} needs about {human(size * EXPANSION)} once installed.",
                "free up space: smartpm clean --dry-run shows what can go."))
        elif free < LOW_SPACE:
            result.findings.append(Finding("warn", "disk", f"Low disk space: only {human(free)} free.",
                                           "free up space: smartpm clean --dry-run shows what can go."))

    # 4. Rights.
    problem = backend.admin_problem()
    if problem is not None:
        message, fix, blocks = problem
        result.findings.append(Finding("block" if blocks else "warn", "rights", message, fix))
    return result
