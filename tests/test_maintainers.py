"""Maintainer risk: a new publisher, an archived repository, and the notes around them."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from smartpm import cli, maintainers
from smartpm.backends import Registry
from smartpm.backends.npm import DOWNLOADS_URL, REGISTRY, NpmBackend, facts_from_doc
from smartpm.db import StateDB
from smartpm.engine import Engine
from smartpm.errors import SmartpmError
from smartpm.http import HttpResult
from smartpm.models import PackageFacts, Verdict
from smartpm.policy import from_data
from smartpm.runner import RunResult
from smartpm.safety import SafetyChecker, evaluate

from conftest import FakeHttp, FakeRunner

FIX = Path(__file__).parent / "fixtures"
TODAY = date(2026, 12, 15)
REPO_API = maintainers.GITHUB_REPO_API.format(owner="dominictarr", repo="event-stream")


def load(rel: str) -> dict:
    return json.loads((FIX / rel).read_text(encoding="utf-8"))


def es_facts() -> PackageFacts:
    return facts_from_doc(load("npm/packument_event_stream_trimmed.json"), 1_000_000)


def gh(archived: bool = True) -> FakeHttp:
    data = load("github/repo_event_stream.json") if archived else load("github/repo_requests.json")
    return FakeHttp({REPO_API: HttpResult(200, data)})


def keys(result) -> dict[str, str]:
    return {s["key"]: s["level"] for s in result["signals"]}


def test_npm_facts_keep_publisher_per_version():
    f = es_facts()
    assert f.publishers["3.3.4"] == "dominictarr" and f.publishers["3.3.5"] == "right9ctrl"
    assert f.version_maintainers["3.3.5"] == ["dominictarr", "right9ctrl"] and f.maintainers == ["npm"]
    assert maintainers.github_repo(f.repository) == ("dominictarr", "event-stream")


def test_event_stream_hand_over_is_a_caution():
    result = maintainers.assess(gh(), es_facts(), "3.3.5", today=TODAY)
    k = keys(result)
    assert k["new-publisher"] == "caution" and k["archived"] == "caution"
    assert k["new-maintainer"] == "note" and k["stale"] == "note" and k["single-maintainer"] == "note"
    text = next(s["text"] for s in result["signals"] if s["key"] == "new-publisher")
    assert "'right9ctrl'" in text and "'dominictarr'" in text and result["publisher"] == "right9ctrl"


def test_same_publisher_and_later_versions_are_not_new():
    assert "new-publisher" not in keys(maintainers.assess(FakeHttp(), es_facts(), "3.3.4", today=TODAY))
    assert "new-publisher" not in keys(maintainers.assess(FakeHttp(), es_facts(), "4.0.0", today=TODAY))
    assert "archived" not in keys(maintainers.assess(FakeHttp(), es_facts(), "3.3.4", today=TODAY))  # GitHub unknown


def facts(pubs: dict[str, str]) -> PackageFacts:
    return PackageFacts(exists=True, publishers=pubs,
                        release_dates={v: f"2026-0{i + 1}-01" for i, v in enumerate(pubs)}, latest_release="2026-06-01")


def test_ci_publishing_and_busy_teams_are_only_notes():
    ci = maintainers.assess(FakeHttp(), facts({"1.0": "alex", "1.1": "alex", "1.2": "GitHub Actions"}), "1.2", today=TODAY)
    assert keys(ci) == {"ci-publisher": "note"}
    team = maintainers.assess(FakeHttp(), facts({"1.0": "a", "1.1": "b", "1.2": "c", "1.3": "d"}), "1.3", today=TODAY)
    assert keys(team) == {"new-publisher": "note"}
    first = maintainers.assess(FakeHttp(), facts({"1.0": "alex"}), "1.0", today=TODAY)
    assert keys(first) == {}


def test_repository_status_is_cached_and_unknown_when_offline():
    url = "https://github.com/dominictarr/event-stream"
    assert maintainers.repo_status(FakeHttp(), url) is None  # offline: unknown, never a signal
    assert maintainers.repo_status(gh(), url)["archived"] is True
    assert maintainers.cached(url) and maintainers.repo_status(FakeHttp(), url)["archived"] is True
    gone = FakeHttp({maintainers.GITHUB_REPO_API.format(owner="x", repo="y"): HttpResult(404, {})})
    status = maintainers.repo_status(gone, "git+https://github.com/x/y.git")
    assert status == {"repo": "x/y", "archived": False, "missing": True}
    assert maintainers.repo_signals(status)[0]["level"] == "note"
    assert maintainers.repo_status(FakeHttp(), "https://gitlab.com/x/y") is None


def test_safety_verdict_and_risk_include_maintainer_cautions():
    f = es_facts()
    f.vulnerabilities = []
    m = maintainers.assess(gh(), f, "3.3.5", today=TODAY)
    report = evaluate("event-stream", f, [], today=TODAY, maintainer=m)
    assert report.verdict is Verdict.CAUTION and report.risk == 40 and report.maintainer is m
    assert any("new publisher" in r for r in report.reasons)
    f.repository = None
    quiet = evaluate("event-stream", f, [], today=TODAY, maintainer=maintainers.assess(FakeHttp(), f, "3.3.4", today=TODAY))
    assert quiet.verdict is Verdict.ALLOW and quiet.risk == 0


def test_policy_can_refuse_a_new_publisher():
    f = es_facts()
    f.vulnerabilities = []
    report = evaluate("event-stream", f, [], today=TODAY, maintainer=maintainers.assess(gh(), f, "3.3.5", today=TODAY))
    strict = from_data({"block_new_publisher": True}, "t")
    problems = strict.check_report("npm", "event-stream", "3.3.5", report)
    assert any("block_new_publisher" in p and "right9ctrl" in p for p in problems)
    assert not from_data({}, "t").check_report("npm", "event-stream", "3.3.5", report)
    assert strict.describe()["block_new_publisher"] is True
    with pytest.raises(SmartpmError, match="block_new_publisher"):
        from_data({"block_new_publisher": "yes"}, "t")


def npm_engine(tmp_path, http) -> Engine:
    ls = json.dumps({"dependencies": {"event-stream": {"version": "3.3.5"}, "typescript": {"version": "5.4.5"}}})
    runner_ = FakeRunner(["npm", "node"], {("npm", "ls"): RunResult([], 0, ls, "")})
    registry = Registry(runner=runner_, http=http, classes={"npm": NpmBackend})
    registry.available = lambda: [registry.get("npm")]  # type: ignore[method-assign]
    return Engine(registry, StateDB(tmp_path / "state.db"), SafetyChecker(http, popular={}))


def test_check_and_scan_show_maintainer_warnings(tmp_path, monkeypatch):
    doc = load("npm/packument_event_stream_trimmed.json")
    http = FakeHttp({
        f"{REGISTRY}/event-stream": HttpResult(200, doc),
        DOWNLOADS_URL.format(name="event-stream"): HttpResult(200, {"downloads": 1_000_000}),
        f"{REGISTRY}/typescript": HttpResult(200, load("npm/packument_typescript.json")),
        REPO_API: HttpResult(200, load("github/repo_event_stream.json")),
    })
    engine = npm_engine(tmp_path, http)
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    runner = CliRunner()
    res = runner.invoke(cli.app, ["check", "npm:event-stream@3.3.5"])
    assert res.exit_code == 0 and "CAUTION" in res.output and "right9ctrl" in res.output
    assert "Maintainers: published by right9ctrl" in res.output and "(archived)" in res.output
    data = json.loads(runner.invoke(cli.app, ["--json", "check", "npm:event-stream@3.3.5"]).stdout)
    assert {s["key"] for s in data["maintainer"]["signals"]} >= {"new-publisher", "archived"}

    scan = json.loads(runner.invoke(cli.app, ["--json", "scan", "--maintainers"]).stdout)
    assert scan["scanned"] == 2 and [i["ref"] for i in scan["items"]] == ["npm:event-stream"]
    assert scan["items"][0]["signals"][0]["key"] == "new-publisher"
    text = runner.invoke(cli.app, ["scan", "--maintainers"]).output
    assert "1 of 2 installed packages have maintainer warnings" in text and "warning signs, not proof" in text
