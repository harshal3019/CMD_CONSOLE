"""PyPI backend: installs with ``uv pip`` when available, else ``python -m pip``.

Registry data (info, versions, facts) comes from the PyPI JSON API, which also
reports known vulnerabilities per release.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from smartpm import accel
from smartpm.backends.base import Backend
from smartpm.models import (
    InstalledPackage,
    CacheInfo,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.disk import dir_size
from smartpm.paths import data_dir
from smartpm.runner import RunResult

PYPI_URL = "https://pypi.org/pypi/{name}/json"


def normalize(name: str) -> str:
    """PEP 503 normalised project name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pip_list(text: str) -> list[dict]:
    """Parse ``pip list --format json`` (tolerates warnings before the JSON)."""
    start = text.find("[")
    if start < 0:
        return []
    try:
        data = json.loads(text[start:])
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


#: Trove classifier tail -> SPDX id, for packages that state their license only as a classifier.
CLASSIFIER_SPDX = {
    "MIT License": "MIT", "BSD License": "BSD-3-Clause", "Apache Software License": "Apache-2.0", "ISC License (ISCL)": "ISC",
    "GNU General Public License v2 (GPLv2)": "GPL-2.0", "GNU General Public License v3 (GPLv3)": "GPL-3.0",
    "GNU General Public License v2 or later (GPLv2+)": "GPL-2.0-or-later", "GNU General Public License v3 or later (GPLv3+)": "GPL-3.0-or-later",
    "GNU Lesser General Public License v2 (LGPLv2)": "LGPL-2.0", "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0",
    "GNU Lesser General Public License v2 or later (LGPLv2+)": "LGPL-2.0-or-later",
    "GNU Lesser General Public License v3 or later (LGPLv3+)": "LGPL-3.0-or-later",
    "GNU Affero General Public License v3": "AGPL-3.0", "GNU Affero General Public License v3 or later (AGPLv3+)": "AGPL-3.0-or-later",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0", "The Unlicense (Unlicense)": "Unlicense", "Python Software Foundation License": "PSF-2.0",
}
REPO_KEYS = ("source", "source code", "repository", "code", "github", "homepage", "home")


def pypi_license(info: dict) -> str | None:
    """SPDX expression (PEP 639), else the license classifiers, else a short license field."""
    if info.get("license_expression"):
        return str(info["license_expression"])
    found = [CLASSIFIER_SPDX.get(c.rsplit(" :: ", 1)[-1], c.rsplit(" :: ", 1)[-1])
             for c in info.get("classifiers") or [] if c.startswith("License :: ") and c.count("::") >= 2]
    if found:
        return " OR ".join(dict.fromkeys(found))
    text = (info.get("license") or "").strip()
    return text if text and len(text) <= 60 and "\n" not in text else None


def pypi_repository(info: dict) -> str | None:
    urls = {str(k).lower(): v for k, v in (info.get("project_urls") or {}).items() if isinstance(v, str)}
    for key in REPO_KEYS:
        if "github.com/" in urls.get(key, "") or "gitlab.com/" in urls.get(key, ""):
            return urls[key]
    return next((v for v in urls.values() if "github.com/" in v), None)


def release_dates(data: dict) -> dict[str, str]:
    """version -> first upload date, ignoring versions whose files are all yanked."""
    out = {}
    for version, files in (data.get("releases") or {}).items():
        dates = [f["upload_time_iso_8601"][:10] for f in files or [] if f.get("upload_time_iso_8601") and not f.get("yanked")]
        if dates:
            out[version] = min(dates)
    return out


def per_version(data: dict) -> tuple[dict[str, str], dict[str, int], dict[str, list[str]]]:
    """(requires_python, largest file size, file names) per version, ignoring yanked files."""
    requires: dict[str, str] = {}
    sizes: dict[str, int] = {}
    files: dict[str, list[str]] = {}
    for version, entries in (data.get("releases") or {}).items():
        live = [f for f in entries or [] if not f.get("yanked")]
        if not live:
            continue
        files[version] = [f["filename"] for f in live if f.get("filename")]
        spec = next((f.get("requires_python") for f in live if f.get("requires_python")), None)
        if spec:
            requires[version] = spec
        known = [f["size"] for f in live if isinstance(f.get("size"), int)]
        if known:
            sizes[version] = max(known)
    return requires, sizes, files


def info_from_json(data: dict) -> PackageInfo:
    """Build PackageInfo from a PyPI JSON API document."""
    info = data.get("info") or {}
    urls = info.get("project_urls") or {}
    return PackageInfo(
        ecosystem="pypi",
        name=info.get("name") or "",
        version=info.get("version") or None,
        publisher=info.get("author") or info.get("maintainer") or None,
        description=info.get("summary") or None,
        homepage=info.get("home_page") or urls.get("Homepage") or urls.get("Source") or None,
        license=pypi_license(info),
        versions=list((data.get("releases") or {}).keys()) or None,
        repository=pypi_repository(info),
    )


def facts_from_json(data: dict) -> PackageFacts:
    """Extract safety facts from a PyPI JSON API document."""
    dates = [
        f["upload_time_iso_8601"][:10]
        for files in (data.get("releases") or {}).values()
        for f in files
        if f.get("upload_time_iso_8601")
    ]
    vulns = [v.get("id") for v in data.get("vulnerabilities") or [] if v.get("id")]
    info = data.get("info") or {}
    requires, sizes, files = per_version(data)
    return PackageFacts(
        exists=True,
        latest_version=info.get("version") or None,
        publisher=info.get("author") or info.get("maintainer") or None,
        first_release=min(dates) if dates else None,
        latest_release=max(dates) if dates else None,
        vulnerabilities=vulns,
        deprecated=bool(info.get("yanked")) or None,
        license=pypi_license(info),
        release_dates=release_dates(data),
        runtime_requirements=requires or None,
        sizes=sizes or None,
        files=files or None,
        repository=pypi_repository(info),
    )


def parse_required_by(text: str) -> list[str] | None:
    """``Required-by:`` names from ``pip show`` / ``uv pip show`` (None if the line is missing)."""
    for line in text.splitlines():
        if line.lower().startswith("required-by:"):
            return [n.strip() for n in line.split(":", 1)[1].split(",") if n.strip()]
    return None


class PypiBackend(Backend):
    """Python packages from PyPI."""

    name = "pypi"
    display = "PyPI (pip/uv)"
    tool = "python"
    kind = "library"
    osv_ecosystem = "PyPI"
    publishes_dates = True
    install_hint = "winget install Python.Python.3.12  (or https://www.python.org/downloads/)"

    def _python(self) -> str | None:
        """The user's Python (never smartpm's own venv interpreter).

        ``SMARTPM_PYTHON`` overrides. The Windows Store ``python.exe`` alias in
        ``WindowsApps`` is a stub that opens the Store, so it is skipped.
        """
        override = os.environ.get("SMARTPM_PYTHON")
        if override:
            return override
        for cand in ("python", "python3", "py"):
            path = shutil.which(cand)
            if path and "windowsapps" not in path.lower():
                return path
        return None

    def available(self) -> bool:
        return self._python() is not None

    def _uv(self) -> bool:
        return self.runner.which("uv") is not None

    def _pip(self, args: list[str], timeout: float | None = 1800) -> RunResult:
        python = self._python()
        if python is None:
            return RunResult(["python", *args], 127, "", "Python was not found. Fix: " + self.install_hint)
        if self._uv():
            return self.runner.run("uv", ["pip", *args, "--python", python], timeout=timeout)
        return self.runner.run(python, ["-m", "pip", *args, "--disable-pip-version-check"], timeout=timeout)

    def tool_version(self) -> str | None:
        res = self.runner.run("uv", ["--version"], timeout=30) if self._uv() else self._pip(["--version"], timeout=30)
        lines = res.stdout.strip().splitlines()
        return lines[0] if res.ok and lines else None

    def _fetch(self, name: str):
        return self.http.get_json(PYPI_URL.format(name=normalize(name)))

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        # PyPI has no search API; an exact lookup is the honest answer.
        info = self.info(query)
        return [SearchResult("pypi", info.name, info.version, description=info.description)] if info else []

    def info(self, name: str) -> PackageInfo | None:
        res = self._fetch(name)
        return info_from_json(res.data) if res.ok and isinstance(res.data, dict) else None

    def facts(self, name: str) -> PackageFacts:
        res = self._fetch(name)
        if res.not_found:
            return PackageFacts(exists=False)
        if not res.ok or not isinstance(res.data, dict):
            return PackageFacts()
        return facts_from_json(res.data)

    def installed(self) -> list[InstalledPackage]:
        res = self._pip(["list", "--format", "json"], timeout=120)
        return [InstalledPackage("pypi", p["name"], p.get("version")) for p in parse_pip_list(res.stdout) if p.get("name")]

    def installed_version(self, name: str) -> str | None:
        key = normalize(name)
        for p in self.installed():
            if normalize(p.name) == key:
                return p.version
        return None

    def dependents(self, name: str) -> list[str] | None:
        res = self._pip(["show", name], timeout=120)
        return parse_required_by(res.stdout) if res.ok else None

    def outdated(self) -> list[OutdatedPackage]:
        res = self._pip(["list", "--outdated", "--format", "json"], timeout=300)
        return [
            OutdatedPackage("pypi", p["name"], p.get("version"), p.get("latest_version"))
            for p in parse_pip_list(res.stdout)
            if p.get("name")
        ]

    # ----- hardware-aware builds ------------------------------------------
    def _python_facts(self) -> tuple[str, str, str] | None:
        """(version, cp tag, platform) of the Python that will install; asked once."""
        if not hasattr(self, "_py_facts"):
            python = self._python()
            res = self.runner.run(python, ["-c", "import platform, sys, sysconfig; print(platform.python_version(), "
                                           "f'cp{sys.version_info[0]}{sys.version_info[1]}', sysconfig.get_platform())"],
                                  timeout=60) if python else None
            parts = res.stdout.split() if res is not None and res.ok else []
            self._py_facts = (parts[0], parts[1], parts[2]) if len(parts) == 3 and parts[1].startswith("cp") else None
        return self._py_facts

    def runtime(self) -> tuple[str, str] | None:
        facts = self._python_facts()
        return ("Python", facts[0]) if facts else None

    def build_target(self) -> tuple[str, str] | None:
        facts = self._python_facts()
        return (facts[1], facts[2]) if facts else None

    def install_root(self) -> str | None:
        python = self._python()
        return str(Path(python).parent) if python and os.path.isabs(python) else None

    def _target_python(self) -> tuple[str, str] | None:
        """(``cp313``, ``win-amd64``) of the Python that will install, or None if it can't be asked."""
        python = self._python()
        if python is None:
            return None
        res = self.runner.run(python, ["-c", "import sys, sysconfig; "
                                       "print(f'cp{sys.version_info[0]}{sys.version_info[1]}', sysconfig.get_platform())"], timeout=60)
        parts = res.stdout.split()
        return (parts[0], parts[1]) if res.ok and len(parts) == 2 else None

    def gpu_choice(self, name: str, version: str | None = None) -> accel.Choice | None:
        """How to install ``name`` for this machine's GPU; None for ordinary packages."""
        key = normalize(name)
        if key == "tensorflow":
            return accel.tensorflow_notes(self._hardware())
        if key not in accel.TORCH_PACKAGES:
            return None
        hw = self._hardware()
        target = self._target_python()
        if target is None:
            return accel.Choice(notes=["Could not ask Python for its version; using the default PyPI build of PyTorch."], warning=True)
        if hw.os == "darwin":
            return accel.choose_torch(hw, [], *target)
        wheels = accel.torch_wheels(self.http, data_dir())
        if not wheels:
            return accel.Choice(notes=["download.pytorch.org could not be reached; using the default PyPI build of PyTorch."], warning=True)
        # torchvision/torchaudio versions differ from torch's, so only torch pins the build by version.
        return accel.choose_torch(hw, wheels, *target, version=version if key == "torch" else None)

    def hardware_notes(self, name: str) -> list[str]:
        choice = self.gpu_choice(name)
        return [("WARNING: " if choice.warning else "") + n for n in choice.notes] if choice else []

    def _install_args(self, name: str, version: str | None, upgrade: bool = False) -> list[str]:
        choice = self.gpu_choice(name, version)
        spec = name
        if choice and choice.variant == "and-cuda" and "[" not in name:
            spec = f"{name}[and-cuda]"
        if version:
            spec += f"=={version}"
        return ["install", *(["--upgrade"] if upgrade else []), spec, *(choice.args if choice else [])]

    def install(self, name: str, version: str | None = None) -> OpResult:
        return self.op_result(self._pip(self._install_args(name, version)))

    # ----- offline bundles -----------------------------------------------------
    def bundle_fetch(self, name: str, version: str, dest: Path) -> dict | OpResult:
        """Download ``name==version`` and every dependency (wheels/sdists for this Python) into ``dest``."""
        python = self._python()
        if python is None:
            return OpResult(False, 127, "Python was not found.", hint=self.install_hint)
        dest.mkdir(parents=True, exist_ok=True)
        args = self._install_args(name, version)[1:]  # same spec and GPU index as a real install
        res = self.runner.run(python, ["-m", "pip", "download", *args, "-d", str(dest), "--disable-pip-version-check"], timeout=3600)
        if not res.ok:
            hint = f"{python} -m ensurepip" if "No module named pip" in res.stderr else None
            tail = (res.stderr.strip() or res.stdout.strip()).splitlines()
            return OpResult(False, res.returncode, tail[-1] if tail else "pip download failed.", hint=hint)
        target = self._target_python()
        return {"spec": args, "python": target[0] if target else None, "platform": target[1] if target else None}

    def install_bundled(self, record: dict, folder: Path, name: str, version: str) -> OpResult:
        """Install from the bundle's wheel folder only (``--no-index``)."""
        spec = [a for a in record.get("spec") or [f"{name}=={version}"] if not a.startswith("--index-url") and "download.pytorch.org" not in a]
        return self.op_result(self._pip(["install", "--no-index", "--find-links", str(folder), *spec]))

    def uninstall(self, name: str) -> OpResult:
        args = ["uninstall", name] if self._uv() else ["uninstall", "-y", name]
        return self.op_result(self._pip(args))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self._pip(self._install_args(name, None, upgrade=True)))

    def cache_info(self) -> CacheInfo | None:
        if self._uv():
            res = self.runner.run("uv", ["cache", "dir"], timeout=60)
            cmd = "uv cache clean"
        else:
            res = self._pip(["cache", "dir"], timeout=60)
            cmd = "pip cache purge"
        path = res.stdout.strip().splitlines()[-1].strip() if res.ok and res.stdout.strip() else None
        return CacheInfo(self.name, path, dir_size(path), cmd)

    def clean_cache(self) -> OpResult:
        if self._uv():
            return self.op_result(self.runner.run("uv", ["cache", "clean"], timeout=1800))
        return self.op_result(self._pip(["cache", "purge"], timeout=1800))

