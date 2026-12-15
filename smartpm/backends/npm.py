"""npm backend (global packages). Registry data comes from the npm HTTP API."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

from smartpm.errors import SmartpmError
from smartpm.backends.base import Backend
from smartpm.disk import dir_size
from smartpm.models import (
    CacheInfo,
    InstalledPackage,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    OpResult,
    SearchResult,
)

REGISTRY = "https://registry.npmjs.org"
SEARCH_URL = REGISTRY + "/-/v1/search?text={q}&size={n}"
DOWNLOADS_URL = "https://api.npmjs.org/downloads/point/last-week/{name}"


def _load(text: str) -> dict:
    start = text.find("{")
    if start < 0:
        return {}
    try:
        data = json.loads(text[start:])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def parse_ls(text: str) -> list[InstalledPackage]:
    """Parse ``npm ls -g --json --depth=0``."""
    deps = _load(text).get("dependencies") or {}
    return [InstalledPackage("npm", n, d.get("version")) for n, d in deps.items() if isinstance(d, dict)]


def parse_outdated(text: str) -> list[OutdatedPackage]:
    """Parse ``npm outdated -g --json``.

    On a failure npm prints ``{"error": {"code": ..., "summary": ...}}`` instead: ENOENT (no global
    folder yet) means nothing is installed globally; anything else is reported as an error.
    """
    data = _load(text)
    err = data.get("error")
    if isinstance(err, dict) and "summary" in err and "current" not in err:
        if err.get("code") == "ENOENT":
            return []
        raise SmartpmError(f"npm outdated failed: {err.get('summary')}")
    return [
        OutdatedPackage("npm", n, d.get("current"), d.get("latest"))
        for n, d in data.items()
        if isinstance(d, dict)
    ]


def parse_search_json(data: dict) -> list[SearchResult]:
    """Parse the registry search API response."""
    out = []
    for obj in data.get("objects") or []:
        pkg = obj.get("package") or {}
        if pkg.get("name"):
            out.append(SearchResult("npm", pkg["name"], pkg.get("version"), description=pkg.get("description")))
    return out


def repository_url(doc: dict) -> str | None:
    """``git+https://github.com/a/b.git`` / ``{"url": ...}`` / ``github:a/b`` -> https URL."""
    repo = doc.get("repository")
    url = repo.get("url") if isinstance(repo, dict) else repo if isinstance(repo, str) else None
    if not url:
        return None
    url = url.strip()
    if url.startswith("github:") or (url.count("/") == 1 and ":" not in url):
        url = "https://github.com/" + url.split(":", 1)[-1]
    url = url.removeprefix("git+").replace("git://", "https://").replace("ssh://git@", "https://").replace("git@github.com:", "https://github.com/")
    return url.removesuffix(".git")


INSTALL_SCRIPTS = ("preinstall", "install", "postinstall")


def has_install_scripts(meta: dict) -> bool:
    """Does this version run code at install time (lifecycle scripts or a node-gyp build)?"""
    scripts = meta.get("scripts") if isinstance(meta.get("scripts"), dict) else {}
    return bool(meta.get("hasInstallScript") or meta.get("gypfile") or any(k in scripts for k in INSTALL_SCRIPTS))


def npm_license(meta: dict) -> str | None:
    lic = meta.get("license")
    if isinstance(lic, dict):
        lic = lic.get("type")
    return lic if isinstance(lic, str) and lic else None


def info_from_doc(doc: dict) -> PackageInfo:
    """Build PackageInfo from a registry packument."""
    latest = (doc.get("dist-tags") or {}).get("latest")
    maint = doc.get("maintainers") or []
    return PackageInfo(
        ecosystem="npm",
        name=doc.get("name") or "",
        version=latest,
        publisher=(maint[0].get("name") if maint and isinstance(maint[0], dict) else None),
        description=doc.get("description") or None,
        homepage=doc.get("homepage") or None,
        license=npm_license(doc),
        versions=list((doc.get("versions") or {}).keys()) or None,
        repository=repository_url(doc),
    )


def facts_from_doc(doc: dict, downloads: int | None) -> PackageFacts:
    """Safety facts from a packument plus weekly downloads."""
    times = doc.get("time") or {}
    latest = (doc.get("dist-tags") or {}).get("latest")
    latest_meta = (doc.get("versions") or {}).get(latest) or {}
    info = info_from_doc(doc)
    return PackageFacts(
        exists=True,
        latest_version=latest,
        publisher=info.publisher,
        first_release=(times.get("created") or "")[:10] or None,
        latest_release=(times.get(latest) or times.get("modified") or "")[:10] or None,
        downloads=downloads,
        deprecated=bool(latest_meta.get("deprecated")) if latest_meta else None,
        license=npm_license(latest_meta) or info.license,
        release_dates={v: str(t)[:10] for v, t in times.items() if v not in ("created", "modified") and v in (doc.get("versions") or {})} or None,
        install_scripts=has_install_scripts(latest_meta) if latest_meta else None,
        **npm_requirements(doc.get("versions") or {}),
        **npm_people(doc),
    )


def npm_people(doc: dict) -> dict:
    """Who published each version, each version's maintainers, the current maintainers, the repository."""
    pubs: dict[str, str] = {}
    vmaint: dict[str, list[str]] = {}
    for v, meta in (doc.get("versions") or {}).items():
        if not isinstance(meta, dict):
            continue
        user = meta.get("_npmUser")
        if isinstance(user, dict) and user.get("name"):
            pubs[v] = str(user["name"])
        names = [m.get("name") for m in meta.get("maintainers") or [] if isinstance(m, dict) and m.get("name")]
        if names:
            vmaint[v] = names
    current = [m.get("name") for m in doc.get("maintainers") or [] if isinstance(m, dict) and m.get("name")]
    return {"publishers": pubs or None, "version_maintainers": vmaint or None,
            "maintainers": current or None, "repository": repository_url(doc)}


def npm_requirements(versions: dict) -> dict:
    """engines.node, unpacked size and os/cpu limits per version (only what the registry states)."""
    engines: dict[str, str] = {}
    sizes: dict[str, int] = {}
    platforms: dict[str, dict[str, list[str]]] = {}
    for version, meta in versions.items():
        if not isinstance(meta, dict):
            continue
        node = (meta.get("engines") or {}).get("node") if isinstance(meta.get("engines"), dict) else None
        if isinstance(node, str) and node.strip():
            engines[version] = node.strip()
        size = (meta.get("dist") or {}).get("unpackedSize")
        if isinstance(size, int):
            sizes[version] = size
        limits = {k: [str(x) for x in meta[k]] for k in ("os", "cpu") if isinstance(meta.get(k), list) and meta[k]}
        if limits:
            platforms[version] = limits
    return {"runtime_requirements": engines or None, "sizes": sizes or None, "platforms": platforms or None}


def parse_ls_parents(text: str, name: str) -> list[str] | None:
    """Packages in an ``npm ls --all --json`` tree that directly depend on ``name``."""
    try:
        tree = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(tree, dict):
        return None
    found: set[str] = set()

    def walk(deps: dict, parent: str | None) -> None:
        for dep_name, node in (deps or {}).items():
            if dep_name == name and parent:
                found.add(parent)
            if isinstance(node, dict):
                walk(node.get("dependencies") or {}, dep_name)

    walk(tree.get("dependencies") or {}, None)
    return sorted(found)


class NpmBackend(Backend):
    """Global npm packages."""

    name = "npm"
    display = "npm (global)"
    tool = "npm"
    kind = "library"
    osv_ecosystem = "npm"
    publishes_dates = True
    install_hint = "winget install OpenJS.NodeJS.LTS"

    def _doc(self, name: str):
        return self.http.get_json(f"{REGISTRY}/{quote(name, safe='@')}")

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.http.get_json(SEARCH_URL.format(q=quote(query), n=limit))
        return parse_search_json(res.data) if res.ok and isinstance(res.data, dict) else []

    def info(self, name: str) -> PackageInfo | None:
        res = self._doc(name)
        return info_from_doc(res.data) if res.ok and isinstance(res.data, dict) else None

    def runtime(self) -> tuple[str, str] | None:
        if not hasattr(self, "_node_version"):
            res = self.runner.run("node", ["--version"], timeout=30) if self.runner.which("node") else None
            text = res.stdout.strip() if res is not None and res.ok else ""
            self._node_version = text.lstrip("v") if re.match(r"^v?\d+\.\d+", text) else None
        return ("Node.js", self._node_version) if self._node_version else None

    def facts(self, name: str) -> PackageFacts:
        res = self._doc(name)
        if res.not_found:
            return PackageFacts(exists=False)
        if not res.ok or not isinstance(res.data, dict):
            return PackageFacts()
        dl = self.http.get_json(DOWNLOADS_URL.format(name=quote(name, safe="@")))
        downloads = dl.data.get("downloads") if dl.ok and isinstance(dl.data, dict) else None
        return facts_from_doc(res.data, downloads)

    def installed(self) -> list[InstalledPackage]:
        return parse_ls(self.run(["ls", "-g", "--json", "--depth=0"], timeout=120).stdout)

    def dependents(self, name: str) -> list[str] | None:
        return parse_ls_parents(self.run(["ls", "-g", "--all", "--json"], timeout=300).stdout, name)

    def outdated(self) -> list[OutdatedPackage]:
        # npm outdated exits 1 when anything is outdated; parse stdout regardless.
        return parse_outdated(self.run(["outdated", "-g", "--json"], timeout=300).stdout)

    def _scripts(self) -> list[str]:
        """Install scripts run arbitrary code: off unless the engine allowed them for this package."""
        return [] if self.allow_scripts else ["--ignore-scripts"]

    def install(self, name: str, version: str | None = None) -> OpResult:
        return self.op_result(self.run(["install", "-g", f"{name}@{version}" if version else name, *self._scripts()]))

    # ----- offline bundles -----------------------------------------------------
    def bundle_fetch(self, name: str, version: str, dest: Path) -> dict | OpResult:
        """Fill an npm cache folder with ``name@version`` and its whole dependency tree.

        npm installs into a throw-away prefix with ``--cache dest``; the cache then holds every
        tarball, and ``npm install --offline --cache dest`` works without a network.
        """
        dest.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="smartpm-npm-") as tmp:
            res = self.run(["install", "-g", f"{name}@{version}", "--prefix", tmp, "--cache", str(dest), "--ignore-scripts",
                            "--no-audit", "--no-fund"], timeout=3600)
        if not res.ok:
            return OpResult(False, res.returncode, (res.stderr.strip() or "npm install failed.").splitlines()[-1])
        return {"spec": f"{name}@{version}"}

    def install_bundled(self, record: dict, folder: Path, name: str, version: str) -> OpResult:
        return self.op_result(self.run(["install", "-g", record.get("spec") or f"{name}@{version}", "--offline", "--cache", str(folder),
                                        "--no-audit", "--no-fund", *self._scripts()]))

    def uninstall(self, name: str) -> OpResult:
        return self.op_result(self.run(["uninstall", "-g", name]))

    def upgrade(self, name: str) -> OpResult:
        return self.op_result(self.run(["install", "-g", f"{name}@latest", *self._scripts()]))

    def cache_info(self) -> CacheInfo | None:
        res = self.run(["config", "get", "cache"], timeout=60)
        path = res.stdout.strip() if res.ok and res.stdout.strip() else None
        return CacheInfo(self.name, path, dir_size(path), "npm cache clean --force")

    def clean_cache(self) -> OpResult:
        return self.op_result(self.run(["cache", "clean", "--force"], timeout=1800))

