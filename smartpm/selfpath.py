"""Is the ``smartpm`` command itself reachable from PATH?

``pip install --user`` (what pip does when it cannot write to the system Python) puts
``smartpm.exe`` in a folder such as ``%APPDATA%\\Python\\Python313\\Scripts`` that is often not on
PATH, so ``smartpm`` is "not recognized" while ``python -m smartpm`` works. ``smartpm doctor``
reports that, and ``smartpm doctor --fix-path`` adds the folder to the user PATH.
"""

from __future__ import annotations

import shutil
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from smartpm.direct.userpath import ensure_user_path, on_path


@dataclass
class SelfPath:
    command_dir: Optional[Path]  # folder holding the smartpm launcher, if found
    on_path: bool  # `smartpm` resolves from this process's PATH
    frozen: bool  # standalone exe (PyInstaller)

    @property
    def problem(self) -> bool:
        """True when the launcher exists but typing `smartpm` would not find it."""
        return self.command_dir is not None and not self.on_path

    def hint(self) -> Optional[str]:
        if not self.problem:
            return None
        if sys.platform == "win32":
            return (f"The smartpm command is in {self.command_dir}, which is not on PATH, so typing "
                    "`smartpm` fails. Fix: python -m smartpm doctor --fix-path (then open a new "
                    "terminal). Meanwhile use: python -m smartpm ...")
        return (f"The smartpm command is in {self.command_dir}, which is not on PATH. Add to your shell "
                f'profile, then open a new terminal: export PATH="{self.command_dir}:$PATH"')

    def as_dict(self) -> dict[str, object]:
        return {"command_dir": str(self.command_dir) if self.command_dir else None,
                "on_path": self.on_path, "frozen": self.frozen, "hint": self.hint()}


def launcher_name() -> str:
    return "smartpm.exe" if sys.platform == "win32" else "smartpm"


def script_dirs() -> list[Path]:
    """Where pip puts console scripts: the interpreter's own folder, then the per-user one."""
    dirs: list[Path] = []
    schemes: list[Optional[str]] = [None]
    try:
        schemes.append(sysconfig.get_preferred_scheme("user"))
    except (AttributeError, KeyError):  # pragma: no cover - Python < 3.10 or odd builds
        pass
    for scheme in schemes:
        try:
            path = sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")
        except KeyError:
            continue
        if path and Path(path) not in dirs:
            dirs.append(Path(path))
    return dirs


def find_self(
    candidates: Optional[list[Path]] = None,
    which: Optional[Callable[[str], Optional[str]]] = None,
    frozen: Optional[bool] = None,
    executable: Optional[str] = None,
) -> SelfPath:
    """Locate the smartpm launcher and whether PATH reaches it."""
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    reachable = (which or shutil.which)("smartpm") is not None
    if frozen:
        folder = Path(executable or sys.executable).parent
        return SelfPath(folder, reachable or on_path(folder), True)
    for folder in (script_dirs() if candidates is None else candidates):
        if (folder / launcher_name()).exists():
            return SelfPath(folder, reachable, False)
    return SelfPath(None, reachable, False)  # e.g. running from a source checkout


def this_window(found: SelfPath) -> dict[str, str]:
    """Commands that put the launcher on PATH in an already open terminal (an open window never
    sees a PATH change; only new ones do)."""
    if not found.problem or found.command_dir is None:
        return {}
    d = str(found.command_dir)
    if sys.platform == "win32":
        return {"cmd": f'set "PATH=%PATH%;{d}"', "PowerShell": f'$env:Path += ";{d}"'}
    return {"bash/zsh": f'export PATH="{d}:$PATH"'}


def fix_path(found: SelfPath) -> str:
    """Put the launcher's folder on the user PATH (Windows); returns what to tell the user."""
    if found.command_dir is None:
        return "Could not find the smartpm launcher; reinstall with: pipx install smartpm"
    if not found.problem:
        return f"The smartpm command is already on PATH ({found.command_dir})."
    return ensure_user_path(found.command_dir) or "Open a new terminal to use the smartpm command."
