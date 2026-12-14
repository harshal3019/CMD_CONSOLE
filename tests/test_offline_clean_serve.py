"""Phase 7 batch C: offline bundles, ``smartpm clean``, ``smartpm serve``."""

from __future__ import annotations

import io
import json
import os
import threading
import zipfile
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from conftest import FakeBackend, FakeHttp, FakeRunner
from smartpm import bundle, clean, cli, serve
from smartpm.backends import Registry
from smartpm.backends.apt import parse_apt_autoremove
from smartpm.backends.brew import parse_brew_autoremove
from smartpm.backends.direct import GithubBackend
from smartpm.backends.npm import NpmBackend
from smartpm.backends.pacman import PacmanBackend
from smartpm.backends.pypi import PypiBackend
from smartpm.db import StateDB
from smartpm.direct.store import AppStore
from smartpm.engine import Engine
from smartpm.errors import SmartpmError
from smartpm.models import CacheInfo, InstalledPackage, OpResult, PackageRef
from smartpm.policy import Policy
from smartpm.runner import RunResult
from smartpm.safety import SafetyChecker
from smartpm.setupfile import parse_setup


# ----- bundles ------------------------------------------------------------------------------------
class BundlingFake(FakeBackend):
    """FakeBackend that can fetch into a folder and install from it."""

    def bundle_fetch(self, name, version, dest: Path):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{name}-{version}.pkg").write_bytes(f"{name} {version}".encode())
        return {"spec": f"{name}=={version}"}

    def install_bundled(self, record, folder: Path, name, version):
        if not (folder / f"{name}-{version}.pkg").is_file():
            return OpResult(False, 1, "file missing")
        return self.install(name, version)


@pytest.fixture
def bundling(engine, monkeypatch):
    fake = BundlingFake()
    engine.registry._cache = {}
    engine.registry.classes["fake"] = BundlingFake
    monkeypatch.setattr(engine.registry, "get", lambda name, *a, **k: fake)
    monkeypatch.setattr(bundle, "BUNDLEABLE", ("fake",))
    monkeypatch.setattr(engine, "backend_for", lambda name, *a, **k: fake)
    return engine, fake


def make_bundle(engine, folder: Path):
    setup = parse_setup({"packages": ["fake:tool@2.0", {"ref": "fake:lib", "pin": True}]})
    return bundle.create(engine, setup, folder)


def test_bundle_create_and_install(tmp_path, bundling):
    engine, fake = bundling
    result = make_bundle(engine, tmp_path / "b")
    assert [(i.name, i.version) for i in result.items] == [("tool", "2.0"), ("lib", "0.1")] and result.skipped == []
    data = json.loads((tmp_path / "b" / "bundle.json").read_text(encoding="utf-8"))
    assert set(data["files"]) == {"npm-cache/tool-2.0.pkg", "npm-cache/lib-0.1.pkg"} and data["items"][1]["pin"] is True
    outcomes = bundle.install(engine, tmp_path / "b")
    assert all(o.ok for o in outcomes) and fake.state == {"tool": "2.0", "lib": "0.1"}
    assert engine.db.get_pin("fake", "lib")
    assert engine.db.history(limit=5)[-1].detail == "bundle b"
    again = bundle.install(engine, tmp_path / "b")
    assert all(o.skipped for o in again)  # idempotent


def test_bundle_refuses_tampered_or_foreign_bundles(tmp_path, bundling, monkeypatch):
    engine, fake = bundling
    make_bundle(engine, tmp_path / "b")
    (tmp_path / "b" / "npm-cache" / "tool-2.0.pkg").write_bytes(b"evil")
    (tmp_path / "b" / "npm-cache" / "extra.exe").write_bytes(b"MZ")
    with pytest.raises(SmartpmError, match="does not match") as exc:
        bundle.install(engine, tmp_path / "b")
    assert "changed since" in exc.value.message and "not part of the bundle: npm-cache/extra.exe" in exc.value.message
    assert fake.state == {}
    make_bundle(engine, tmp_path / "c")
    monkeypatch.setattr(bundle, "current_os", lambda: "plan9")
    with pytest.raises(SmartpmError, match="made for"):
        bundle.install(engine, tmp_path / "c")
    assert len(bundle.install(engine, tmp_path / "c", force_platform=True)) == 2
    with pytest.raises(SmartpmError, match="not empty"):
        make_bundle(engine, tmp_path / "c")
    with pytest.raises(SmartpmError, match="not a smartpm bundle"):
        bundle.load(tmp_path)


def test_bundle_policy_applies_on_the_offline_machine(tmp_path, bundling):
    engine, fake = bundling
    make_bundle(engine, tmp_path / "b")
    engine.policy = Policy(source="t", deny_packages=["fake:tool"])
    outcomes = bundle.install(engine, tmp_path / "b")
    assert [o.ok for o in outcomes] == [False, True] and outcomes[0].blocked and "tool" not in fake.state


def test_bundle_skips_managers_without_local_installs(tmp_path, engine):
    setup = parse_setup({"packages": ["fake:tool"]})
    result = bundle.create(engine, setup, tmp_path / "b")  # FakeBackend is not bundleable by default
    assert result.items == [] and "cannot install from local files" in result.skipped[0]["reason"]


def test_pypi_and_npm_bundle_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "python")
    runner = FakeRunner(["python", "npm"], {("python", "-c"): RunResult([], 0, "cp313 win-amd64\n", "")})
    pypi = PypiBackend(runner, FakeHttp())
    rec = pypi.bundle_fetch("requests", "2.32.3", tmp_path / "pypi")
    assert ["python", "-m", "pip", "download", "requests==2.32.3", "-d", str(tmp_path / "pypi"), "--disable-pip-version-check"] in runner.calls
    assert rec["python"] == "cp313"
    pypi.install_bundled(rec, tmp_path / "pypi", "requests", "2.32.3")
    assert runner.calls[-1] == ["python", "-m", "pip", "install", "--no-index", "--find-links", str(tmp_path / "pypi"), "requests==2.32.3",
                                "--disable-pip-version-check"]
    npm = NpmBackend(runner, FakeHttp())
    rec = npm.bundle_fetch("is-odd", "3.0.1", tmp_path / "npm-cache")
    fetch = runner.calls[-1]
    assert fetch[:3] == ["npm", "install", "-g"] and "--cache" in fetch and "--ignore-scripts" in fetch and "--prefix" in fetch
    npm.install_bundled(rec, tmp_path / "npm-cache", "is-odd", "3.0.1")
    assert runner.calls[-1][:6] == ["npm", "install", "-g", "is-odd@3.0.1", "--offline", "--cache"] and runner.calls[-1][-1] == "--ignore-scripts"


def test_direct_install_from_bundle_needs_no_network(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("tool.exe", b"MZ tool 1.0")
    folder = tmp_path / "github" / "acme-tool"
    folder.mkdir(parents=True)
    (folder / "tool-1.0-windows-x64.zip").write_bytes(buf.getvalue())
    import hashlib
    sha = hashlib.sha256(buf.getvalue()).hexdigest()
    record = {"app": "tool", "source": "acme/tool", "version": "1.0", "tag": "v1.0",
              "files": [{"name": "tool-1.0-windows-x64.zip", "url": "https://github.com/acme/tool/releases/download/v1.0/tool-1.0-windows-x64.zip",
                         "sha256": sha, "verified_by": "checksums file"}]}
    http = FakeHttp()
    b = GithubBackend(FakeRunner(), http, store=AppStore(tmp_path / "store", windows=True))
    res = b.install_bundled(record, folder)
    assert res.ok and "bundle checksum" in res.message, res.message
    assert (tmp_path / "store" / "apps" / "tool" / "1.0" / "tool.exe").is_file()
    assert http.calls == []  # nothing fetched from the network
    record["files"][0]["sha256"] = "0" * 64
    b2 = GithubBackend(FakeRunner(), FakeHttp(), store=AppStore(tmp_path / "store2", windows=True))
    assert "SHA256 mismatch" in b2.install_bundled(record, folder).message


def test_bundle_cli(tmp_path, bundling, monkeypatch):
    engine, fake = bundling
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    (tmp_path / "setup.yaml").write_text("packages: [fake:tool@2.0]\n", encoding="utf-8")
    res = CliRunner().invoke(cli.app, ["--json", "bundle", "create", str(tmp_path / "setup.yaml"), str(tmp_path / "b")])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["files"] == 1
    res = CliRunner().invoke(cli.app, ["--json", "--yes", "bundle", "install", str(tmp_path / "b")])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["results"][0]["to_version"] == "2.0"


# ----- clean --------------------------------------------------------------------------------------
def test_orphan_parsers():
    apt = "NOTE: This is only a simulation!\nRemv libllvm15 [1:15.0.7-0ubuntu0.22.04.3]\nRemv libz3-4 [4.8.12-1]\n"
    assert parse_apt_autoremove(apt) == ["libllvm15", "libz3-4"]
    brew = "==> Would autoremove 2 unneeded formulae:\nlibyaml\nopenssl@1.1\n"
    assert parse_brew_autoremove(brew) == ["libyaml", "openssl@1.1"]
    assert parse_brew_autoremove("") == []
    pac = PacmanBackend(FakeRunner(["pacman"], {("pacman", "-Qdtq"): RunResult([], 1, "", "")}), FakeHttp())
    assert pac.orphans() == []


class CleaningFake(FakeBackend):
    cleaned = 0

    def __init__(self, *a, cache: Path | None = None, **k):
        super().__init__(*a, **k)
        self.cache = cache

    def cache_info(self):
        return CacheInfo(self.name, str(self.cache), sum(p.stat().st_size for p in self.cache.rglob("*") if p.is_file()), "fake cache clean")

    def clean_cache(self):
        for p in self.cache.rglob("*"):
            if p.is_file():
                p.unlink()
        return OpResult(True, 0, "cleaned")

    def orphans(self):
        return ["lib"] if "lib" in self.state else []


def test_clean_scan_and_run(tmp_path, engine, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "a.whl").write_bytes(b"x" * 1000)
    fake = CleaningFake(cache=cache)
    fake.state.update({"tool": "3.0", "lib": "0.1"})
    monkeypatch.setattr(engine.registry, "available", lambda: [fake])
    monkeypatch.setattr(engine, "backend_for", lambda name, *a, **k: fake)
    monkeypatch.setattr(engine.registry, "get", lambda name, *a, **k: fake)
    report = clean.scan(engine, ecosystems=["fake"])
    assert [(c.ecosystem, c.size) for c in report.caches] == [("fake", 1000)] and report.reclaimable == 1000
    assert [o.name for o in report.orphans] == ["lib"]
    out = clean.run(engine, report)
    assert all(o.ok for o in out) and not list(cache.rglob("*.whl")) and "lib" not in fake.state
    ops = [(h.op, h.name) for h in engine.db.history(limit=5)]
    assert ("clean", "cache") in ops and ("uninstall", "lib") in ops


def test_clean_duplicates_need_keep(engine, monkeypatch):
    from smartpm import insight
    from smartpm.insight import DuplicateGroup

    group = DuplicateGroup("git", [InstalledPackage("winget", "Git.Git", "2.47.0"), InstalledPackage("scoop", "git", "2.47.0")])
    monkeypatch.setattr(insight, "find_duplicates", lambda registry, installed=None: [group])
    monkeypatch.setattr(engine.registry, "available", lambda: [])
    listed = clean.scan(engine, ("duplicates",))
    assert [d.remove for d in listed.duplicates] == [False, False]
    keep = clean.scan(engine, ("duplicates",), keep="winget")
    assert [(d.ecosystem, d.remove) for d in keep.duplicates] == [("winget", False), ("scoop", True)]
    assert all(not d.remove for d in clean.scan(engine, ("duplicates",), keep="choco").duplicates)  # keep must be one of them


def test_clean_cli_dry_run_json(tmp_path, engine, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "x").write_bytes(b"12345")
    fake = CleaningFake(cache=cache)
    monkeypatch.setattr(engine.registry, "available", lambda: [fake])
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    res = CliRunner().invoke(cli.app, ["--json", "clean", "--caches", "--dry-run", "-e", "fake"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["caches"][0]["size"] == 5 and data["dry_run"] and (cache / "x").exists()


# ----- serve ----------------------------------------------------------------------------------------
def test_token_is_created_once_and_renewable():
    first = serve.get_token()
    assert len(first) >= 40 and serve.get_token() == first
    assert serve.get_token(renew=True) != first


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    from smartpm import spec

    monkeypatch.setitem(spec.ALIASES, "fake", "fake")
    registry = Registry(runner=FakeRunner(["fake"]), http=FakeHttp(), classes={"fake": FakeBackend})
    registry.default_order = lambda: [registry.get("fake")]  # type: ignore[method-assign]

    def factory() -> Engine:  # a fresh engine per request, like the real server
        return Engine(registry, StateDB(tmp_path / "state.db"), SafetyChecker(FakeHttp(), popular={"fake": ["toolkit"]}))

    now = [1000.0]
    return serve.Api(factory, clock=lambda: now[0]), registry.get("fake"), now


def test_plan_then_confirm(api_env):
    api, fake, now = api_env
    plan = api.plan({"action": "install", "refs": ["fake:tool", "fake:nope"]})
    assert [(i["ref"], i["will"]) for i in plan["items"]] == [("fake:tool", "install"), ("fake:nope", "refused")]
    assert plan["plan_id"] and plan["say"].startswith("I will install fake:tool 3.0") and "can't install fake:nope" in plan["say"]
    assert fake.state == {}  # planning changes nothing
    done = api.confirm({"plan_id": plan["plan_id"]})
    assert done["ok"] and fake.state == {"tool": "3.0"} and done["results"][0]["to_version"] == "3.0"
    with pytest.raises(serve.ApiError, match="Unknown or expired"):
        api.confirm({"plan_id": plan["plan_id"]})  # single use
    up = api.plan({"action": "upgrade", "refs": ["fake:tool"]})
    assert up["items"][0]["will"] == "nothing" and up["plan_id"] is None
    rm = api.plan({"action": "uninstall", "refs": ["fake:tool"]})
    now[0] += serve.PLAN_TTL_SECONDS + 1
    with pytest.raises(serve.ApiError, match="expired"):
        api.confirm({"plan_id": rm["plan_id"]})
    assert fake.state == {"tool": "3.0"}
    assert api.history({"limit": ["5"]})["history"][0]["name"] == "tool"


def test_api_validation(api_env):
    api, _, _ = api_env
    assert api.handle("POST", "/v1/plan", {"action": "format-disk", "refs": ["x"]})[0] == 400
    assert api.handle("POST", "/v1/plan", {"action": "install", "refs": []})[0] == 400
    assert api.handle("POST", "/v1/check", {})[0] == 400
    assert api.handle("GET", "/v1/nothing", None)[0] == 404
    assert api.handle("GET", "/v1/plan", None)[0] == 405
    status, body = api.handle("POST", "/v1/check", {"ref": "fake:tool"})
    assert status == 200 and body["verdict"] == "ALLOW"
    assert api.handle("POST", "/v1/recommend", {"task": "zzzz-nothing-matches"})[0] == 200


def test_http_server_auth_and_guards(api_env):
    api, fake, _ = api_env
    server = serve.make_server(api, "t" * 43, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    auth = {"Authorization": "Bearer " + "t" * 43}
    try:
        with httpx.Client(timeout=10, trust_env=False) as c:
            assert c.get(base + "/v1/health").json()["ok"] is True
            assert c.post(base + "/v1/check", json={"ref": "fake:tool"}).status_code == 401
            assert c.post(base + "/v1/check", json={"ref": "fake:tool"}, headers={"Authorization": "Bearer wrong"}).status_code == 401
            assert c.get(base + "/v1/history", headers={**auth, "Host": "attacker.example"}).status_code == 403
            assert c.post(base + "/v1/check", content=b"ref=x", headers={**auth, "Content-Type": "text/plain"}).status_code == 415
            assert c.options(base + "/v1/plan", headers=auth).status_code == 405
            plan = c.post(base + "/v1/plan", json={"action": "install", "refs": ["fake:lib"]}, headers=auth).json()
            done = c.post(base + "/v1/confirm", json={"plan_id": plan["plan_id"]}, headers=auth).json()
            assert done["ok"] and fake.state.get("lib") == "0.1"
            big = c.post(base + "/v1/check", content=b"{" + b" " * (serve.MAX_BODY + 1) + b"}",
                         headers={**auth, "Content-Type": "application/json"})
            assert big.status_code == 413
    finally:
        server.shutdown()
        server.server_close()
    assert server.server_address[0] == "127.0.0.1"
