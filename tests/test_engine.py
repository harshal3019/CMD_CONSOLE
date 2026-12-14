"""Engine behaviour over an in-memory backend: history, pins, rollback, safety."""

from __future__ import annotations

import pytest

from smartpm.errors import BlockedError, SmartpmError
from smartpm.models import PackageRef


def fake(engine):
    return engine.registry.get("fake")


def test_install_records_history(engine):
    out = engine.install(PackageRef("fake", "tool"))
    assert out.ok and (out.from_version, out.to_version) == (None, "3.0")
    entry = engine.history()[0]
    assert (entry.op, entry.from_version, entry.to_version, entry.status) == ("install", None, "3.0", "ok")


def test_bare_ref_uses_default_order(engine):
    out = engine.install(PackageRef(None, "tool"))
    assert out.ecosystem == "fake"


def test_install_already_installed_is_noop(engine):
    engine.install(PackageRef("fake", "tool"))
    out = engine.install(PackageRef("fake", "tool"))
    assert out.skipped and len(engine.history()) == 1


def test_downgrade_with_version(engine):
    engine.install(PackageRef("fake", "tool"))
    out = engine.install(PackageRef("fake", "tool", "1.0"))
    assert (out.from_version, out.to_version) == ("3.0", "1.0")


def test_nonexistent_package_blocked_and_recorded(engine):
    with pytest.raises(BlockedError) as exc:
        engine.install(PackageRef("fake", "hallucinated-pkg"))
    assert exc.value.exit_code == 2
    assert engine.history()[0].status == "blocked"
    assert "hallucinated-pkg" not in fake(engine).state


def test_force_overrides_block_but_native_tool_decides(engine):
    fake(engine).registry["toolkjt"] = ["1.0"]  # typo of popular "toolkit"
    fake(engine).facts = lambda n: __import__("smartpm.models", fromlist=["PackageFacts"]).PackageFacts(
        exists=True, first_release="2026-12-10", vulnerabilities=[]
    )
    with pytest.raises(BlockedError):
        engine.install(PackageRef("fake", "toolkjt"))
    assert engine.install(PackageRef("fake", "toolkjt"), force=True).ok


def test_failed_install_recorded_as_failed(engine):
    fake(engine).fail_next = True
    out = engine.install(PackageRef("fake", "tool"))
    assert not out.ok and engine.history()[0].status == "failed"


def test_uninstall_and_rollback_reinstalls_previous_version(engine):
    engine.install(PackageRef("fake", "tool", "2.0"))
    engine.uninstall(PackageRef("fake", "tool"))
    assert "tool" not in fake(engine).state
    out = engine.rollback()
    assert out.ok and fake(engine).state["tool"] == "2.0"
    assert engine.history()[0].op == "rollback"


def test_rollback_install_removes_package(engine):
    engine.install(PackageRef("fake", "tool"))
    engine.rollback()
    assert "tool" not in fake(engine).state


def test_rollback_upgrade_restores_old_version(engine):
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.upgrade(PackageRef("fake", "tool"))
    assert fake(engine).state["tool"] == "3.0"
    engine.rollback()
    assert fake(engine).state["tool"] == "1.0"


def test_rollback_specific_entry_and_nothing_to_undo(engine):
    with pytest.raises(SmartpmError):
        engine.rollback()
    engine.install(PackageRef("fake", "tool", "1.0"))
    first = engine.history()[0].id
    engine.install(PackageRef("fake", "lib"))
    engine.rollback(first)
    assert "tool" not in fake(engine).state and "lib" in fake(engine).state


def test_pin_blocks_upgrade_and_version_change(engine):
    engine.install(PackageRef("fake", "tool", "1.0"))
    version, native = engine.pin(PackageRef("fake", "tool"))
    assert version == "1.0" and native.ok and fake(engine).native_pins["tool"] == "1.0"
    assert engine.upgrade(PackageRef("fake", "tool")).skipped
    summary = engine.upgrade_all()
    assert all(o.skipped for o in summary.outcomes)
    with pytest.raises(BlockedError):
        engine.install(PackageRef("fake", "tool", "2.0"))
    assert engine.unpin(PackageRef(None, "tool"))
    assert engine.upgrade(PackageRef("fake", "tool")).to_version == "3.0"


def test_upgrade_all(engine):
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.install(PackageRef("fake", "lib"))
    summary = engine.upgrade_all()
    assert [(o.name, o.from_version, o.to_version) for o in summary.outcomes] == [("tool", "1.0", "3.0")]


def test_unknown_or_missing_backend_gives_fix_hint(engine):
    with pytest.raises(SmartpmError):
        engine.backend_for("nope")
    engine.registry.runner.tools.clear()
    with pytest.raises(SmartpmError) as exc:
        engine.backend_for("fake")
    assert exc.value.hint == "install fake"


def test_uninstall_not_installed(engine):
    with pytest.raises(SmartpmError):
        engine.uninstall(PackageRef("fake", "tool"))


def test_snapshot_save_and_diff(engine):
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.snapshot_save("base")
    engine.install(PackageRef("fake", "tool", "2.0"))
    engine.install(PackageRef("fake", "lib"))
    diff = {d["name"]: d["change"] for d in engine.snapshot_diff("base")}
    assert diff == {"tool": "changed", "lib": "added"}
    with pytest.raises(SmartpmError):
        engine.snapshot_diff("missing")


# ----- regressions found in Phase 1 live runs ----------------------------------


def test_noop_upgrade_is_skipped_and_not_recorded(engine):
    engine.install(PackageRef("fake", "tool"))
    out = engine.upgrade(PackageRef("fake", "tool"))
    assert out.skipped and out.message == "Already up to date."
    assert [e.op for e in engine.history()] == ["install"]


def test_upgrade_and_pin_refuse_when_not_installed(engine):
    with pytest.raises(SmartpmError, match="not installed"):
        engine.upgrade(PackageRef("fake", "tool"))
    with pytest.raises(SmartpmError, match="no version to pin"):
        engine.pin(PackageRef("fake", "tool"))
    assert fake(engine).native_pins == {}


def test_rollback_plan_describes_action_before_running(engine):
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.upgrade(PackageRef("fake", "tool"))
    plan = engine.plan_rollback()
    assert plan.action == "install" and plan.version == "1.0"
    assert "install fake:tool@1.0" in plan.describe()
    assert fake(engine).state["tool"] == "3.0"  # planning changes nothing


def test_failed_entries_cannot_be_rolled_back(engine):
    fake(engine).fail_next = True
    engine.install(PackageRef("fake", "tool"))
    with pytest.raises(SmartpmError, match="cannot be undone"):
        engine.rollback(engine.history()[0].id)
