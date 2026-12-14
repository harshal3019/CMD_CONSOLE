"""OS / privilege detection helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys


def is_admin() -> bool:
    """True if running elevated (Windows) or as root (POSIX)."""
    if sys.platform == "win32":
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return hasattr(os, "geteuid") and os.geteuid() == 0


def powershell_execution_policy() -> str | None:
    """Effective PowerShell execution policy (None if unknown / not Windows)."""
    if sys.platform != "win32":
        return None
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        return None
    try:
        out = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", "Get-ExecutionPolicy"],
            capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None
