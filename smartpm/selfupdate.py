"""``smartpm self-update``: find out how smartpm was installed and upgrade it the same way.

| Installed with              | Upgrade command                                    |
|-----------------------------|----------------------------------------------------|
| winget (standalone exe)     | winget upgrade --id <WINGET_ID> --exact            |
| standalone exe, by hand     | none: download the new exe from the releases page  |
| pipx                        | pipx upgrade smartpm                               |
| pip                         | <python> -m pip install --upgrade smartpm          |
| source checkout (editable)  | none: git pull                                     |

The newest version is read from PyPI (the exe and winget releases use the same version numbers).
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

from smartpm import __version__
from smartpm.versions import compare_versions

PYPI_URL = "https://pypi.org/pypi/smartpm/json"
WINGET_ID = "harshal3019.smartpm"
RELEASES_URL = "https://github.com/harshal3019/CMD_CONSOLE/releases/latest"


@dataclass
class InstallMethod:
    """How this copy of smartpm was installed. ``command`` None = cannot upgrade itself."""

    kind: str  # winget | exe | pipx | pip | source
    command: list[str] | None = None
    hint: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def _winget_dirs() -> list[Path]:
    local = os.environ.get("LOCALAPPDATA")
    roots = [Path(local) / "Microsoft" / "WinGet"] if local else []
    roots += [Path(os.environ.get(v, "")) / "WinGet" for v in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(v)]
    return roots


def _direct_url() -> dict[str, Any] | None:
    try:
        text = metadata.distribution("smartpm").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def detect_install(frozen: bool | None = None, executable: str | None = None, prefix: str | None = None,
                   direct_url: dict[str, Any] | None | bool = False) -> InstallMethod:
    """How smartpm is installed (arguments exist for tests; defaults read the running process)."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    executable = executable or sys.executable
    if frozen:
        exe = Path(executable).resolve()
        if any(str(exe).lower().startswith(str(d).lower()) for d in _winget_dirs()):
            return InstallMethod("winget", ["winget", "upgrade", "--id", WINGET_ID, "--exact",
                                            "--accept-source-agreements", "--accept-package-agreements"])
        return InstallMethod("exe", None, f"Download the new smartpm.exe from {RELEASES_URL} and replace {exe}.")
    info = _direct_url() if direct_url is False else direct_url
    # A directory install (editable or not) is a source checkout; a wheel/sdist file ("archive_info"),
    # even a local one, is a normal pip install.
    if isinstance(info, dict) and "dir_info" in info:
        return InstallMethod("source", None, "This is a source checkout. Update it with: git pull, then pip install -e .",
                             {"url": info.get("url")})
    parts = [p.lower() for p in Path(prefix or sys.prefix).parts]
    if "pipx" in parts and "venvs" in parts:
        return InstallMethod("pipx", ["pipx", "upgrade", "smartpm"])
    return InstallMethod("pip", [executable, "-m", "pip", "install", "--upgrade", "smartpm"])


def latest_version(http: Any) -> str | None:
    """Newest smartpm on PyPI (None = unknown: offline or not published)."""
    res = http.get_json(PYPI_URL)
    if res.ok and isinstance(res.data, dict):
        return (res.data.get("info") or {}).get("version")
    return None


def is_newer(latest: str, current: str = __version__) -> bool:
    return compare_versions(latest, current) > 0
