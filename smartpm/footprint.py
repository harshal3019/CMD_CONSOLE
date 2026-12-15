"""Install footprint: what an installer really changed on this computer, and what an uninstall left.

Before an app install smartpm takes a snapshot, after it another one; the difference is the
footprint, saved per package:

- startup items (Run registry keys, Startup folders; autostart / LaunchAgents elsewhere)
- services (Windows services; systemd units / LaunchDaemons elsewhere)
- scheduled tasks (Task Scheduler; /etc/cron.d)
- network ports that started listening
- new folders (Program Files, ProgramData, AppData, your profile; /opt, ~/.local/share ...), with size
- "Apps & features" entries and PATH entries (Windows)
- disk space used

Anything else that changed on the computer during the install is included too, so the output says
"during the install". After an uninstall, each recorded item that still exists is a leftover;
``smartpm footprint <ref> --clean`` removes the ones that can be removed safely (asks first).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from smartpm.paths import data_dir
from smartpm.runner import Runner

CATEGORIES = ("startup", "services", "tasks", "ports", "folders", "programs", "path")
LABELS = {"startup": "startup item", "services": "service", "tasks": "scheduled task", "ports": "listening port",
          "folders": "folder", "programs": "Apps & features entry", "path": "PATH entry"}
RUN_KEYS = (r"Software\Microsoft\Windows\CurrentVersion\Run", r"Software\Microsoft\Windows\CurrentVersion\RunOnce",
            r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run")
UNINSTALL_KEYS = (r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                  r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")

Snapshot = dict[str, dict[str, str]]


def windows() -> bool:
    return sys.platform == "win32"


# ----- where things live ----------------------------------------------------------
def folder_roots() -> list[Path]:
    """Folders whose direct children are watched for new install folders."""
    if windows():
        env = os.environ
        names = [env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("ProgramData"), env.get("LOCALAPPDATA"),
                 os.path.join(env["LOCALAPPDATA"], "Programs") if env.get("LOCALAPPDATA") else None,
                 env.get("APPDATA"), env.get("USERPROFILE")]
    else:
        home = str(Path.home())
        names = ["/opt", "/Applications", os.path.join(home, "Applications"), os.path.join(home, ".local", "share"),
                 os.path.join(home, ".config"), home]
    out, seen = [], set()
    for n in names:
        if n and os.path.isdir(n) and os.path.normcase(n) not in seen:
            seen.add(os.path.normcase(n))
            out.append(Path(n))
    return out


def _startup_dirs() -> list[Path]:
    if windows():
        dirs = [os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup"),
                os.path.join(os.environ.get("ProgramData", ""), r"Microsoft\Windows\Start Menu\Programs\StartUp")]
    else:
        home = Path.home()
        dirs = [str(home / ".config" / "autostart"), "/etc/xdg/autostart", str(home / "Library" / "LaunchAgents"),
                "/Library/LaunchAgents"]
    return [Path(d) for d in dirs if d and os.path.isdir(d)]


def _service_dirs() -> list[Path]:
    dirs = ["/etc/systemd/system", "/lib/systemd/system", "/usr/lib/systemd/system",
            str(Path.home() / ".config" / "systemd" / "user"), "/Library/LaunchDaemons"]
    return [Path(d) for d in dirs if os.path.isdir(d)]


def _files(dirs: list[Path]) -> dict[str, str]:
    out = {}
    for d in dirs:
        try:
            for entry in os.scandir(d):
                if entry.is_file():
                    out[f"file:{entry.path}"] = entry.name
        except OSError:
            continue
    return out


# ----- collectors (each returns {key: description}) ----------------------------------
def _reg_values(hive_name: str, subkey: str) -> dict[str, str]:
    import winreg

    hive = getattr(winreg, hive_name)
    out = {}
    try:
        with winreg.OpenKey(hive, subkey) as key:
            i = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                out[f"reg:{hive_name}\\{subkey}\\{name}"] = str(value)[:300]
                i += 1
    except OSError:
        pass
    return out


def startup() -> dict[str, str]:
    out = _files(_startup_dirs())
    if windows():
        for hive in ("HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE"):
            for sub in RUN_KEYS:
                out.update(_reg_values(hive, sub))
    return out


def services() -> dict[str, str]:
    if not windows():
        return _files(_service_dirs())
    import psutil

    out = {}
    try:
        for svc in psutil.win_service_iter():
            out[svc.name()] = svc.display_name()
    except Exception:
        pass
    return out


def tasks(runner: Runner) -> dict[str, str]:
    if not windows():
        return _files([Path("/etc/cron.d")] if os.path.isdir("/etc/cron.d") else [])
    res = runner.run("schtasks", ["/query", "/fo", "csv", "/nh"], timeout=120)
    out = {}
    for line in res.stdout.splitlines():
        m = re.match(r'^"([^"]+)"', line.strip())
        if m and m.group(1).startswith("\\"):
            out[m.group(1)] = ""
    return out


def ports() -> dict[str, str]:
    import socket

    import psutil

    out = {}
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception:
        return out
    for c in conns:
        if c.status != psutil.CONN_LISTEN or c.type != socket.SOCK_STREAM or not c.laddr:
            continue
        proc = ""
        if c.pid:
            try:
                proc = psutil.Process(c.pid).name()
            except Exception:
                proc = f"pid {c.pid}"
        out[f"TCP {c.laddr.port}"] = proc
    return out


def folders() -> dict[str, str]:
    out = {}
    for root in folder_roots():
        try:
            for entry in os.scandir(root):
                if entry.is_dir(follow_symlinks=False):
                    out[entry.path] = ""
        except OSError:
            continue
    return out


def programs() -> dict[str, str]:
    if not windows():
        return {}
    import winreg

    out = {}
    for hive_name in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
        hive = getattr(winreg, hive_name)
        for sub in UNINSTALL_KEYS:
            try:
                with winreg.OpenKey(hive, sub) as key:
                    i = 0
                    while True:
                        try:
                            child = winreg.EnumKey(key, i)
                        except OSError:
                            break
                        i += 1
                        name = child
                        try:
                            with winreg.OpenKey(key, child) as ck:
                                name = str(winreg.QueryValueEx(ck, "DisplayName")[0])
                        except OSError:
                            pass
                        out[f"{hive_name}\\{sub}\\{child}"] = name
            except OSError:
                continue
    return out


def path_entries() -> dict[str, str]:
    if not windows():
        return {}
    import winreg

    out = {}
    for hive_name, sub in (("HKEY_CURRENT_USER", "Environment"),
                           ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(getattr(winreg, hive_name), sub) as key:
                value = str(winreg.QueryValueEx(key, "Path")[0])
        except OSError:
            continue
        for part in value.split(";"):
            if part.strip():
                out[part.strip()] = "user" if hive_name == "HKEY_CURRENT_USER" else "machine"
    return out


def free_bytes() -> int | None:
    try:
        anchor = Path(os.environ.get("SystemDrive", "C:") + "\\") if windows() else Path("/")
        return shutil.disk_usage(anchor).free
    except OSError:
        return None


def collect(runner: Runner | None = None) -> dict[str, Any]:
    """A snapshot of everything watched (a few seconds)."""
    runner = runner or Runner()
    jobs: dict[str, Callable[[], dict[str, str]]] = {
        "startup": startup, "services": services, "tasks": lambda: tasks(runner), "ports": ports,
        "folders": folders, "programs": programs, "path": path_entries}
    snap: dict[str, Any] = {}
    for name, job in jobs.items():
        try:
            snap[name] = job()
        except Exception:
            snap[name] = None  # unknown: never reported as added or left over
    snap["free"] = free_bytes()
    return snap


# ----- details for new items ------------------------------------------------------
def folder_size(path: str, max_files: int = 200_000, max_seconds: float = 10.0) -> tuple[int, bool]:
    """(bytes, complete): stops early on very large folders."""
    total, count, start = 0, 0, time.monotonic()
    for dirpath, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
            count += 1
            if count >= max_files or time.monotonic() - start > max_seconds:
                return total, False
    return total, True


def service_detail(name: str) -> str:
    if not windows():
        return ""
    try:
        import psutil

        info = psutil.win_service_get(name).as_dict()
        return f"{info.get('display_name') or name}, start: {info.get('start_type')}, {info.get('status')}"
    except Exception:
        return ""


def human(n: int | None) -> str:
    if n is None:
        return "?"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size) < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def diff(before: dict[str, Any], after: dict[str, Any], detail: bool = True) -> dict[str, Any]:
    """What appeared between two snapshots; folders get their size, services their start type."""
    out: dict[str, Any] = {}
    for cat in CATEGORIES:
        b, a = before.get(cat), after.get(cat)
        if b is None or a is None:
            continue
        items = []
        for key in sorted(set(a) - set(b)):
            info = a[key]
            item: dict[str, Any] = {"key": key, "info": info}
            if detail and cat == "folders":
                size, complete = folder_size(key)
                item["size"] = size
                item["info"] = human(size) + ("" if complete else "+")
            elif detail and cat == "services":
                item["info"] = service_detail(key) or info
            items.append(item)
        if items:
            out[cat] = items
    fb, fa = before.get("free"), after.get("free")
    out["disk_used"] = (fb - fa) if fb is not None and fa is not None and fb > fa else 0
    return out


def counts(fp: dict[str, Any]) -> dict[str, int]:
    return {cat: len(fp.get(cat) or []) for cat in CATEGORIES if fp.get(cat)}


def summary(fp: dict[str, Any]) -> str:
    """One line: "1 service, 2 startup items, port TCP 5939, 1 folder (312.4 MB)"."""
    parts = []
    for cat in ("services", "startup", "tasks", "ports", "folders", "programs", "path"):
        items = fp.get(cat) or []
        if not items:
            continue
        if cat == "ports":
            parts.append("listening on " + ", ".join(i["key"] for i in items[:3]) + (" ..." if len(items) > 3 else ""))
            continue
        label = LABELS[cat] + ("" if len(items) == 1 else "s")
        text = f"{len(items)} {label}"
        if cat == "folders":
            text += f" ({human(sum(i.get('size') or 0 for i in items))})"
        parts.append(text)
    used = fp.get("disk_used") or 0
    if used >= 10 * 1024 * 1024:
        parts.append(f"about {human(used)} of disk")
    return ", ".join(parts) if parts else "no startup items, services, tasks, ports or new folders"


# ----- records ---------------------------------------------------------------------
def _dir() -> Path:
    return data_dir() / "footprints"


def _file(ref: str) -> Path:
    return _dir() / (re.sub(r"[^A-Za-z0-9._-]+", "_", ref) + ".json")


def save(ref: str, history_id: int | None, fp: dict[str, Any]) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    rec = {"ref": ref, "history_id": history_id, "installed": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
           "footprint": fp, "uninstalled": None, "leftovers": None}
    _file(ref).write_text(json.dumps(rec, indent=2), encoding="utf-8")


def load(ref: str) -> dict[str, Any] | None:
    try:
        return json.loads(_file(ref).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def update(rec: dict[str, Any]) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    _file(rec["ref"]).write_text(json.dumps(rec, indent=2), encoding="utf-8")


def all_records() -> list[dict[str, Any]]:
    out = []
    if _dir().is_dir():
        for f in sorted(_dir().glob("*.json")):
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
    return out


# ----- leftovers and cleaning --------------------------------------------------------
def exists(cat: str, key: str, runner: Runner | None = None) -> bool | None:
    """Is a recorded item still there? None = cannot tell."""
    try:
        if key.startswith("file:"):
            return os.path.exists(key[5:])
        if cat == "folders":
            return os.path.isdir(key)
        if cat == "startup" and key.startswith("reg:"):
            import winreg

            hive_name, rest = key[4:].split("\\", 1)
            sub, value = rest.rsplit("\\", 1)
            try:
                with winreg.OpenKey(getattr(winreg, hive_name), sub) as k:
                    winreg.QueryValueEx(k, value)
                return True
            except FileNotFoundError:
                return False
        if cat == "services" and windows():
            import psutil

            try:
                psutil.win_service_get(key)
                return True
            except psutil.NoSuchProcess:
                return False
        if cat == "tasks" and windows():
            return (runner or Runner()).run("schtasks", ["/query", "/tn", key], timeout=60).ok
        if cat == "programs" and windows():
            import winreg

            hive_name, sub = key.split("\\", 1)
            try:
                winreg.OpenKey(getattr(winreg, hive_name), sub).Close()
                return True
            except FileNotFoundError:
                return False
        if cat == "path":
            return key in path_entries()
    except Exception:
        return None
    return None


def leftovers(fp: dict[str, Any], runner: Runner | None = None) -> list[dict[str, Any]]:
    """Recorded items (except ports) that still exist."""
    out = []
    for cat in CATEGORIES:
        if cat == "ports":
            continue
        for item in fp.get(cat) or []:
            if exists(cat, item["key"], runner):
                out.append({"category": cat, **item})
    return out


def _safe_folder(path: str) -> str | None:
    """Why this folder must not be removed, or None when it may be."""
    p = Path(path)
    if not p.is_absolute() or p.parent == p:
        return "not a full folder path"
    roots = {os.path.normcase(str(r)) for r in folder_roots()}
    if os.path.normcase(str(p)) in roots:
        return "a top-level system folder"
    if os.path.normcase(str(p.parent)) not in roots:
        return "not directly inside a watched install folder"
    if os.path.normcase(str(p)) == os.path.normcase(str(data_dir())):
        return "smartpm's own data folder"
    return None


def removable(item: dict[str, Any]) -> str | None:
    """None when smartpm can remove the leftover, else what to do instead."""
    cat, key = item["category"], item["key"]
    if cat == "folders":
        why = _safe_folder(key)
        return f"not removed: {why}" if why else None
    if cat == "startup":
        return None
    if cat == "services":
        return None if windows() else "remove it with: sudo systemctl disable --now <unit>, then delete the file"
    if cat == "tasks":
        return None
    if cat == "programs":
        return "the app is still registered: run its uninstaller from Settings > Apps"
    if cat == "path":
        return None if item.get("info") == "user" else "machine PATH: remove it in System Properties > Environment Variables"
    return "cannot be removed"


def remove(item: dict[str, Any], runner: Runner | None = None) -> tuple[bool, str]:
    """Remove one leftover; (ok, message)."""
    runner = runner or Runner()
    cat, key = item["category"], item["key"]
    why = removable(item)
    if why:
        return False, why
    try:
        if key.startswith("file:"):
            os.remove(key[5:])
            return True, "deleted"
        if cat == "folders":
            shutil.rmtree(key)
            return True, "deleted"
        if cat == "startup":
            import winreg

            hive_name, rest = key[4:].split("\\", 1)
            sub, value = rest.rsplit("\\", 1)
            with winreg.OpenKey(getattr(winreg, hive_name), sub, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, value)
            return True, "removed from startup"
        if cat == "services":
            runner.run("sc.exe", ["stop", key], timeout=120)
            res = runner.run("sc.exe", ["delete", key], timeout=120)
            return (True, "service deleted") if res.ok else (False, (res.output.splitlines() or ["failed"])[-1]
                                                             + " (needs an admin terminal)")
        if cat == "tasks":
            res = runner.run("schtasks", ["/delete", "/tn", key, "/f"], timeout=120)
            return (True, "task deleted") if res.ok else (False, (res.output.splitlines() or ["failed"])[-1])
        if cat == "path":
            from smartpm.direct import userpath

            if os.environ.get("SMARTPM_NO_PATH_UPDATE"):
                return False, "PATH changes are turned off (SMARTPM_NO_PATH_UPDATE)"

            current = userpath._read_user_path()
            if current is None:
                return False, "could not read the user PATH"
            kept = [p for p in current.split(";") if p.strip() and p.strip() != key]
            return (True, "removed from your PATH") if userpath._write_user_path(";".join(kept)) else \
                (False, "could not write the user PATH")
    except PermissionError:
        return False, "access denied (needs an admin terminal)"
    except OSError as exc:
        return False, str(exc)
    return False, "cannot be removed"
