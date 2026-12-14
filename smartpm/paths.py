"""Filesystem locations used by smartpm."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def data_dir() -> Path:
    """Return (and create) the per-user data directory.

    ``SMARTPM_HOME`` overrides everything (used by tests). On Windows this is
    ``%LOCALAPPDATA%\\smartpm``; elsewhere ``$XDG_DATA_HOME/smartpm``.
    """
    override = os.environ.get("SMARTPM_HOME")
    if override:
        path = Path(override)
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(base) / "smartpm"
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        path = Path(base) / "smartpm"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    """Path of the SQLite state database."""
    return data_dir() / "smartpm.db"
