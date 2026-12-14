"""Installing a missing package manager first (Node.js for npm:, Python for pip:, ...)."""

from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from conftest import FakeBackend, FakeHttp, FakeRunner
from smartpm import bootstrap, cli, serve
from smartpm.backends import Registry
from smartpm.db import StateDB
from smartpm.engine import Engine
from smartpm.models import OpResult
from smartpm.safety import SafetyChecker


class FakeNpm(FakeBackend):
    name = "npm"
    display = "npm (global)"
    tool = "npm"
    install_hint = "winget install OpenJS.NodeJS.LTS"


class FakeWinget(FakeBackend):
    name = "winget"
    display = "winget"
    tool = "winget"

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.registry = {"OpenJS.NodeJS.LTS": ["24.11.1"], "7zip.7zip": ["26.06"]}
        self.puts_node_on_path = True

    def install(self, name: str, version: str | None = None) -> OpResult:
        result = super().install(name, version)
        if result.ok and name == "OpenJS.NodeJS.LTS" and self.puts_node_on_path:
            self.runner.tools.add("npm")  # what the Node.js installer does to PATH
        return result


@pytest.fixture
def env(tmp_path, monkeypatch):
    runner = FakeRunner(["winget"])
    registry = Registry(runner=runner, http=FakeHttp(), classes={"npm": FakeNpm, "winget": FakeWinget})
    registry.default_order = lambda: [registry.get("winget")]  # type: ignore[method-assign]
    engine = Engine(registry, StateDB(tmp_path / "state.db"), SafetyChecker(FakeHttp(), popular={}))
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(bootstrap, "_os_key", lambda: "win32")
    monkeypatch.setattr(bootstrap, "refresh_path", lambda: None)
    return engine, registry.get("npm"), registry.get("winget"), runner


def run(*args: str):
    return CliRunner().invoke(cli.app, list(args))


def test_plan_for_knows_the_fix(env):
    engine, npm, winget, runner = env
    boot = bootstrap.plan_for(engine, "npm")
    assert boot.automatic and boot.refs == ["winget:OpenJS.NodeJS.LTS"] and boot.needs == "Node.js"
    assert bootstrap.plan_for(engine, "winget") is None  # works already
    assert bootstrap.plan_for(engine, "no-such-thing") is None
    runner.tools.discard("winget")
    boot = bootstrap.plan_for(engine, "npm")
    assert not boot.automatic and boot.hint == "winget install OpenJS.NodeJS.LTS"  # nothing to install it with


def test_install_puts_node_first_then_the_package(env):
    engine, npm, winget, _ = env
    res = run("--yes", "--json", "install", "npm:tool")
    assert res.exit_code == 0, res.output
    results = json.loads(res.output)["results"]
    assert [(r["ecosystem"], r["name"], r["ok"]) for r in results] == [("winget", "OpenJS.NodeJS.LTS", True), ("npm", "tool", True)]
    assert winget.state == {"OpenJS.NodeJS.LTS": "24.11.1"} and npm.state == {"tool": "3.0"}
    assert [(h.ecosystem, h.name) for h in engine.history(5)] == [("npm", "tool"), ("winget", "OpenJS.NodeJS.LTS")]  # undo works for both


def test_dry_run_changes_nothing(env):
    _, npm, winget, _ = env
    res = run("--json", "install", "npm:tool", "--dry-run")
    assert res.exit_code == 0, res.output
    results = json.loads(res.output)["results"]
    assert results[0]["name"] == "OpenJS.NodeJS.LTS" and results[0]["skipped"] and "would install first" in results[0]["message"]
    assert results[1]["name"] == "tool" and results[1]["skipped"] and "needs Node.js first" in results[1]["message"]
    assert winget.state == {} and npm.state == {}


def test_declined_or_non_interactive_installs_nothing(env):
    _, npm, winget, _ = env
    res = run("install", "npm:tool")  # no terminal, no --yes
    assert res.exit_code == 1 and winget.state == {} and npm.state == {}
    flat = " ".join(res.output.split())  # the console wraps long lines
    assert "Node.js is needed for npm packages" in flat and "smartpm install winget:OpenJS.NodeJS.LTS" in flat


def test_new_terminal_needed_is_said_plainly(env):
    _, npm, winget, _ = env
    winget.puts_node_on_path = False  # installed, but this process can't see it yet
    res = run("--yes", "--json", "install", "npm:tool", "winget:7zip.7zip")
    results = json.loads(res.output)["results"]
    assert res.exit_code == 3  # partial: Node.js and 7-Zip installed, the npm package waits
    tool = next(r for r in results if r["name"] == "tool")
    assert not tool["ok"] and "open a new terminal" in tool["message"]
    assert winget.state == {"OpenJS.NodeJS.LTS": "24.11.1", "7zip.7zip": "26.06"} and npm.state == {}


def test_failed_runtime_install_skips_its_packages(env):
    _, npm, winget, _ = env
    winget.fail_next = True
    res = run("--yes", "--json", "install", "npm:tool")
    results = json.loads(res.output)["results"]
    assert res.exit_code == 1 and [r["ok"] for r in results] == [False, False]
    assert "could not be installed" in results[1]["message"] and npm.state == {}


def test_doctor_and_api_offer_the_one_command_fix(env):
    engine, npm, winget, _ = env
    res = run("--json", "doctor")
    rows = {r["ecosystem"]: r for r in json.loads(res.output)["backends"]}
    assert rows["npm"]["smartpm_fix"] == "smartpm install winget:OpenJS.NodeJS.LTS" and rows["winget"]["smartpm_fix"] is None
    api = serve.Api(lambda: engine)
    item = api.plan({"action": "install", "refs": ["npm:tool"]})["items"][0]
    assert item["will"] == "refused" and item["needs"]["refs"] == ["winget:OpenJS.NodeJS.LTS"]
    assert item["hint"] == "Install Node.js first: winget:OpenJS.NodeJS.LTS"
    first = api.plan({"action": "install", "refs": item["needs"]["refs"]})
    api.confirm({"plan_id": first["plan_id"]})
    assert winget.state == {"OpenJS.NodeJS.LTS": "24.11.1"}
    assert api.plan({"action": "install", "refs": ["npm:tool"]})["items"][0]["will"] == "install"
    assert b"first" in serve.dashboard_page() and b"smartpm_fix" in serve.dashboard_page()


def test_every_recipe_names_a_real_manager_and_a_known_ecosystem():
    from smartpm.backends import BACKEND_CLASSES

    for eco, per_os in bootstrap.RECIPES.items():
        assert eco in BACKEND_CLASSES and eco in bootstrap.NEEDS
        for osname, managers in per_os.items():
            assert osname in ("win32", "darwin", "linux")
            for manager, ids in managers.items():
                assert manager in BACKEND_CLASSES and ids and all(i.strip() == i and i for i in ids)


def test_refresh_path_appends_new_folders_once(tmp_path, monkeypatch):
    new = tmp_path / "nodejs"
    new.mkdir()
    monkeypatch.setenv("PATH", "C:\\one" if os.name == "nt" else "/one")
    bootstrap._append(str(new))
    bootstrap._append(str(new))
    bootstrap._append(str(tmp_path / "missing"))
    parts = os.environ["PATH"].split(os.pathsep)
    assert parts[-1] == str(new) and parts.count(str(new)) == 1 and len(parts) == 2
