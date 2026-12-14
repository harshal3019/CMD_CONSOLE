"""On-disk layout of directly installed apps, their manifests and their shims.

::

    <root>/apps/<app>/<version>/...     unpacked files of each installed version
    <root>/apps/<app>/smartpm.json      manifest: source, current version, per-version details
    <root>/bin/<command>(.cmd)          shims for the current version's commands

Windows shims are ``.cmd`` files (``@"%~dp0..\\apps\\fzf\\0.75.0\\fzf.exe" %*``);
POSIX shims are relative symlinks. Every shim names its app, so one app never
overwrites another app's command.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tarfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from smartpm.errors import SmartpmError

MANIFEST = "smartpm.json"
SHIM_MARK = "smartpm-shim app="
#: Only commands this close to the app root get shims (root/, bin/, <dir>/bin/).
MAX_BIN_DEPTH = 3
SKIP_EXE_WORDS = ("unins", "setup", "installer", "crashpad", "update", "elevate", "helper")


@dataclass
class VersionRecord:
    """One installed version of an app."""

    version: str
    tag: str | None
    asset: str
    url: str
    sha256: str
    verified_by: str | None  # "checksums file" | "github digest" | None (unverified, hash recorded)
    bins: list[str] = field(default_factory=list)  # paths relative to the version dir
    installed_at: str = ""


@dataclass
class AppManifest:
    """What smartpm knows about one directly installed app."""

    app: str
    ecosystem: str  # "github" | "url"
    source: str  # owner/repo or the download URL
    current: str | None = None
    versions: dict[str, VersionRecord] = field(default_factory=dict)

    def to_json(self) -> str:
        data = {
            "app": self.app, "ecosystem": self.ecosystem, "source": self.source, "current": self.current,
            "versions": {v: vars(r) for v, r in self.versions.items()},
        }
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, text: str) -> AppManifest:
        d = json.loads(text)
        versions = {v: VersionRecord(**r) for v, r in (d.get("versions") or {}).items()}
        return cls(d["app"], d["ecosystem"], d["source"], d.get("current"), versions)


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----- extraction ------------------------------------------------------------------
def _safe_target(root: Path, member: str) -> Path:
    target = (root / member).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise SmartpmError(f"Archive entry escapes the install folder: {member}", hint="The archive is malformed or malicious; not installed.")
    return target


def extract(archive: Path, dest: Path, command_name: str) -> None:
    """Unpack ``archive`` into ``dest`` (a bare binary is copied as ``command_name``)."""
    dest.mkdir(parents=True, exist_ok=True)
    low = archive.name.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                _safe_target(dest, info.filename)
            zf.extractall(dest)
            for info in zf.infolist():  # keep Unix exec bits stored in the zip
                mode = info.external_attr >> 16
                if mode & 0o111 and not info.is_dir():
                    p = dest / info.filename
                    p.chmod(p.stat().st_mode | 0o755)
    elif low.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar")):
        with tarfile.open(archive) as tf:
            members = []
            for m in tf.getmembers():
                _safe_target(dest, m.name)
                if m.issym() or m.islnk():
                    _safe_target(dest, os.path.join(os.path.dirname(m.name), m.linkname))
                if m.isdev():
                    continue
                members.append(m)
            if sys.version_info >= (3, 12):
                tf.extractall(dest, members=members, filter="tar")
            else:  # paths were validated above
                tf.extractall(dest, members=members)
    elif low.endswith(".msi"):
        raise SmartpmError("MSI assets are unpacked by the backend (msiexec /a), not here.")
    else:
        suffix = ".exe" if low.endswith(".exe") else ""
        target = dest / f"{command_name}{suffix}"
        shutil.copyfile(archive, target)
        target.chmod(target.stat().st_mode | 0o755)
    flatten_single_dir(dest)


def flatten_single_dir(dest: Path) -> None:
    """``fd-v10/fd.exe`` -> ``fd.exe``: lift a lone top-level folder's contents."""
    entries = [e for e in dest.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        for child in list(inner.iterdir()):
            shutil.move(str(child), str(dest / child.name))
        inner.rmdir()


def find_commands(version_dir: Path, windows: bool | None = None) -> list[str]:
    """Executables to expose, as paths relative to ``version_dir``."""
    windows = sys.platform == "win32" if windows is None else windows
    found = []
    for path in sorted(version_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(version_dir)
        depth = len(rel.parts)
        in_bin = "bin" in (p.lower() for p in rel.parts[:-1])
        if not (depth == 1 or (in_bin and depth <= MAX_BIN_DEPTH)):
            continue
        name = path.name.lower()
        if windows:
            if not name.endswith(".exe") or any(w in name for w in SKIP_EXE_WORDS):
                continue
        else:
            if not os.access(path, os.X_OK) or path.suffix.lower() in (".so", ".dylib", ".dll", ".txt", ".md", ".sh"):
                continue
            if not _is_native_binary(path):
                continue
        found.append(rel.as_posix())
    # Prefer commands at the root / in bin over deeper ones with the same name.
    seen: dict[str, str] = {}
    for rel in sorted(found, key=lambda r: (r.count("/"), r)):
        seen.setdefault(command_of(rel), rel)
    return sorted(seen.values())


def _is_native_binary(path: Path) -> bool:
    try:
        head = path.read_bytes()[:4]
    except OSError:
        return False
    return head.startswith(b"\x7fELF") or head in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xcf") or head.startswith(b"#!")


def command_of(rel: str) -> str:
    """``bin/gh.exe`` -> ``gh``."""
    name = rel.rsplit("/", 1)[-1]
    return name[:-4] if name.lower().endswith(".exe") else name


# ----- the store --------------------------------------------------------------------
class AppStore:
    """Apps, versions and shims under one root (``<data_dir>``)."""

    def __init__(self, root: Path, windows: bool | None = None) -> None:
        self.root = root
        self.apps = root / "apps"
        self.bin = root / "bin"
        self.windows = sys.platform == "win32" if windows is None else windows

    # manifests
    def manifest_path(self, app: str) -> Path:
        return self.apps / app / MANIFEST

    def load(self, app: str) -> AppManifest | None:
        p = self.manifest_path(app)
        if not p.is_file():
            return None
        try:
            return AppManifest.from_json(p.read_text(encoding="utf-8"))
        except (ValueError, KeyError, TypeError):
            return None

    def save(self, m: AppManifest) -> None:
        p = self.manifest_path(m.app)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(m.to_json(), encoding="utf-8")
        tmp.replace(p)

    def all(self) -> list[AppManifest]:
        if not self.apps.is_dir():
            return []
        out = [self.load(d.name) for d in sorted(self.apps.iterdir()) if d.is_dir()]
        return [m for m in out if m is not None]

    def find(self, ecosystem: str, key: str) -> AppManifest | None:
        """Manifest by source (owner/repo or URL) or app name, within one ecosystem."""
        low = key.lower()
        for m in self.all():
            if m.ecosystem == ecosystem and (m.source.lower() == low or m.app.lower() == low):
                return m
        return None

    def version_dir(self, app: str, version: str) -> Path:
        return self.apps / app / version

    def staging_dir(self, app: str, version: str) -> Path:
        return self.apps / app / f".{version}.partial"

    # shims
    def shim_path(self, command: str) -> Path:
        return self.bin / (f"{command}.cmd" if self.windows else command)

    def shim_owner(self, command: str) -> str | None:
        """App owning an existing shim (None if no shim)."""
        p = self.shim_path(command)
        if self.windows:
            if not p.is_file():
                return None
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if SHIM_MARK in line:
                    return line.split(SHIM_MARK, 1)[1].strip()
            return "?"
        if p.is_symlink():
            parts = Path(os.readlink(p)).parts
            return parts[parts.index("apps") + 1] if "apps" in parts else "?"
        return "?" if p.exists() else None

    def write_shims(self, m: AppManifest) -> tuple[list[str], list[str]]:
        """Point shims at the current version. Returns (created, skipped-because-owned-elsewhere)."""
        self.bin.mkdir(parents=True, exist_ok=True)
        self.remove_shims(m.app)
        if m.current is None:
            return [], []
        rec = m.versions[m.current]
        created, skipped = [], []
        for rel in rec.bins:
            cmd = command_of(rel)
            owner = self.shim_owner(cmd)
            if owner not in (None, m.app):
                skipped.append(f"{cmd} (owned by {owner})")
                continue
            target = Path("..") / "apps" / m.app / m.current / rel
            shim = self.shim_path(cmd)
            if self.windows:
                win_target = str(target).replace("/", "\\")
                shim.write_text(f"@rem {SHIM_MARK}{m.app}\r\n@\"%~dp0{win_target}\" %*\r\n", encoding="utf-8")
            else:
                if shim.is_symlink() or shim.exists():
                    shim.unlink()
                os.symlink(target, shim)
            created.append(cmd)
        return created, skipped

    def remove_shims(self, app: str) -> list[str]:
        """Delete every shim owned by ``app``."""
        removed = []
        if not self.bin.is_dir():
            return removed
        for p in list(self.bin.iterdir()):
            cmd = p.name[:-4] if p.name.lower().endswith(".cmd") else p.name
            if self.shim_owner(cmd) == app:
                p.unlink()
                removed.append(cmd)
        return removed

    def remove_app(self, app: str) -> None:
        """Remove all versions, the manifest and the shims of ``app``."""
        self.remove_shims(app)
        target = self.apps / app
        if target.exists():
            _rmtree(target)

    def remove_version(self, app: str, version: str) -> None:
        d = self.version_dir(app, version)
        if d.exists():
            _rmtree(d)


def _rmtree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force_remove)
    else:
        shutil.rmtree(path, onerror=_force_remove)


def _force_remove(func, path, _exc) -> None:  # noqa: ANN001 - shutil callback
    """Clear read-only bits (common in Windows archives) and retry."""
    os.chmod(path, stat.S_IWRITE)
    func(path)
