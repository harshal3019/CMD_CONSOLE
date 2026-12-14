"""--json must give parseable JSON from every command (Phase 4 requirement)."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from smartpm import cli

runner = CliRunner()

COMMANDS = [
    ["doctor"], ["search", "tool"], ["info", "fake:tool"], ["check", "fake:tool"],
    ["install", "fake:lib"], ["upgrade", "fake:tool"], ["upgrade", "--all"], ["use", "fake:tool@1.0"],
    ["list"], ["outdated"], ["pin", "fake:tool"], ["pins"], ["unpin", "fake:tool"], ["history"],
    ["rollback"], ["recommend", "tool"], ["recommend", "tool", "--explain-score"], ["why", "fake:tool"], ["duplicates"], ["self-update", "--check"], ["export"], ["audit"], ["policy", "show"],
    ["snapshot", "save", "s1"], ["snapshot", "list"], ["snapshot", "diff", "s1"], ["uninstall", "fake:lib"],
]


@pytest.fixture
def cli_engine(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    runner.invoke(cli.app, ["--yes", "install", "fake:tool@1.0"])
    return engine


@pytest.mark.parametrize("args", COMMANDS, ids=lambda a: " ".join(a))
def test_every_command_supports_json(cli_engine, args):
    res = runner.invoke(cli.app, ["--json", "--yes", *args])
    assert res.stdout.strip(), res.output
    json.loads(res.stdout)  # the whole of stdout is one JSON document
