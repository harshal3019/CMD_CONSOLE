"""Phase 4: setup files (apply/export), policy, audit log, unattended mode."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FakeHttp
from smartpm import cli, fileformat, setupfile
from smartpm.audit import AuditLog, read_events
from smartpm.errors import BlockedError, SmartpmError
from smartpm.http import HttpResult
from smartpm.models import PackageFacts, PackageRef, Verdict
from smartpm.policy import Policy, from_data, load_policy, satisfies
from smartpm.safety import SafetyReport

runner = CliRunner()


@pytest.fixture
def fake_alias(monkeypatch):
    from smartpm import spec
    monkeypatch.setitem(spec.ALIASES, "fake", "fake")


def fake(engine):
    return engine.registry.get("fake")


# ----- policy rules -------------------------------------------------------------------
def test_policy_rules_and_globs(fake_alias):
    p = from_data({
        "ecosystems": {"allow": ["fake", "pip"], "deny": ["npm"]},
        "packages": {"deny": ["fake:evil*", "*crypto*"]},
        "versions": {"fake:tool": ">=2.0,<3"},
    }, "t")
    assert p.allow_ecosystems == {"fake", "pypi"}  # aliases resolved
    assert p.check_ref("fake", "tool", "2.5") == []
    assert "denied by policy (rule 'fake:evil*')" in p.check_ref("fake", "evil-tool")[0]
    assert p.check_ref("pypi", "pycryptodome")  # bare glob matches any ecosystem
    assert "not allowed by policy" in p.check_ref("winget", "Git.Git")[0]
    assert "violates the policy version rule" in p.check_ref("fake", "tool", "3.0")[0]
    only = from_data({"packages": {"allow": ["fake:tool"]}}, "t")
    assert only.check_ref("fake", "tool") == [] and "allow list" in only.check_ref("fake", "lib")[0]


def test_policy_sources_for_direct_installs():
    p = from_data({"sources": {"allow": ["github.com/junegunn/*", "dl.example.com/*"], "deny": ["github.com/junegunn/evil"]}}, "t")
    assert p.check_ref("github", "junegunn/fzf") == []
    assert p.check_ref("github", "JunegUNN/fzf") == []  # GitHub names are case-insensitive
    assert "denied by policy" in p.check_ref("github", "junegunn/evil")[0]
    assert "allowed sources" in p.check_ref("github", "someone/tool")[0]
    assert p.check_ref("url", "https://dl.example.com/tool-1.0.zip") == []
    assert "allowed sources" in p.check_ref("url", "https://evil.example.net/dl.example.com/x.zip")[0]
    assert p.check_ref("pypi", "requests") == []  # registry ecosystems: use ecosystems allow/deny
    with pytest.raises(SmartpmError, match="'sources' takes"):
        from_data({"sources": ["github.com/*"]}, "t")


@pytest.mark.parametrize("version, spec, ok", [
    ("2.31.0", ">=2.31,<3", True), ("3.0", ">=2.31,<3", False), ("1:2.0", ">3.0", True),
    ("1.0", "==1.0.0", True), ("1.0", "!=1.0", False), ("2.0", "bogus clause!", False),
])
def test_version_constraints(version, spec, ok):
    assert satisfies(version, spec) is ok


def test_policy_verdict_and_ages():
    p = from_data({"min_verdict": "ALLOW", "max_age_days": 365, "min_age_days": 14}, "t")
    today = date(2026, 12, 14)
    fresh = SafetyReport(Verdict.ALLOW, [], PackageFacts(exists=True, first_release="2020-01-01", latest_release="2026-06-01"))
    assert p.check_report("fake", "x", None, fresh, today) == []
    caution = SafetyReport(Verdict.CAUTION, [], fresh.facts)
    assert "below the policy minimum" in p.check_report("fake", "x", None, caution, today)[0]
    stale = SafetyReport(Verdict.ALLOW, [], PackageFacts(first_release="2010-01-01", latest_release="2019-01-01"))
    assert "days ago; policy allows at most 365" in p.check_report("fake", "x", None, stale, today)[0]
    brand_new = SafetyReport(Verdict.ALLOW, [], PackageFacts(first_release="2026-12-10", latest_release="2026-12-10"))
    assert "policy requires at least 14" in p.check_report("fake", "x", None, brand_new, today)[0]
    unknown = SafetyReport(Verdict.ALLOW, [], PackageFacts())
    assert len(p.check_report("fake", "x", None, unknown, today)) == 2  # unknown dates are not assumed fine


def test_policy_typos_and_bad_values_fail_closed(tmp_path, monkeypatch):
    with pytest.raises(SmartpmError, match="unknown keys: min_verdcit"):
        from_data({"min_verdcit": "ALLOW"}, "t")
    bad = tmp_path / "p.yaml"
    bad.write_text("ecosystems: {deny: [npm]}\nmax_age_days: soon\n", encoding="utf-8")
    monkeypatch.setenv("SMARTPM_POLICY", str(bad))
    p = load_policy()
    assert p.error and "whole number" in p.error
    assert "installs are refused" in p.check_ref("fake", "tool")[0]
    monkeypatch.setenv("SMARTPM_POLICY", str(tmp_path / "missing.yaml"))
    assert load_policy().error == "file not found"


def test_policy_lookup_order(tmp_path, monkeypatch):
    monkeypatch.delenv("SMARTPM_POLICY", raising=False)
    monkeypatch.setattr("smartpm.policy.machine_policy_dir", lambda: tmp_path / "machine")
    assert not load_policy().active
    user = Path(os.environ["SMARTPM_HOME"]) / "policy.json"
    user.write_text('{"ecosystems": {"deny": ["npm"]}}', encoding="utf-8")
    assert load_policy().source == str(user)
    (tmp_path / "machine").mkdir()
    (tmp_path / "machine" / "policy.yaml").write_text("ecosystems: {deny: [pypi]}\n", encoding="utf-8")
    assert load_policy().deny_ecosystems == {"pypi"}  # machine policy wins over the user's


def test_url_policy_uses_cache_when_offline(monkeypatch):
    url = "https://example.com/policy.yaml"
    monkeypatch.setenv("SMARTPM_POLICY", url)
    online = FakeHttp({url: HttpResult(200, "packages: {deny: ['fake:tool']}\n")})
    assert load_policy(online).deny_packages == ["fake:tool"]
    offline = load_policy(FakeHttp())
    assert offline.stale and offline.deny_packages == ["fake:tool"] and not offline.error
    monkeypatch.setenv("SMARTPM_POLICY", "https://example.com/other.yaml")
    assert "no cached copy" in load_policy(FakeHttp()).error  # never fetched: fail closed
    monkeypatch.setenv("SMARTPM_POLICY", "http://example.com/p.yaml")
    assert "https" in load_policy().error


# ----- policy in the engine ---------------------------------------------------------------
def test_engine_policy_block_beats_force_and_is_audited(engine, tmp_path):
    engine.policy = from_data({"packages": {"deny": ["fake:tool"]}}, "corp-policy")
    engine.audit = AuditLog(tmp_path / "audit.jsonl", command=["smartpm", "install", "fake:tool"])
    with pytest.raises(BlockedError, match="Blocked by policy") as exc:
        engine.install(PackageRef("fake", "tool"), force=True)
    assert "--force does not override policy" in exc.value.hint
    assert fake(engine).state == {}
    entry = engine.db.history(1)[0]
    assert entry.status == "blocked" and entry.detail.startswith("policy:")
    event = read_events(tmp_path / "audit.jsonl")[-1]
    assert event["status"] == "blocked" and event["command"] == "smartpm install fake:tool"
    assert event["user"] and event["host"] and event["policy"] == "corp-policy"


def test_engine_policy_version_rules_cover_upgrade_and_rollback(engine):
    engine.install(PackageRef("fake", "tool", "1.0"))
    engine.install(PackageRef("fake", "tool", "2.0"))
    engine.policy = from_data({"versions": {"fake:tool": "<3"}}, "p")
    summary = engine.upgrade_all()
    assert summary.outcomes[0].blocked and fake(engine).state["tool"] == "2.0"  # 3.0 refused
    engine.policy = from_data({"versions": {"fake:tool": ">=2"}}, "p")
    with pytest.raises(BlockedError):
        engine.rollback()  # would go back to 1.0
    _, _, report = engine.check(PackageRef("fake", "tool", "1.0"))
    assert report.policy and report.verdict is Verdict.ALLOW


def test_audit_log_is_append_only_and_tolerant(engine, tmp_path):
    log = tmp_path / "a.jsonl"
    engine.audit = AuditLog(log, command=["smartpm", "x"])
    engine.install(PackageRef("fake", "tool"))
    engine.uninstall(PackageRef("fake", "tool"))
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("not json\n")
    engine.install(PackageRef("fake", "lib"))
    events = read_events(log)
    assert [(e["op"], e["name"], e["before"], e["after"]) for e in events] == [
        ("install", "tool", None, "3.0"), ("uninstall", "tool", "3.0", None), ("install", "lib", None, "0.1")]
    assert len(log.read_text(encoding="utf-8").splitlines()) == 4  # nothing rewritten


# ----- setup files ----------------------------------------------------------------------------
SETUP = """
version: 1
packages:
  - fake:tool@2.0
  - ref: fake:lib
    pin: true
os:
  windows:
    packages: [fake:winonly]
  linux:
    packages: [fake:linuxonly]
"""


def test_parse_setup_per_os_and_validation(fake_alias):
    data = fileformat.parse(SETUP, "s.yaml")
    win = setupfile.parse_setup(data, "windows")
    assert [str(e.ref) for e in win.entries] == ["fake:tool@2.0", "fake:lib", "fake:winonly"] and win.entries[1].pin
    assert [str(e.ref) for e in setupfile.parse_setup(data, "linux").entries][-1] == "fake:linuxonly"
    with pytest.raises(SmartpmError, match="Unknown keys"):
        setupfile.parse_setup({"packages": [], "pakages": []})
    with pytest.raises(SmartpmError, match="Unknown OS section"):
        setupfile.parse_setup({"os": {"beos": {"packages": []}}})
    with pytest.raises(SmartpmError, match="two different versions"):
        setupfile.parse_setup({"packages": [{"ref": "fake:tool@1.0", "version": "2.0"}]})
    assert setupfile.parse_setup({"packages": [], "strict": ["pip"]}).strict == ["pypi"]
    with pytest.raises(SmartpmError, match="not valid JSON"):
        fileformat.parse("{bad", "x.json")


def test_plan_apply_is_idempotent_and_moves_versions(engine):
    fake(engine).registry.update({"winonly": ["1.0"], "linuxonly": ["1.0"]})
    setup = setupfile.Setup([setupfile.Entry(PackageRef("fake", "tool", "2.0")),
                             setupfile.Entry(PackageRef("fake", "lib"), pin=True)])
    plan = setupfile.plan_setup(engine, setup)
    assert [(p.action, p.name) for p in plan] == [("install", "tool"), ("install", "lib"), ("pin", "lib")]
    outcomes = setupfile.apply_plan(engine, plan)
    assert all(o.ok for o in outcomes) and fake(engine).state == {"tool": "2.0", "lib": "0.1"}
    assert engine.db.get_pin("fake", "lib")["version"] == "0.1"
    assert {p.action for p in setupfile.plan_setup(engine, setup)} == {"noop"}  # re-run: nothing to do
    fake(engine).state["tool"] = "3.0"  # drifted
    again = setupfile.plan_setup(engine, setup)
    assert ("downgrade", "3.0", "2.0") in [(p.action, p.from_version, p.to_version) for p in again]


def test_strict_removes_only_in_named_ecosystems(engine):
    engine.install(PackageRef("fake", "tool"))
    engine.install(PackageRef("fake", "lib"))
    keep_tool = [setupfile.Entry(PackageRef("fake", "tool"))]
    assert [p.action for p in setupfile.plan_setup(engine, setupfile.Setup(keep_tool, False))] == ["noop"]
    strict = setupfile.plan_setup(engine, setupfile.Setup(keep_tool, True))
    assert [(p.action, p.name) for p in strict] == [("noop", "tool"), ("remove", "lib")]
    setupfile.apply_plan(engine, strict)
    assert fake(engine).state == {"tool": "3.0"}


def test_plan_reports_policy_and_errors_without_aborting(engine):
    engine.policy = from_data({"packages": {"deny": ["fake:lib"]}}, "p")
    setup = setupfile.Setup([setupfile.Entry(PackageRef("fake", "lib")), setupfile.Entry(PackageRef("nosuch", "x")),
                             setupfile.Entry(PackageRef("fake", "tool"))])
    plan = setupfile.plan_setup(engine, setup)
    assert [p.action for p in plan] == ["blocked", "error", "install"]
    outcomes = setupfile.apply_plan(engine, plan)
    assert [o.blocked for o in outcomes] == [True, False, False] and outcomes[2].ok
    assert [(e.name, e.status) for e in engine.db.history(5)][-1] == ("lib", "blocked")  # planned refusal recorded


def test_pin_is_skipped_when_its_install_failed(engine):
    engine.policy = from_data({"packages": {"deny": ["fake:lib"]}}, "p")
    item = setupfile.PlanItem("install", "fake:lib", "fake", "lib", None, None, "not installed")
    pin = setupfile.PlanItem("pin", "fake:lib", "fake", "lib", None, "installed version", "pin requested")
    outcomes = setupfile.apply_plan(engine, [item, pin])
    assert outcomes[0].blocked and "installing it failed" in outcomes[1].message
    assert engine.db.get_pin("fake", "lib") is None


def test_export_then_apply_is_a_noop(engine):
    engine.install(PackageRef("fake", "tool", "2.0"))
    engine.install(PackageRef("fake", "lib"))
    engine.pin(PackageRef("fake", "lib"))
    data = setupfile.export_machine(engine)
    pkgs = data["os"][setupfile.current_os()]["packages"]
    assert pkgs == [{"ref": "fake:lib@0.1", "pin": True}, "fake:tool@2.0"]
    text = fileformat.dump(data, as_json=False, header=setupfile.export_header())
    assert text.startswith("# smartpm setup file exported")
    plan = setupfile.plan_setup(engine, setupfile.parse_setup(fileformat.parse(text, "x.yaml")))
    assert {p.action for p in plan} == {"noop"}


# ----- CLI ------------------------------------------------------------------------------------------
@pytest.fixture
def cli_engine(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    return engine


def test_cli_apply_dry_run_then_apply_then_rerun(cli_engine, tmp_path):
    f = tmp_path / "setup.yaml"
    f.write_text("packages: [fake:tool@2.0, fake:lib]\n", encoding="utf-8")
    dry = runner.invoke(cli.app, ["apply", str(f), "--dry-run"])
    assert dry.exit_code == 0 and "2 change(s)" in dry.stdout and fake(cli_engine).state == {}
    no = runner.invoke(cli.app, ["apply", str(f)])  # not a terminal, no --yes: nothing happens
    assert no.exit_code == 1 and fake(cli_engine).state == {}
    res = runner.invoke(cli.app, ["--yes", "--json", "apply", str(f)])
    assert res.exit_code == 0, res.output
    assert [r["to_version"] for r in json.loads(res.stdout)["results"]] == ["2.0", "0.1"]
    again = runner.invoke(cli.app, ["--yes", "apply", str(f)])
    assert again.exit_code == 0 and "Nothing to do" in again.stdout


def test_cli_denied_package_exit_2(cli_engine, tmp_path):
    cli_engine.policy = from_data({"packages": {"deny": ["fake:tool"]}}, "corp")
    f = tmp_path / "setup.json"
    f.write_text(json.dumps({"packages": ["fake:tool"]}), encoding="utf-8")
    assert runner.invoke(cli.app, ["--yes", "apply", str(f)]).exit_code == 2
    assert runner.invoke(cli.app, ["--yes", "install", "fake:tool", "--force"]).exit_code == 2
    chk = runner.invoke(cli.app, ["--json", "check", "fake:tool"])
    assert chk.exit_code == 2 and json.loads(chk.stdout)["policy"]


def test_cli_export_policy_audit_and_silent(cli_engine, tmp_path, monkeypatch):
    cli_engine.audit = AuditLog(tmp_path / "audit.jsonl")
    runner.invoke(cli.app, ["--yes", "install", "fake:tool"])
    out = tmp_path / "machine.yaml"
    assert runner.invoke(cli.app, ["export", str(out)]).exit_code == 0
    assert "fake:tool@3.0" in out.read_text(encoding="utf-8")
    assert json.loads(runner.invoke(cli.app, ["--json", "export"]).stdout)["version"] == 1
    assert json.loads(runner.invoke(cli.app, ["--json", "policy", "show"]).stdout)["source"] is None
    monkeypatch.setenv("SMARTPM_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    events = json.loads(runner.invoke(cli.app, ["--json", "audit"]).stdout)
    assert events[-1]["op"] == "install" and events[-1]["name"] == "tool"
    quiet = runner.invoke(cli.app, ["--silent", "--yes", "install", "fake:lib"])
    assert quiet.exit_code == 0 and quiet.stdout == ""
    cli.console.quiet = False  # the shared console outlives this invocation


def test_upgrade_all_json_summary(cli_engine):
    runner.invoke(cli.app, ["--yes", "install", "fake:tool@1.0"])
    cli_engine.policy = Policy(source="p", deny_packages=["fake:tool"])
    res = runner.invoke(cli.app, ["--json", "upgrade", "--all"])
    data = json.loads(res.stdout)
    assert data["summary"] == {"upgraded": 0, "skipped": 0, "blocked": 1, "rolled_back": 0, "failed": 0} and res.exit_code == 2
