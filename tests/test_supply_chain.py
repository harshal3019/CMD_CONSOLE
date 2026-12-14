"""Phase 7 batch B: update cooldown, npm install scripts, license policy, SBOM, upgrade --explain."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FakeHttp, FakeRunner
from smartpm import cli, explain, sbom
from smartpm.backends.npm import NpmBackend, facts_from_doc, repository_url
from smartpm.backends.pypi import pypi_license, pypi_repository, release_dates
from smartpm.errors import BlockedError, SmartpmError
from smartpm.http import HttpResult
from smartpm.llm import API_URL, ClaudeAdvisor
from smartpm.models import InstalledPackage, PackageFacts, PackageRef
from smartpm.policy import Policy, from_data
from smartpm.supply import cooldown_pick, is_prerelease, license_alternatives, license_problems, scripts_allowed

TODAY = date(2026, 12, 14)


def ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


# ----- cooldown -----------------------------------------------------------------------------------
def facts(latest: str, dates: dict[str, int], today: date | None = None, **kw) -> PackageFacts:
    base = today or TODAY
    return PackageFacts(exists=True, latest_version=latest, first_release="2020-01-01",
                        release_dates={v: (base - timedelta(days=d)).isoformat() for v, d in dates.items()}, vulnerabilities=[],
                        downloads=10_000, **kw)


def test_cooldown_picks_newest_settled_release():
    f = facts("2.1.0", {"1.9.0": 90, "2.0.0": 30, "2.0.1": 8, "2.1.0b1": 9, "2.1.0": 2})
    pick = cooldown_pick(f, 7, TODAY)
    assert pick.version == "2.0.1" and "2.1.0 was published 2 day(s) ago" in pick.note  # the beta is skipped
    assert cooldown_pick(f, 0, TODAY).version is None  # --cooldown 0
    assert cooldown_pick(f, 2, TODAY).version is None  # old enough
    assert cooldown_pick(facts("1.0.0", {"1.0.0": 1}), 7, TODAY).blocked
    assert cooldown_pick(PackageFacts(latest_version="1.0"), 7, TODAY).version is None  # dates unknown: no change


@pytest.mark.parametrize("v, pre", [("2.0.0", False), ("2.0.0rc1", True), ("1.0.0-beta.2", True), ("3.1a1", True),
                                    ("0.0.0-canary-123", True), ("2024.10.1", False), ("1.2.3.post1", False)])
def test_prerelease_detection(v, pre):
    assert is_prerelease(v) is pre


@pytest.fixture
def dated(engine):
    fake = engine.registry.get("fake")
    fake.publishes_dates = True
    fake.facts = lambda name: facts("3.0", {"1.0": 400, "2.0": 60, "3.0": 1}, today=date.today())  # type: ignore[method-assign]
    return engine, fake


def test_install_takes_the_settled_release(dated):
    engine, fake = dated
    out = engine.install(PackageRef("fake", "tool"))
    assert out.ok and fake.state["tool"] == "2.0" and "Cooldown: 3.0" in out.notes[0]
    engine.cooldown_override = 0
    fake.state.clear()
    assert engine.install(PackageRef("fake", "tool")).to_version == "3.0"
    fake.state.clear()
    engine.cooldown_override = None
    assert engine.install(PackageRef("fake", "tool", "3.0")).to_version == "3.0"  # an explicit version is never changed


def test_policy_cooldown_and_everything_too_new(dated):
    engine, fake = dated
    engine.policy = Policy(source="test", cooldown_days=0)
    assert engine.install(PackageRef("fake", "tool")).to_version == "3.0"
    fake.state.clear()
    engine.policy = Policy(source="test", cooldown_days=500)
    with pytest.raises(BlockedError, match="younger than the 500-day"):
        engine.install(PackageRef("fake", "tool"))
    assert engine.db.history(limit=1)[0].status == "blocked"


def test_upgrade_respects_cooldown(dated):
    engine, fake = dated
    fake.state["tool"] = "1.0"
    up = engine.upgrade(PackageRef("fake", "tool"))
    assert up.ok and up.to_version == "2.0" and up.notes  # newest settled, not 3.0
    again = engine.upgrade(PackageRef("fake", "tool"))
    assert again.skipped and "younger than the 7-day" in again.message and fake.state["tool"] == "2.0"
    summary = engine.upgrade_all()
    assert all(o.skipped for o in summary.outcomes)
    engine.cooldown_override = 0
    assert engine.upgrade(PackageRef("fake", "tool")).to_version == "3.0"


# ----- npm install scripts ------------------------------------------------------------------------
def test_npm_ignores_install_scripts_unless_allowed():
    runner = FakeRunner(["npm"])
    b = NpmBackend(runner, FakeHttp())
    b.install("esbuild")
    assert runner.calls[-1] == ["npm", "install", "-g", "esbuild", "--ignore-scripts"]
    b.upgrade("esbuild")
    assert runner.calls[-1][-1] == "--ignore-scripts"
    b.allow_scripts = True
    b.install("esbuild", "0.25.0")
    assert runner.calls[-1] == ["npm", "install", "-g", "esbuild@0.25.0"]


def test_scripts_allowed_rules(engine):
    assert not scripts_allowed("npm", "esbuild", "block", [])
    assert scripts_allowed("npm", "esbuild", "block", ["npm:esbuild"])
    assert scripts_allowed("npm", "@swc/core", "block", ["@swc/*"])
    assert scripts_allowed("npm", "x", "allow", [])
    assert scripts_allowed("npm", "x", "block", [], override=True)


def test_npm_facts_report_install_scripts_and_dates():
    doc = {"name": "esbuild", "dist-tags": {"latest": "0.25.0"}, "license": "MIT",
           "repository": {"type": "git", "url": "git+https://github.com/evanw/esbuild.git"},
           "time": {"created": "2020-01-01T00:00:00Z", "modified": "2026-12-01T00:00:00Z", "0.24.0": "2026-10-01T00:00:00Z",
                    "0.25.0": "2026-12-01T00:00:00Z"},
           "versions": {"0.24.0": {}, "0.25.0": {"hasInstallScript": True, "license": "MIT"}}}
    f = facts_from_doc(doc, 100)
    assert f.install_scripts is True and f.license == "MIT"
    assert f.release_dates == {"0.24.0": "2026-10-01", "0.25.0": "2026-12-01"}
    assert repository_url(doc) == "https://github.com/evanw/esbuild"
    doc["versions"]["0.25.0"] = {"scripts": {"postinstall": "node install.js", "test": "x"}}  # full packument form
    assert facts_from_doc(doc, 1).install_scripts is True
    doc["versions"]["0.25.0"] = {"scripts": {"test": "x", "prepare": "y"}}
    assert facts_from_doc(doc, 1).install_scripts is False
    assert repository_url({"repository": "github:sindresorhus/got"}) == "https://github.com/sindresorhus/got"
    assert repository_url({"repository": "git@github.com:a/b.git"}) == "https://github.com/a/b"


def test_engine_notes_blocked_scripts(engine):
    npm = NpmBackend(FakeRunner(["npm"]), FakeHttp())
    note = engine.script_note(npm, "esbuild", PackageFacts(install_scripts=True))
    assert note and "--allow-scripts" in note
    engine.allow_scripts_override = True
    assert engine.script_note(npm, "esbuild", PackageFacts(install_scripts=True)) is None


# ----- licenses ---------------------------------------------------------------------------------
def test_license_expressions():
    assert license_alternatives("MIT") == [["MIT"]]
    assert license_alternatives("MIT OR Apache-2.0") == [["MIT"], ["Apache-2.0"]]
    assert license_alternatives("(MIT OR Apache-2.0) AND BSD-3-Clause") == [["MIT", "BSD-3-Clause"], ["Apache-2.0", "BSD-3-Clause"]]
    assert license_alternatives("GPL-2.0-only WITH Classpath-exception-2.0") == [["GPL-2.0-only", "Classpath-exception-2.0"]]
    assert license_alternatives("MIT, BSD-2-Clause") == [["MIT"], ["BSD-2-Clause"]]


def test_license_policy_decisions():
    deny = ["GPL-*", "AGPL-*"]
    assert license_problems("MIT", None, deny) == []
    assert license_problems("MIT OR GPL-3.0-only", None, deny) == []  # may be used under MIT
    assert "GPL-3.0-only" in license_problems("MIT AND GPL-3.0-only", None, deny)[0]
    assert license_problems("LGPL-3.0", None, deny) == []  # GPL-* does not match LGPL
    assert license_problems(None, None, deny) == []
    assert license_problems(None, None, deny, unknown="block") == ["License unknown; policy requires a known license."]
    allow = ["MIT", "Apache-2.0", "BSD-*"]
    assert license_problems("BSD-3-Clause", allow, []) == []
    assert "not on the allow list" in license_problems("MPL-2.0", allow, [])[0]
    assert license_problems("NOASSERTION", allow, []) == []  # unknown, allowed by default


def test_policy_file_supply_keys_and_enforcement(engine):
    p = from_data({"cooldown_days": 3, "licenses": {"deny": ["GPL-*"], "unknown": "block"},
                   "npm_scripts": {"default": "block", "allow": ["npm:esbuild"]}}, "test.yaml")
    assert p.cooldown_days == 3 and p.deny_licenses == ["GPL-*"] and p.unknown_license == "block" and p.allow_scripts == ["npm:esbuild"]
    assert from_data({"npm_scripts": "allow"}, "x").npm_scripts == "allow"
    for bad in ({"licenses": {"deny": ["GPL-*"], "maybe": 1}}, {"npm_scripts": "sometimes"}, {"cooldown_days": -1},
                {"licenses": {"unknown": "warn"}}):
        with pytest.raises(SmartpmError):
            from_data(bad, "bad.yaml")
    fake = engine.registry.get("fake")
    fake.facts = lambda name: PackageFacts(exists=True, latest_version="3.0", first_release="2020-01-01", downloads=10_000,  # type: ignore[method-assign]
                                           vulnerabilities=[], license="GPL-3.0-only")
    engine.policy = p
    with pytest.raises(BlockedError, match="License GPL-3.0-only is not allowed"):
        engine.install(PackageRef("fake", "tool"), force=True)  # --force does not override policy
    assert engine.policy.describe()["licenses"]["deny"] == ["GPL-*"]


def test_pypi_license_and_repository_metadata():
    assert pypi_license({"license_expression": "Apache-2.0 OR MIT"}) == "Apache-2.0 OR MIT"
    assert pypi_license({"classifiers": ["License :: OSI Approved :: MIT License", "Programming Language :: Python"]}) == "MIT"
    assert pypi_license({"classifiers": ["License :: OSI Approved :: GNU General Public License v3 (GPLv3)"]}) == "GPL-3.0"
    assert pypi_license({"license": "Copyright (c) 2020 Someone\n\nPermission is hereby granted..."}) is None
    assert pypi_repository({"project_urls": {"Documentation": "https://docs.x.org", "Source": "https://github.com/psf/requests"}}) \
        == "https://github.com/psf/requests"
    data = {"releases": {"1.0": [{"upload_time_iso_8601": "2025-01-02T00:00:00Z"}], "1.1": [{"upload_time_iso_8601": "2025-02-01T00:00:00Z", "yanked": True}],
                         "1.2": []}}
    assert release_dates(data) == {"1.0": "2025-01-02"}


# ----- SBOM ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("eco, name, version, expected", [
    ("pypi", "Flask_Login", "0.6.3", "pkg:pypi/flask-login@0.6.3"),
    ("npm", "@angular/core", "19.0.0", "pkg:npm/%40angular/core@19.0.0"),
    ("npm", "typescript", "5.7.2", "pkg:npm/typescript@5.7.2"),
    ("composer", "laravel/framework", "11.0.0", "pkg:composer/laravel/framework@11.0.0"),
    ("go", "golang.org/x/tools/gopls", "v0.17.0", "pkg:golang/golang.org/x/tools/gopls@v0.17.0"),
    ("github", "junegunn/fzf", "0.75.0", "pkg:github/junegunn/fzf@0.75.0"),
    ("dotnet", "dotnet-ef", "9.0.0", "pkg:nuget/dotnet-ef@9.0.0"),
    ("apt", "libc6", "2.39-0ubuntu8", None),
    ("winget", "Git.Git", "2.47.0", "pkg:generic/Git.Git@2.47.0?manager=winget"),
])
def test_purls(eco, name, version, expected):
    got = sbom.purl(eco, name, version, distro="ubuntu")
    assert got == (expected or "pkg:deb/ubuntu/libc6@2.39-0ubuntu8")


def test_sbom_document(engine):
    fake = engine.registry.get("fake")
    fake.state.update({"tool": "2.0", "lib": "0.1"})
    fake.facts = lambda name: PackageFacts(license="MIT" if name == "tool" else "MIT OR Apache-2.0")  # type: ignore[method-assign]

    class Broken(type(fake)):
        name = "broken"

        def installed(self):
            raise RuntimeError("tool crashed")

    doc = sbom.build([fake, Broken()], with_licenses=True)
    assert doc["bomFormat"] == "CycloneDX" and doc["specVersion"] == "1.6" and doc["serialNumber"].startswith("urn:uuid:")
    comps = {c["name"]: c for c in doc["components"]}
    assert comps["tool"]["purl"] == "pkg:generic/tool@2.0?manager=fake" and comps["tool"]["version"] == "2.0"
    assert comps["tool"]["licenses"] == [{"license": {"id": "MIT"}}]
    assert comps["lib"]["licenses"] == [{"expression": "MIT OR Apache-2.0"}]
    assert doc["metadata"]["properties"] == [{"name": "smartpm:error", "value": "broken: tool crashed"}]


def test_sbom_cli_writes_file(tmp_path, engine, monkeypatch):
    engine.registry.get("fake").state["tool"] = "3.0"
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    out = tmp_path / "bom.json"
    res = CliRunner().invoke(cli.app, ["--json", "sbom", str(out), "-e", "fake"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["components"] == 1
    assert json.loads(out.read_text(encoding="utf-8"))["components"][0]["bom-ref"] == "fake:tool@3.0"


# ----- upgrade --explain --------------------------------------------------------------------------
RELEASES = [
    {"tag_name": "v2.33.0", "published_at": "2026-12-01T00:00:00Z", "body": "### Breaking\n- `Session.mount` now requires a prefix."},
    {"tag_name": "v2.32.4", "published_at": "2026-10-01T00:00:00Z", "body": "Fix proxy auth."},
    {"tag_name": "v2.32.3", "published_at": "2026-06-01T00:00:00Z", "body": "Older, already installed."},
    {"tag_name": "v2.34.0rc1", "published_at": "2026-12-10T00:00:00Z", "body": "Not in range.", "prerelease": True},
]


def test_release_notes_cover_only_the_range():
    http = FakeHttp({f"{explain.GITHUB_API}/repos/psf/requests/releases?per_page=100": HttpResult(200, RELEASES)})
    text, src = explain.release_notes(http, "psf/requests", "2.32.3", "2.33.0")
    assert src == "https://github.com/psf/requests/releases"
    assert text.index("v2.32.4") < text.index("v2.33.0") and "Older" not in text and "Not in range" not in text


def test_changelog_file_fallback():
    changelog = ("# Changelog\n\n## 2.33.0 (2026-12-01)\n\n- Breaking: drop Python 3.9\n\n## 2.32.4\n\n- fix\n\n"
                 "## 2.32.3\n\n- old\n")
    http = FakeHttp({f"{explain.GITHUB_API}/repos/psf/requests/releases?per_page=100": HttpResult(200, []),
                     explain.RAW_URL.format(repo="psf/requests", file="CHANGELOG.md"): HttpResult(200, changelog)})
    text, src = explain.release_notes(http, "psf/requests", "2.32.3", "2.33.0")
    assert src.endswith("/blob/HEAD/CHANGELOG.md")
    assert "drop Python 3.9" in text and "2.32.4" in text and "old" not in text
    rst = "Release History\n===============\n\n2.33.0\n------\n\n- new\n\n2.32.3\n------\n\n- old\n"
    assert explain.changelog_section(rst, "2.32.3", "2.33.0") == "2.33.0\n------\n\n- new"


def test_github_repo_from_urls():
    assert explain.github_repo("https://github.com/psf/requests/tree/main") == "psf/requests"
    assert explain.github_repo("https://github.com/evanw/esbuild.git") == "evanw/esbuild"
    assert explain.github_repo("https://gitlab.com/a/b") is None


def test_find_usages(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "client.py").write_text("import os\nimport requests\nfrom requests.adapters import HTTPAdapter\n", encoding="utf-8")
    (tmp_path / "src" / "other.py").write_text("import requests_toolbelt\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("requests==2.32.3\nrequests-toolbelt\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.py").write_text("import requests\n", encoding="utf-8")
    found = [(u.path, u.line) for u in explain.find_usages(tmp_path, "pypi", "requests")]
    assert found == [("requirements.txt", 1), ("src/client.py", 2), ("src/client.py", 3)]
    (tmp_path / "web.ts").write_text("import { z } from 'zod';\nconst x = require(\"zod/v4\");\nimport 'zodiac';\n", encoding="utf-8")
    assert [u.line for u in explain.find_usages(tmp_path, "npm", "zod") if u.path == "web.ts"] == [1, 2]


def claude_reply(answer: dict) -> HttpResult:
    return HttpResult(200, {"model": "claude-opus-5-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(answer)}]})


def test_claude_summary_is_checked_and_cached(tmp_path):
    http = FakeHttp({API_URL: claude_reply({
        "summary": "Session.mount changed.", "risk": "medium",
        "breaking_changes": [{"change": "Session.mount requires a prefix", "action": "Pass a prefix."}],
        "affected_files": [{"path": "src/client.py", "why": "mounts an adapter"}, {"path": "invented.py", "why": "?"}]})})
    advisor = ClaudeAdvisor(http, {"x-api-key": "k", "anthropic-version": "2026-10-21"})
    exp = explain.Explanation("pypi", "requests", "2.32.3", "2.33.0", notes="## v2.33.0\nBreaking", usages=[explain.Usage("src/client.py", 3, "from requests.adapters import HTTPAdapter")])
    explain.ask_claude(advisor, exp)
    assert exp.risk == "medium" and exp.affected_files == [{"path": "src/client.py", "why": "mounts an adapter"}]  # invented path dropped
    url, body, headers = http.posted[0]
    sent = body["messages"][0]["content"]
    assert "<release_notes" in sent and "src/client.py:3" in sent and body["model"] == "claude-opus-5-5"
    assert body["output_config"]["format"]["type"] == "json_schema" and "thinking" not in body
    again = explain.Explanation("pypi", "requests", "2.32.3", "2.33.0", notes=exp.notes, usages=exp.usages)
    explain.ask_claude(advisor, again)
    assert again.cached and len(http.posted) == 1
    http.routes[API_URL] = HttpResult(401, {"error": {"message": "invalid x-api-key"}})
    failed = explain.Explanation("pypi", "requests", "2.32.3", "2.34.0")
    explain.ask_claude(advisor, failed)
    assert failed.summary is None and "rejected the credentials" in failed.error


def test_upgrade_explain_cli_without_claude(tmp_path, engine, monkeypatch):
    fake = engine.registry.get("fake")
    fake.state["tool"] = "1.0"
    fake.info = lambda name: __import__("smartpm.models", fromlist=["PackageInfo"]).PackageInfo(  # type: ignore[method-assign]
        "fake", name, "3.0", repository="https://github.com/acme/tool")
    fake.http.routes[f"{explain.GITHUB_API}/repos/acme/tool/releases?per_page=100"] = HttpResult(200, [
        {"tag_name": "v3.0", "published_at": "2026-01-01T00:00:00Z", "body": "Removed --legacy."}])
    fake.facts = lambda name: PackageFacts(exists=True, latest_version="3.0", first_release="2020-01-01", downloads=1, vulnerabilities=[])  # type: ignore[method-assign]
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.chdir(tmp_path)
    res = CliRunner().invoke(cli.app, ["--json", "upgrade", "fake:tool", "--explain"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output[res.output.index("{"):])
    (exp,) = out["explanations"]
    assert exp["target"] == "3.0" and "Removed --legacy" in exp["notes"] and "ant auth login" in exp["error"]
    assert out["results"] == [] and fake.state["tool"] == "1.0"  # not confirmed: nothing upgraded
    res = CliRunner().invoke(cli.app, ["--json", "--yes", "upgrade", "fake:tool", "--explain"])
    out = json.loads(res.output)
    assert res.exit_code == 0 and out["results"][0]["to_version"] == "3.0" and out["explanations"]
    res = CliRunner().invoke(cli.app, ["upgrade", "--all", "--explain"])
    assert res.exit_code != 0 and "named packages" in res.output


def test_install_cli_shows_cooldown_plan(dated, monkeypatch):
    engine, fake = dated
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    res = CliRunner().invoke(cli.app, ["--json", "install", "fake:tool", "--dry-run"])
    (r,) = json.loads(res.output)["results"]
    assert r["to_version"] == "2.0" and "Cooldown" in r["notes"][0]
    res = CliRunner().invoke(cli.app, ["--json", "install", "fake:tool", "--dry-run", "--cooldown", "0"])
    assert json.loads(res.output)["results"][0]["to_version"] == "3.0"
