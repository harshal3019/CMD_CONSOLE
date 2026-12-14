"""Install readiness: runtime versions, builds for this OS, disk space and rights (smartpm.readiness).

Registry data are real, trimmed captures (2026-12-14): numpy (requires_python per version, wheels
per Python/OS), eslint (engines.node) and fsevents (os: darwin).
"""

from __future__ import annotations

import json
import sys

import pytest
from typer.testing import CliRunner

from conftest import FIXTURES, FakeHttp, FakeRunner
from smartpm import cli
from smartpm.backends import choco as choco_mod
from smartpm.backends.choco import ChocoBackend
from smartpm.backends.npm import NpmBackend, facts_from_doc
from smartpm.backends.pypi import PypiBackend, facts_from_json
from smartpm.errors import BlockedError
from smartpm.models import PackageFacts, PackageRef
from smartpm.readiness import assess
from smartpm.requirements import node_satisfies, python_satisfies, wheel_fits

PLENTY = lambda path: 500 * 1024**3  # noqa: E731 - 500 GB free


def numpy_facts() -> PackageFacts:
    return facts_from_json(json.loads((FIXTURES / "pypi" / "numpy_trimmed.json").read_text(encoding="utf-8")))


def npm_facts(name: str) -> PackageFacts:
    return facts_from_doc(json.loads((FIXTURES / "npm" / f"packument_{name}_trimmed.json").read_text(encoding="utf-8")), 1000)


def pypi_with_python(monkeypatch, version: str, tag: str, platform: str) -> PypiBackend:
    monkeypatch.setenv("SMARTPM_PYTHON", "py")
    runner = FakeRunner(["py"], {("py", "-c"): _rr(f"{version} {tag} {platform}\n")})
    return PypiBackend(runner, FakeHttp())


def npm_with_node(version: str | None) -> NpmBackend:
    tools = ["npm"] + (["node"] if version else [])
    return NpmBackend(FakeRunner(tools, {("node", "--version"): _rr(f"v{version}\n")} if version else {}), FakeHttp())


def _rr(out: str):
    from smartpm.runner import RunResult

    return RunResult(["x"], 0, out, "")


# ----- parsers on the real captures --------------------------------------------------------------
def test_facts_carry_requirements_sizes_and_files():
    f = numpy_facts()
    assert f.runtime_requirements == {"1.26.4": ">=3.9", "2.2.6": ">=3.10", "2.5.5": ">=3.12"}
    assert f.sizes["2.5.5"] == 20873892  # the largest file (the sdist)
    assert "numpy-2.5.5-cp313-cp313-win_amd64.whl" in f.files["2.5.5"]
    fs = npm_facts("fsevents")
    assert fs.platforms == {"2.3.3": {"os": ["darwin"]}} and fs.sizes == {"2.3.3": 173224}
    assert npm_facts("eslint").runtime_requirements["10.17.0"] == "^20.19.0 || ^22.13.0 || >=24"


@pytest.mark.parametrize("have,spec,ok", [
    ("3.11.9", ">=3.12", False), ("3.12.0", ">=3.12", True), ("3.11.2", ">=3.9,!=3.11.*", False),
    ("3.9.5", "~=3.9", True), ("3.12.1", ">=3.7.*", None),
])
def test_python_specifiers(have, spec, ok):
    assert python_satisfies(have, spec) is ok


@pytest.mark.parametrize("have,spec,ok", [
    ("v18.20.0", "^20.19.0 || ^22.13.0 || >=24", False), ("22.13.0", "^20.19.0 || ^22.13.0 || >=24", True),
    ("22.12.9", "^20.19.0 || ^22.13.0 || >=24", False), ("0.2.9", "^0.2.3", True), ("0.3.0", "^0.2.3", False),
    ("1.2.9", "~1.2.3", True), ("19.0.0", "14 - 18", False), ("18.9.0", "<=18", True), ("20.1.0", "18.x || 20.x", True),
])
def test_node_ranges(have, spec, ok):
    assert node_satisfies(have, spec) is ok


@pytest.mark.parametrize("filename,tag,platform,ok", [
    ("numpy-2.5.5-cp313-cp313-win_amd64.whl", "cp313", "win-amd64", True),
    ("numpy-2.5.5-cp312-cp312-win_amd64.whl", "cp313", "win-amd64", False),
    ("numpy-2.5.5-cp313-cp313-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl", "cp313", "linux-x86_64", True),
    ("numpy-2.5.5-cp313-cp313-macosx_14_0_arm64.whl", "cp313", "macosx-14.0-arm64", True),
    ("numpy-2.5.5-cp313-cp313-macosx_14_0_arm64.whl", "cp313", "macosx-14.0-x86_64", False),
    ("requests-2.32.3-py3-none-any.whl", "cp310", "win-amd64", True),
    ("cryptography-44.0.0-cp39-abi3-win_amd64.whl", "cp313", "win-amd64", True),
])
def test_wheel_tags(filename, tag, platform, ok):
    assert wheel_fits(filename, tag, platform) is ok


# ----- runtime ----------------------------------------------------------------------------------
def test_latest_too_new_for_python_picks_newest_that_fits(monkeypatch):
    b = pypi_with_python(monkeypatch, "3.11.9", "cp311", "win-amd64")
    r = assess(b, "numpy", None, numpy_facts(), explicit=False, free_bytes=PLENTY)
    assert r.version == "2.2.6" and not r.blocked
    assert "needs Python >=3.12 (you have 3.11.9)" in r.picked_note and "installing 2.2.6" in r.picked_note


def test_exact_version_too_new_for_python_is_refused(monkeypatch):
    b = pypi_with_python(monkeypatch, "3.11.9", "cp311", "win-amd64")
    r = assess(b, "numpy", "2.5.5", numpy_facts(), explicit=True, free_bytes=PLENTY)
    assert r.blocked and r.version == "2.5.5"
    message, fix = r.block_message()
    assert "needs Python >=3.12, you have 3.11.9" in message
    assert "winget:Python.Python.3.13" in fix and "smartpm info pypi:numpy" in fix


def test_matching_python_has_no_findings(monkeypatch):
    b = pypi_with_python(monkeypatch, "3.13.1", "cp313", "win-amd64")
    r = assess(b, "numpy", None, numpy_facts(), explicit=False, free_bytes=PLENTY)
    assert r.findings == [] and r.picked_note is None and r.version is None


def test_unknown_python_skips_the_check(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "py")
    b = PypiBackend(FakeRunner([], {("py", "-c"): _rr("")}), FakeHttp())  # Python could not be asked
    r = assess(b, "numpy", "2.5.5", numpy_facts(), explicit=True, free_bytes=PLENTY)
    assert not r.blocked and r.findings == []


def test_npm_engine_mismatch_is_a_warning(monkeypatch):
    r = assess(npm_with_node("18.20.0"), "eslint", None, npm_facts("eslint"), explicit=False, free_bytes=PLENTY)
    assert not r.blocked
    assert any(f.check == "runtime" and "needs Node.js ^20.19.0" in f.message for f in r.findings)
    assert assess(npm_with_node("22.13.0"), "eslint", None, npm_facts("eslint"), explicit=False,
                  free_bytes=PLENTY).findings == []


# ----- builds -----------------------------------------------------------------------------------
def test_no_wheel_for_this_python_means_compiling(monkeypatch):
    b = pypi_with_python(monkeypatch, "3.13.1", "cp313", "win-amd64")
    r = assess(b, "numpy", "1.26.4", numpy_facts(), explicit=True, free_bytes=PLENTY)
    (finding,) = r.findings
    assert finding.level == "warn" and finding.check == "build" and "compile it from source" in finding.message


def test_no_build_at_all_blocks(monkeypatch):
    facts = numpy_facts()
    facts.files["1.26.4"] = [f for f in facts.files["1.26.4"] if f.endswith(".whl")]  # drop the sdist
    b = pypi_with_python(monkeypatch, "3.13.1", "cp313", "win-amd64")
    r = assess(b, "numpy", "1.26.4", facts, explicit=True, free_bytes=PLENTY)
    assert r.blocked and "has no build for Python 3.13 on win-amd64" in r.block_message()[0]


@pytest.mark.parametrize("os_name,blocked", [("win32", True), ("linux", True), ("darwin", False)])
def test_npm_os_limited_package(monkeypatch, os_name, blocked):
    monkeypatch.setattr(sys, "platform", os_name)
    r = assess(npm_with_node(None), "fsevents", None, npm_facts("fsevents"), explicit=False, free_bytes=PLENTY)
    assert r.blocked is blocked
    if blocked:
        assert "only runs on macOS" in r.block_message()[0]


# ----- disk and rights --------------------------------------------------------------------------
def test_disk_space(monkeypatch):
    b = pypi_with_python(monkeypatch, "3.13.1", "cp313", "win-amd64")
    tiny = assess(b, "numpy", None, numpy_facts(), explicit=False, free_bytes=lambda p: 1024)
    assert tiny.blocked and "Not enough disk space" in tiny.block_message()[0]
    low = assess(b, "numpy", None, numpy_facts(), explicit=False, free_bytes=lambda p: 100 * 1024**2)
    assert not low.blocked and any(f.check == "disk" and f.level == "warn" for f in low.findings)


def test_chocolatey_needs_an_elevated_terminal(monkeypatch):
    monkeypatch.setattr(choco_mod, "is_admin", lambda: False)
    b = ChocoBackend(FakeRunner(["choco"]), FakeHttp())
    r = assess(b, "git", None, PackageFacts(exists=True, latest_version="2.47.0"), explicit=False, free_bytes=PLENTY)
    assert r.blocked and "Terminal (Admin)" in r.block_message()[1]
    monkeypatch.setattr(choco_mod, "is_admin", lambda: True)
    assert not assess(b, "git", None, PackageFacts(exists=True), explicit=False, free_bytes=PLENTY).blocked


# ----- engine and CLI ---------------------------------------------------------------------------
def _needs_new_runtime(engine, monkeypatch):
    backend = engine.registry.get("fake")
    monkeypatch.setattr(type(backend), "facts", lambda self, name: PackageFacts(
        exists=True, latest_version="3.0", vulnerabilities=[], downloads=10_000, first_release="2020-01-01",
        runtime_requirements={"3.0": ">=3.13"}))
    monkeypatch.setattr(type(backend), "runtime", lambda self: ("Python", "3.12.4"))
    engine.free_bytes = PLENTY
    return backend


def test_engine_refuses_and_records_then_force_installs(engine, monkeypatch):
    backend = _needs_new_runtime(engine, monkeypatch)
    with pytest.raises(BlockedError) as err:
        engine.install(PackageRef("fake", "tool", "3.0"))
    assert "needs Python >=3.13, you have 3.12.4" in err.value.message and "--force" in err.value.hint
    assert engine.db.history(limit=1)[0].status == "blocked" and "tool" not in backend.state
    engine.install(PackageRef("fake", "tool", "3.0"), force=True)
    assert backend.state["tool"] == "3.0"


def test_cli_dry_run_reports_would_not_install(engine, monkeypatch):
    _needs_new_runtime(engine, monkeypatch)
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["--json", "install", "fake:tool@3.0", "--dry-run"])
    assert result.exit_code == 2
    (row,) = json.loads(result.stdout)["results"]
    assert row["blocked"] and "would not install" in row["message"]
    assert any(n.startswith("BLOCKED: ") for n in row["notes"])
    text = runner.invoke(cli.app, ["install", "fake:tool@3.0"])
    assert text.exit_code == 2 and "Won't install fake:tool" in text.output
