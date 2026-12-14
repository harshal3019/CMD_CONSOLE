"""``smartpm sbom``: everything installed, across every ecosystem, as a CycloneDX 1.6 JSON document.

Each component gets a package URL (purl) in the type its registry uses (pkg:pypi, pkg:npm,
pkg:cargo, ...). Managers without a purl type (winget, Scoop, Chocolatey, the Store, Homebrew
casks) use ``pkg:generic`` with the manager as a qualifier, so the entry stays traceable.
Licenses are added only with ``--licenses`` (one registry lookup per package).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from smartpm import __version__
from smartpm.backends import Backend
from smartpm.models import InstalledPackage
from smartpm.supply import UNKNOWN_LICENSES

SPEC_VERSION = "1.6"
#: smartpm ecosystem -> purl type (https://github.com/package-url/purl-spec).
PURL_TYPES = {"pypi": "pypi", "npm": "npm", "cargo": "cargo", "gem": "gem", "composer": "composer", "go": "golang",
              "dotnet": "nuget", "conda": "conda", "github": "github",
              "apt": "deb", "dnf": "rpm", "pacman": "alpm"}


def _os_release_id() -> str | None:
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("ID="):
            return line[3:].strip().strip('"') or None
    return None


def purl(ecosystem: str, name: str, version: str | None, distro: str | None = None) -> str:
    """Package URL for an installed package."""
    kind = PURL_TYPES.get(ecosystem)
    ver = f"@{quote(version, safe='.+-~')}" if version else ""
    if kind == "npm" and name.startswith("@") and "/" in name:
        scope, pkg = name.split("/", 1)
        return f"pkg:npm/{quote(scope)}/{quote(pkg)}{ver}"
    if kind == "pypi":
        return f"pkg:pypi/{name.lower().replace('_', '-')}{ver}"
    if kind in ("composer", "github", "golang"):
        return f"pkg:{kind}/{'/'.join(quote(p, safe='') for p in name.split('/'))}{ver}"
    if kind in ("deb", "rpm", "alpm"):
        ns = distro or {"deb": "debian", "rpm": "fedora", "alpm": "arch"}[kind]
        return f"pkg:{kind}/{ns}/{quote(name, safe='+')}{ver}"
    if kind:
        return f"pkg:{kind}/{quote(name, safe='')}{ver}"
    return f"pkg:generic/{quote(name, safe='')}{ver}?manager={ecosystem}"


def component(backend: Backend, pkg: InstalledPackage, license_of: Callable[[str], str | None] | None, distro: str | None) -> dict[str, Any]:
    ref = purl(backend.name, pkg.name, pkg.version, distro)
    comp: dict[str, Any] = {
        "type": "library" if backend.kind == "library" else "application",
        "bom-ref": f"{backend.name}:{pkg.name}@{pkg.version or ''}",
        "name": pkg.name,
        "purl": ref,
        "properties": [{"name": "smartpm:ecosystem", "value": backend.name},
                       {"name": "smartpm:scope", "value": backend.scope}],
    }
    if pkg.version:
        comp["version"] = pkg.version
    if backend.name in ("composer", "github") and "/" in pkg.name:
        comp["group"], comp["name"] = pkg.name.split("/", 1)
    if license_of:
        lic = license_of(pkg.name)
        if lic and lic.strip().lower() not in UNKNOWN_LICENSES:
            if any(op in lic for op in (" OR ", " AND ", " WITH ")):
                comp["licenses"] = [{"expression": lic}]
            else:
                comp["licenses"] = [{"license": {"id": lic} if _spdx_like(lic) else {"name": lic}}]
    return comp


#: Common SPDX ids; anything else is written as a license *name* so the document stays schema-valid.
SPDX_IDS = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MPL-2.0", "GPL-2.0-only", "GPL-2.0-or-later", "GPL-3.0-only",
            "GPL-3.0-or-later", "LGPL-2.1-only", "LGPL-2.1-or-later", "LGPL-3.0-only", "LGPL-3.0-or-later", "AGPL-3.0-only",
            "AGPL-3.0-or-later", "Unlicense", "0BSD", "Zlib", "PSF-2.0", "Python-2.0", "BSL-1.0", "CC0-1.0", "EPL-2.0", "Artistic-2.0",
            "MIT-0", "BlueOak-1.0.0", "WTFPL", "CC-BY-4.0", "OpenSSL", "Unicode-3.0", "Unicode-DFS-2016", "GPL-2.0", "GPL-3.0",
            "LGPL-2.1", "LGPL-3.0", "AGPL-3.0", "LGPL-2.0", "LGPL-2.0-only", "LGPL-2.0-or-later"}


def _spdx_like(text: str) -> bool:
    return text in SPDX_IDS


def build(backends: list[Backend], with_licenses: bool = False, now: datetime | None = None,
          notify: Callable[[str], None] | None = None) -> dict[str, Any]:
    """The CycloneDX document for every package the given backends report as installed."""
    distro = _os_release_id()
    components: list[dict[str, Any]] = []
    errors: list[str] = []
    for backend in backends:
        if notify:
            notify(f"Reading {backend.display}...")
        try:
            installed = backend.installed()
        except Exception as exc:  # noqa: BLE001 - one broken manager must not lose the rest
            errors.append(f"{backend.name}: {exc}")
            continue
        license_of = (lambda n, b=backend: b.facts(n).license) if with_licenses else None
        components += [component(backend, p, license_of, distro) for p in installed]
    doc: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": SPEC_VERSION,
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "tools": {"components": [{"type": "application", "name": "smartpm", "version": __version__}]},
            "component": {"type": "device", "name": "this machine", "bom-ref": "machine"},
        },
        "components": components,
    }
    if errors:
        doc["metadata"]["properties"] = [{"name": "smartpm:error", "value": e} for e in errors]
    return doc
