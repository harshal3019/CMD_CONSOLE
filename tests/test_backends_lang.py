"""cargo, go, gem and conda backends: parsers, command construction, facts."""

from __future__ import annotations

import json
import sys

import pytest

from conftest import FIXTURES, FakeHttp, FakeRunner, fixture_text
from smartpm.backends import cargo, conda, gem, go
from smartpm.backends.cargo import CRATES_API, CargoBackend
from smartpm.backends.conda import ANACONDA_API, CondaBackend
from smartpm.backends.gem import API as GEM_API, GemBackend
from smartpm.backends.go import PROXY, GoBackend
from smartpm.http import HttpResult
from smartpm.runner import RunResult


def rr(stdout: str = "", code: int = 0) -> RunResult:
    return RunResult([], code, stdout, "")


def fx_json(rel: str):
    return json.loads((FIXTURES / rel).read_text(encoding="utf-8"))


# ----- cargo -------------------------------------------------------------------


def test_cargo_crates2_and_install_list():
    pkgs = {p.name: p.version for p in cargo.parse_crates2(fixture_text("cargo/crates2.json"))}
    assert pkgs == {"ripgrep": "15.1.0", "fd-find": "10.5.2"}
    listed = {p.name: p.version for p in cargo.parse_install_list(fixture_text("cargo/install_list.txt"))}
    assert listed == {"fd-find": "10.5.2", "ripgrep": "15.1.0", "mytool": "0.1.0"}
    assert cargo.parse_crates2("not json") == []


def test_cargo_installed_prefers_crates2(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_HOME", str(tmp_path))
    (tmp_path / ".crates2.json").write_text(fixture_text("cargo/crates2.json"), encoding="utf-8")
    runner = FakeRunner(["cargo"])
    assert {p.name for p in CargoBackend(runner, FakeHttp()).installed()} == {"ripgrep", "fd-find"}
    assert runner.calls == []
    (tmp_path / ".crates2.json").unlink()
    runner = FakeRunner(["cargo"], {("cargo", "install", "--list"): rr(fixture_text("cargo/install_list.txt"))})
    assert "mytool" in {p.name for p in CargoBackend(runner, FakeHttp()).installed()}


def test_cargo_registry_info_facts_and_search():
    doc = fx_json("cargo/crate_ripgrep.json")
    http = FakeHttp({
        f"{CRATES_API}/ripgrep": HttpResult(200, doc),
        f"{CRATES_API}/nope-crate": HttpResult(404, {"errors": [{"detail": "Not Found"}]}),
        f"{CRATES_API}?q=ripgrep&per_page=3": HttpResult(200, fx_json("cargo/search_ripgrep.json")),
    })
    b = CargoBackend(FakeRunner(["cargo"]), http)
    info = b.info("ripgrep")
    assert info.version == "16.0.0" and "16.0.0" in info.versions
    facts = b.facts("ripgrep")
    assert facts.exists and facts.latest_version == "16.0.0" and facts.first_release == "2016-09-14"
    assert b.facts("nope-crate").exists is False
    assert b.facts("offline").exists is None
    assert b.search("ripgrep", 3)[0].name == "ripgrep"


def test_cargo_commands_and_downgrade_force(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_HOME", str(tmp_path))
    runner = FakeRunner(["cargo"])
    b = CargoBackend(runner, FakeHttp())
    b.install("ripgrep", "15.1.0")
    assert runner.calls[-1] == ["cargo", "install", "ripgrep", "--version", "15.1.0", "--force"]
    b.upgrade("ripgrep")
    assert runner.calls[-1] == ["cargo", "install", "ripgrep"]
    b.uninstall("ripgrep")
    assert runner.calls[-1] == ["cargo", "uninstall", "ripgrep"]


def test_cargo_outdated(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_HOME", str(tmp_path))
    (tmp_path / ".crates2.json").write_text(fixture_text("cargo/crates2.json"), encoding="utf-8")
    http = FakeHttp({f"{CRATES_API}/ripgrep": HttpResult(200, fx_json("cargo/crate_ripgrep.json"))})
    out = CargoBackend(FakeRunner(["cargo"]), http).outdated()
    assert [(o.name, o.current, o.latest) for o in out] == [("ripgrep", "15.1.0", "16.0.0")]


# ----- go ----------------------------------------------------------------------


def test_go_version_m_parser():
    bins = go.parse_version_m(fixture_text("go/version_m.txt"))
    assert [(b.path, b.module, b.version) for b in bins] == [
        ("github.com/junegunn/fzf", "github.com/junegunn/fzf", "v0.54.0"),
        ("golang.org/x/tools/gopls", "golang.org/x/tools/gopls", "v0.15.2"),
        ("example.com/local", "example.com/local", "(devel)"),
    ]
    assert bins[1].file.endswith("gopls.exe")


def test_go_escape_and_version_prefix():
    assert go.escape_path("github.com/BurntSushi/toml") == "github.com/!burnt!sushi/toml"
    assert go.with_v("0.15.2") == "v0.15.2" and go.with_v("v1.0.0") == "v1.0.0" and go.with_v("latest") == "latest"


def test_go_module_lookup_walks_prefixes_and_distinguishes_unknown():
    latest = fx_json("go/gopls_latest.json")
    pkg = "golang.org/x/tools/gopls/internal/cmd"
    http = FakeHttp({
        f"{PROXY}/golang.org/x/tools/gopls/internal/cmd/@latest": HttpResult(404),
        f"{PROXY}/golang.org/x/tools/gopls/internal/@latest": HttpResult(404),
        f"{PROXY}/golang.org/x/tools/gopls/@latest": HttpResult(200, latest),
        f"{PROXY}/example.com/nothing/@latest": HttpResult(404),
        f"{PROXY}/example.com/@latest": HttpResult(410),
    })
    b = GoBackend(FakeRunner([]), http)
    status, module, data = b._lookup(pkg)
    assert (status, module, data["Version"]) == ("found", "golang.org/x/tools/gopls", "v0.24.0")
    assert b.facts("example.com/nothing").exists is False
    assert b.facts("offline.example/x").exists is None  # network failure, not "missing"


def test_go_info_and_facts_with_go_tool():
    http = FakeHttp({
        f"{PROXY}/golang.org/x/tools/gopls/@latest": HttpResult(200, fx_json("go/gopls_latest.json")),
        f"{PROXY}/golang.org/x/tools/gopls/@v/v0.1.0.info": HttpResult(200, fx_json("go/gopls_v0.1.0_info.json")),
    })
    runner = FakeRunner(["go"], {("go", "list", "-m", "-versions"): rr(fixture_text("go/list_versions_gopls.txt"))})
    b = GoBackend(runner, http)
    info = b.info("golang.org/x/tools/gopls")
    assert info.version == "v0.24.0" and info.versions[-1] == "v0.24.0"
    facts = b.facts("golang.org/x/tools/gopls")
    assert facts.first_release == "2019-06-12" and facts.latest_release == "2026-10-14"


WINDOWS_CAPTURE = pytest.mark.skipif(
    sys.platform != "win32", reason="go fixtures were captured on Windows (C:\\ paths)")


@WINDOWS_CAPTURE
def test_go_bin_dir_and_installed(monkeypatch):
    monkeypatch.delenv("GOBIN", raising=False)
    runner = FakeRunner(["go"], {
        ("go", "env"): rr(fixture_text("go/env_no_gobin.txt")),
        ("go", "version", "-m"): rr(fixture_text("go/version_m.txt")),
    })
    b = GoBackend(runner, FakeHttp())
    assert str(b.bin_dir()).replace("\\", "/").endswith("u/go/bin")
    assert b.installed_version("golang.org/x/tools/gopls") == "v0.15.2"


def test_go_commands(monkeypatch):
    runner = FakeRunner(["go"])
    b = GoBackend(runner, FakeHttp())
    b.install("golang.org/x/tools/gopls", "0.15.2")
    assert runner.calls[-1] == ["go", "install", "golang.org/x/tools/gopls@v0.15.2"]
    b.install("golang.org/x/tools/gopls")
    assert runner.calls[-1] == ["go", "install", "golang.org/x/tools/gopls@latest"]
    b.upgrade("github.com/junegunn/fzf")
    assert runner.calls[-1] == ["go", "install", "github.com/junegunn/fzf@latest"]


@WINDOWS_CAPTURE
def test_go_uninstall_removes_only_matching_binary(tmp_path, monkeypatch):
    fzf, gopls = tmp_path / "fzf.exe", tmp_path / "gopls.exe"
    fzf.write_bytes(b"x")
    gopls.write_bytes(b"x")
    text = fixture_text("go/version_m.txt").replace("C:\\Users\\u\\go\\bin", str(tmp_path))
    monkeypatch.setenv("GOBIN", str(tmp_path))
    runner = FakeRunner(["go"], {("go", "version", "-m"): rr(text)})
    b = GoBackend(runner, FakeHttp())
    assert b.uninstall("golang.org/x/tools/gopls").ok
    assert not gopls.exists() and fzf.exists()
    assert not b.uninstall("github.com/not/installed").ok


def test_go_outdated_skips_devel():
    runner = FakeRunner(["go"], {("go", "version", "-m"): rr(fixture_text("go/version_m.txt")), ("go", "env"): rr("C:\\b\n")})
    http = FakeHttp({
        f"{PROXY}/golang.org/x/tools/gopls/@latest": HttpResult(200, {"Version": "v0.24.0"}),
        f"{PROXY}/github.com/junegunn/fzf/@latest": HttpResult(200, {"Version": "v0.54.0"}),
    })
    out = GoBackend(runner, http).outdated()
    assert [(o.name, o.current, o.latest) for o in out] == [("golang.org/x/tools/gopls", "v0.15.2", "v0.24.0")]


# ----- gem ---------------------------------------------------------------------


def test_gem_list_and_outdated():
    versions = gem.parse_list(fixture_text("gem/list_local.txt"))
    assert versions == {"bundler": ["2.5.22"], "nokogiri": ["1.19.7"], "rake": ["13.4.2", "13.3.1"]}
    out = gem.parse_outdated(fixture_text("gem/outdated.txt"))
    assert [(o.name, o.current, o.latest) for o in out] == [("rake", "13.3.1", "13.4.2"), ("nokogiri", "1.19.6", "1.19.7")]


def test_gem_registry_info_and_facts():
    http = FakeHttp({
        f"{GEM_API}/gems/rake.json": HttpResult(200, fx_json("gem/gem_rake.json")),
        f"{GEM_API}/versions/rake.json": HttpResult(200, fx_json("gem/versions_rake.json")),
        f"{GEM_API}/gems/nope-gem.json": HttpResult(404),
        f"{GEM_API}/search.json?query=rake": HttpResult(200, fx_json("gem/search_rake.json")),
    })
    b = GemBackend(FakeRunner(["gem"]), http)
    info = b.info("rake")
    assert info.version == "13.4.2" and info.license == "MIT" and "13.3.1" in info.versions
    facts = b.facts("rake")
    assert facts.first_release == "2009-07-25" and facts.downloads and facts.downloads > 10**6
    assert b.facts("nope-gem").exists is False and b.facts("offline").exists is None
    assert b.search("rake")[0].name == "rake"


def test_gem_highest_version_is_installed_version():
    runner = FakeRunner(["gem"], {("gem", "list"): rr(fixture_text("gem/list_local.txt"))})
    assert GemBackend(runner, FakeHttp()).installed_version("rake") == "13.4.2"


def test_gem_version_install_removes_other_versions():
    state = {"rake": ["13.4.2", "13.3.1"]}

    def listing(argv):
        return rr("\n".join(f"{n} ({', '.join(v)})" for n, v in state.items()))

    def uninstall(argv):
        state["rake"].remove(argv[argv.index("-v") + 1])
        return rr("Successfully uninstalled")

    runner = FakeRunner(["gem"], {("gem", "list"): listing, ("gem", "uninstall"): uninstall})
    b = GemBackend(runner, FakeHttp())
    res = b.install("rake", "13.3.1")
    assert res.ok
    assert ["gem", "install", "rake", "--no-document", "-v", "13.3.1"] in runner.calls
    assert ["gem", "uninstall", "rake", "-v", "13.4.2", "-x"] in runner.calls
    assert b.installed_version("rake") == "13.3.1"


def test_gem_cleanup_failure_is_reported():
    runner = FakeRunner(["gem"], {
        ("gem", "list"): rr("rake (13.4.2, 13.3.1)"),
        ("gem", "uninstall"): rr("ERROR:  rake-13.4.2 is a default gem and can't be uninstalled.", 1),
    })
    res = GemBackend(runner, FakeHttp()).install("rake", "13.3.1")
    assert not res.ok and res.hint and "default gems" in res.hint


def test_gem_uninstall_and_upgrade_commands():
    runner = FakeRunner(["gem"])
    b = GemBackend(runner, FakeHttp())
    b.uninstall("rake")
    assert runner.calls[-1] == ["gem", "uninstall", "rake", "-a", "-x"]
    b.upgrade("rake")
    assert runner.calls[-1] == ["gem", "update", "rake", "--no-document"]


# ----- conda -------------------------------------------------------------------


def test_conda_parsers():
    assert {p.name: p.version for p in conda.parse_list(fixture_text("conda/list.json"))} == {"numpy": "2.5.3", "python": "3.12.15"}
    assert conda.parse_search(fixture_text("conda/search_numpy.json")) == {"numpy": ["2.4.0", "2.5.3", "2.5.5"]}
    assert conda.parse_search(fixture_text("conda/search_not_found.json")) == {}
    out = conda.parse_dry_run(fixture_text("conda/dry_run.json"))  # has a WARNING line before the JSON
    assert [(o.name, o.current, o.latest) for o in out] == [("numpy", "2.5.3", "2.5.5"), ("python", "3.12.15", "3.12.16")]
    assert conda.parse_dry_run(fixture_text("conda/dry_run_nothing.json")) == []
    legacy = json.dumps({"actions": [{"LINK": [{"name": "a", "version": "2"}], "UNLINK": [{"name": "a", "version": "1"}]}]})
    assert conda.parse_dry_run(legacy)[0].latest == "2"
    assert conda.parse_pinned(fixture_text("conda/pinned.json")) == ["numpy==2.5.3", "python 3.12.*"]
    assert conda.pin_name("python 3.12.*") == "python" and conda.pin_name("numpy==2.5.3") == "numpy"


def test_conda_prefers_mamba_and_builds_commands():
    runner = FakeRunner(["conda", "mamba"])
    b = CondaBackend(runner, FakeHttp())
    b.install("numpy", "2.5.3")
    assert runner.calls[-1] == ["mamba", "install", "-y", "numpy==2.5.3"]
    runner = FakeRunner(["conda"])
    b = CondaBackend(runner, FakeHttp())
    b.uninstall("numpy")
    assert runner.calls[-1] == ["conda", "remove", "-y", "numpy"]
    b.upgrade("numpy")
    assert runner.calls[-1] == ["conda", "update", "-y", "numpy"]


def test_conda_info_and_facts():
    runner = FakeRunner(["conda"], {("conda", "search", "numpy"): rr(fixture_text("conda/search_numpy.json"))})
    np_doc = fx_json("conda/anaconda_numpy.json")
    http = FakeHttp({
        ANACONDA_API.format(owner="conda-forge", name="numpy"): HttpResult(200, np_doc),
        ANACONDA_API.format(owner="conda-forge", name="nope"): HttpResult(404),
        ANACONDA_API.format(owner="anaconda", name="nope"): HttpResult(404),
        ANACONDA_API.format(owner="conda-forge", name="half"): HttpResult(404),
    })
    b = CondaBackend(runner, http)
    assert b.info("numpy").version == "2.5.5"
    facts = b.facts("numpy")
    assert facts.exists and facts.latest_version == "2.5.5" and facts.first_release == "2020-06-06"
    assert b.facts("nope").exists is False
    assert b.facts("half").exists is None  # second channel unreachable -> unknown, not missing


def test_conda_pin_replaces_existing_pin():
    runner = FakeRunner(["conda"], {
        ("conda", "config", "--env", "--show"): rr(fixture_text("conda/pinned.json")),
        ("conda", "list"): rr(fixture_text("conda/list.json")),
    })
    b = CondaBackend(runner, FakeHttp())
    assert b.native_pin("numpy").ok
    assert ["conda", "config", "--env", "--remove", "pinned_packages", "numpy==2.5.3"] in runner.calls
    assert runner.calls[-1] == ["conda", "config", "--env", "--add", "pinned_packages", "numpy==2.5.3"]
    b.native_unpin("python")
    assert runner.calls[-1] == ["conda", "config", "--env", "--remove", "pinned_packages", "python 3.12.*"]


@pytest.mark.parametrize("cls", [CargoBackend, GoBackend, GemBackend, CondaBackend])
def test_install_hints_and_metadata(cls, monkeypatch):
    b = cls(FakeRunner([]), FakeHttp())
    assert b.kind == "library" and b.install_hint and b.fallback_locations()
    # Nothing on PATH in this fake; the real standard locations (e.g. ~/.cargo/bin on CI
    # runners, which do have cargo and gem) must not count either.
    monkeypatch.setattr(b, "fallback_locations", lambda: [])
    assert b.unavailable_reason() is not None
