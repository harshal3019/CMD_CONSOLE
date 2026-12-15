"""``smartpm find``: search everything, best match first, with the command to install each hit."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from conftest import FakeBackend, FakeHttp, FakeRunner
from smartpm import bootstrap, cli, find
from smartpm.backends import Registry
from smartpm.db import StateDB
from smartpm.engine import Engine
from smartpm.models import SearchResult
from smartpm.safety import SafetyChecker


class Apps(FakeBackend):
    name = "winget"
    tool = "winget"
    kind = "app"

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.registry = {"7zip.7zip": ["26.06"], "M2Team.NanaZip": ["7.0"], "Elcomsoft.ArchivePassword": ["4.6"]}

    def search(self, query, limit=20):
        hits = [SearchResult(self.name, "Elcomsoft.ArchivePassword", "4.6", display_name="Archive Password Recovery",
                             description="Recovers 7zip passwords"),
                SearchResult(self.name, "7zip.7zip", "26.06", display_name="7-Zip")]
        return hits[:limit]


class Libs(FakeBackend):
    name = "pypi"
    tool = "pip"
    kind = "library"

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.registry = {"py7zr": ["1.0"]}

    def search(self, query, limit=20):
        return [SearchResult(self.name, "py7zr", "1.0", description="7zip in pure Python")][:limit]


class Broken(FakeBackend):
    name = "npm"
    tool = "npm"
    kind = "library"

    def search(self, query, limit=20):
        raise RuntimeError("registry down")


class Missing(FakeBackend):
    name = "cargo"
    tool = "cargo"
    kind = "library"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    runner = FakeRunner(["winget", "pip", "npm"])
    registry = Registry(runner=runner, http=FakeHttp(),
                        classes={"winget": Apps, "pypi": Libs, "npm": Broken, "cargo": Missing})
    registry.default_order = lambda: [registry.get("winget")]  # type: ignore[method-assign]
    eng = Engine(registry, StateDB(tmp_path / "state.db"), SafetyChecker(FakeHttp(), popular={}))
    monkeypatch.setattr(cli, "engine_factory", lambda: eng)
    monkeypatch.setattr(bootstrap, "_os_key", lambda: "win32")
    return eng


@pytest.mark.parametrize("query,name,display,expected", [
    ("7zip", "7zip.7zip", "7-Zip", 100),           # the id's last part
    ("7-zip", "7zip.7zip", None, 100),             # punctuation doesn't matter
    ("node", "@types/node", None, 100),
    ("visual studio code", "Microsoft.VisualStudioCode", "Visual Studio Code", 100),
    ("code", "Microsoft.VisualStudioCode", "Code", 95),
    ("nana", "M2Team.NanaZip", "NanaZip", 80),
    ("zip", "M2Team.NanaZip", None, 60),
    ("password", "X.Y", "Archive Recovery", 10),
])
def test_score(query, name, display, expected):
    assert find.score(query, SearchResult("winget", name, None, display_name=display)) == expected


def test_best_match_first_with_install_commands(engine):
    result = find.find(engine, "7zip")
    # exact id first; then description-only matches, apps before libraries
    assert [h.ref for h in result.hits] == ["winget:7zip.7zip", "winget:Elcomsoft.ArchivePassword", "pypi:py7zr"]
    assert result.hits[0].install == "smartpm install winget:7zip.7zip"
    assert result.hits[2].install == "smartpm install pip:py7zr"  # the prefix people know
    assert result.warnings == ["npm: search failed (registry down)"]
    assert result.not_searched == [("cargo", "smartpm install winget:Rustlang.Rustup")]
    assert [h.ref for h in find.find(engine, "7zip", ["pypi"]).hits] == ["pypi:py7zr"]


def test_command_quotes_names_with_spaces_and_cuts_long_text():
    assert find.command_for("winget", "Some App") == 'smartpm install "winget:Some App"'
    assert find.command_for("github", "o/r") == "smartpm install gh:o/r"
    assert find._short("word " * 40).endswith("...") and len(find._short("word " * 40)) <= 113


def test_cli_find_json_and_text(engine):
    res = CliRunner().invoke(cli.app, ["--json", "find", "7zip"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["results"][0]["install"] == "smartpm install winget:7zip.7zip"
    assert data["not_searched"] == [{"ecosystem": "cargo", "add_with": "smartpm install winget:Rustlang.Rustup"}]
    res = CliRunner().invoke(cli.app, ["find", "7", "zip"])  # several words are one query
    flat = " ".join(res.output.split())
    assert res.exit_code == 0 and "winget:7zip.7zip" in flat and "smartpm install" in flat and "Not searched" in flat


def test_cli_find_nothing(engine, monkeypatch):
    monkeypatch.setattr(Apps, "search", lambda self, q, limit=20: [])
    monkeypatch.setattr(Libs, "search", lambda self, q, limit=20: [])
    res = CliRunner().invoke(cli.app, ["find", "zzzz"])
    assert res.exit_code == 0 and "Nothing found" in res.output and "smartpm recommend" in res.output


def test_pick_a_number_to_install(engine, monkeypatch):
    monkeypatch.setattr(cli, "interactive", lambda: True)
    res = CliRunner().invoke(cli.app, ["--yes", "find", "7zip"], input="1\n")
    assert res.exit_code == 0, res.output
    assert engine.registry.get("winget").state == {"7zip.7zip": "26.06"}
    res = CliRunner().invoke(cli.app, ["find", "7zip"], input="9\n")
    assert res.exit_code == 1 and "not one of the numbers" in res.output
    res = CliRunner().invoke(cli.app, ["find", "7zip"], input="\n")  # Enter skips
    assert res.exit_code == 0
