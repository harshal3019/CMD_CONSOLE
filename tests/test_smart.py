"""Phase 5: Claude suggestions (cached, verified), --explain-score, why, duplicates, catalog data."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FakeBackend, FakeHttp, FakeRunner
from smartpm import cli, insight, llm
from smartpm.backends import Registry
from smartpm.backends import apt, choco, composer, dnf, gem, npm, pacman, pypi, scoop
from smartpm.backends.base import normalize_software
from smartpm.http import HttpResult
from smartpm.models import InstalledPackage, PackageRef
from smartpm.recommend import load_catalog, recommend
from smartpm.runner import clean_output
from smartpm.spec import parse_ref

FIX = Path(__file__).parent / "fixtures"
runner = CliRunner()


def fake(engine):
    return engine.registry.get("fake")


# ----- Claude client ---------------------------------------------------------------------
def claude_reply(candidates, stop="end_turn", model="claude-opus-5-5"):
    return HttpResult(200, {"model": model, "stop_reason": stop, "content": [
        {"type": "thinking", "thinking": ""}, {"type": "text", "text": json.dumps({"candidates": candidates})}]})


def advisor(http, tmp_path):
    return llm.ClaudeAdvisor(http, {"x-api-key": "k", "anthropic-version": llm.API_VERSION}, cache=tmp_path / "c.json")


def test_advisor_is_opt_in(monkeypatch):
    assert llm.ClaudeAdvisor.from_env(FakeHttp()) is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    a = llm.ClaudeAdvisor.from_env(FakeHttp())
    assert a.headers == {"anthropic-version": "2026-10-21", "x-api-key": "sk-test"} and a.model == "claude-opus-5-5"
    monkeypatch.setenv("SMARTPM_LLM", "off")
    assert llm.ClaudeAdvisor.from_env(FakeHttp()) is None
    monkeypatch.delenv("SMARTPM_LLM")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    assert llm.ClaudeAdvisor.from_env(FakeHttp()).headers["authorization"] == "Bearer tok"


def test_request_shape_and_cache(tmp_path):
    http = FakeHttp({llm.API_URL: claude_reply([{"ecosystem": "fake", "id": "tool", "why": "good"}])})
    a = advisor(http, tmp_path)
    ans = a.suggest("Fuzzy  Finder", "windows", ["fake", "pypi"])
    assert ans.error is None and not ans.cached and ans.suggestions == [llm.Suggestion("fake", "tool", "good")]
    url, body, headers = http.posted[0]
    assert url == "https://api.anthropic.com/v1/messages" and headers["x-api-key"] == "k"
    assert body["model"] == "claude-opus-5-5" and "thinking" not in body and "temperature" not in body
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["properties"]["candidates"]["items"]["properties"]["ecosystem"]["enum"] == ["fake", "pypi"]
    again = a.suggest("fuzzy finder", "windows", ["pypi", "fake"])  # same task (case/space-insensitive)
    assert again.cached and len(http.posted) == 1
    a.suggest("fuzzy finder", "windows", ["fake", "pypi"], refresh=True)
    assert len(http.posted) == 2
    a.suggest("fuzzy finder", "linux", ["fake", "pypi"])  # another OS is another question
    assert len(http.posted) == 3


def test_cache_expires(tmp_path, monkeypatch):
    http = FakeHttp({llm.API_URL: claude_reply([{"ecosystem": "fake", "id": "tool", "why": "w"}])})
    a = advisor(http, tmp_path)
    a.suggest("x", "windows", ["fake"])
    real = time.time()
    monkeypatch.setattr(llm.time, "time", lambda: real + llm.CACHE_TTL_SECONDS + 1)
    assert not a.suggest("x", "windows", ["fake"]).cached


@pytest.mark.parametrize("res, needle", [
    (HttpResult(None), "Could not reach"),
    (HttpResult(401, {"error": {"message": "invalid x-api-key"}}), "ANTHROPIC_API_KEY"),
    (HttpResult(429), "rate limit"),
    (HttpResult(400, {"error": {"message": "bad schema"}}), "bad schema"),
    (claude_reply([], stop="refusal"), "declined"),
    (claude_reply([], stop="max_tokens"), "cut off"),
    (HttpResult(200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": "not json"}]}), "not valid JSON"),
])
def test_failures_become_errors_and_are_not_cached(tmp_path, res, needle):
    http = FakeHttp({llm.API_URL: res})
    a = advisor(http, tmp_path)
    assert needle in a.suggest("x", "windows", ["fake"]).error
    a.suggest("x", "windows", ["fake"])
    assert len(http.posted) == 2  # an error is never served from the cache


def test_malformed_candidates_are_skipped(tmp_path):
    http = FakeHttp({llm.API_URL: claude_reply([{"ecosystem": "fake", "id": " ", "why": "w"}, {"ecosystem": "fake"},
                                                {"ecosystem": "fake", "id": "tool", "why": "ok"}])})
    assert [s.id for s in advisor(http, tmp_path).suggest("x", "w", ["fake"]).suggestions] == ["tool"]


# ----- recommend -------------------------------------------------------------------------
@pytest.fixture
def fake_registry(engine):
    return engine.registry


def test_claude_suggestions_are_verified(fake_registry, tmp_path):
    http = FakeHttp({llm.API_URL: claude_reply([
        {"ecosystem": "fake", "id": "invented-pkg", "why": "made up"},
        {"ecosystem": "fake", "id": "tool", "why": "the real one"},
        {"ecosystem": "nosuch", "id": "x", "why": "?"}])})
    res = recommend("frobnicate widgets", fake_registry, catalog={}, advisor=advisor(http, tmp_path))
    assert [(r.id, r.source) for r in res.recommendations] == [("tool", "claude")]
    assert res.rejected == ["fake:invented-pkg: not found in its registry", "nosuch:x: unknown ecosystem"]
    r = res.recommendations[0]
    assert r.breakdown == {"task_match": 30.0, "manager_available": 30.0, "already_installed": 0.0, "rank": 7.0}
    assert r.score == sum(r.breakdown.values())


def test_claude_only_asked_when_catalog_is_empty_or_ai(fake_registry, tmp_path):
    catalog = {"widgets": {"keywords": [], "candidates": [{"ecosystem": "fake", "id": "lib", "why": "catalog"}]}}
    http = FakeHttp({llm.API_URL: claude_reply([{"ecosystem": "fake", "id": "tool", "why": "w"}])})
    a = advisor(http, tmp_path)
    assert not recommend("widgets", fake_registry, catalog=catalog, advisor=a).llm_used and not http.calls
    res = recommend("widgets", fake_registry, catalog=catalog, advisor=a, ask_llm=True)
    assert res.llm_used and {r.source for r in res.recommendations} == {"catalog", "claude"}


def test_already_installed_bonus(fake_registry):
    fake_registry.get("fake").state["lib"] = "0.1"
    catalog = {"widgets": {"keywords": [], "candidates": [{"ecosystem": "fake", "id": "tool", "why": "a"},
                                                          {"ecosystem": "fake", "id": "lib", "why": "b"}]}}
    recs = recommend("widgets", fake_registry, catalog=catalog).recommendations
    assert recs[0].id == "lib" and recs[0].breakdown["already_installed"] == 20.0


@pytest.fixture
def cli_engine(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    return engine


def test_cli_explain_score_and_ai_flag(cli_engine, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "advisor_factory", lambda: None)
    monkeypatch.setattr("smartpm.recommend.load_catalog", lambda: {
        "widgets": {"keywords": [], "candidates": [{"ecosystem": "fake", "id": "tool", "why": "w"}]}})
    res = runner.invoke(cli.app, ["recommend", "widgets", "--explain-score"])
    assert res.exit_code == 0 and "Rank" in res.stdout and "Score = Task" in res.stdout
    ai = runner.invoke(cli.app, ["recommend", "widgets", "--ai"])
    assert ai.exit_code == 1 and "ANTHROPIC_API_KEY" in ai.output
    none = runner.invoke(cli.app, ["recommend", "unheard of"])
    assert none.exit_code == 1 and "ANTHROPIC_API_KEY" in none.output
    http = FakeHttp({llm.API_URL: claude_reply([{"ecosystem": "fake", "id": "lib", "why": "w"}])})
    monkeypatch.setattr(cli, "advisor_factory", lambda: advisor(http, tmp_path))
    data = json.loads(runner.invoke(cli.app, ["--json", "recommend", "unheard of"]).stdout)
    assert data["claude"]["used"] and data["recommendations"][0]["source"] == "claude"


# ----- dependents parsers (real captures where the tool was available) ----------------------------
def test_pip_required_by_real_capture():
    assert pypi.parse_required_by((FIX / "why/pip_show_idna.txt").read_text(encoding="utf-8")) == ["requests"]
    assert pypi.parse_required_by((FIX / "why/pip_show_requests.txt").read_text(encoding="utf-8")) == []
    assert pypi.parse_required_by("WARNING: Package(s) not found: x") is None


def test_composer_depends_real_capture():
    text = (FIX / "why/composer_depends.txt").read_text(encoding="utf-8")
    assert composer.parse_depends(text) == ["guzzlehttp/psr7", "psr/http-factory"]
    root_only = (FIX / "why/composer_depends_root_only.txt").read_text(encoding="utf-8")
    assert composer.parse_depends(root_only) == []  # the project itself requiring it is not a dependent


def test_npm_tree_parents():
    tree = {"dependencies": {"eslint": {"version": "9.0.0", "dependencies": {
        "chalk": {"version": "4.1.2", "dependencies": {"supports-color": {"version": "7.2.0"}}},
        "debug": {"version": "4.3.4", "dependencies": {"ms": {"version": "2.1.2"}}}}},
        "nodemon": {"version": "3.1.0", "dependencies": {"debug": {"version": "4.3.4"}, "supports-color": {"version": "5.5.0"}}}}}
    assert npm.parse_ls_parents(json.dumps(tree), "supports-color") == ["chalk", "nodemon"]
    assert npm.parse_ls_parents(json.dumps(tree), "eslint") == []
    assert npm.parse_ls_parents("not json", "x") is None


def test_documented_format_parsers():
    # gem dependency NAME --reverse-dependencies
    assert gem.parse_used_by("Gem rake-13.2.1\n\n  Used by\n    rspec-core-3.13.0 (rake (>= 0))\n"
                             "    rails-7.1.3 (rake (>= 12.2))\n") == ["rspec-core", "rails"]
    # apt-cache rdepends --installed
    assert apt.parse_rdepends("git\nReverse Depends:\n  git-man\n  |git-lfs\n  git-man\n", "git") == ["git-man", "git-lfs"]
    # dnf repoquery --installed --whatrequires
    assert dnf.parse_nevra_names("git-core-doc-0:2.43.0-1.fc39.noarch\ngit-0:2.43.0-1.fc39.x86_64\n", "git-core") == ["git-core-doc", "git"]
    # pacman -Qi
    assert pacman.parse_required_by("Name            : curl\nRequired By     : cmake  git  libcurl\nOptional For    : None\n") == ["cmake", "git", "libcurl"]
    assert pacman.parse_required_by("Name : x\nRequired By     : None\n") == []
    assert choco.nuspec_dependencies('<dependencies><dependency id="Git.Install" version="2.0" /></dependencies>') == {"git.install"}
    assert scoop.manifest_depends({"depends": ["extras/vcredist2022", "7zip"]}) == {"vcredist2022", "7zip"}


def test_runner_strips_hyperlinks():
    raw = "\x1b]8;;https://github.com/guzzle/psr7\x1b\\guzzlehttp/psr7\x1b]8;;\x1b\\  2.13.7 requires psr/http-message\n"
    assert clean_output(raw).startswith("guzzlehttp/psr7  2.13.7 requires")


# ----- why -------------------------------------------------------------------------------------------
def test_why_verdicts(engine):
    b = fake(engine)
    b.state.update({"tool": "3.0", "lib": "0.1"})
    b.dependents = lambda name: ["tool"] if name == "lib" else []
    report = insight.why(engine.registry, engine.db, PackageRef("fake", "lib"))[0]
    assert report.removal == "not_safe" and report.dependents == ["tool"]
    engine.pin(PackageRef("fake", "tool"))
    report = insight.why(engine.registry, engine.db, PackageRef("fake", "tool"))[0]
    assert report.removal == "safe" and report.pinned == "3.0" and "smartpm unpin fake:tool" in report.reasons[-1]
    b.dependents = lambda name: None
    assert insight.why(engine.registry, engine.db, PackageRef("fake", "lib"))[0].removal == "unknown"
    with pytest.raises(Exception, match="not installed"):
        insight.why(engine.registry, engine.db, PackageRef("fake", "nothere"))


class OtherFake(FakeBackend):
    name = "fake2"


def two_managers():
    reg = Registry(runner=FakeRunner(["fake"]), http=FakeHttp(), classes={"fake": FakeBackend, "fake2": OtherFake})
    return reg, reg.get("fake"), reg.get("fake2")


def test_why_bare_name_and_duplicates(engine):
    reg, a, b = two_managers()
    a.state["tool"] = "3.0"
    b.state["tool"] = "2.0"
    reports = insight.why(reg, engine.db, PackageRef(None, "tool"))
    assert [r.ecosystem for r in reports] == ["fake", "fake2"]
    assert reports[0].also_installed == ["fake2:tool 2.0"] and "keeps that one" in reports[0].reasons[-1]


def test_find_duplicates_heuristics_and_equivalents(monkeypatch):
    from smartpm.backends import choco as choco_mod, scoop as scoop_mod, winget, pypi as pypi_mod, npm as npm_mod
    reg = Registry(runner=FakeRunner([]), http=FakeHttp(), classes={
        "winget": winget.WingetBackend, "scoop": scoop_mod.ScoopBackend, "chocolatey": choco_mod.ChocoBackend,
        "pypi": pypi_mod.PypiBackend, "npm": npm_mod.NpmBackend})
    installed = {
        "winget": [InstalledPackage("winget", "Git.Git", "2.47"), InstalledPackage("winget", "BurntSushi.ripgrep.MSVC", "14"),
                   InstalledPackage("winget", "Python.Python.3.13", "3.13.0")],
        "scoop": [InstalledPackage("scoop", "git", "2.46"), InstalledPackage("scoop", "ripgrep", "14")],
        "chocolatey": [InstalledPackage("chocolatey", "7zip.install", "24"), InstalledPackage("chocolatey", "python3", "3.12")],
        "pypi": [InstalledPackage("pypi", "requests", "2"), InstalledPackage("pypi", "ruff", "0.8")],
        "npm": [InstalledPackage("npm", "requests", "1")],
    }
    groups = {g.software: g.ecosystems for g in insight.find_duplicates(reg, installed)}
    assert groups == {"git": ["scoop", "winget"], "ripgrep": ["scoop", "winget"], "python": ["chocolatey", "winget"]}
    # a PyPI and an npm package that share a name are different software
    assert "requests" not in groups


def test_cli_why_and_duplicates(cli_engine, monkeypatch):
    fake(cli_engine).state["lib"] = "0.1"
    res = runner.invoke(cli.app, ["why", "fake:lib"])
    assert res.exit_code == 0 and "UNKNOWN" in res.stdout  # FakeBackend cannot report dependents
    data = json.loads(runner.invoke(cli.app, ["--json", "why", "fake:lib"]).stdout)
    assert data[0]["removal"] == "unknown" and data[0]["dependents"] is None
    assert runner.invoke(cli.app, ["why", "fake:nothere"]).exit_code == 1
    out = runner.invoke(cli.app, ["duplicates"])
    assert out.exit_code == 0 and "No duplicates" in out.stdout
    assert json.loads(runner.invoke(cli.app, ["--json", "duplicates"]).stdout) == []


# ----- bundled data ------------------------------------------------------------------------------------
def test_catalog_and_equivalents_are_well_formed():
    known = set(Registry().names())
    for task, spec in load_catalog().items():
        assert spec["candidates"], task
        for c in spec["candidates"]:
            assert c["ecosystem"] in known, (task, c)
            parse_ref(f"{c['ecosystem']}:{c['id']}")
    seen: dict[tuple[str, str], str] = {}
    for software, group in insight.load_equivalents().items():
        for eco, ids in group.items():
            assert eco in known, (software, eco)
            for pid in ids:
                parse_ref(f"{eco}:{pid}")
                assert seen.setdefault((eco, pid.lower()), software) == software, f"{eco}:{pid} in two groups"


def test_normalize_software():
    assert normalize_software("Fd-Find") == "fdfind" and normalize_software("--") is None
