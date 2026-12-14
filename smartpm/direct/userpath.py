"""Putting smartpm's shim folder on the user's PATH.

Windows: appended to the *user* Path in ``HKCU\\Environment`` (no admin), then
other programs are told the environment changed. New terminals see it; the
current one does not, which the caller tells the user.

Linux/macOS: shells are configured by dotfiles smartpm does not edit; the
caller prints the line to add instead.

``SMARTPM_NO_PATH_UPDATE=1`` disables the change (CI, locked-down machines,
tests).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expandvars(p.strip().strip('"')))) if p.strip() else ""


def on_path(directory: Path, path_value: str | None = None) -> bool:
    """True if ``directory`` is in a PATH string (default: this process's PATH)."""
    value = os.environ.get("PATH", "") if path_value is None else path_value
    target = _norm(str(directory))
    return any(_norm(p) == target for p in value.split(os.pathsep))


def ensure_user_path(directory: Path) -> str | None:
    """Make sure ``directory`` will be on PATH; return a note for the user, or None if nothing to say."""
    if os.environ.get("SMARTPM_NO_PATH_UPDATE"):
        if on_path(directory):
            return None
        return f"Add {directory} to PATH to run the installed commands (automatic PATH update is disabled)."
    if sys.platform != "win32":
        if on_path(directory):
            return None
        return f'Add this to your shell profile, then open a new terminal: export PATH="{directory}:$PATH"'
    current = _read_user_path()
    if current is not None and on_path(directory, current):
        return None if on_path(directory) else "Open a new terminal to use the installed commands (PATH is already set)."
    if current is None:
        return f"Could not read your user PATH. Add {directory} to it manually."
    new_value = f"{current.rstrip(';')};{directory}" if current.strip() else str(directory)
    if not _write_user_path(new_value):
        return f"Could not update your user PATH. Add {directory} to it manually."
    _broadcast_environment_change()
    return f"Added {directory} to your user PATH. Open a new terminal to use the installed commands."


def _read_user_path() -> str | None:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            try:
                value, _ = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                return ""
            return str(value)
    except OSError:
        return None


def _write_user_path(value: str) -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
            # REG_EXPAND_SZ keeps entries such as %USERPROFILE%\bin working.
            winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, value)
        return True
    except OSError:
        return False


def _broadcast_environment_change() -> None:
    """WM_SETTINGCHANGE("Environment"), so Explorer-launched terminals pick up the new PATH."""
    try:
        import ctypes

        HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x001A, 0x0002
        result = ctypes.c_ulong()
        ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 2000, ctypes.byref(result)
        )
    except (OSError, AttributeError):
        pass
