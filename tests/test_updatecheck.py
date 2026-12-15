"""The daily update check: the "updates available" line, smartpm updates, and the dashboard badge."""

from __future__ import annotations

import json
import os
import time

import pytest
from typer.testing import CliRunner

from smartpm import agent, cli, selfupdate, updatecheck
from smartpm.fleet import FleetApi, Request, Store
from smartpm.models import PackageFacts
from smartpm.readiness import Finding, Readiness


def runner_split() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)  # click 8.1
    except TypeError:
        return CliRunner()  # click 8.2+: stderr is always separate


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.delenv("SMARTPM_NO_UPDATE_CHECK", raising=False)
    spawned = []
    monkeypatch.setattr(agent, "spawn", lambda args: spawned.append(args) or True)
    return spawned


def saved(**over) -> dict:
    data = {"checked": "2026-12-15T10:00:00+00:00", "updates": 3, "issues": 1, "pinned": 0,
            "smartpm": {"current": "0.1.9", "latest": "0.1.9", "newer": False}, "errors": {},
            "items": [{"ref": "pypi:torch", "current": "2.1", "latest": "2.6", "pinned": False, "checked": True,
                       "issue": "torch 2.6 needs Python >=3.14 (this machine: 3.12).", "fix": "smartpm install pypi:torch@2.5"},
                      {"ref": "winget:Git.Git", "current": "2.45", "latest": "2.47", "pinned": False, "checked": False,
                       "issue": None, "fix": None},
                      {"ref": "npm:typescript", "current": "5.0", "latest": "5.7", "pinned": False, "checked": True,
                       "issue": None, "fix": None}]}
    data.update(over)
    updatecheck._save(data)
    return data


def test_check_finds_updates_marks_issues_and_newer_smartpm(engine, monkeypatch):
    fake = engine.registry.get("fake")
    fake.state = {"tool": "1.0"}
    monkeypatch.setattr(updatecheck, "READY_ECOSYSTEMS", ("fake",))
    monkeypatch.setattr(fake, "facts", lambda name: PackageFacts(exists=True, latest_version="3.0"), raising=False)
    monkeypatch.setattr(engine, "readiness", lambda b, n, v, f, explicit: Readiness(
        v, [Finding("block", "runtime", f"{n} {v} needs Python >=3.14.", "smartpm install fake:tool@2.0")]))
    monkeypatch.setattr(selfupdate, "latest_version", lambda http: "9.9.9")
    data = updatecheck.check(engine)
    assert data["updates"] == 1 and data["issues"] == 1 and data["smartpm"]["newer"]
    item = data["items"][0]
    assert item["ref"] == "fake:tool" and item["latest"] == "3.0" and "Python" in item["issue"] and item["fix"]
    assert updatecheck.load() == data


def test_pinned_packages_are_not_counted_or_checked(engine, monkeypatch):
    engine.registry.get("fake").state = {"tool": "1.0"}
    engine.pin(cli.parse_ref("fake:tool"))
    monkeypatch.setattr(selfupdate, "latest_version", lambda http: None)
    data = updatecheck.check(engine)
    assert data["updates"] == 0 and data["pinned"] == 1 and not data["items"][0]["checked"]


def test_line_text():
    assert updatecheck.line(None) is None
    assert updatecheck.line(saved(updates=0, issues=0)) is None
    assert updatecheck.line(saved()) == ("smartpm: 3 updates available, 1 of them won't run on this machine. "
                                         "Details: smartpm updates")
    newer = saved(updates=1, issues=0, smartpm={"current": "0.1.9", "latest": "0.2.0", "newer": True})
    assert updatecheck.line(newer) == ("smartpm: 1 update available; smartpm 0.2.0 is out (smartpm self-update). "
                                       "Details: smartpm updates")


def test_commands_print_the_line_once_then_rest(enabled, engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    saved()
    r = runner_split()
    first = r.invoke(cli.app, ["history"])
    assert first.exit_code == 0 and "3 updates available, 1 of them won't run" in first.stderr
    assert "updates available" not in r.invoke(cli.app, ["history"]).stderr  # shown at most every 6 hours
    assert enabled == []  # the saved check is fresh: no background check
    old = time.time() - 7 * 3600
    os.utime(updatecheck._marker("update-check-shown"), (old, old))
    assert "updates available" in r.invoke(cli.app, ["history"]).stderr
    js = r.invoke(cli.app, ["--json", "history"])
    assert "updates available" not in js.stderr and json.loads(js.stdout) == []


def test_missing_or_old_check_starts_one_background_check(enabled, engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    r = CliRunner()
    r.invoke(cli.app, ["history"])
    assert enabled == [["updates", "--refresh", "--quiet"]]
    r.invoke(cli.app, ["history"])
    assert len(enabled) == 1  # started (or failed offline) less than an hour ago: not again
    saved()
    day = time.time() - 25 * 3600
    os.utime(updatecheck.cache_path(), (day, day))
    os.utime(updatecheck._marker("update-check-started"), (day, day))
    r.invoke(cli.app, ["history"])
    assert len(enabled) == 2


def test_switched_off_by_environment(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    saved()  # SMARTPM_NO_UPDATE_CHECK=1 comes from conftest
    assert "updates available" not in runner_split().invoke(cli.app, ["history"]).stderr
    assert updatecheck.refresh_in_background() is False


def test_updates_command_lists_issues_first(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    saved()
    res = CliRunner().invoke(cli.app, ["updates"])
    assert res.exit_code == 0, res.output
    text = res.output
    assert text.index("pypi:torch") < text.index("npm:typescript")
    assert "won't run" in text and "smartpm install pypi:torch@2.5" in text and "ready" in text and "not checked" in text
    out = json.loads(CliRunner().invoke(cli.app, ["--json", "updates"]).output)
    assert out["issues"] == 1


def test_upgrading_removes_the_package_from_the_saved_check(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    engine.registry.get("fake").state = {"tool": "1.0"}
    saved(items=[{"ref": "fake:tool", "current": "1.0", "latest": "3.0", "pinned": False, "checked": False,
                  "issue": None, "fix": None}], updates=1, issues=0)
    assert CliRunner().invoke(cli.app, ["--yes", "upgrade", "fake:tool"]).exit_code == 0
    assert updatecheck.load()["updates"] == 0


def test_report_carries_the_check_and_dashboard_shows_issue_badges():
    saved(smartpm={"current": "0.1.9", "latest": "0.2.0", "newer": True})
    part = updatecheck.for_report()
    assert part["issues"] == 1 and part["problems"][0]["ref"] == "pypi:torch" and "checked" not in part["problems"][0]
    store = Store(":memory:", rounds=1000)
    api = FleetApi(store)
    got = api.handle(Request("POST", "/api/agent/join", {}, {"code": store.join_code(), "hostname": "PC", "user": "alex"},
                             "10.0.0.1"))
    token = got.payload["token"]
    api.handle(Request("POST", "/api/agent/report", {}, {"report": {"system": {}, "updates": part}}, "10.0.0.1", "", token))
    m = store.machines()[0]
    assert m["issues"] == 1 and m["smartpm_update"] == "0.2.0"
