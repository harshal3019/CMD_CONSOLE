"""Tests over real outputs captured in Phase 1 live runs (see tests/fixtures/README.md)."""

from __future__ import annotations

from conftest import FakeHttp, FakeRunner, fixture_text
from smartpm.backends import Registry
from smartpm.backends.scoop import GENERATED_SOURCE, ScoopBackend, normalize_source, parse_export, parse_status
from smartpm.backends.winget import WingetBackend, interpret_exit, parse_tables, table_rows
from smartpm.db import StateDB
from smartpm.engine import Engine
from smartpm.models import PackageRef
from smartpm.runner import RunResult
from smartpm.safety import SafetyChecker


def rr(rel: str, code: int = 0) -> RunResult:
    return RunResult([], code, fixture_text(rel), "")


# ----- winget ----------------------------------------------------------------


def test_winget_install_and_uninstall_success_output():
    assert interpret_exit(0, fixture_text("winget/install_ok.txt")).ok
    assert interpret_exit(0, fixture_text("winget/uninstall_ok.txt")).ok


def test_winget_revocation_error_has_fix_hint():
    res = interpret_exit(0x80072F19, fixture_text("winget/install_revocation_error.txt"), "sharkdp.fd")
    assert not res.ok
    assert "revocation" in res.message
    assert res.hint and "smartpm search fd" in res.hint


def test_winget_negative_and_unsigned_codes_are_equivalent():
    assert interpret_exit(0x8A15002B - (1 << 32), "").ok  # "no applicable upgrade" is not a failure
    assert interpret_exit(0x8A15002B, "").ok


def test_winget_installed_version_from_list_id():
    runner = FakeRunner(["winget"], {("winget", "list"): rr("winget/list_id_installed.txt")})
    assert WingetBackend(runner, FakeHttp()).installed_version("Microsoft.Sysinternals.Strings") == "2.54"
    runner = FakeRunner(["winget"], {("winget", "list"): rr("winget/list_id_missing.txt", 0x8A150014)})
    assert WingetBackend(runner, FakeHttp()).installed_version("sharkdp.fd") is None


def test_winget_search_without_source_column():
    text = (
        "Name     Id                             Version Match\n"
        "-----------------------------------------------------\n"
        "Strings  Microsoft.Sysinternals.Strings 2.54    Tag: sysinternals\n"
    )
    rows = table_rows(parse_tables(text)[0])
    assert rows[0]["id"] == "Microsoft.Sysinternals.Strings" and "source" not in rows[0]


def test_winget_localized_without_source_column_does_not_mislabel_match():
    text = (
        "Name     ID                             Version Übereinstimmung\n"
        "---------------------------------------------------------------\n"
        "Strings  Microsoft.Sysinternals.Strings 2.54    Tag: sysinternals\n"
    )
    rows = table_rows(parse_tables(text)[0])
    assert "source" not in rows[0] and rows[0]["col3"] == "Tag: sysinternals"


# ----- scoop -----------------------------------------------------------------


def test_scoop_export_source_variants():
    manifest_path = parse_export(fixture_text("scoop/export_manifest_path.json"))
    assert (manifest_path[0].name, manifest_path[0].source) == ("fd", "main")
    versioned = parse_export(fixture_text("scoop/export_versioned.json"))
    assert (versioned[0].version, versioned[0].source) == ("10.4.2", GENERATED_SOURCE)
    assert normalize_source("main") == "main" and normalize_source(None) is None


def test_scoop_status_with_only_warning():
    assert parse_status(fixture_text("scoop/status_buckets_out_of_date.txt")) == []


def test_scoop_outdated_includes_version_locked_apps():
    runner = FakeRunner(["scoop"], {
        ("scoop", "status"): rr("scoop/status_buckets_out_of_date.txt"),
        ("scoop", "export"): rr("scoop/export_versioned.json"),
        ("scoop", "search"): rr("scoop/search_fd.txt"),
    })
    out = ScoopBackend(runner, FakeHttp()).outdated()
    assert [(p.name, p.current, p.latest) for p in out] == [("fd", "10.4.2", "10.5.2")]


def test_scoop_upgrade_forces_version_locked_app_only():
    runner = FakeRunner(["scoop"], {("scoop", "export"): rr("scoop/export_versioned.json")})
    ScoopBackend(runner, FakeHttp()).upgrade("fd")
    assert runner.calls[-1] == ["scoop", "update", "fd", "--force"]
    runner = FakeRunner(["scoop"], {("scoop", "export"): rr("scoop/export_manifest_path.json")})
    ScoopBackend(runner, FakeHttp()).upgrade("fd")
    assert runner.calls[-1] == ["scoop", "update", "fd"]


def test_scoop_versioned_install_falls_back_to_reset():
    runner = FakeRunner(["scoop"], {
        ("scoop", "install"): rr("scoop/install_already_installed.txt"),
        ("scoop", "reset"): rr("scoop/reset_versioned.txt"),
    })
    res = ScoopBackend(runner, FakeHttp()).install("fd", "10.4.2")
    assert res.ok and runner.calls[-1] == ["scoop", "reset", "fd@10.4.2"]


def test_scoop_successful_outputs_are_not_failures():
    for rel in ("scoop/install_fd.txt", "scoop/install_versioned_generated.txt", "scoop/update_force.txt", "scoop/uninstall_fd.txt"):
        runner = FakeRunner(["scoop"], {("scoop",): rr(rel)})
        assert ScoopBackend(runner, FakeHttp())._ok(["x"]).ok, rel


# ----- engine verification against a lying native tool ------------------------


class _StuckScoop(ScoopBackend):
    """Scoop whose install 'succeeds' but leaves the old version (the real bug)."""

    def installed_version(self, name: str) -> str | None:
        return "10.5.2"


def test_engine_fails_when_version_did_not_change(tmp_path, monkeypatch):
    from smartpm import spec

    monkeypatch.setitem(spec.ALIASES, "stuck", "stuck")
    _StuckScoop.name = "stuck"
    runner = FakeRunner(["scoop"], {("scoop", "install"): RunResult([], 0, "", "")})
    registry = Registry(runner=runner, http=FakeHttp(), classes={"stuck": _StuckScoop})
    registry.get("stuck").facts = lambda n: __import__("smartpm.models", fromlist=["PackageFacts"]).PackageFacts(
        exists=True, first_release="2015-01-01", vulnerabilities=[]
    )
    registry.get("stuck").supported_platform = lambda: True
    engine = Engine(registry, StateDB(tmp_path / "s.db"), SafetyChecker(FakeHttp(), popular={}))
    out = engine.install(PackageRef("stuck", "fd", "10.4.2"))
    assert not out.ok and "installed version is 10.5.2" in out.message
    assert engine.history()[0].status == "failed"


# ----- stale PATH right after installing a manager ------------------------------


def test_backend_uses_known_location_when_path_is_stale(tmp_path, monkeypatch):
    shim = tmp_path / "scoop" / "shims" / "scoop.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("@echo off\n")
    monkeypatch.setenv("SCOOP", str(tmp_path / "scoop"))
    runner = FakeRunner([])  # nothing on PATH
    b = ScoopBackend(runner, FakeHttp())
    monkeypatch.setattr(b, "supported_platform", lambda: True)
    assert b.available() and not b.on_path()
    b.run(["list"])
    assert runner.calls[-1][0] == str(shim)


def test_winget_portable_install_notes_path_change():
    res = interpret_exit(0, fixture_text("winget/install_ok.txt"))
    assert res.ok and res.hint and "new terminal" in res.hint
