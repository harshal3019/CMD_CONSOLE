"""What this machine is and what is using it: system totals, and CPU/RAM per installed package.

Used by ``smartpm report`` (sent to the central dashboard) and ``smartpm usage``.

Process -> package attribution is best effort and works from the program's file path:

* Windows: the "Installed apps" registry entries (``InstallLocation`` / ``DisplayIcon``), which is
  what winget, Chocolatey and installers write; Scoop's ``apps\\<name>``; Store apps under
  ``WindowsApps``; smartpm's own GitHub/URL installs.
* macOS: the ``.app`` bundle, Homebrew's ``Cellar/<formula>``.
* Linux: ``dpkg -S`` / ``rpm -qf`` / ``pacman -Qqo`` for the busiest programs, in one call.
* Anything else: the folder under ``Program Files`` / ``/opt``; otherwise the process name.
"""

from __future__ import annotations

import getpass
import os
import platform
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

MB = 1024 * 1024


@dataclass
class Proc:
    pid: int
    name: str
    exe: str
    cpu: float  # percent of the whole machine (all cores = 100)
    rss: int  # bytes


@dataclass
class Owner:
    label: str
    source: str  # "registry", "scoop", "msstore", "smartpm", "brew", "app", "dpkg", "rpm", "pacman", "folder", "process"


@dataclass
class Usage:
    label: str
    source: str
    cpu: float = 0.0
    rss: int = 0
    processes: int = 0
    names: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {"package": self.label, "source": self.source, "cpu": round(self.cpu, 1),
                "ram_mb": round(self.rss / MB, 1), "processes": self.processes,
                "programs": sorted(self.names)[:6]}


def _norm(path: str) -> str:
    p = path.replace("\\", "/").rstrip("/")
    return p.lower() if sys.platform == "win32" else p


# ---------------------------------------------------------------------------------------------
# System totals
# ---------------------------------------------------------------------------------------------

def local_ips() -> list[str]:
    """IPv4 addresses of this machine's network adapters (no loopback, no link-local)."""
    import psutil

    ips = []
    for addrs in psutil.net_if_addrs().values():
        for a in addrs:
            if a.family == socket.AF_INET and not a.address.startswith(("127.", "169.254.")):
                ips.append(a.address)
    return sorted(set(ips))


def system_info(cpu_interval: float = 0.5) -> dict[str, Any]:
    import psutil

    vm = psutil.virtual_memory()
    disks = []
    for part in psutil.disk_partitions(all=False):
        if sys.platform == "win32" and "cdrom" in part.opts:
            continue
        if part.fstype in ("squashfs", "tmpfs", "devtmpfs", "overlay") or part.mountpoint.startswith(("/snap", "/boot/efi")):
            continue
        try:
            du = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        disks.append({"mount": part.mountpoint, "total_gb": round(du.total / 1024**3, 1),
                      "used_gb": round(du.used / 1024**3, 1), "percent": du.percent})
    try:
        user = getpass.getuser()
    except Exception:  # no login name (some containers)
        user = ""
    return {
        "hostname": socket.gethostname(), "user": user, "ips": local_ips(),
        "os": platform.platform(), "cpu_model": platform.processor() or platform.machine(),
        "cpu_count": psutil.cpu_count() or 1, "cpu_percent": psutil.cpu_percent(interval=cpu_interval),
        "ram_total_mb": round(vm.total / MB), "ram_used_mb": round((vm.total - vm.available) / MB),
        "ram_percent": vm.percent, "disks": disks,
        "boot_time": int(psutil.boot_time()),
    }


def processes(sample: float = 1.0) -> list[Proc]:
    """Running processes with CPU (sampled over ``sample`` seconds) and memory."""
    import psutil

    cores = psutil.cpu_count() or 1
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(None)  # first call primes the counter
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    time.sleep(sample)
    out = []
    for p in procs:
        try:
            with p.oneshot():
                cpu = p.cpu_percent(None) / cores
                rss = p.memory_info().rss
                try:
                    exe = p.exe() or ""
                except (psutil.AccessDenied, OSError):
                    exe = ""
                name = p.info.get("name") or ""
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
        if p.pid == 0 or name in ("System Idle Process", "Idle"):
            continue
        out.append(Proc(p.pid, name, exe, cpu, rss))
    return out


# ---------------------------------------------------------------------------------------------
# Which package owns a program
# ---------------------------------------------------------------------------------------------

class Locator:
    """Maps a program path to the package that installed it."""

    def __init__(self, roots: Iterable[tuple[str, str, str]] = (),
                 query: Callable[[list[str]], dict[str, Owner]] | None = None) -> None:
        # (folder, label, source); the longest matching folder wins
        self.roots = sorted(((_norm(f), lbl, src) for f, lbl, src in roots if f), key=lambda r: -len(r[0]))
        self.query = query  # Linux: ask the distro package manager about many paths at once
        self.known: dict[str, Owner] = {}

    def prepare(self, exes: list[str]) -> None:
        if self.query:
            todo = [e for e in exes if e and e not in self.known]
            if todo:
                self.known.update(self.query(todo))

    def owner(self, proc: Proc) -> Owner:
        exe = proc.exe
        if exe in self.known:
            return self.known[exe]
        n = _norm(exe)
        if n:
            for folder, label, source in self.roots:
                if n == folder or n.startswith(folder + "/"):
                    return Owner(label, source)
            guess = _path_guess(exe)
            if guess:
                return guess
        return Owner(_proc_label(proc.name), "process")


def _proc_label(name: str) -> str:
    return re.sub(r"\.exe$", "", name, flags=re.I) or "unknown"


_PROGRAM_DIRS = re.compile(r"^(?:[a-z]:/program files(?: \(x86\))?|/opt|/usr/local/opt)/([^/]+)/", re.I)


def _path_guess(exe: str) -> Owner | None:
    p = exe.replace("\\", "/")
    m = re.search(r"/WindowsApps/([^/_]+)_", p, re.I)
    if m:
        return Owner(m.group(1), "msstore")
    m = re.search(r"/scoop/apps/([^/]+)/", p, re.I)
    if m:
        return Owner(m.group(1), "scoop")
    m = re.search(r"/Cellar/([^/]+)/", p)
    if m:
        return Owner(m.group(1), "brew")
    m = re.search(r"/([^/]+)\.app/Contents/", p)
    if m:
        return Owner(m.group(1), "app")
    m = _PROGRAM_DIRS.match(p)
    if m:
        return Owner(m.group(1), "folder")
    return None


def windows_roots() -> list[tuple[str, str, str]]:
    """Install folders of the apps in "Installed apps" (HKLM, HKLM 32-bit, HKCU)."""
    import winreg

    roots = []
    keys = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall")]
    for hive, path in keys:
        try:
            root = winreg.OpenKey(hive, path)
        except OSError:
            continue
        with root:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, sub) as k:
                        def val(name: str) -> str:
                            try:
                                v = winreg.QueryValueEx(k, name)[0]
                                return v if isinstance(v, str) else ""
                            except OSError:
                                return ""
                        label = val("DisplayName")
                        if not label:
                            continue
                        folder = val("InstallLocation").strip().strip('"')
                        if not folder:
                            icon = val("DisplayIcon").strip().strip('"').split(",")[0]
                            if icon.lower().endswith(".exe"):
                                folder = str(Path(icon).parent)
                        # a whole drive or a shared parent would claim everything under it
                        if folder and len(Path(folder).parts) >= 3:
                            roots.append((folder, label, "registry"))
                except OSError:
                    continue
    return roots


def linux_query(exes: list[str]) -> dict[str, Owner]:
    """Ask dpkg / rpm / pacman which package owns each path (one call each)."""
    import shutil

    out: dict[str, Owner] = {}
    if shutil.which("dpkg"):
        wanted = set(exes)
        r = _run(["dpkg", "-S", *exes])
        for line in r.splitlines():  # "coreutils: /usr/bin/ls"; errors name no wanted path
            if ": " in line:
                pkg, path = line.rsplit(": ", 1)
                if path.strip() in wanted:
                    out[path.strip()] = Owner(pkg.split(":")[0].split(",")[0].strip(), "dpkg")
    elif shutil.which("rpm"):
        for exe in exes:
            name = _run(["rpm", "-qf", "--qf", "%{NAME}\n", exe]).strip()
            if name and "not owned" not in name:
                out[exe] = Owner(name.splitlines()[0], "rpm")
    elif shutil.which("pacman"):
        for exe in exes:
            name = _run(["pacman", "-Qqo", exe]).strip()
            if name and "error" not in name:
                out[exe] = Owner(name.splitlines()[0], "pacman")
    return out


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20, errors="replace").stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def default_locator() -> Locator:
    from smartpm.paths import data_dir

    roots: list[tuple[str, str, str]] = []
    apps = data_dir() / "apps"
    if apps.is_dir():
        roots += [(str(d), d.name, "smartpm") for d in apps.iterdir() if d.is_dir()]
    if sys.platform == "win32":
        try:
            roots += windows_roots()
        except Exception:  # registry access can fail under odd policies; fall back to path guesses
            pass
        return Locator(roots)
    if sys.platform.startswith("linux"):
        return Locator(roots, query=linux_query)
    return Locator(roots)


# ---------------------------------------------------------------------------------------------
# Putting it together
# ---------------------------------------------------------------------------------------------

def by_package(procs: list[Proc], locator: Locator, top: int = 25) -> list[dict[str, Any]]:
    """CPU and RAM summed per package, busiest first (CPU, then RAM)."""
    busy = sorted(procs, key=lambda p: (p.cpu, p.rss), reverse=True)
    locator.prepare(sorted({p.exe for p in busy[:60] if p.exe}))
    groups: dict[tuple[str, str], Usage] = {}
    for p in procs:
        o = locator.owner(p)
        u = groups.setdefault((o.label.lower(), o.source if o.source == "process" else "pkg"), Usage(o.label, o.source))
        u.cpu += p.cpu
        u.rss += p.rss
        u.processes += 1
        u.names.add(p.name)
    ranked = sorted(groups.values(), key=lambda u: (round(u.cpu, 1), u.rss), reverse=True)
    return [u.to_dict() for u in ranked[:top]]


def snapshot(sample: float = 1.0, top: int = 25) -> dict[str, Any]:
    """System totals plus the busiest packages. Takes about ``sample`` + 0.5 seconds."""
    info = system_info()
    procs = processes(sample)
    info["process_count"] = len(procs)
    info["packages"] = by_package(procs, default_locator(), top)
    info["taken_at"] = int(time.time())
    return info


def os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USERNAME") or os.environ.get("USER") or ""
