"""Disk-usage helpers for ``smartpm clean``."""

from __future__ import annotations

import os
from pathlib import Path


def dir_size(path: str | os.PathLike[str] | None, limit_files: int = 500_000) -> int | None:
    """Total bytes of the files under ``path`` (None if it does not exist or cannot be read)."""
    if not path or not Path(path).exists():
        return None
    total = 0
    count = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            count += 1
                            if count >= limit_files:
                                return total
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def human(size: int | None) -> str:
    if size is None:
        return "unknown"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"
