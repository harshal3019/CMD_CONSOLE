"""`smartpm doctor` notices when the smartpm command itself is not on PATH (pip --user installs)."""

from __future__ import annotations

import json
import os
import sys

from typer.testing import CliRunner

from smartpm import cli, selfpath
from smartpm.cli import app


def _launcher(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / selfpath.launcher_name()).write_bytes(b"")
    return folder


def test_user_scripts_folder_not_on_path(tmp_path):
    system, user = tmp_path / "system", _launcher(tmp_path / "Roaming" / "Scripts")
    found = selfpath.find_self(candidates=[system, user], which=lambda name: None, frozen=False)
    assert found.command_dir == user and found.problem
    hint = found.hint()
    assert hint and str(user) in hint
    if sys.platform == "win32":
        assert "doctor --fix-path" in hint and "python -m smartpm" in hint
    else:
        assert "export PATH=" in hint


def test_on_path_is_fine(tmp_path):
    user = _launcher(tmp_path / "Scripts")
    found = selfpath.find_self(candidates=[user], which=lambda name: str(user / "smartpm"), frozen=False)
    assert not found.problem and found.hint() is None
    assert "already on PATH" in selfpath.fix_path(found)


def test_source_checkout_has_no_launcher(tmp_path):
    found = selfpath.find_self(candidates=[tmp_path / "none"], which=lambda name: None, frozen=False)
    assert found.command_dir is None and not found.problem
    assert "pipx install smartpm" in selfpath.fix_path(found)


def test_frozen_exe_uses_its_own_folder(tmp_path, monkeypatch):
    exe = tmp_path / "tools" / "smartpm.exe"
    monkeypatch.setenv("PATH", str(tmp_path / "tools"))
    found = selfpath.find_self(which=lambda name: None, frozen=True, executable=str(exe))
    assert found.command_dir == exe.parent and found.frozen and not found.problem


def test_fix_path_respects_no_path_update(tmp_path, monkeypatch):
    user = _launcher(tmp_path / "Scripts")
    monkeypatch.setenv("SMARTPM_NO_PATH_UPDATE", "1")
    monkeypatch.setenv("PATH", str(tmp_path / "elsewhere"))
    found = selfpath.find_self(candidates=[user], which=lambda name: None, frozen=False)
    note = selfpath.fix_path(found)
    assert str(user) in note and "disabled" in note  # told what to do, PATH untouched


def test_doctor_reports_and_fixes(tmp_path, monkeypatch, engine):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    user = _launcher(tmp_path / "Scripts")
    monkeypatch.setattr(selfpath, "script_dirs", lambda: [user])
    monkeypatch.setattr(selfpath.shutil, "which", lambda name, *a, **k: None)
    monkeypatch.setenv("PATH", str(tmp_path / "elsewhere") + os.pathsep + os.environ.get("PATH", ""))
    runner = CliRunner()
    data = json.loads(runner.invoke(app, ["--json", "doctor"]).stdout)
    assert data["command"]["command_dir"] == str(user) and data["command"]["on_path"] is False
    result = runner.invoke(app, ["--json", "doctor", "--fix-path"])
    assert result.exit_code == 0
    fixed = json.loads(result.stdout)
    assert str(user) in fixed["result"]  # SMARTPM_NO_PATH_UPDATE (set by conftest) keeps the real PATH
    assert str(user) in " ".join(fixed["this_window"].values())  # the open window can be fixed too
    result = runner.invoke(app, ["doctor", "--fix-path"])
    assert "THIS window" in result.stdout


def test_doctor_table_when_smartpm_is_on_path_and_a_manager_is_missing(tmp_path, monkeypatch, engine):
    # Regression: `escape` was imported only in the "not on PATH" branch, so a healthy setup with a
    # missing manager crashed with UnboundLocalError.
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(selfpath, "find_self", lambda: selfpath.SelfPath(tmp_path, True, False))
    from smartpm import status

    real = status.backend_rows
    monkeypatch.setattr(status, "backend_rows", lambda e: real(e) + [{
        "ecosystem": "chocolatey", "display": "Chocolatey", "kind": "app", "supported": True, "available": False,
        "on_path": None, "version": None, "hint": "In an elevated PowerShell: [x] iex ...", "smartpm_fix": None}])
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "missing" in result.stdout and "[x] iex" in result.stdout and "warning" not in result.output
