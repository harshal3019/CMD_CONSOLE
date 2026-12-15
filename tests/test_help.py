"""``smartpm help``: the built-in guide stays complete and accurate."""

from __future__ import annotations

import json
import re

import typer.main
from typer.testing import CliRunner

from smartpm import cli, guide


def run(*args: str):
    return CliRunner().invoke(cli.app, list(args))


def registered_commands() -> set[str]:
    group = typer.main.get_command(cli.app)
    names = set()
    for name, cmd in group.commands.items():
        subs = getattr(cmd, "commands", None)
        if subs:
            names.update(f"{name} {sub}" for sub in subs)
        else:
            names.add(name)
    return names


def test_command_list_covers_every_command_exactly_once():
    listed = [c for _, cmds in guide.COMMAND_GROUPS for c, _ in cmds]
    assert len(listed) == len(set(listed))
    assert set(listed) == registered_commands()


def test_every_command_shown_in_a_topic_exists():
    known = registered_commands() | {n.split()[0] for n in registered_commands()}
    for t in guide.TOPICS:
        # commands in code: indented example lines and `inline code`
        for cmd in re.findall(r"(?:^ {4}|`)(?:python -m )?smartpm (?:--\w+ )*([a-z][a-z-]+)", t.body, re.M):
            assert cmd in known, (t.key, cmd)


def test_aliases_point_at_real_topics():
    keys = {t.key for t in guide.TOPICS}
    assert len(keys) == len(guide.TOPICS)
    assert all(v in keys for v in guide.ALIASES.values())
    assert guide.topic("Rollback").key == "undo" and guide.topic("search").key == "find" and guide.topic("nope") is None


def test_help_overview_topic_and_commands():
    res = run("help")
    assert res.exit_code == 0 and "smartpm help find" in res.output and "Quick start" in res.output
    res = run("help", "find")
    assert res.exit_code == 0 and "Finding the right package name" in res.output and "smartpm find 7zip" in res.output
    res = run("help", "upgrade")  # alias of "update"
    assert res.exit_code == 0 and "Keeping things up to date" in res.output
    res = run("help", "commands")
    assert res.exit_code == 0 and "smartpm bundle create" in res.output and "smartpm self-update" in res.output
    res = run("help", "completion")  # a command without its own topic
    assert res.exit_code == 0 and "smartpm completion --help" in res.output


def test_help_json_and_unknown_topic():
    data = json.loads(run("--json", "help").output)
    assert [t["topic"] for t in data["topics"]] == [t.key for t in guide.TOPICS] and data["commands"]
    data = json.loads(run("--json", "help", "install").output)
    assert data["topic"] == "install" and "--dry-run" in data["text"]
    res = run("help", "zzz")
    assert res.exit_code == 1 and "No help topic" in res.output


def test_plain_console_gets_ascii_bullets(monkeypatch):
    printed = []
    monkeypatch.setattr(cli.console, "out", lambda text, **k: printed.append(text))
    monkeypatch.setattr(type(cli.console), "encoding", property(lambda self: "cp1252"))
    cli.print_markdown("- one\n- two")
    assert "•" not in printed[0] and "- one" in printed[0]


def test_main_help_points_to_the_guide():
    res = run("--help")
    assert "smartpm help" in " ".join(res.output.split())
