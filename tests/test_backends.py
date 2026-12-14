"""Backend command construction and behaviour, using FakeRunner/FakeHttp."""

from __future__ import annotations

from conftest import FakeHttp, FakeRunner, fixture_text
from smartpm.backends.choco import ChocoBackend
from smartpm.backends.npm import NpmBackend
from smartpm.backends.pypi import PYPI_URL, PypiBackend
from smartpm.backends.scoop import ScoopBackend, parse_version
from smartpm.backends.winget import NO_PACKAGE_FOUND, WingetBackend
from smartpm.http import HttpResult
from smartpm.models import PackageFacts, Verdict
from smartpm.runner import RunResult
from smartpm.safety import OSV_URL, SafetyChecker

SHOW_GIT = fixture_text("winget/show_git.txt")
NOT_FOUND = "No package found matching input criteria.\n"


def rr(stdout: str = "", code: int = 0) -> RunResult:
    return RunResult([], code, stdout, "")


def test_winget_resolves_moniker_after_id_miss():
    runner = FakeRunner(["winget"], {
        ("winget", "show", "--id"): rr(NOT_FOUND, NO_PACKAGE_FOUND),
        ("winget", "show", "--moniker", "git"): rr(SHOW_GIT),
    })
    assert WingetBackend(runner, FakeHttp()).resolve("git") == "Git.Git"


def test_winget_install_command_and_version_downgrade_flags():
    runner = FakeRunner(["winget"])
    WingetBackend(runner, FakeHttp()).install("Git.Git", "2.40.0")
    argv = runner.calls[-1]
    assert argv[:5] == ["winget", "install", "--id", "Git.Git", "--exact"]
    assert "--silent" in argv and "--accept-package-agreements" in argv
    assert argv[argv.index("--version") + 1] == "2.40.0" and "--force" in argv


def test_winget_unsigned_exit_codes():
    b = WingetBackend(FakeRunner(["winget"], {("winget", "install"): rr("", NO_PACKAGE_FOUND - (1 << 32))}), FakeHttp())
    res = b.install("Nope.Nope")
    assert not res.ok and "No package found" in res.message


def test_winget_search_completes_truncated_id():
    runner = FakeRunner(["winget"], {
        ("winget", "search", "--query"): rr(fixture_text("winget/search_truncated.txt")),
        ("winget", "search", "--id"): rr(
            "Name                         Id                          Version Source\n"
            "-----------------------------------------------------------------------\n"
            "Microsoft Visual Studio Code Microsoft.VisualStudioCode  1.96.0  winget\n"
        ),
    })
    results = WingetBackend(runner, FakeHttp()).search("code")
    assert results[0].name == "Microsoft.VisualStudioCode"


def test_scoop_version_and_failure_detection():
    assert parse_version("Current Scoop version:\nv0.6.0 - Released at 2026-09-30\n\n'main' bucket:\n") == "v0.6.0"
    runner = FakeRunner(["scoop"], {("scoop", "install"): rr("Couldn't find manifest for 'nope'.", 0)})
    res = ScoopBackend(runner, FakeHttp()).install("nope", "1.0")
    assert not res.ok and runner.calls[-1] == ["scoop", "install", "nope@1.0"]


def test_choco_requires_admin(monkeypatch):
    from smartpm.backends import choco

    monkeypatch.setattr(choco, "is_admin", lambda: False)
    runner = FakeRunner(["choco"])
    res = ChocoBackend(runner, FakeHttp()).install("git")
    assert not res.ok and res.needs_admin and "elevated" in res.message
    assert runner.calls == []
    monkeypatch.setattr(choco, "is_admin", lambda: True)
    ChocoBackend(runner, FakeHttp()).install("git", "2.40.0")
    assert runner.calls[-1] == ["choco", "install", "git", "--version", "2.40.0", "--allow-downgrade", "-y", "--no-progress"]


def test_choco_reboot_exit_code_is_success(monkeypatch):
    from smartpm.backends import choco

    monkeypatch.setattr(choco, "is_admin", lambda: True)
    b = ChocoBackend(FakeRunner(["choco"], {("choco", "install"): rr("", 3010)}), FakeHttp())
    assert b.install("git").ok


def test_pypi_uses_uv_when_present(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "C:/Python/python.exe")
    runner = FakeRunner(["uv"])
    PypiBackend(runner, FakeHttp()).install("requests", "2.31.0")
    assert runner.calls[-1] == ["uv", "pip", "install", "requests==2.31.0", "--python", "C:/Python/python.exe"]
    runner = FakeRunner([])
    PypiBackend(runner, FakeHttp()).install("requests")
    assert runner.calls[-1][:4] == ["C:/Python/python.exe", "-m", "pip", "install"]


def test_pypi_facts_not_found_vs_unknown():
    http = FakeHttp({PYPI_URL.format(name="nope"): HttpResult(404)})
    b = PypiBackend(FakeRunner(), http)
    assert b.facts("nope").exists is False
    assert b.facts("offline").exists is None


def test_npm_scoped_name_url():
    http = FakeHttp()
    NpmBackend(FakeRunner(), http).info("@types/node")
    assert http.calls[-1] == "https://registry.npmjs.org/@types%2Fnode"


class _FactsBackend(PypiBackend):
    def __init__(self, facts: PackageFacts, http: FakeHttp) -> None:
        super().__init__(FakeRunner(), http)
        self._facts = facts

    def facts(self, name: str) -> PackageFacts:
        return PackageFacts(**self._facts.__dict__)


def test_safety_queries_osv_for_latest_not_all_history():
    posted: list = []
    http = FakeHttp()
    http.post_json = lambda url, body: (posted.append(body), HttpResult(200, {"vulns": []}))[1]
    facts = PackageFacts(exists=True, latest_version="2.32.3", first_release="2011-01-01", vulnerabilities=[])
    report = SafetyChecker(http, popular={}).check(_FactsBackend(facts, http), "requests")
    assert posted[0]["version"] == "2.32.3"
    assert report.verdict is Verdict.ALLOW


def test_safety_old_version_uses_osv_not_latest_data():
    http = FakeHttp({OSV_URL: HttpResult(200, {"vulns": [{"id": "GHSA-old"}]})})
    facts = PackageFacts(exists=True, latest_version="2.32.3", first_release="2011-01-01", vulnerabilities=["GHSA-latest"])
    report = SafetyChecker(http, popular={}).check(_FactsBackend(facts, http), "requests", "2.0.0")
    assert report.facts.vulnerabilities == ["GHSA-old"]
    assert report.verdict is Verdict.CAUTION
