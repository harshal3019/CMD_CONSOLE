"""Machine and package-manager status, shared by ``smartpm doctor`` and the dashboard."""

from __future__ import annotations

import platform
from typing import TYPE_CHECKING, Any

from smartpm import __version__
from smartpm.paths import data_dir
from smartpm.platform import is_admin, powershell_execution_policy

if TYPE_CHECKING:
    from smartpm.engine import Engine


def environment() -> dict[str, Any]:
    return {
        "smartpm": __version__, "python": platform.python_version(), "os": platform.platform(),
        "admin": is_admin(), "execution_policy": powershell_execution_policy(), "data_dir": str(data_dir()),
        "license": license_key(),
    }


def license_key() -> str | None:
    """This machine's smartpm license key (``smartpm.licp``), without creating one."""
    from smartpm import licensefile

    try:
        lic = licensefile.read()
    except (ValueError, OSError):
        return None
    return lic.key if lic else None


def backend_rows(engine: Engine) -> list[dict[str, Any]]:
    """One row per package manager: supported here, available, version, how to install it."""
    from smartpm import bootstrap

    rows = []
    for b in engine.registry.all():
        supported = b.supported_platform()
        avail = supported and b.available()
        stale_path = avail and not b.on_path()
        hint = None if avail or not supported else b.install_hint
        if stale_path:
            hint = f"Found at {b.tool_command()} but not on PATH. Open a new terminal (smartpm works meanwhile)."
        rows.append({
            "ecosystem": b.name, "display": b.display, "kind": b.kind,
            "supported": supported, "available": avail, "on_path": (not stale_path) if avail else None,
            "version": b.tool_version() if avail else None,
            "hint": hint,
            # One command that installs what this manager needs (Node.js for npm...), when smartpm can.
            "smartpm_fix": None,
        })
        if supported and not avail:
            boot = bootstrap.plan_for(engine, b.name)
            if boot is not None and boot.automatic:
                rows[-1]["smartpm_fix"] = "smartpm install " + " ".join(boot.refs)
    return rows
