"""winget (Windows Package Manager) backend.

Machine-readable sources are preferred: ``winget export`` (JSON) for the
installed list. Tables (search, upgrade, list --id) go through tables.py with
positional fallback so localised headers still parse.
"""

from __future__ import annotations

import json
import os
import re
import tempfile

from smartpm.backends.base import Backend, normalize_software
from smartpm.backends.tables import (
    Table,
    clean_version,
    complete_truncated,
    is_truncated,
    parse_key_values,
    parse_tables,
    strip_truncation,
)
from smartpm.models import InstalledPackage, OpResult, OutdatedPackage, PackageFacts, PackageInfo, SearchResult

COMMON = ["--accept-source-agreements", "--disable-interactivity"]
AGREE = ["--accept-package-agreements", *COMMON]
SOURCE = ["--source", "winget"]

# winget HRESULT exit codes (unsigned) we interpret.
NO_PACKAGE_FOUND = 0x8A150014
UPDATE_NOT_APPLICABLE = 0x8A15002B
ALREADY_INSTALLED = 0x8A150061
INSTALLER_HASH_MISMATCH = 0x8A150008
EXIT_MESSAGES = {
    NO_PACKAGE_FOUND: "No package found matching the id.",
    UPDATE_NOT_APPLICABLE: "No applicable upgrade found (already up to date or pinned).",
    ALREADY_INSTALLED: "Package is already installed.",
    INSTALLER_HASH_MISMATCH: "Installer hash does not match the manifest; winget refused to run it.",
}

# Network failures while downloading the installer: (message, fix hint).
REVOCATION_HINT = (
    "Your network blocks certificate-revocation (CRL/OCSP) checks for the download host. "
    "Ask IT to allow CRL/OCSP traffic, or install from another manager, e.g. smartpm search {name}"
)
NETWORK_ERRORS: dict[int, tuple[str, str]] = {
    0x80072F19: ("Download failed: the certificate revocation server could not be reached.", REVOCATION_HINT),
    0x80092013: ("Download failed: certificate revocation check is offline.", REVOCATION_HINT),
    0x80072EE7: ("Download failed: the server name could not be resolved.", "Check your internet connection / DNS, then retry."),
    0x80072EFD: ("Download failed: could not connect to the server.", "Check your internet connection or proxy (netsh winhttp show proxy), then retry."),
    0x80072EE2: ("Download failed: the connection timed out.", "Retry, or check your proxy settings."),
    0x8A15005E: (
        "The package source could not be opened: the server certificate did not match (your network inspects TLS).",
        "winget pins the Microsoft Store certificate. Ask IT to exempt storeedgefd.dsx.mp.microsoft.com from TLS "
        "inspection, or (admin) run: winget settings --enable BypassCertificatePinningForMicrosoftStore",
    ),
}
#: "Failed when opening source(s)": the registry was unreachable, so "not found" means unknown.
SOURCE_OPEN_FAILED = 0x8A15005E

#: Microsoft Store product ids (9NBLGGH4NNS1, XP89DCGQ3K6VLD): 12+ upper-case alphanumerics starting 9 or X.
STORE_ID_RE = re.compile(r"^[9X][0-9A-Z]{11,13}$")

# Portable installs add a command alias and change PATH for new shells only.
PATH_CHANGED_MARKER = "path environment variable modified"
RESTART_HINT = "Open a new terminal to use the new command (PATH was updated)."

# English header -> our key. Anything else falls back to position.
HEADER_KEYS = {
    "name": "name", "id": "id", "version": "version", "available": "available",
    "source": "source", "match": "match",
}
KNOWN_SOURCES = {"winget", "msstore"}


def _unsigned(code: int) -> int:
    return code & 0xFFFFFFFF


def _positional_keys(table: Table) -> list[str]:
    """Keys for a table whose headers are not English.

    Layout is Name, Id, Version, then optional Available/Match, then optional
    Source. The Source column is absent when ``--source`` is given, so the last
    column is only treated as Source if its values look like source names.
    """
    n = len(table.headers)
    keys = ["name", "id", "version"][:n] + [f"col{i}" for i in range(3, n)]
    if n >= 4:
        last = {row[-1].lower() for row in table.rows if row and row[-1]}
        if last and last <= KNOWN_SOURCES:
            keys[-1] = "source"
    return keys


def table_rows(table: Table) -> list[dict[str, str]]:
    """Map winget table columns to keys (by English header, else by position)."""
    keys = [HEADER_KEYS.get(h.lower()) for h in table.headers]
    if None in keys:
        keys = _positional_keys(table)
    rows = []
    for row in table.rows:
        d = {k: v for k, v in zip(keys, row) if k}
        if d.get("id"):
            rows.append(d)
    return rows


def parse_search(text: str) -> list[SearchResult]:
    """Parse ``winget search`` output."""
    tables = parse_tables(text)
    if not tables:
        return []
    return [
        SearchResult(
            ecosystem="winget",
            name=r["id"],
            version=clean_version(r.get("version")),
            display_name=r.get("name") or None,
            source=r.get("source") or None,
        )
        for r in table_rows(tables[0])
    ]


def parse_upgrade(text: str) -> list[OutdatedPackage]:
    """Parse ``winget upgrade`` output.

    A second table lists packages that "require explicit targeting" (pinned or
    unknown-version); those are reported with ``pinned=True``.
    """
    result: list[OutdatedPackage] = []
    for index, table in enumerate(parse_tables(text)):
        for r in table_rows(table):
            available = r.get("available")
            if available is None:  # localised: Name, Id, Version, Available, Source
                available = r.get("col3")
            result.append(
                OutdatedPackage(
                    ecosystem="winget",
                    name=r["id"],
                    current=clean_version(r.get("version")),
                    latest=clean_version(available),
                    pinned=index > 0,
                )
            )
    return result


def parse_export(text: str) -> list[InstalledPackage]:
    """Parse the JSON written by ``winget export --include-versions``."""
    try:
        data = json.loads(text.lstrip("﻿"))
    except json.JSONDecodeError:
        return []
    result: list[InstalledPackage] = []
    for source in data.get("Sources") or []:
        src_name = ((source.get("SourceDetails") or {}).get("Name")) or None
        for pkg in source.get("Packages") or []:
            pid = pkg.get("PackageIdentifier")
            if pid:
                result.append(
                    InstalledPackage("winget", pid, clean_version(pkg.get("Version")), source=src_name)
                )
    return result


def parse_show(text: str) -> PackageInfo | None:
    """Parse ``winget show --id X --exact`` output (None if not found)."""
    found_line = next((l for l in text.splitlines() if l.strip().endswith("]") and "[" in l), None)
    if found_line is None:
        return None
    display, _, rest = found_line.strip().rpartition("[")
    pkg_id = rest.rstrip("]").strip()
    display = display.split(" ", 1)[1].strip() if " " in display.strip() else display.strip()
    kv = parse_key_values(text)
    return PackageInfo(
        ecosystem="winget",
        name=pkg_id,
        version=clean_version(kv.get("version")),
        display_name=display or None,
        publisher=kv.get("publisher") or None,
        description=kv.get("description") or kv.get("short description") or None,
        homepage=kv.get("homepage") or kv.get("publisher url") or None,
        license=kv.get("license") or None,
        extra={k: kv[k] for k in ("release date", "installer type", "installer sha256") if k in kv},
    )


def parse_versions(text: str) -> list[str]:
    """Parse ``winget show --versions`` output."""
    tables = parse_tables(text)
    if not tables:
        return []
    return [row[0] for row in tables[0].rows if row and row[0]]


def interpret_exit(returncode: int, output: str, package_id: str = "") -> OpResult:
    """Turn a winget exit code (an HRESULT) into an OpResult with a clear message."""
    code = _unsigned(returncode)
    if code in NETWORK_ERRORS:
        msg, hint = NETWORK_ERRORS[code]
        short = package_id.split(".")[-1] if package_id else "<name>"
        return OpResult(False, returncode, msg, hint=hint.format(name=short))
    ok = code == 0 or code in (ALREADY_INSTALLED, UPDATE_NOT_APPLICABLE)
    hint = RESTART_HINT if ok and PATH_CHANGED_MARKER in output.lower() else None
    return OpResult(ok, returncode, EXIT_MESSAGES.get(code, output), hint=hint)


class WingetBackend(Backend):
    """Windows Package Manager (winget, community source)."""

    name = "winget"
    display = "winget"
    tool = "winget"
    platforms = ("win32",)
    kind = "app"
    install_hint = "Install 'App Installer' from the Microsoft Store: ms-windows-store://pdp/?productid=9NBLGGH4NNS1"
    #: winget source this backend uses (subclasses: msstore).
    source = "winget"

    def software_key(self, name: str) -> str | None:
        # "Git.Git" / "sharkdp.fd" -> the product part. Longer ids (Python.Python.3.13) and Store
        # product ids are linked only through data/equivalents.json.
        parts = name.split(".")
        return normalize_software(parts[1]) if len(parts) == 2 else None

    def _src(self) -> list[str]:
        return ["--source", self.source]

    def _label(self, items: list) -> list:
        """Parsers label results 'winget'; subclasses re-label them with their own ecosystem."""
        for item in items:
            item.ecosystem = self.name
        return items

    def _owns(self, source: str | None) -> bool:
        """True if an installed package from ``source`` belongs to this backend (msstore ones do not)."""
        return (source or "").lower() != "msstore"

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.run(["search", "--query", query, "--count", str(limit), *self._src(), *COMMON], timeout=120)
        self.last_returncode = res.returncode
        results = self._label(parse_search(res.stdout))
        for r in results:
            if is_truncated(r.name):
                r.name = self._complete_id(r.name) or strip_truncation(r.name)
        return results

    def _complete_id(self, truncated: str) -> str | None:
        prefix = strip_truncation(truncated)
        res = self.run(["search", "--id", prefix, *self._src(), *COMMON], timeout=120)
        return complete_truncated(prefix, [r.name for r in parse_search(res.stdout) if not is_truncated(r.name)])

    def _show(self, name: str) -> PackageInfo | None:
        """``winget show`` by exact id, then by exact moniker (``git`` -> Git.Git)."""
        for flag in ("--id", "--moniker"):
            res = self.run(["show", flag, name, "--exact", *self._src(), *COMMON], timeout=120)
            self.last_returncode = res.returncode
            info = parse_show(res.stdout)
            if info is not None:
                info.ecosystem = self.name
                return info
            if _unsigned(res.returncode) in NETWORK_ERRORS:
                return None  # source unreachable: trying the moniker would fail the same way
        return None

    def facts(self, name: str) -> PackageFacts:
        """Existence and publisher; an unreachable source gives unknown, never "does not exist"."""
        info = self._show(name)
        if info is None and _unsigned(getattr(self, "last_returncode", 0)) in NETWORK_ERRORS:
            return PackageFacts()
        return PackageFacts(exists=info is not None, publisher=info.publisher if info else None)

    def resolve(self, name: str) -> str | None:
        info = self._show(name)
        return info.name if info else None

    def info(self, name: str) -> PackageInfo | None:
        info = self._show(name)
        if info is not None:
            vres = self.run(["show", "--id", info.name, "--exact", "--versions", *self._src(), *COMMON], timeout=120)
            info.versions = parse_versions(vres.stdout) or None
        return info

    def installed(self) -> list[InstalledPackage]:
        fd, path = tempfile.mkstemp(prefix="smartpm-winget-", suffix=".json")
        os.close(fd)
        try:
            self.run(["export", "-o", path, "--include-versions", *COMMON], timeout=300)
            with open(path, "rb") as fh:
                pkgs = parse_export(fh.read().decode("utf-8", errors="replace"))
            return self._label([p for p in pkgs if self._owns(p.source)])
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def installed_version(self, name: str) -> str | None:
        res = self.run(["list", "--id", name, "--exact", *COMMON], timeout=120)
        tables = parse_tables(res.stdout)
        if not tables:
            return None
        for r in table_rows(tables[0]):
            if r["id"].lower() == name.lower():
                return clean_version(r.get("version"))
        return None

    def outdated(self) -> list[OutdatedPackage]:
        res = self.run(["upgrade", "--include-unknown", *COMMON], timeout=300)
        # Store apps are reported by the msstore backend.
        return [p for p in parse_upgrade(res.stdout) if not STORE_ID_RE.match(p.name)]

    def _act(self, args: list[str]) -> OpResult:
        res = self.run(args)
        return interpret_exit(res.returncode, res.output, args[2] if len(args) > 2 else "")

    def install(self, name: str, version: str | None = None) -> OpResult:
        args = ["install", "--id", name, "--exact", *self._src(), "--silent", *AGREE]
        if version:
            args += ["--version", version, "--force"]
        return self._act(args)

    def uninstall(self, name: str) -> OpResult:
        return self._act(["uninstall", "--id", name, "--exact", "--silent", *COMMON])

    def upgrade(self, name: str) -> OpResult:
        return self._act(["upgrade", "--id", name, "--exact", *self._src(), "--silent", *AGREE])

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        args = ["pin", "add", "--id", name, "--exact", "--force", *COMMON]
        if version:
            args += ["--version", version]
        return self.op_result(self.run(args, timeout=120))

    def native_unpin(self, name: str) -> OpResult | None:
        return self.op_result(self.run(["pin", "remove", "--id", name, "--exact", *COMMON], timeout=120))
