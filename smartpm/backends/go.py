"""go backend: commands installed with ``go install path@version``.

Go keeps no install registry, so the installed list is read from the build
info embedded in each binary (``go version -m <bin dir>``). Registry data
comes from the module proxy (proxy.golang.org). There is no search API, so
``search`` is an exact lookup. Names are package paths
(``golang.org/x/tools/gopls``); the module is the longest prefix the proxy knows.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from smartpm.backends.base import Backend, normalize_software
from smartpm.disk import dir_size
from smartpm.models import (
    CacheInfo,
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.versions import compare_versions

PROXY = "https://proxy.golang.org"
BINARY_LINE_RE = re.compile(r"^(?P<file>.+?): (?P<go>go\S+|devel.*)$")


@dataclass
class GoBinary:
    """One binary found by ``go version -m``."""

    file: str
    path: str | None = None
    module: str | None = None
    version: str | None = None


def escape_path(path: str) -> str:
    """Module-proxy case encoding: uppercase letters become ``!`` + lowercase."""
    return re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), path)


def with_v(version: str) -> str:
    """Go versions carry a ``v`` prefix; accept ``0.15.2`` too."""
    return version if version.startswith("v") or not version[:1].isdigit() else "v" + version


def parse_version_m(text: str) -> list[GoBinary]:
    """Parse ``go version -m`` output for a directory of binaries."""
    out: list[GoBinary] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[:1].isspace():
            m = BINARY_LINE_RE.match(line.strip())
            if m:
                out.append(GoBinary(m.group("file")))
            continue
        if not out:
            continue
        fields = line.split()
        if fields[0] == "path" and len(fields) >= 2:
            out[-1].path = fields[1]
        elif fields[0] == "mod" and len(fields) >= 3:
            out[-1].module, out[-1].version = fields[1], fields[2]
    return out


def parse_go_env(text: str) -> list[str]:
    """Lines of ``go env GOBIN GOPATH`` (an unset GOBIN prints an empty line)."""
    return [line.strip() for line in text.splitlines()]


class GoBackend(Backend):
    """Go commands via ``go install``."""

    name = "go"
    display = "Go (go install)"
    tool = "go"
    kind = "library"
    osv_ecosystem = "Go"

    @property
    def install_hint(self) -> str:  # type: ignore[override]
        if sys.platform == "win32":
            return "winget install GoLang.Go"
        return "Download from https://go.dev/dl/ (or your distro: apt install golang-go / brew install go)"

    def fallback_locations(self) -> list[str]:
        if sys.platform == "win32":
            return [r"C:\Program Files\Go\bin\go.exe"]
        return ["/usr/local/go/bin/go", "/opt/homebrew/bin/go"]

    # ----- proxy ---------------------------------------------------------
    def _lookup(self, path: str) -> tuple[str, str | None, dict | None]:
        """("found"|"missing"|"unknown", module, @latest info) trying path then prefixes."""
        parts = path.strip("/").split("/")
        for n in range(len(parts), 0, -1):
            module = "/".join(parts[:n])
            res = self.http.get_json(f"{PROXY}/{escape_path(module)}/@latest")
            if res.status is None:
                return "unknown", None, None
            if res.ok and isinstance(res.data, dict):
                return "found", module, res.data
        return "missing", None, None

    def _versions(self, module: str) -> list[str] | None:
        # The proxy's version list is plain text; the go tool reads it for us.
        if self.tool_command() is None:
            return None
        res = self.run(["list", "-m", "-versions", f"{module}@latest"], timeout=120)
        fields = res.stdout.split()  # "<module> v0.1.0 v0.2.0 ..."
        if not res.ok or len(fields) < 2:
            return None
        return fields[1:]

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        info = self.info(query)
        return [SearchResult("go", info.name, info.version, description=info.description)] if info else []

    def info(self, name: str) -> PackageInfo | None:
        status, module, latest = self._lookup(name)
        if status != "found" or module is None or latest is None:
            return None
        return PackageInfo(
            ecosystem="go",
            name=name,
            version=latest.get("Version"),
            description=f"module {module}" if module != name else None,
            homepage=f"https://pkg.go.dev/{name}",
            versions=self._versions(module),
            extra={"module": module},
        )

    def facts(self, name: str) -> PackageFacts:
        status, module, latest = self._lookup(name)
        if status == "missing":
            return PackageFacts(exists=False)
        if status == "unknown" or module is None or latest is None:
            return PackageFacts()
        first = None
        versions = self._versions(module)
        if versions:
            res = self.http.get_json(f"{PROXY}/{escape_path(module)}/@v/{versions[0]}.info")
            if res.ok and isinstance(res.data, dict):
                first = (res.data.get("Time") or "")[:10] or None
        return PackageFacts(
            exists=True,
            latest_version=latest.get("Version"),
            first_release=first,
            latest_release=(latest.get("Time") or "")[:10] or None,
        )

    # ----- local state ---------------------------------------------------
    def bin_dir(self) -> Path:
        """Where ``go install`` puts binaries: GOBIN, else GOPATH/bin, else ~/go/bin."""
        if os.environ.get("GOBIN"):
            return Path(os.environ["GOBIN"])
        lines = parse_go_env(self.run(["env", "GOBIN", "GOPATH"], timeout=60).stdout)
        if lines and lines[0]:
            return Path(lines[0])
        if len(lines) > 1 and lines[1]:
            return Path(lines[1].split(os.pathsep)[0]) / "bin"
        return Path.home() / "go" / "bin"

    def binaries(self) -> list[GoBinary]:
        """Build info of every binary in the bin directory."""
        directory = self.bin_dir()
        res = self.run(["version", "-m", str(directory)], timeout=120)
        return [b for b in parse_version_m(res.stdout) if b.path]

    def installed(self) -> list[InstalledPackage]:
        return [InstalledPackage("go", b.path or "", b.version, source=b.module) for b in self.binaries()]

    def software_key(self, name: str) -> str | None:
        return normalize_software(name.rstrip("/").split("/")[-1])  # golang.org/x/tools/gopls -> gopls

    def dependents(self, name: str) -> list[str] | None:
        return []  # installed commands are standalone: nothing in this ecosystem depends on them

    def outdated(self) -> list[OutdatedPackage]:
        out = []
        for b in self.binaries():
            if not b.module or not b.version or b.version == "(devel)":
                continue
            res = self.http.get_json(f"{PROXY}/{escape_path(b.module)}/@latest")
            latest = res.data.get("Version") if res.ok and isinstance(res.data, dict) else None
            if latest and compare_versions(b.version, latest) < 0:
                out.append(OutdatedPackage("go", b.path or "", b.version, latest))
        return out

    # ----- actions -------------------------------------------------------
    def install(self, name: str, version: str | None = None) -> OpResult:
        return self.op_result(self.run(["install", f"{name}@{with_v(version) if version else 'latest'}"]))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self.run(["install", f"{name}@latest"]))

    def uninstall(self, name: str) -> OpResult:
        """Delete the binary built from ``name`` (Go has no uninstall command)."""
        matches = [b for b in self.binaries() if b.path == name]
        if not matches:
            return OpResult(False, 1, f"No binary built from {name} found in {self.bin_dir()}.")
        for b in matches:
            try:
                os.remove(b.file)
            except OSError as exc:
                return OpResult(False, 1, f"Could not delete {b.file}: {exc}",
                                hint="Close any program using it and retry.")
        return OpResult(True, 0, "Removed " + ", ".join(b.file for b in matches))

    def cache_info(self) -> CacheInfo | None:
        res = self.run(["env", "GOMODCACHE"], timeout=60)
        path = res.stdout.strip() if res.ok and res.stdout.strip() else None
        return CacheInfo(self.name, path, dir_size(path), "go clean -modcache")

    def clean_cache(self) -> OpResult:
        return self.op_result(self.run(["clean", "-modcache"], timeout=1800))

