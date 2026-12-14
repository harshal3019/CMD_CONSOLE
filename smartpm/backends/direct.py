"""The "direct" backends: GitHub releases (``gh:owner/repo[@tag]``) and plain URLs (``url:https://...``).

Unlike every other backend these do not delegate to a native tool: smartpm
itself picks the asset, downloads it (with resume), verifies SHA256, unpacks
it to ``<data_dir>/apps/<app>/<version>`` and writes shims to ``<data_dir>/bin``.
Versions live side by side; ``smartpm use`` switches which one the shims run.

Checksums, strongest first: a checksum file published with the release
(``*checksums.txt``, ``SHA256SUMS``, ``<asset>.sha256``), then the SHA256
digest GitHub records for the asset. When both exist they must agree. With
neither, the hash is recorded and the install is reported as unverified.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from smartpm.backends.base import Backend, normalize_software
from smartpm.direct.assets import (Asset, asset_ext, checksum_candidates, companion_assets, current_arch, current_os,
                                   digest_sha256, has_accelerator, parse_checksum, pick_asset)
from smartpm.direct.download import Downloader, DownloadResult, sha256_file
from smartpm.direct.store import AppManifest, AppStore, VersionRecord, command_of, extract, find_commands, now
from smartpm.direct.userpath import ensure_user_path
from smartpm.errors import SmartpmError
from smartpm.models import (
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.paths import data_dir
from smartpm.versions import compare_versions

GITHUB_API = "https://api.github.com"
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
TOKEN_HINT = "Set a GitHub token to raise the limit: $env:GITHUB_TOKEN = '<token>'  (export GITHUB_TOKEN=... on Linux/macOS)"


def normalize_tag(tag: str, repo: str | None = None) -> str:
    """Release tag -> version: ``v0.75.0`` -> ``0.75.0``, ``jq-1.8.2`` -> ``1.8.2``; tags without digits stay as they are."""
    t = tag.strip()
    if repo and t.lower().startswith(repo.lower() + "-"):
        t = t[len(repo) + 1 :]
    m = re.search(r"\d", t)
    return t[m.start():] if m else t


class DirectBackend(Backend):
    """Shared install pipeline for the github and url backends."""

    kind = "app"
    tool = ""
    install_hint = ""

    def __init__(self, runner=None, http=None, scope: str = "global", store: AppStore | None = None,
                 downloader: Downloader | None = None) -> None:
        super().__init__(runner, http, scope)
        self._store = store
        self.downloader = downloader or Downloader()

    @property
    def store(self) -> AppStore:
        if self._store is None:
            self._store = AppStore(data_dir())
        return self._store

    # Built in: nothing to install first.
    def available(self) -> bool:
        return True

    def on_path(self) -> bool:
        return True

    def tool_version(self) -> str | None:
        return f"built-in (apps in {self.store.apps})"

    # ----- local state ---------------------------------------------------
    def _manifest(self, name: str) -> AppManifest | None:
        return self.store.find(self.name, name)

    def installed(self) -> list[InstalledPackage]:
        return [InstalledPackage(self.name, self._display_name(m), m.current, display_name=m.app, source=m.source)
                for m in self.store.all() if m.ecosystem == self.name]

    def _display_name(self, m: AppManifest) -> str:
        return m.source

    def installed_version(self, name: str) -> str | None:
        m = self._manifest(name)
        return m.current if m else None

    def installed_versions(self, name: str) -> list[str]:
        m = self._manifest(name)
        return sorted(m.versions, key=_cmp_key, reverse=True) if m else []

    def uninstall(self, name: str) -> OpResult:
        m = self._manifest(name)
        if m is None:
            return OpResult(False, 1, f"{name} is not installed by smartpm.")
        self.store.remove_app(m.app)
        return OpResult(True, 0, f"Removed {m.app} ({len(m.versions)} version(s)) and its commands.")

    def install_root(self) -> str | None:
        return str(self.store.root)

    def use(self, name: str, version: str) -> OpResult | None:
        """Make an installed version current (shims point to it)."""
        m = self._manifest(name)
        if m is None:
            return OpResult(False, 1, f"{name} is not installed.", hint=f"smartpm install {self.name}:{name}@{version}")
        want = self.canonical_version(version)
        if want not in m.versions:
            have = ", ".join(self.installed_versions(name)) or "none"
            return OpResult(False, 1, f"{m.app} {want} is not installed (installed: {have}).",
                            hint=f"Install it side by side: smartpm install {self.name}:{name}@{want}")
        m.current = want
        self.store.save(m)
        created, skipped = self.store.write_shims(m)
        return OpResult(True, 0, f"{m.app} now runs {want}." + _skipped_note(skipped))

    # ----- the pipeline ----------------------------------------------------
    def _app_name(self, preferred: str, source: str) -> str:
        """Folder name for a new app; falls back to a longer name if another source owns it."""
        app = re.sub(r"[^A-Za-z0-9._-]", "-", preferred).strip(".-") or "app"
        existing = self.store.load(app)
        if existing is None or (existing.ecosystem == self.name and existing.source.lower() == source.lower()):
            return app
        alt = re.sub(r"[^A-Za-z0-9._-]", "-", source.replace("/", "-")).strip(".-")[:80]
        if self.store.load(alt) is None:
            return alt
        raise SmartpmError(f"An app folder named '{app}' already belongs to {existing.ecosystem}:{existing.source}.")

    def _expected_sha(self, asset: Asset, assets: list[Asset]) -> tuple[str | None, str | None, str | None]:
        """(sha256, how it was obtained, error). Publisher checksum file first, then the API digest."""
        from_file = None
        for cand in checksum_candidates(assets, asset.name):
            res = self.http.get_text(cand.url)
            if res.ok and isinstance(res.data, str):
                single = cand.name.lower().startswith(asset.name.lower())
                from_file = parse_checksum(res.data, asset.name, single_file=single)
                if from_file:
                    break
        from_api = digest_sha256(asset.digest)
        if from_file and from_api and from_file != from_api:
            return None, None, (f"Checksum file says {from_file[:16]}... but GitHub records {from_api[:16]}... "
                                f"for {asset.name}; refusing to install.")
        if from_file:
            return from_file, "checksums file", None
        if from_api:
            return from_api, getattr(self, "_digest_source", "github digest"), None
        return None, None, None

    def _pick(self, assets: list[Asset]) -> Asset | None:
        if any(has_accelerator(a.name) for a in assets):
            return pick_asset(assets, hw=self._hardware(), gpu_aware=True)
        return pick_asset(assets)

    def _fetch_verified(self, app: str, asset: Asset, assets: list[Asset]) -> tuple[Path | None, str | None, str | None, OpResult | None]:
        """Download ``asset`` and check its SHA256: (path, sha256, verified_by, error)."""
        expected, verified_by, err = self._expected_sha(asset, assets)
        if err:
            return None, None, None, OpResult(False, 1, err)
        dl = self.downloader.fetch(asset.url, self.store.root / "cache" / app / asset.name, asset.size)
        if dl.error or dl.path is None:
            return None, None, None, OpResult(False, 1, dl.error or "Download failed.", hint="Run the same command again to resume.")
        if expected and dl.sha256 != expected:
            dl.path.unlink(missing_ok=True)
            return None, None, None, OpResult(False, 1, f"SHA256 mismatch for {asset.name}: expected {expected}, got {dl.sha256}. "
                                                        "The download was deleted; nothing was installed.")
        return dl.path, dl.sha256, verified_by, None

    def _install_asset(self, app: str, source: str, version: str | None, tag: str | None,
                       asset: Asset, assets: list[Asset]) -> OpResult:
        m = self.store.load(app) or AppManifest(app, self.name, source)
        if version and version in m.versions:
            # Already unpacked side by side: just switch to it.
            return self.use(source, version) or OpResult(False, 1, "switch failed")
        path, sha, verified_by, fail = self._fetch_verified(app, asset, assets)
        if fail:
            return fail
        version = version or f"sha-{sha[:12]}"
        if version in m.versions:  # url: installs identified by content
            path.unlink(missing_ok=True)
            return self.use(source, version) or OpResult(False, 1, "switch failed")
        companions = companion_assets(asset, assets, current_os(), current_arch())
        extra: list[Path] = []
        for comp in companions:  # e.g. CUDA runtime DLLs a GPU build needs next to it
            cpath, _, _, cfail = self._fetch_verified(app, comp, assets)
            if cfail:
                return cfail
            extra.append(cpath)
        staging = self.store.staging_dir(app, version)
        if staging.exists():
            shutil.rmtree(staging)
        try:
            if asset_ext(asset.name) == ".msi":
                res = self.runner.run("msiexec", ["/a", str(path), "/qn", f"TARGETDIR={staging}"], timeout=900)
                if not res.ok:
                    raise SmartpmError(f"msiexec could not unpack {asset.name} (exit {res.returncode}).")
            else:
                extract(path, staging, command_name=_command_for(app))
            bins = find_commands(staging, windows=self.store.windows)
            if bins and extra:
                _merge_companions(extra, bins[0].parent, staging)
            if not bins:
                listing = ", ".join(sorted(p.name for p in staging.iterdir())[:10])
                raise SmartpmError(f"No commands found in {asset.name} (contains: {listing}).")
        except (SmartpmError, OSError, ValueError) as exc:
            shutil.rmtree(staging, ignore_errors=True)
            msg = exc.message if isinstance(exc, SmartpmError) else f"Could not unpack {asset.name}: {exc}"
            return OpResult(False, 1, msg, hint=getattr(exc, "hint", None))
        final = self.store.version_dir(app, version)
        if final.exists():
            shutil.rmtree(final)
        os.replace(staging, final)
        for p_ in [path, *extra]:
            p_.unlink(missing_ok=True)
        m.versions[version] = VersionRecord(version, tag, asset.name, asset.url, sha or "", verified_by, bins, now())
        m.current = version
        self.store.save(m)
        created, skipped = self.store.write_shims(m)
        check = f"SHA256 verified ({verified_by})" if verified_by else f"no published checksum; recorded SHA256 {sha}"
        msg = f"Installed {app} {version} from {asset.name}: {check}. Commands: {', '.join(created) or 'none'}." + _skipped_note(skipped)
        if companions:
            msg += f" Also unpacked {', '.join(c.name for c in companions)} next to it."
        return OpResult(True, 0, msg, hint=ensure_user_path(self.store.bin))

    # ----- offline bundles -------------------------------------------------
    def _resolve_asset(self, name: str, version: str | None):  # pragma: no cover - overridden
        raise NotImplementedError

    def bundle_fetch(self, name: str, version: str | None, dest: Path) -> dict | OpResult:
        """Download (and verify) what ``install`` would unpack into ``dest``; a record for :meth:`install_bundled`."""
        target = self._resolve_asset(name, version)
        if isinstance(target, OpResult):
            return target
        app, source, ver, tag, asset, assets, _ = target
        files = []
        for a in [asset, *companion_assets(asset, assets, current_os(), current_arch())]:
            path, sha, verified_by, fail = self._fetch_verified(app, a, assets)
            if fail:
                return fail
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(dest / a.name))
            files.append({"name": a.name, "url": a.url, "sha256": sha, "verified_by": verified_by})
        return {"app": app, "source": source, "version": ver, "tag": tag, "files": files}

    def install_bundled(self, record: dict, folder: Path) -> OpResult:
        """Install from files a bundle carries (no network: their SHA256 was checked when the bundle was made)."""
        assets = [Asset(f["name"], f["url"], None, f"sha256:{f['sha256']}") for f in record["files"]]
        saved = self.downloader
        self.downloader = LocalDownloader({f["url"]: folder / f["name"] for f in record["files"]})
        self._digest_source = "bundle checksum, checked when the bundle was made"
        try:
            return self._install_asset(record["app"], record["source"], record.get("version"), record.get("tag"), assets[0], assets)
        finally:
            self.downloader = saved
            del self._digest_source


class LocalDownloader:
    """A Downloader that serves files already on disk (offline bundles), by URL."""

    def __init__(self, files: dict[str, Path]) -> None:
        self.files = files

    def fetch(self, url: str, dest: Path, expected_size: int | None = None, progress=None) -> DownloadResult:  # noqa: ANN001
        src = self.files.get(url)
        if src is None or not src.is_file():
            return DownloadResult(None, error=f"{url} is not in the bundle.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        return DownloadResult(dest, sha256_file(dest), dest.stat().st_size)


def _merge_companions(archives: list[Path], target: Path, staging: Path) -> None:
    """Unpack runtime-library archives and put their files next to the program's binaries."""
    for i, archive in enumerate(archives):
        tmp = staging.parent / f"{staging.name}.companion{i}"
        shutil.rmtree(tmp, ignore_errors=True)
        extract(archive, tmp, command_name="")
        for f in tmp.rglob("*"):
            if f.is_file() and not (target / f.name).exists():
                shutil.move(str(f), str(target / f.name))
        shutil.rmtree(tmp, ignore_errors=True)


def _cmp_key(v: str):
    from functools import cmp_to_key

    return cmp_to_key(compare_versions)(v)


def _skipped_note(skipped: list[str]) -> str:
    return f" Not linked (name taken): {', '.join(skipped)}." if skipped else ""


def _command_for(app: str) -> str:
    """Name for a bare-binary asset: the app name (``jq-windows-amd64.exe`` installs as ``jq.exe``)."""
    return command_of(app)


# ----- GitHub releases -----------------------------------------------------------------
class GithubBackend(DirectBackend):
    """Portable apps from GitHub releases."""

    name = "github"
    display = "GitHub releases"

    def canonical_version(self, version: str) -> str:
        return normalize_tag(version)

    # API
    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def _api(self, path: str):
        res = self.http.get_json(f"{GITHUB_API}{path}", headers=self._headers())
        hdr = res.headers or {}
        if res.status in (403, 429) and (hdr.get("x-ratelimit-remaining") == "0" or "rate limit" in str(res.data).lower()):
            raise SmartpmError("GitHub API rate limit reached.", hint=TOKEN_HINT)
        return res

    @staticmethod
    def _valid(name: str) -> bool:
        return bool(REPO_RE.match(name))

    def _repo(self, name: str):
        return self._api(f"/repos/{name}") if self._valid(name) else None

    def _releases(self, name: str) -> list[dict]:
        res = self._api(f"/repos/{name}/releases?per_page=100")
        return [r for r in res.data if not r.get("draft")] if res.ok and isinstance(res.data, list) else []

    def _release(self, name: str, version: str | None) -> dict | None:
        """Latest stable release, or the one matching ``version`` (tag in any common spelling)."""
        if version is None:
            res = self._api(f"/repos/{name}/releases/latest")
            return res.data if res.ok and isinstance(res.data, dict) else None
        repo = name.split("/", 1)[1]
        want = normalize_tag(version, repo)
        candidates = dict.fromkeys([version, f"v{want}", want, f"{repo}-{want}"])
        for tag in candidates:
            res = self._api(f"/repos/{name}/releases/tags/{quote(tag, safe='')}")
            if res.ok and isinstance(res.data, dict):
                return res.data
            if res.status is None:
                return None
        for rel in self._releases(name):
            if normalize_tag(rel.get("tag_name", ""), repo) == want:
                return rel
        return None

    def _newest_installable(self, name: str) -> tuple[dict, list[Asset], Asset] | None:
        """Newest stable release (by publish date) that has a file for this machine.

        Some projects publish every build as a prerelease (llama.cpp); only when no stable
        release fits is the newest fitting prerelease used.
        """
        releases = sorted(self._releases(name), key=lambda r: r.get("published_at") or "", reverse=True)
        for stable in (True, False):
            for rel in [r for r in releases if bool(r.get("prerelease")) != stable][:20]:
                assets = self._assets(rel)
                asset = self._pick(assets)
                if asset is not None:
                    return rel, assets, asset
        return None

    @staticmethod
    def _assets(release: dict) -> list[Asset]:
        return [Asset(a["name"], a["browser_download_url"], a.get("size"), a.get("digest"))
                for a in release.get("assets") or [] if a.get("name") and a.get("browser_download_url")]

    # queries
    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self._api(f"/search/repositories?q={quote(query)}&per_page={limit}")
        items = res.data.get("items", []) if res.ok and isinstance(res.data, dict) else []
        return [SearchResult("github", i["full_name"], None, description=i.get("description"))
                for i in items if i.get("full_name")][:limit]

    def resolve(self, name: str) -> str | None:
        res = self._repo(name)
        if res is not None and res.ok and isinstance(res.data, dict):
            return res.data.get("full_name") or name
        m = self._manifest(name)  # offline / renamed: what we installed
        return m.source if m else None

    def info(self, name: str) -> PackageInfo | None:
        res = self._repo(name)
        if res is None or not res.ok or not isinstance(res.data, dict):
            return None
        repo = res.data
        full = repo.get("full_name") or name
        short = full.split("/", 1)[1]
        latest = self._release(full, None)
        versions = [normalize_tag(r["tag_name"], short) for r in self._releases(full) if r.get("tag_name")]
        return PackageInfo(
            "github", full,
            normalize_tag(latest["tag_name"], short) if latest else None,
            display_name=repo.get("name"),
            publisher=(repo.get("owner") or {}).get("login"),
            description=repo.get("description"),
            homepage=repo.get("html_url"),
            license=(repo.get("license") or {}).get("spdx_id") if isinstance(repo.get("license"), dict) else repo.get("license"),
            versions=versions or None,
            extra={"tag": latest.get("tag_name") if latest else None, "archived": repo.get("archived"),
                   "stars": repo.get("stargazers_count")},
            repository=repo.get("html_url"),
        )

    def facts(self, name: str) -> PackageFacts:
        res = self._repo(name)
        if res is None or res.not_found:
            return PackageFacts(exists=False)
        if not res.ok or not isinstance(res.data, dict):
            return PackageFacts()
        repo = res.data
        full = repo.get("full_name") or name
        latest = self._release(full, None)
        downloads = sum(int(a.get("download_count") or 0) for a in (latest or {}).get("assets") or []) if latest else None
        return PackageFacts(
            exists=True,
            latest_version=normalize_tag(latest["tag_name"], full.split("/", 1)[1]) if latest else None,
            publisher=(repo.get("owner") or {}).get("login"),
            first_release=(repo.get("created_at") or "")[:10] or None,
            latest_release=((latest or {}).get("published_at") or "")[:10] or None,
            downloads=downloads,
            deprecated=bool(repo.get("archived")),
            license=(repo.get("license") or {}).get("spdx_id") if isinstance(repo.get("license"), dict) else None,
        )

    def software_key(self, name: str) -> str | None:
        return normalize_software(name.split("/")[-1])

    def dependents(self, name: str) -> list[str] | None:
        return []  # portable apps are standalone: nothing installed by smartpm depends on them

    def outdated(self) -> list[OutdatedPackage]:
        out = []
        for m in self.store.all():
            if m.ecosystem != self.name or not m.current:
                continue
            rel = self._release(m.source, None)
            if rel and rel.get("tag_name"):
                latest = normalize_tag(rel["tag_name"], m.source.split("/", 1)[1])
                if compare_versions(m.current, latest) < 0:
                    out.append(OutdatedPackage("github", m.source, m.current, latest))
        return out

    # actions
    def install(self, name: str, version: str | None = None) -> OpResult:
        target = self._resolve_asset(name, version)
        if isinstance(target, OpResult):
            return target
        app, source, ver, tag, asset, assets, prerelease = target
        result = self._install_asset(app, source, ver, tag, asset, assets)
        if result.ok and prerelease and version is None:
            result.message += f" Note: {tag} is a prerelease; {name} has no stable release with a build for this machine."
        return result

    def _resolve_asset(self, name: str, version: str | None):
        """(app, source, version, tag, asset, assets, prerelease) to install, or an OpResult saying why not."""
        if not self._valid(name):
            return OpResult(False, 2, f"'{name}' is not a GitHub repository (expected owner/repo).")
        short = name.split("/", 1)[1]
        rel = self._release(name, version)
        if rel is None:
            what = f"release {version}" if version else "a stable release"
            return OpResult(False, 1, f"{name} has no {what}.", hint=f"See available versions: smartpm info gh:{name}")
        tag = rel.get("tag_name") or version or ""
        assets = self._assets(rel)
        asset = self._pick(assets)
        if asset is None and version is None:
            # Some repos mark an unrelated release "latest" (llama.cpp): use the newest one that fits.
            newer = self._newest_installable(name)
            if newer:
                rel, assets, asset = newer
                tag = rel.get("tag_name") or ""
        if asset is None:
            names = ", ".join(a.name for a in assets[:12]) or "no files"
            return OpResult(False, 1, f"No asset in {name} {tag} fits this OS/CPU (has: {names}).",
                            hint="Pick a file yourself: smartpm install url:<download URL>")
        app = self._app_name(short, name)
        return app, name, normalize_tag(tag, short), tag, asset, assets, bool(rel.get("prerelease"))

    def upgrade(self, name: str) -> OpResult:
        m = self._manifest(name)
        if m is None:
            return OpResult(False, 1, f"{name} is not installed.")
        rel = self._release(m.source, None)
        if rel is not None and self._pick(self._assets(rel)) is None:
            newer = self._newest_installable(m.source)
            rel = newer[0] if newer else rel
        if rel is None:
            return OpResult(False, 1, f"Could not read the latest release of {m.source}.")
        latest = normalize_tag(rel["tag_name"], m.source.split("/", 1)[1])
        if m.current and compare_versions(m.current, latest) >= 0:
            return OpResult(True, 0, f"{m.app} {m.current} is the latest release.")
        return self.install(m.source, rel["tag_name"])  # the exact tag: no lookup by spelling


# ----- plain URLs --------------------------------------------------------------------------
URL_RE = re.compile(r"^https://[^\s\"'<>|^`{}\;]+$")
VERSION_IN_NAME = re.compile(r"(?<![A-Za-z])v?(\d+(?:\.\d+)+)")


def url_app_and_version(url: str) -> tuple[str, str | None, str]:
    """(app name, version or None, file name) guessed from the URL's file name."""
    fname = unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "download"
    stem = fname
    ext = asset_ext(fname)
    if ext and stem.lower().endswith(ext):
        stem = stem[: -len(ext)]
    m = VERSION_IN_NAME.search(stem)
    version = m.group(1) if m else None
    head = re.split(r"[-_.](?=v?\d)|[-_](?:windows|win64|win32|linux|darwin|macos|x86_64|amd64|x64|arm64|aarch64)", stem, maxsplit=1, flags=re.I)[0]
    app = re.sub(r"[^A-Za-z0-9._-]", "-", head).strip(".-").lower() or "app"
    return app, version, fname


class UrlBackend(DirectBackend):
    """A portable app downloaded from a fixed https URL."""

    name = "url"
    display = "Direct URL"
    supports_version_install = False
    version_install_hint = "A URL is one fixed file: install the URL of the version you want."

    def _display_name(self, m: AppManifest) -> str:
        return m.app

    def _valid(self, name: str) -> bool:
        return bool(URL_RE.match(name))

    def resolve(self, name: str) -> str | None:
        if self._valid(name):
            return name
        m = self._manifest(name)
        return m.app if m else None

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        return []

    def info(self, name: str) -> PackageInfo | None:
        if self._valid(name):
            app, version, fname = url_app_and_version(name)
            return PackageInfo("url", name, version, display_name=app, homepage=name, extra={"file": fname})
        m = self._manifest(name)
        if m is None:
            return None
        return PackageInfo("url", m.app, m.current, display_name=m.app, homepage=m.source,
                           versions=self.installed_versions(name))

    def facts(self, name: str) -> PackageFacts:
        # No registry behind a URL: existence and reputation are unknown (=> CAUTION).
        return PackageFacts()

    def outdated(self) -> list[OutdatedPackage]:
        return []  # nothing to compare a fixed URL against

    def install(self, name: str, version: str | None = None) -> OpResult:
        if not self._valid(name):
            return OpResult(False, 2, f"'{name}' is not an https URL.", hint="smartpm install url:https://example.com/tool-1.0-windows-x64.zip")
        app, source, ver, tag, asset, assets, _ = self._resolve_asset(name, version)
        return self._install_asset(app, source, ver, tag, asset, assets)

    def _resolve_asset(self, name: str, version: str | None):
        if not self._valid(name):
            return OpResult(False, 2, f"'{name}' is not an https URL.", hint="smartpm install url:https://example.com/tool-1.0-windows-x64.zip")
        app_guess, guessed_version, fname = url_app_and_version(name)
        asset = Asset(fname, name)
        siblings = [Asset(fname + ".sha256", name + ".sha256")]
        return self._app_name(app_guess, name), name, guessed_version, None, asset, siblings + [asset], False

    def upgrade(self, name: str) -> OpResult:
        m = self._manifest(name)
        if m is None:
            return OpResult(False, 1, f"{name} is not installed.")
        return OpResult(True, 0, "A URL install has no newer version; install the new URL instead.")
