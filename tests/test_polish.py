"""Phase 6: self-update, shell completion, plain-text-safe output, winget manifest."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
import yaml
from rich.console import Console
from typer.testing import CliRunner

from smartpm import __version__, cli, selfupdate
from smartpm.http import HttpResult
from smartpm.runner import RunResult

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


# ----- install detection ---------------------------------------------------------------------
def test_detect_winget_and_plain_exe(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    exe = tmp_path / "Microsoft" / "WinGet" / "Packages" / "harshal3019.smartpm_Microsoft.Winget.Source_8wekyb3d8bbwe" / "smartpm.exe"
    m = selfupdate.detect_install(frozen=True, executable=str(exe))
    assert m.kind == "winget" and m.command[:4] == ["winget", "upgrade", "--id", "harshal3019.smartpm"]
    m = selfupdate.detect_install(frozen=True, executable=str(tmp_path / "tools" / "smartpm.exe"))
    assert m.kind == "exe" and m.command is None and "releases/latest" in m.hint


@pytest.mark.parametrize("direct_url, prefix, kind", [
    ({"url": "file:///E:/src/smartpm", "dir_info": {"editable": True}}, "/venv", "source"),
    ({"url": "file:///E:/src/smartpm", "dir_info": {}}, "/venv", "source"),
    ({"url": "file:///C:/dist/smartpm-0.1.0-py3-none-any.whl", "archive_info": {}}, "/venv", "pip"),
    (None, "C:/Users/u/pipx/venvs/smartpm", "pipx"),
    (None, "/usr/lib/python3", "pip"),
])
def test_detect_python_installs(direct_url, prefix, kind):
    m = selfupdate.detect_install(frozen=False, executable="/py/python", prefix=prefix, direct_url=direct_url)
    assert m.kind == kind
    if kind == "pip":
        assert m.command == ["/py/python", "-m", "pip", "install", "--upgrade", "smartpm"]
    if kind == "pipx":
        assert m.command == ["pipx", "upgrade", "smartpm"]


def test_latest_version_and_compare(engine):
    from conftest import FakeHttp
    assert selfupdate.latest_version(FakeHttp()) is None
    http = FakeHttp({selfupdate.PYPI_URL: HttpResult(200, {"info": {"version": "0.2.0"}})})
    assert selfupdate.latest_version(http) == "0.2.0"
    assert selfupdate.is_newer("0.2.0", "0.1.0") and not selfupdate.is_newer("0.1.0", "0.1.0")


# ----- self-update command ---------------------------------------------------------------------
@pytest.fixture
def cli_engine(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    return engine


def pip_method():
    return selfupdate.InstallMethod("pip", ["python", "-m", "pip", "install", "--upgrade", "smartpm"])


def publish(engine, version):
    engine.registry.http.routes[selfupdate.PYPI_URL] = HttpResult(200, {"info": {"version": version}})


def test_self_update_runs_the_right_command(cli_engine, monkeypatch, tmp_path):
    from smartpm.audit import AuditLog, read_events
    monkeypatch.setattr(selfupdate, "detect_install", pip_method)
    cli_engine.audit = AuditLog(tmp_path / "a.jsonl")
    publish(cli_engine, __version__)
    assert "up to date" in runner.invoke(cli.app, ["self-update"]).stdout
    publish(cli_engine, "99.0.0")
    check = runner.invoke(cli.app, ["self-update", "--check"])
    assert check.exit_code == 0 and "99.0.0 is available" in check.stdout and not cli_engine.registry.runner.calls
    assert runner.invoke(cli.app, ["self-update"]).exit_code == 1  # not a terminal and no --yes: nothing runs
    assert not cli_engine.registry.runner.calls
    res = runner.invoke(cli.app, ["--yes", "self-update"])
    assert res.exit_code == 0, res.output
    assert cli_engine.registry.runner.calls[-1] == ["python", "-m", "pip", "install", "--upgrade", "smartpm"]
    event = read_events(tmp_path / "a.jsonl")[-1]
    assert (event["op"], event["before"], event["after"], event["status"]) == ("self-update", __version__, "99.0.0", "ok")


def test_self_update_failures(cli_engine, monkeypatch):
    monkeypatch.setattr(selfupdate, "detect_install", pip_method)
    offline = runner.invoke(cli.app, ["self-update"])
    assert offline.exit_code == 1 and "PyPI" in offline.output
    publish(cli_engine, "99.0.0")
    cli_engine.registry.runner.responses[("python",)] = RunResult(["python"], 1, "", "permission denied")
    failed = runner.invoke(cli.app, ["--yes", "self-update"])
    assert failed.exit_code == 1 and "Run it yourself: python -m pip install --upgrade smartpm" in failed.output
    monkeypatch.setattr(selfupdate, "detect_install", lambda: selfupdate.InstallMethod("source", None, "git pull"))
    src = runner.invoke(cli.app, ["--yes", "self-update"])
    assert src.exit_code == 1 and "git pull" in src.output
    data = json.loads(runner.invoke(cli.app, ["--json", "self-update", "--check"]).stdout)
    assert data == {"current": __version__, "latest": "99.0.0", "update_available": True, "installed_with": "source",
                    "command": None, "hint": "git pull"}


# ----- completion, colours, plain-text safety --------------------------------------------------
@pytest.mark.parametrize("shell, marker", [("powershell", "Register-ArgumentCompleter"), ("bash", "complete -o"),
                                           ("zsh", "compdef"), ("fish", "complete --command smartpm")])
def test_completion_scripts(shell, marker):
    res = runner.invoke(cli.app, ["completion", shell])
    assert res.exit_code == 0 and marker in res.stdout and "_SMARTPM_COMPLETE" in res.stdout


def test_completion_unknown_shell():
    res = runner.invoke(cli.app, ["completion", "cmd"])
    assert res.exit_code == 1 and "powershell" in res.output


def test_no_color_flag(cli_engine):
    try:
        runner.invoke(cli.app, ["--no-color", "pins"])
        assert cli.console.no_color and cli.err_console.no_color
    finally:
        cli.console.no_color = cli.err_console.no_color = False


def test_tables_wrap_instead_of_ellipsis():
    out = io.StringIO()
    table = cli.make_table("Ref", "Why")
    table.add_row("url:https://github.com/BurntSushi/ripgrep/releases/download/14.1.1/x.zip", "a long reason " * 5)
    Console(file=out, width=50, legacy_windows=False).print(table)
    assert "…" not in out.getvalue() and "x.zip" in out.getvalue().replace("\n", "").replace("|", "").replace(" ", "")


def test_safe_streams_replace_unencodable(monkeypatch):
    raw = io.BytesIO()
    legacy = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", legacy)
    cli.safe_streams()
    print("ok ✓ 中文")  # would raise UnicodeEncodeError in a cp1252 stream without safe_streams()
    legacy.flush()
    assert raw.getvalue().startswith(b"ok ? ")


def test_short_ts():
    assert cli.short_ts("2026-12-14T06:46:12+00:00") == "2026-12-14 06:46:12" and cli.short_ts("") == ""


# ----- winget manifest -------------------------------------------------------------------------------
def load_make_manifest():
    spec = importlib.util.spec_from_file_location("make_manifest", ROOT / "packaging" / "winget" / "make_manifest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_winget_manifest(tmp_path, monkeypatch):
    mm = load_make_manifest()
    files = {name: yaml.safe_load(text) for name, text in mm.manifests("1.2.3", "AB" * 32, "2026-12-14").items()}
    version, installer, locale = (files[f"harshal3019.smartpm{suffix}.yaml"] for suffix in ("", ".installer", ".locale.en-US"))
    assert {d["PackageIdentifier"] for d in files.values()} == {selfupdate.WINGET_ID}
    assert {d["PackageVersion"] for d in files.values()} == {"1.2.3"}
    assert {d["ManifestVersion"] for d in files.values()} == {"1.10.0"}
    assert version["ManifestType"] == "version" and version["DefaultLocale"] == "en-US"
    assert installer["InstallerType"] == "portable" and installer["Commands"] == ["smartpm"]
    assert installer["Installers"][0]["InstallerUrl"].endswith("/releases/download/v1.2.3/smartpm-1.2.3-windows-x64.exe")
    assert locale["License"] == "MIT" and locale["PackageName"] == "smartpm"
    exe = tmp_path / "smartpm.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "argv", ["make_manifest", "--version", "1.2.3", "--exe", str(exe), "--out", str(tmp_path / "o")])
    assert mm.main() == 0
    folder = tmp_path / "o" / "manifests" / "h" / "harshal3019" / "smartpm" / "1.2.3"
    text = (folder / "harshal3019.smartpm.installer.yaml").read_text(encoding="utf-8")
    assert mm.sha256_of(exe) in text and mm.sha256_of(exe).isupper()


def test_version_has_one_source():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'dynamic = ["version"]' in text and 'attr = "smartpm.__version__"' in text
