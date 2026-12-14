"""Phase 3: the direct backends (GitHub releases, URLs) and smartpm's own installer engine."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from conftest import FIXTURES, FakeHttp, FakeRunner
from smartpm import cli
from smartpm.backends import Registry
from smartpm.backends import direct as direct_mod
from smartpm.backends.direct import GITHUB_API, GithubBackend, UrlBackend, normalize_tag, url_app_and_version
from smartpm.db import StateDB
from smartpm.direct.assets import Asset, checksum_candidates, digest_sha256, parse_checksum, pick_asset, score_asset
from smartpm.direct.download import Downloader, DownloadResult
from smartpm.direct.store import AppStore, extract, find_commands
from smartpm.engine import Engine
from smartpm.errors import SmartpmError
from smartpm.http import HttpResult
from smartpm.models import PackageRef
from smartpm.safety import SafetyChecker
from smartpm.spec import parse_ref


def release_assets(short: str) -> list[Asset]:
    d = json.loads((FIXTURES / f"github/release_{short}_latest.json").read_text(encoding="utf-8"))
    return [Asset(a["name"], a["browser_download_url"], a["size"], a["digest"]) for a in d["assets"]]


# ----- asset selection on real releases -------------------------------------------------
@pytest.mark.parametrize("short, os_name, arch, expected", [
    ("fzf", "windows", "x64", "fzf-0.75.0-windows_amd64.zip"),
    ("fzf", "windows", "arm64", "fzf-0.75.0-windows_arm64.zip"),
    ("fzf", "windows", "x86", None),  # no 32-bit build: never guess
    ("fzf", "linux", "x64", "fzf-0.75.0-linux_amd64.tar.gz"),
    ("fzf", "linux", "arm64", "fzf-0.75.0-linux_arm64.tar.gz"),
    ("fzf", "darwin", "arm64", "fzf-0.75.0-darwin_arm64.tar.gz"),
    ("jq", "windows", "x64", "jq-win64.exe"),
    ("jq", "windows", "arm64", "jq-windows-arm64.exe"),
    ("jq", "windows", "x86", "jq-windows-i386.exe"),
    ("jq", "linux", "x64", "jq-linux64"),
    ("jq", "darwin", "arm64", "jq-macos-arm64"),
    ("ripgrep", "windows", "x64", "ripgrep-16.0.0-x86_64-pc-windows-msvc.zip"),  # msvc over gnu
    ("ripgrep", "windows", "arm64", "ripgrep-16.0.0-aarch64-pc-windows-msvc.zip"),
    ("ripgrep", "linux", "x64", "ripgrep-16.0.0-x86_64-unknown-linux-musl.tar.gz"),  # static build
    ("ripgrep", "linux", "arm64", "ripgrep-16.0.0-aarch64-unknown-linux-musl.tar.gz"),
    ("ripgrep", "darwin", "x64", "ripgrep-16.0.0-x86_64-apple-darwin.tar.gz"),
])
def test_pick_asset_real_releases(short, os_name, arch, expected):
    picked = pick_asset(release_assets(short), os_name, arch)
    assert (picked.name if picked else None) == expected


def test_asset_rules():
    assert score_asset("fzf-0.75.0-linux_armv7.tar.gz", "linux", "arm64") is None
    assert score_asset("jq-1.8.2.tar.gz", "linux", "x64") is None  # source archive (no OS in name)
    assert score_asset("fzf_0.75.0_amd64.deb", "linux", "x64") is None
    assert score_asset("tool-setup-x64.exe", "windows", "x64") < score_asset("tool-x64.exe", "windows", "x64")
    # .zip beats .msi for the same build
    assert score_asset("fzf-0.75.0-windows_amd64.zip", "windows", "x64") > score_asset("fzf-0.75.0-windows_amd64.msi", "windows", "x64")
    # Windows ARM can run x64 builds when nothing native exists
    assert pick_asset([Asset("t-windows-x86_64.zip", "u")], "windows", "arm64").name == "t-windows-x86_64.zip"


# ----- checksum files -------------------------------------------------------------------
def test_checksum_files_real_formats():
    fzf = (FIXTURES / "github/fzf_0.75.0_checksums.txt").read_text(encoding="utf-8")
    assert parse_checksum(fzf, "fzf-0.75.0-windows_amd64.zip").startswith("e3fb809d48094")
    jq = (FIXTURES / "github/jq_sha256sum.txt").read_text(encoding="utf-8")
    assert parse_checksum(jq, "jq-windows-amd64.exe").startswith("a6fc67fedaf91")
    assert parse_checksum(jq, "nope.zip") is None
    # ripgrep publishes CertUtil output: "SHA256 hash of <file>:" then the bare hash
    rg = (FIXTURES / "github/ripgrep-16.0.0-x86_64-pc-windows-msvc.zip.sha256").read_bytes().decode("utf-8")
    assert parse_checksum(rg, "ripgrep-16.0.0-x86_64-pc-windows-msvc.zip", single_file=True).startswith("f418ae83e6304")
    bsd = "SHA256 (tool.zip) = " + "ab" * 32
    assert parse_checksum(bsd, "tool.zip") == "ab" * 32
    assert digest_sha256("sha256:" + "CD" * 32) == "cd" * 32 and digest_sha256("sha512:xx") is None


def test_checksum_candidates_prefer_per_asset_file():
    assets = release_assets("ripgrep")
    cands = checksum_candidates(assets, "ripgrep-16.0.0-x86_64-pc-windows-msvc.zip")
    assert cands[0].name == "ripgrep-16.0.0-x86_64-pc-windows-msvc.zip.sha256"
    assert [c.name for c in checksum_candidates(release_assets("fzf"), "fzf-0.75.0-windows_amd64.zip")] == ["fzf_0.75.0_checksums.txt"]


# ----- refs and names -------------------------------------------------------------------
def test_refs_for_direct_backends():
    r = parse_ref("gh:junegunn/fzf@v0.74.5")
    assert (r.ecosystem, r.name, r.version) == ("github", "junegunn/fzf", "v0.74.5")
    u = parse_ref("https://example.com/dl/tool-1.2.3-windows-x64.zip")
    assert (u.ecosystem, u.name, u.version) == ("url", "https://example.com/dl/tool-1.2.3-windows-x64.zip", None)
    assert parse_ref("url:tool").name == "tool"  # installed app name
    with pytest.raises(SmartpmError, match="https"):
        parse_ref("url:http://example.com/x.zip")
    with pytest.raises(SmartpmError):
        parse_ref("url:https://example.com/x.zip;calc")
    assert normalize_tag("v0.75.0") == "0.75.0" and normalize_tag("jq-1.8.2", "jq") == "1.8.2"
    assert normalize_tag("16.0.0") == "16.0.0" and normalize_tag("nightly") == "nightly"
    assert url_app_and_version("https://x.org/d/tool-1.2.3-windows-x64.zip") == ("tool", "1.2.3", "tool-1.2.3-windows-x64.zip")
    assert url_app_and_version("https://x.org/d/mytool_windows_amd64.exe")[:2] == ("mytool", None)


# ----- extraction and shims ---------------------------------------------------------------
def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_extract_flattens_and_finds_commands(tmp_path):
    archive = tmp_path / "tool.zip"
    archive.write_bytes(make_zip({"tool-1.0/tool.exe": b"MZ", "tool-1.0/bin/tool-extra.exe": b"MZ",
                                  "tool-1.0/docs/readme.txt": b"x", "tool-1.0/docs/extra/deep.exe": b"MZ",
                                  "tool-1.0/unins000.exe": b"MZ"}))
    dest = tmp_path / "out"
    extract(archive, dest, "tool")
    assert (dest / "tool.exe").exists()  # single top folder lifted
    assert find_commands(dest, windows=True) == ["bin/tool-extra.exe", "tool.exe"]  # not docs/, not unins


def test_extract_rejects_path_traversal(tmp_path):
    archive = tmp_path / "evil.zip"
    archive.write_bytes(make_zip({"../escape.exe": b"MZ"}))
    with pytest.raises(SmartpmError, match="escapes"):
        extract(archive, tmp_path / "out", "evil")
    tgz = tmp_path / "evil.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        info = tarfile.TarInfo("../../escape")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"hi"))
    with pytest.raises(SmartpmError, match="escapes"):
        extract(tgz, tmp_path / "out2", "evil")


def test_bare_binary_is_renamed_to_the_app(tmp_path):
    exe = tmp_path / "jq-windows-amd64.exe"
    exe.write_bytes(b"MZ")
    extract(exe, tmp_path / "out", "jq")
    assert find_commands(tmp_path / "out", windows=True) == ["jq.exe"]


def test_windows_shims_and_ownership(tmp_path):
    from smartpm.direct.store import AppManifest, VersionRecord

    store = AppStore(tmp_path, windows=True)
    a = AppManifest("fzf", "github", "junegunn/fzf", "0.75.0",
                    {"0.75.0": VersionRecord("0.75.0", "v0.75.0", "a.zip", "u", "h", "github digest", ["fzf.exe"])})
    assert store.write_shims(a) == (["fzf"], [])
    text = (tmp_path / "bin" / "fzf.cmd").read_text(encoding="utf-8")
    assert "smartpm-shim app=fzf" in text and r'"%~dp0..\apps\fzf\0.75.0\fzf.exe" %*' in text
    b = AppManifest("other", "url", "https://x/fzf.zip", "1",
                    {"1": VersionRecord("1", None, "fzf.zip", "u", "h", None, ["fzf.exe"])})
    assert store.write_shims(b) == ([], ["fzf (owned by fzf)"])  # never steals another app's command
    assert store.remove_shims("fzf") == ["fzf"] and not (tmp_path / "bin" / "fzf.cmd").exists()


# ----- downloads ---------------------------------------------------------------------------
def test_download_resumes_with_range(tmp_path):
    body = os.urandom(5000)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("range"))
        start = int(request.headers["range"].split("=")[1].rstrip("-")) if "range" in request.headers else 0
        return httpx.Response(206 if start else 200, content=body[start:])

    dest = tmp_path / "f.zip"
    (tmp_path / "f.zip.part").write_bytes(body[:2000])
    res = Downloader(transport=httpx.MockTransport(handler)).fetch("https://x/f.zip", dest, len(body))
    assert res.error is None and res.resumed and seen == ["bytes=2000-"]
    assert res.sha256 == hashlib.sha256(body).hexdigest() and dest.read_bytes() == body


def test_download_restarts_when_range_ignored_and_checks_size(tmp_path):
    body = b"x" * 100
    dl = Downloader(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    (tmp_path / "f.part").write_bytes(b"garbage")
    res = dl.fetch("https://x/f", tmp_path / "f", 100)
    assert res.error is None and not res.resumed and (tmp_path / "f").read_bytes() == body
    short = Downloader(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 10)))
    assert "incomplete" in short.fetch("https://x/g", tmp_path / "g", 100).error
    assert "non-HTTPS" in Downloader().fetch("http://x/f", tmp_path / "h").error


# ----- full pipeline over a fake GitHub ----------------------------------------------------------
class FakeDownloader:
    """Serves bytes by URL, like Downloader.fetch (no network)."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.fetched: list[str] = []

    def fetch(self, url, dest: Path, expected_size=None, progress=None) -> DownloadResult:
        self.fetched.append(url)
        if url not in self.files:
            return DownloadResult(None, error=f"Download failed: HTTP 404 for {url}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.files[url])
        return DownloadResult(dest, hashlib.sha256(self.files[url]).hexdigest(), len(self.files[url]))


class RecordingHttp(FakeHttp):
    """FakeHttp that also records the headers sent with each request."""

    def __init__(self, routes=None) -> None:
        super().__init__(routes)
        self.sent_headers: list[tuple[str, dict]] = []

    def get_json(self, url, headers=None):
        self.sent_headers.append((url, dict(headers or {})))
        if url not in self.routes and url.startswith(GITHUB_API):
            return HttpResult(404, {"message": "Not Found"})  # like the real API
        return super().get_json(url, headers)


DL = "https://github.com/acme/tool/releases/download"


def fake_github(versions=("1.0.0", "2.0.0"), checksum_file=True, digest=True, tamper=None):
    """A fake acme/tool repo whose releases contain real zip files; returns (http, downloader)."""
    routes, files, releases = {}, {}, []
    for v in versions:
        zbytes = make_zip({f"tool-{v}/tool.exe": f"MZ tool {v}".encode(), f"tool-{v}/README.md": b"hi"})
        sha = hashlib.sha256(zbytes).hexdigest()
        zname = f"tool-{v}-windows_amd64.zip"
        files[f"{DL}/v{v}/{zname}"] = zbytes if tamper != v else zbytes + b"tampered"
        assets = [{"name": zname, "size": None, "digest": f"sha256:{sha}" if digest else None,
                   "download_count": 1000, "browser_download_url": f"{DL}/v{v}/{zname}"},
                  {"name": f"tool-{v}-linux_amd64.tar.gz", "size": 1, "digest": None, "download_count": 5,
                   "browser_download_url": f"{DL}/v{v}/tool-{v}-linux_amd64.tar.gz"}]
        if checksum_file:
            cname = f"tool_{v}_checksums.txt"
            assets.append({"name": cname, "size": 1, "digest": None, "download_count": 1, "browser_download_url": f"{DL}/v{v}/{cname}"})
            routes[f"{DL}/v{v}/{cname}"] = HttpResult(200, f"{sha}  {zname}\n{'0' * 64}  tool-{v}-linux_amd64.tar.gz\n")
        rel = {"tag_name": f"v{v}", "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z", "assets": assets}
        releases.append(rel)
        routes[f"{GITHUB_API}/repos/acme/tool/releases/tags/v{v}"] = HttpResult(200, rel)
    routes[f"{GITHUB_API}/repos/acme/tool"] = HttpResult(200, {
        "full_name": "acme/tool", "name": "tool", "owner": {"login": "acme"}, "created_at": "2020-01-01T00:00:00Z",
        "archived": False, "description": "A tool", "html_url": "https://github.com/acme/tool", "license": {"spdx_id": "MIT"}})
    routes[f"{GITHUB_API}/repos/acme/tool/releases/latest"] = HttpResult(200, releases[-1])
    routes[f"{GITHUB_API}/repos/acme/tool/releases?per_page=100"] = HttpResult(200, list(reversed(releases)))
    routes[f"{GITHUB_API}/repos/nobody/nothing"] = HttpResult(404, {"message": "Not Found"})
    return RecordingHttp(routes), FakeDownloader(files)


@pytest.fixture
def gh_engine(tmp_path, monkeypatch):
    """Engine with the real github/url backends over a fake GitHub (Windows x64 view)."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    http, downloader = fake_github()
    monkeypatch.setattr(direct_mod, "Downloader", lambda: downloader)
    registry = Registry(runner=FakeRunner(), http=http, classes={"github": GithubBackend, "url": UrlBackend})
    engine = Engine(registry, StateDB(tmp_path / "s.db"), SafetyChecker(http, popular={}))
    engine.fake = (http, downloader)  # type: ignore[attr-defined]
    return engine


def apps_root() -> Path:
    return Path(os.environ["SMARTPM_HOME"]) / "apps"


def test_install_latest_verifies_checksum_and_creates_shim(gh_engine):
    out = gh_engine.install(PackageRef("github", "acme/tool"))
    assert out.ok, out.message
    assert out.to_version == "2.0.0" and "SHA256 verified (checksums file)" in out.message
    assert (apps_root() / "tool" / "2.0.0" / "tool.exe").read_bytes() == b"MZ tool 2.0.0"
    shim = Path(os.environ["SMARTPM_HOME"]) / "bin" / "tool.cmd"
    assert r"apps\tool\2.0.0\tool.exe" in shim.read_text(encoding="utf-8")
    assert not list((Path(os.environ["SMARTPM_HOME"]) / "cache").rglob("*.zip"))  # download cleaned up


def test_downgrade_side_by_side_use_upgrade_and_rollback(gh_engine):
    gh_engine.install(PackageRef("github", "acme/tool"))
    down = gh_engine.install(PackageRef("github", "acme/tool", "v1.0.0"))  # any tag spelling
    assert down.ok and (down.from_version, down.to_version) == ("2.0.0", "1.0.0")
    assert sorted(p.name for p in (apps_root() / "tool").iterdir() if p.is_dir()) == ["1.0.0", "2.0.0"]
    shim = Path(os.environ["SMARTPM_HOME"]) / "bin" / "tool.cmd"
    assert r"tool\1.0.0\tool.exe" in shim.read_text(encoding="utf-8")
    # switching back needs no download
    _, downloader = gh_engine.fake
    fetched = len(downloader.fetched)
    used = gh_engine.use(PackageRef("github", "acme/tool", "2.0.0"))
    assert used.ok and used.to_version == "2.0.0" and len(downloader.fetched) == fetched
    # rollback undoes the switch
    rb = gh_engine.rollback()
    assert rb.ok and rb.to_version == "1.0.0"
    up = gh_engine.upgrade(PackageRef("github", "acme/tool"))
    assert up.ok and up.to_version == "2.0.0"
    assert gh_engine.upgrade(PackageRef("github", "acme/tool")).skipped  # already latest


def test_uninstall_removes_every_version_and_shim(gh_engine):
    gh_engine.install(PackageRef("github", "acme/tool"))
    gh_engine.install(PackageRef("github", "acme/tool", "1.0.0"))
    out = gh_engine.uninstall(PackageRef("github", "acme/tool"))
    assert out.ok and out.to_version is None
    assert not (apps_root() / "tool").exists()
    assert not (Path(os.environ["SMARTPM_HOME"]) / "bin" / "tool.cmd").exists()


def test_checksum_mismatch_installs_nothing(tmp_path, monkeypatch, gh_engine):
    http, downloader = fake_github(tamper="2.0.0")
    b = GithubBackend(FakeRunner(), http, downloader=downloader)
    res = b.install("acme/tool")
    assert not res.ok and "SHA256 mismatch" in res.message
    assert not (apps_root() / "tool" / "2.0.0").exists()
    assert not list((Path(os.environ["SMARTPM_HOME"]) / "cache").rglob("*.zip"))


def test_checksum_sources_must_agree_and_unverified_is_reported(gh_engine, monkeypatch):
    http, downloader = fake_github(digest=False, checksum_file=False)
    res = GithubBackend(FakeRunner(), http, downloader=downloader).install("acme/tool")
    assert res.ok and "no published checksum; recorded SHA256" in res.message
    http, downloader = fake_github()
    http.routes[f"{DL}/v2.0.0/tool_2.0.0_checksums.txt"] = HttpResult(200, f"{'1' * 64}  tool-2.0.0-windows_amd64.zip\n")
    fresh = AppStore(Path(os.environ["SMARTPM_HOME"]) / "other", windows=True)  # nothing installed yet
    res = GithubBackend(FakeRunner(), http, store=fresh, downloader=downloader).install("acme/tool", "2.0.0")
    assert not res.ok and "refusing to install" in res.message and downloader.fetched == []


def test_missing_repo_is_blocked_and_token_only_goes_to_api(gh_engine, monkeypatch):
    with pytest.raises(SmartpmError, match="Blocked"):
        gh_engine.install(PackageRef("github", "nobody/nothing"))
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    http, downloader = gh_engine.fake
    http.sent_headers.clear()
    gh_engine.install(PackageRef("github", "acme/tool"))
    api_calls = [h for url, h in http.sent_headers if url.startswith(GITHUB_API)]
    assert api_calls and all(h.get("Authorization") == "Bearer t0ken" for h in api_calls)
    assert all(not u.startswith(GITHUB_API) for u in downloader.fetched)  # downloads carry no token


def test_rate_limit_gives_token_hint(monkeypatch):
    http = FakeHttp({f"{GITHUB_API}/repos/acme/tool": HttpResult(403, {"message": "API rate limit exceeded"}, {"x-ratelimit-remaining": "0"})})
    with pytest.raises(SmartpmError, match="rate limit") as exc:
        GithubBackend(FakeRunner(), http).facts("acme/tool")
    assert "GITHUB_TOKEN" in exc.value.hint


def test_facts_and_info_from_repo(gh_engine):
    http, _ = gh_engine.fake
    b = GithubBackend(FakeRunner(), http)
    facts = b.facts("acme/tool")
    assert facts.exists and facts.latest_version == "2.0.0" and facts.publisher == "acme" and facts.downloads == 1006
    info = b.info("acme/tool")
    assert info.versions == ["2.0.0", "1.0.0"] and info.license == "MIT"
    assert b.facts("nobody/nothing").exists is False


def test_url_install_and_uninstall_by_app_name(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    url = "https://downloads.example.com/mytool-3.1.0-windows-x64.zip"
    zbytes = make_zip({"mytool.exe": b"MZ"})
    http = FakeHttp({url + ".sha256": HttpResult(200, hashlib.sha256(zbytes).hexdigest() + "\n")})
    b = UrlBackend(FakeRunner(), http, downloader=FakeDownloader({url: zbytes}))
    res = b.install(url)
    assert res.ok and "verified (checksums file)" in res.message
    assert b.installed_version(url) == "3.1.0" and b.installed_version("mytool") == "3.1.0"
    assert [p.name for p in b.installed()] == ["mytool"]
    assert b.facts(url).exists is None  # no registry behind a URL: CAUTION, not ALLOW
    assert b.uninstall("mytool").ok and b.installed() == []


def test_cli_use_command(gh_engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: gh_engine)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["--yes", "install", "gh:acme/tool@1.0.0"]).exit_code == 0
    assert runner.invoke(cli.app, ["--yes", "install", "gh:acme/tool@2.0.0"]).exit_code == 0
    res = runner.invoke(cli.app, ["--json", "use", "gh:acme/tool@1.0.0"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["to_version"] == "1.0.0"
    missing = runner.invoke(cli.app, ["use", "gh:acme/tool@9.9.9"])
    assert missing.exit_code == 1
