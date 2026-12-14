"""Installing a missing package manager first.

``smartpm install npm:typescript`` on a machine without Node.js used to stop with
"npm is not installed". Now smartpm offers to install the runtime first, through a
package manager that *is* here (winget, Homebrew, apt, pacman), with the same safety
check, history and rollback as any other install, and then carries on.

Every package id below was checked against its registry on 2026-12-14
(winget show, formulae.brew.sh, sources.debian.org, archlinux.org). dnf is left out:
Fedora ships versioned Node.js packages, so there is no single safe name.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from smartpm.engine import Engine

#: What each ecosystem needs, in words people know.
NEEDS = {
    "npm": "Node.js", "pypi": "Python", "cargo": "Rust", "go": "Go", "gem": "Ruby",
    "dotnet": "the .NET SDK", "conda": "Miniforge (conda)",
}

#: Per OS, the managers to try in order and what to install with each.
RECIPES: dict[str, dict[str, dict[str, list[str]]]] = {
    "npm": {"win32": {"winget": ["OpenJS.NodeJS.LTS"]}, "darwin": {"brew": ["node"]},
            "linux": {"apt": ["nodejs", "npm"], "pacman": ["nodejs", "npm"]}},
    "pypi": {"win32": {"winget": ["Python.Python.3.13"]}, "darwin": {"brew": ["python@3.13"]},
             "linux": {"apt": ["python3-pip"], "pacman": ["python-pip"]}},
    "cargo": {"win32": {"winget": ["Rustlang.Rustup"]}, "darwin": {"brew": ["rustup"]},
              "linux": {"apt": ["cargo"], "pacman": ["rust"]}},
    "go": {"win32": {"winget": ["GoLang.Go"]}, "darwin": {"brew": ["go"]},
           "linux": {"apt": ["golang-go"], "pacman": ["go"]}},
    "gem": {"win32": {"winget": ["RubyInstallerTeam.RubyWithDevKit.3.3"]}, "darwin": {"brew": ["ruby"]},
            "linux": {"apt": ["ruby-full"], "pacman": ["ruby"]}},
    "dotnet": {"win32": {"winget": ["Microsoft.DotNet.SDK.8"]}},
    "conda": {"win32": {"winget": ["CondaForge.Miniforge3"]}},
}

#: After-install advice where the runtime needs one more step before the manager works.
FOLLOW_UP = {
    "cargo": {"win32": "Rustup installs Rust on first use; if cargo is still missing, open a new terminal and run: rustup default stable",
              "darwin": "Run: rustup default stable"},
}


@dataclass
class Bootstrap:
    """How to make a missing ecosystem usable."""

    ecosystem: str
    needs: str
    problem: str
    refs: list[str] = field(default_factory=list)  # empty: no automatic way here; show ``hint``
    hint: str = ""

    @property
    def automatic(self) -> bool:
        return bool(self.refs)

    def describe(self) -> str:
        if self.automatic:
            return f"{self.problem} smartpm can install {self.needs} first: {' '.join(self.refs)}"
        return f"{self.problem}" + (f" Fix: {self.hint}" if self.hint else "")

    def as_dict(self) -> dict:
        return {"ecosystem": self.ecosystem, "needs": self.needs, "problem": self.problem,
                "refs": self.refs, "hint": self.hint}


def _os_key() -> str:
    if sys.platform.startswith("win"):
        return "win32"
    return "darwin" if sys.platform == "darwin" else "linux"


def plan_for(engine: Engine, ecosystem: str) -> Bootstrap | None:
    """None if ``ecosystem`` works here (or is unknown / not for this OS); else how to fix it."""
    try:
        backend = engine.registry.get(ecosystem)
    except KeyError:
        return None
    if not backend.supported_platform():
        return None
    problem = backend.unavailable_reason()
    if problem is None:
        return None
    message, hint = problem
    boot = Bootstrap(backend.name, NEEDS.get(backend.name, backend.display), message, hint=hint)
    for manager, ids in RECIPES.get(backend.name, {}).get(_os_key(), {}).items():
        try:
            via = engine.registry.get(manager)
        except KeyError:
            continue
        if via.available():
            boot.refs = [f"{manager}:{i}" for i in ids]
            break
    return boot


def follow_up(ecosystem: str) -> str | None:
    return FOLLOW_UP.get(ecosystem, {}).get(_os_key())


def refresh_path() -> None:
    """Add PATH entries that installers just wrote to the registry (Windows) to this process.

    Installers change PATH for *new* terminals only; without this, smartpm would not see the
    Node.js it installed a moment ago. Existing entries keep their order; new ones go last.
    """
    if not sys.platform.startswith("win"):
        for extra in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.cargo/bin")):
            _append(extra)
        return
    try:
        import winreg
    except ImportError:
        return
    places = [(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
              (winreg.HKEY_CURRENT_USER, "Environment")]
    for root, key in places:
        try:
            with winreg.OpenKey(root, key) as k:
                value, _ = winreg.QueryValueEx(k, "Path")
        except OSError:
            continue
        for part in str(value).split(";"):
            if part.strip():
                _append(os.path.expandvars(part.strip()))


def _append(directory: str) -> None:
    current = os.environ.get("PATH", "")
    norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
    if directory and os.path.isdir(directory) and norm(directory) not in {norm(p) for p in current.split(os.pathsep) if p}:
        os.environ["PATH"] = current + (os.pathsep if current else "") + directory
