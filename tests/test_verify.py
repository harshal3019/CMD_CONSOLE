"""Checks after an upgrade, auto-rollback, and `smartpm scan --fix`."""

from __future__ import annotations

import json
import subprocess
import sys

from typer.testing import CliRunner

from smartpm import cli, verify, vulns
from smartpm.backends.npm import NpmBackend
from smartpm.backends.pypi import PypiBackend
from smartpm.http import HttpResult
from smartpm.models import PackageRef
from smartpm.runner import RunResult
from smartpm.verify import Check, Verifier

from conftest import FakeHttp, FakeRunner

runner = CliRunner()


def scripted(monkeypatch, *checks):
    """verify.smoke returns these checks in order (before, after, ...)."""
    seq = list(checks)
    monkeypatch.setattr(verify, "smoke", lambda backend, name: seq.pop(0) if seq else None)
    return seq


def installed(engine, name="tool"):
    return engine.registry.get("fake").installed_version(name)


def test_upgrade_that_breaks_the_package_is_rolled_back(engine, monkeypatch):
    engine.install(PackageRef("fake", "tool", "1.0"))
    scripted(monkeypatch, Check("import", True, "imported tool"), Check("import", False, "import tool failed: ImportError: x"))
    engine.verifier = Verifier()
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert not out.ok and out.rolled_back and installed(engine) == "1.0"
    assert "rolled back to 1.0" in out.message and "ImportError" in out.message
    assert out.verify.failed[0].name == "import" and "smartpm install fake:tool@3.0" in out.hint
    ops = [(e.op, e.status) for e in engine.history()]
    assert ops[0] == ("rollback", "ok") and ops[1] == ("upgrade", "ok")


def test_a_package_that_was_already_broken_is_not_blamed(engine, monkeypatch):
    engine.install(PackageRef("fake", "tool", "1.0"))
    scripted(monkeypatch, Check("import", False, "broken"), Check("import", False, "still broken"))
    engine.verifier = Verifier()
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert out.ok and not out.rolled_back and installed(engine) == "3.0"
    assert out.verify.checks[0].ok is None and "already failing before" in out.verify.checks[0].detail


def test_passing_check_keeps_the_upgrade_and_no_verifier_changes_nothing(engine, monkeypatch):
    engine.install(PackageRef("fake", "tool", "1.0"))
    scripted(monkeypatch, Check("import", True, "a"), Check("import", True, "a"))
    engine.verifier = Verifier()
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert out.ok and installed(engine) == "3.0" and out.verify.ok
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.verifier = None
    assert engine.upgrade(PackageRef("fake", "tool")).verify is None


def test_no_rollback_keeps_the_version_but_reports_failure(engine, monkeypatch):
    engine.install(PackageRef("fake", "tool", "1.0"))
    scripted(monkeypatch, Check("import", True, "a"), Check("import", False, "boom"))
    engine.verifier = Verifier(rollback=False)
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert not out.ok and not out.rolled_back and installed(engine) == "3.0"
    assert "kept as asked" in out.message and out.hint.startswith("Undo it: smartpm rollback ")


def test_own_tests_judge_the_upgrade_only_when_they_passed_before(engine, monkeypatch):
    scripted(monkeypatch)
    engine.install(PackageRef("fake", "tool", "1.0"))
    results = [True, False]
    monkeypatch.setattr(verify, "run_tests", lambda r, cmd, cwd: Check("your tests", results.pop(0), "1 failed"))
    engine.verifier = Verifier("pytest -q")
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert out.rolled_back and installed(engine) == "1.0" and "your tests: 1 failed" in out.message

    results[:] = [False, False]
    engine.verifier = Verifier("pytest -q")
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert out.ok and installed(engine) == "3.0" and "already failed before" in out.verify.checks[0].detail


def test_fresh_install_is_not_verified(engine, monkeypatch):
    calls = scripted(monkeypatch, Check("import", False, "x"), Check("import", False, "x"))
    engine.verifier = Verifier()
    out = engine.install(PackageRef("fake", "tool"))
    assert out.ok and out.verify is None and len(calls) == 2


def test_python_import_check_reads_the_marker_line(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "py")

    def reply(stdout):
        return PypiBackend(runner=FakeRunner(["py"], {("py",): RunResult(["py"], 0, stdout, "")}), http=FakeHttp())

    good = verify._pypi(reply("noise printed on import\n" + verify.MARK + json.dumps({"modules": ["requests"], "errors": {}})), "requests")
    assert good.ok and good.detail == "imported requests"
    bad = verify._pypi(reply(verify.MARK + json.dumps({"modules": ["a"], "errors": {"a": "ImportError: no b"}})), "a")
    assert bad.ok is False and "import a failed: ImportError: no b" in bad.detail
    assert verify._pypi(reply(verify.MARK + json.dumps({"missing": True})), "a").ok is None
    assert verify._pypi(reply(verify.MARK + json.dumps({"modules": [], "errors": {}})), "a").ok is None
    assert verify._pypi(reply("Traceback"), "a").ok is None


def test_python_import_script_runs_for_real():
    out = subprocess.run([sys.executable, "-E", "-c", verify.PY_SMOKE, "typer"], capture_output=True, text=True, timeout=120)
    line = [ln for ln in out.stdout.splitlines() if ln.startswith(verify.MARK)][-1]
    data = json.loads(line[len(verify.MARK):])
    assert "typer" in data["modules"] and data["errors"] == {}
    gone = subprocess.run([sys.executable, "-E", "-c", verify.PY_SMOKE, "no-such-dist-xyz"], capture_output=True, text=True, timeout=120)
    assert json.loads(gone.stdout.strip().split(verify.MARK)[-1]) == {"missing": True}


def test_npm_check_parses_command_files(tmp_path):
    pkg = tmp_path / "cli-tool"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": "cli-tool", "bin": {"cli-tool": "bin/run.js"}}), encoding="utf-8")
    (pkg / "bin" / "run.js").write_text("console.log(1)\n", encoding="utf-8")

    def backend(node_exit):
        return NpmBackend(runner=FakeRunner(["npm", "node"], {
            ("npm", "root", "-g"): RunResult([], 0, str(tmp_path) + "\n", ""),
            ("node", "--check"): RunResult([], node_exit, "", "SyntaxError: Unexpected token"),
        }), http=FakeHttp())

    assert verify._npm(backend(0), "cli-tool").ok is True
    bad = verify._npm(backend(1), "cli-tool")
    assert bad.ok is False and "SyntaxError" in bad.detail
    assert verify._npm(backend(0), "missing-pkg").ok is None
    (pkg / "bin" / "run.js").unlink()
    assert verify._npm(backend(0), "cli-tool").detail == "bin/run.js is missing"


def test_cli_upgrade_shows_the_undo(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    runner.invoke(cli.app, ["--yes", "install", "fake:tool@1.0"])
    scripted(monkeypatch, Check("import", True, "a"), Check("import", False, "import tool failed: boom"))
    res = runner.invoke(cli.app, ["upgrade", "fake:tool"])
    assert res.exit_code != 0 and "UNDO" in res.output and "check FAILED: import" in res.output
    assert "1 rolled back" in res.output
    scripted(monkeypatch, Check("import", True, "a"), Check("import", False, "boom"))
    data = json.loads(runner.invoke(cli.app, ["--json", "upgrade", "fake:tool", "--no-verify"]).stdout)
    assert data["summary"]["upgraded"] == 1 and data["results"][0]["verify"] is None


def fixable(engine, monkeypatch):
    fake = engine.registry.get("fake")
    fake.osv_ecosystem = "npm"
    fake.state = {"tool": "1.0", "lib": "0.1"}
    lodash = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "osv" / "query_lodash_4.17.15.json")
                        .read_text(encoding="utf-8"))
    engine.registry.http = FakeHttp({
        vulns.OSV_BATCH: HttpResult(200, {"results": [{"vulns": [{"id": "GHSA-x"}]}, {}]}),
        vulns.OSV_QUERY: HttpResult(200, lodash),
    })
    monkeypatch.setattr(vulns, "fixed_version", lambda r, e, n, v: "2.0")
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)


def test_scan_fix_plan_dry_run_and_apply(engine, monkeypatch):
    fixable(engine, monkeypatch)
    scripted(monkeypatch)
    dry = json.loads(runner.invoke(cli.app, ["--json", "scan", "--fix", "--dry-run"]).stdout)
    assert dry["plan"] == [{"ref": "fake:tool", "from": "1.0", "to": "2.0", "worst": "high", "malicious": False}]
    assert installed(engine) == "1.0"
    assert "Nothing changed" in runner.invoke(cli.app, ["scan", "--fix"]).output  # not confirmed (non-interactive)
    res = runner.invoke(cli.app, ["--yes", "scan", "--fix"])
    assert res.exit_code == 0 and "1 fixed" in res.output and installed(engine) == "2.0"
    assert "Nothing to fix" in runner.invoke(cli.app, ["scan", "--fix", "--level", "critical"]).output


def test_scan_fix_rolls_back_a_fix_that_breaks(engine, monkeypatch):
    fixable(engine, monkeypatch)
    scripted(monkeypatch, Check("import", True, "a"), Check("import", False, "boom"))
    data = json.loads(runner.invoke(cli.app, ["--json", "--yes", "scan", "--fix"]).stdout)
    assert data["summary"]["rolled_back"] == 1 and data["summary"]["left"] == 1 and installed(engine) == "1.0"
    assert data["results"][0]["rolled_back"] is True


def test_new_pip_conflict_counts_as_broken(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "py")
    outputs = [RunResult([], 1, "fastapi 0.1 has requirement x<2, but you have x 1.0.\n", ""),
               RunResult([], 1, "fastapi 0.1 has requirement x<2, but you have x 1.0.\n"
                                "fastapi 0.1 has requirement starlette<0.47, but you have starlette 1.3.1.\n", "")]
    fake = FakeRunner(["py"], {("py", "-m", "pip", "check"): lambda argv: outputs.pop(0),
                               ("py", "-E"): RunResult([], 0, verify.MARK + json.dumps({"modules": ["x"], "errors": {}}), "")})
    backend = PypiBackend(runner=fake, http=FakeHttp())
    v = Verifier()
    result = v.after(backend, "starlette", v.baseline(backend, "starlette"))
    dep = [c for c in result.checks if c.name == "dependencies"][0]
    assert not result.ok and dep.ok is False and "starlette<0.47" in dep.detail
    outputs[:] = [RunResult([], 0, "No broken requirements found.", ""), RunResult([], 0, "No broken requirements found.", "")]
    assert v.after(backend, "x", v.baseline(backend, "x")).ok
    assert verify.pip_conflicts(PypiBackend(runner=FakeRunner(["py"], {("py",): RunResult([], 2, "", "No module named pip")}),
                                            http=FakeHttp())) is None


def test_upgrade_dry_run_lists_without_changing(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.install(PackageRef("fake", "lib"))
    data = json.loads(runner.invoke(cli.app, ["--json", "upgrade", "--all", "--dry-run"]).stdout)
    assert data["plan"] == [{"ref": "fake:tool", "current": "1.0", "latest": "3.0", "action": "upgrade"}] and data["verify"]
    one = json.loads(runner.invoke(cli.app, ["--json", "upgrade", "fake:lib", "--dry-run", "--no-verify"]).stdout)
    assert one["plan"][0]["action"] == "up to date" and one["verify"] is False
    res = runner.invoke(cli.app, ["upgrade", "--all", "--dry-run"])
    assert "Nothing was changed" in res.output and installed(engine) == "1.0"
