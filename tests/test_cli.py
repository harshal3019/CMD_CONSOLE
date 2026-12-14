"""CLI tests via Typer's runner over the fake engine."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from smartpm import cli

runner = CliRunner()


@pytest.fixture(autouse=True)
def use_fake_engine(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    return engine


def run(*args: str):
    return runner.invoke(cli.app, list(args))


def test_install_and_history_json():
    res = run("--json", "install", "fake:tool@2.0")
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["results"][0]["to_version"] == "2.0"
    hist = json.loads(run("--json", "history").stdout)
    assert hist[0]["op"] == "install"


def test_install_blocked_exit_code_2():
    res = run("install", "fake:not-real")
    assert res.exit_code == 2


def test_check_json_and_block_exit():
    ok = run("--json", "check", "fake:tool")
    assert ok.exit_code == 0 and json.loads(ok.stdout)["verdict"] == "ALLOW"
    assert run("check", "fake:nope").exit_code == 2


def test_dry_run_changes_nothing(engine):
    res = run("install", "--dry-run", "fake:tool")
    assert res.exit_code == 0 and "plan: install" in res.stdout
    assert engine.history() == []


def test_uninstall_requires_yes_when_non_interactive(engine):
    run("install", "fake:tool")
    assert run("uninstall", "fake:tool").exit_code == 1
    assert run("--yes", "uninstall", "fake:tool").exit_code == 0
    assert engine.registry.get("fake").state == {}


def test_partial_failure_exit_code_3():
    res = run("--yes", "install", "fake:tool", "fake:not-real")
    assert res.exit_code == 3


def test_list_outdated_upgrade_all_json():
    run("install", "fake:tool@1.0")
    assert json.loads(run("--json", "list").stdout)[0]["version"] == "1.0"
    assert json.loads(run("--json", "outdated").stdout)[0]["latest"] == "3.0"
    res = run("--json", "upgrade", "--all")
    assert res.exit_code == 0 and json.loads(res.stdout)["results"][0]["to_version"] == "3.0"


def test_pin_unpin_rollback():
    run("install", "fake:tool@1.0")
    assert run("pin", "fake:tool").exit_code == 0
    assert json.loads(run("--json", "pins").stdout)[0]["version"] == "1.0"
    assert run("unpin", "fake:tool").exit_code == 0
    run("upgrade", "fake:tool")
    assert run("--yes", "rollback").exit_code == 0


def test_error_has_fix_hint():
    res = run("--json", "install", "nosuch:pkg")
    assert res.exit_code == 1
    assert "Unknown ecosystem" in json.loads(res.stdout)["error"]


def test_snapshot_commands():
    run("install", "fake:tool")
    assert run("snapshot", "save", "s1").exit_code == 0
    assert json.loads(run("--json", "snapshot", "list").stdout)[0]["name"] == "s1"
    assert json.loads(run("--json", "snapshot", "diff", "s1").stdout) == []


def test_doctor_json():
    data = json.loads(run("--json", "doctor").stdout)
    assert data["backends"][0]["ecosystem"] == "fake"
    assert "admin" in data["environment"]


def test_search_and_info():
    assert "fake:tool" in run("search", "tool").stdout
    assert json.loads(run("--json", "info", "fake:tool").stdout)["version"] == "3.0"


def test_version_flag():
    assert "smartpm" in run("--version").stdout
