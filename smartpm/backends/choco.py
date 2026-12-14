"""Chocolatey backend. Uses ``--limit-output`` (pipe-separated) wherever possible."""

from __future__ import annotations

import os
import re

from smartpm.backends.base import Backend, normalize_software
from smartpm.backends.tables import clean_version
from smartpm.models import InstalledPackage, OpResult, OutdatedPackage, PackageInfo, SearchResult
from smartpm.platform import is_admin

# 1641/3010: success, reboot required.
OK_CODES = (0, 1641, 3010)
INFO_FIELD_RE = re.compile(r"\s*([A-Za-z][A-Za-z ]{1,30}):\s*(.*?)\s*(?=\|\s*[A-Za-z][A-Za-z ]{1,30}:|$)")


def parse_limit_output(text: str, min_fields: int = 2) -> list[list[str]]:
    """Split ``name|version[|...]`` lines, ignoring warnings and chatter."""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if "|" not in line or line.startswith(("WARNING", "Chocolatey v")):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= min_fields and parts[0] and " " not in parts[0]:
            rows.append(parts)
    return rows


def parse_search(text: str) -> list[SearchResult]:
    """Parse ``choco search --limit-output``."""
    return [SearchResult("chocolatey", r[0], clean_version(r[1])) for r in parse_limit_output(text)]


def parse_list(text: str) -> list[InstalledPackage]:
    """Parse ``choco list --limit-output``."""
    return [InstalledPackage("chocolatey", r[0], clean_version(r[1])) for r in parse_limit_output(text)]


def parse_outdated(text: str) -> list[OutdatedPackage]:
    """Parse ``choco outdated --limit-output`` (name|current|available|pinned)."""
    return [
        OutdatedPackage(
            "chocolatey", r[0], clean_version(r[1]), clean_version(r[2]),
            pinned=len(r) > 3 and r[3].lower() == "true",
        )
        for r in parse_limit_output(text, min_fields=3)
    ]


def parse_info(text: str, name: str) -> PackageInfo | None:
    """Parse plain ``choco info`` output ("Title: x | Published: y" style lines)."""
    lines = text.splitlines()
    header = next((l for l in lines if l.lower().startswith(name.lower() + " ")), None)
    if header is None:
        return None
    parts = header.split()
    kv: dict[str, str] = {}
    for line in lines:
        for m in INFO_FIELD_RE.finditer(line):
            kv.setdefault(m.group(1).strip().lower(), m.group(2).strip())
    return PackageInfo(
        ecosystem="chocolatey",
        name=parts[0],
        version=clean_version(parts[1]) if len(parts) > 1 else None,
        display_name=kv.get("title") or None,
        publisher=kv.get("software author") or kv.get("package maintainer(s)") or None,
        description=kv.get("summary") or kv.get("description") or None,
        homepage=kv.get("software site") or None,
        license=kv.get("software license") or None,
        extra={"published": kv["published"]} if "published" in kv else {},
    )


NUSPEC_DEP_RE = re.compile(r"<dependency\b[^>]*\bid\s*=\s*[\"']([^\"']+)[\"']", re.I)


def nuspec_dependencies(xml: str) -> set[str]:
    """Lower-cased dependency ids declared in a .nuspec file."""
    return {m.lower() for m in NUSPEC_DEP_RE.findall(xml)}


class ChocoBackend(Backend):
    """Chocolatey (machine-wide; installs need an elevated terminal)."""

    name = "chocolatey"
    display = "Chocolatey"
    tool = "choco"
    platforms = ("win32",)
    kind = "app"
    needs_admin = True
    install_hint = (
        "In an elevated PowerShell: Set-ExecutionPolicy Bypass -Scope Process -Force; "
        "iex ((New-Object Net.WebClient).DownloadString('https://community.chocolatey.org/install.ps1'))"
    )

    def fallback_locations(self) -> list[str]:
        root = os.environ.get("ChocolateyInstall") or os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "chocolatey")
        return [os.path.join(root, "bin", "choco.exe")]

    def _major(self) -> int:
        v = self.tool_version() or ""
        try:
            return int(v.lstrip("v").split(".")[0])
        except ValueError:
            return 2

    def admin_problem(self) -> tuple[str, str, bool] | None:
        if is_admin():
            return None
        return ("Chocolatey installs need an elevated terminal, and this one is not.",
                "Open 'Terminal (Admin)' (right-click Start -> Terminal (Admin)) and run the command there.", True)

    def _act(self, args: list[str]) -> OpResult:
        if not is_admin():
            return OpResult(
                False, 1,
                "Chocolatey needs an elevated terminal.",
                needs_admin=True,
                hint=f"Open 'Terminal (Admin)' and re-run: smartpm {args[0]} choco:{args[1]}",
            )
        return self.op_result(self.run([*args, "-y", "--no-progress"]), ok_codes=OK_CODES)

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.run(["search", query, "--limit-output", "--page-size", str(limit)], timeout=120)
        return parse_search(res.stdout)[:limit]

    def info(self, name: str) -> PackageInfo | None:
        info = parse_info(self.run(["info", name], timeout=120).stdout, name)
        if info is not None:
            vres = self.run(["search", name, "--exact", "--all-versions", "--limit-output"], timeout=120)
            info.versions = [r.version for r in parse_search(vres.stdout) if r.version] or None
        return info

    def installed(self) -> list[InstalledPackage]:
        args = ["list", "--limit-output"] + (["--local-only"] if self._major() < 2 else [])
        return parse_list(self.run(args, timeout=120).stdout)

    def software_key(self, name: str) -> str | None:
        return normalize_software(re.sub(r"\.(install|portable|commandline)$", "", name, flags=re.I))

    def dependents(self, name: str) -> list[str] | None:
        root = os.environ.get("ChocolateyInstall") or r"C:\ProgramData\chocolatey"
        lib = os.path.join(root, "lib")
        if not os.path.isdir(lib):
            return None
        out = []
        for pkg in sorted(os.listdir(lib)):
            nuspec = os.path.join(lib, pkg, f"{pkg}.nuspec")
            try:
                with open(nuspec, encoding="utf-8-sig") as fh:
                    deps = nuspec_dependencies(fh.read())
            except OSError:
                continue
            if pkg.lower() != name.lower() and name.lower() in deps:
                out.append(pkg)
        return out

    def outdated(self) -> list[OutdatedPackage]:
        return parse_outdated(self.run(["outdated", "--limit-output"], timeout=300).stdout)

    def install(self, name: str, version: str | None = None) -> OpResult:
        args = ["install", name]
        if version:
            args += ["--version", version, "--allow-downgrade"]
        return self._act(args)

    def uninstall(self, name: str) -> OpResult:
        return self._act(["uninstall", name])

    def upgrade(self, name: str) -> OpResult:
        return self._act(["upgrade", name])

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        args = ["pin", "add", f"--name={name}"] + ([f"--version={version}"] if version else [])
        return self.op_result(self.run(args, timeout=120))

    def native_unpin(self, name: str) -> OpResult | None:
        return self.op_result(self.run(["pin", "remove", f"--name={name}"], timeout=120))
