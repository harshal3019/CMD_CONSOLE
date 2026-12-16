"""Activity log of smartpm commands, problems on the dashboard, packages across machines."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from smartpm import activity, agent, cli
from smartpm.errors import SmartpmError
from smartpm.fleet import FleetApi, Store
from test_fleet import FAST, Clock, call, report, sign_in


def at(clock: Clock, minutes_ago: float = 0) -> str:
    return datetime.fromtimestamp(clock.t - minutes_ago * 60, timezone.utc).replace(microsecond=0).isoformat()


# --- the local log ----------------------------------------------------------------------

def test_secrets_are_masked_in_the_log():
    args = activity.clean_args(["join", "http://u:pw@10.0.0.5:8800", "--code", "ABCD-EFGH", "--password=hunter2",
                                "install", "ghp_" + "a" * 30])
    text = " ".join(args)
    assert "ABCD-EFGH" not in text and "hunter2" not in text and "pw@" not in text and "ghp_" not in text
    assert "--code ***" in text and "--password=***" in text and "http://***@10.0.0.5:8800" in text


def test_record_keeps_the_newest_and_skips_background_commands(monkeypatch):
    monkeypatch.setattr(activity, "KEEP", 5)
    for i in range(8):
        activity.record(["install", f"pip:pkg{i}"], 0)
    assert activity.record(["report", "--quiet"], 0) is None
    assert activity.record(["--json", "updates", "--refresh", "--quiet"], 0) is None
    entries = activity.recent()
    assert [e["args"] for e in entries] == [f"install pip:pkg{i}" for i in (7, 6, 5, 4, 3)]
    assert entries[0]["command"] == "install" and entries[0]["kind"] == "ok"
    assert activity.command_name(["--json", "server", "start"]) == "server start"


def test_kinds_follow_the_exit_code():
    assert activity.record(["install", "x"], 2)["kind"] == "blocked"
    assert activity.record(["install", "x"], 1)["kind"] == "failed"
    assert activity.problems(activity.recent()) and len(activity.for_report()["recent"]) == 2


def run_main(monkeypatch, argv, fake_app):
    monkeypatch.setattr(sys, "argv", ["smartpm", *argv])
    monkeypatch.setattr(cli, "app", fake_app)
    monkeypatch.setattr(activity, "report_soon", lambda *a: False)
    cli.STATE.pop("error", None), cli.STATE.pop("failures", None), cli.STATE.pop("ran", None)


def test_main_records_the_error_and_fix_the_user_saw(monkeypatch):
    @cli.handle_errors
    def failing():
        raise SmartpmError("npm (global) ('npm') is not installed.", hint="smartpm install winget:OpenJS.NodeJS.LTS")

    def fake_app():
        try:
            failing()
        except BaseException as exc:  # typer.Exit -> SystemExit like the real app
            raise SystemExit(getattr(exc, "exit_code", 1)) from None

    run_main(monkeypatch, ["install", "npm:typescript"], fake_app)
    with pytest.raises(SystemExit):
        cli.main()
    e = activity.recent()[0]
    assert e["kind"] == "error" and e["exit_code"] == 1 and "not installed" in e["error"]
    assert e["hint"] == "smartpm install winget:OpenJS.NodeJS.LTS" and e["args"] == "install npm:typescript"


def test_main_records_a_crash_with_its_place(monkeypatch):
    def fake_app():
        cli.STATE["ran"] = True
        activity.clean_args([None])  # a bug inside smartpm: the innermost smartpm frame is named

    run_main(monkeypatch, ["doctor"], fake_app)
    with pytest.raises(AttributeError):
        cli.main()
    e = activity.recent()[0]
    assert e["kind"] == "crash" and "AttributeError" in e["error"] and e["where"].startswith("activity.py:")
    assert e["where"].endswith("in clean_args")
    assert "upgrade smartpm" in e["hint"]


def test_main_records_success_and_unknown_commands(monkeypatch):
    run_main(monkeypatch, ["list"], lambda: None)
    cli.main()

    def usage_error():
        raise SystemExit(2)

    run_main(monkeypatch, ["instal", "x"], usage_error)
    with pytest.raises(SystemExit):
        cli.main()
    newest, older = activity.recent()[:2]
    assert older["kind"] == "ok" and newest["kind"] == "usage" and newest["hint"] == "smartpm help commands"


def test_failed_outcomes_become_the_error(monkeypatch, engine):
    from smartpm.engine import ActionOutcome

    cli.STATE.pop("failures", None)
    code = cli.outcomes_exit([ActionOutcome("pip", "torch", "install", ok=False, message="no build for this Python",
                                            hint="smartpm install pip:torch@2.4")])
    assert code == 1
    cli.log_activity(["install", "pip:torch"], code, 3.2)
    e = activity.recent()[0]
    assert e["kind"] == "failed" and "pip:torch: no build" in e["error"] and e["hint"] == "smartpm install pip:torch@2.4"
    cli.STATE.pop("failures", None)


def test_activity_command_lists_problems():
    activity.record(["install", "a"], 0)
    activity.record(["install", "b"], 1, error="download failed", hint="check the network")
    out = CliRunner().invoke(cli.app, ["activity", "--problems"])
    assert out.exit_code == 0 and "download failed" in out.output and "install a" not in out.output
    data = json.loads(CliRunner().invoke(cli.app, ["--json", "activity"]).output)
    assert [e["args"] for e in data["activity"]] == ["install b", "install a"]


def test_report_carries_activity_and_failure_details(engine):
    activity.record(["install", "pip:x"], 1, error="boom")
    engine.db.record("install", "pip", "x", None, "1.0", "failed", detail="pip exited with 1")
    r = agent.collect(engine, sample=0)
    assert r["activity"]["problems"] == 1 and r["activity"]["recent"][0]["error"] == "boom"
    assert r["history"][0]["detail"] == "pip exited with 1"


# --- the dashboard ----------------------------------------------------------------------

@pytest.fixture
def fleet_with_two():
    clock = Clock()
    store = Store(":memory:", clock=clock, rounds=FAST)
    api = FleetApi(store)
    admin_pw = store.ensure_admin()
    code = store.join_code()
    a = call(api, "POST", "/api/agent/join", {"code": code, "hostname": "PC-23", "user": "alex"}, ip="10.0.0.23").payload
    b = call(api, "POST", "/api/agent/join", {"code": code, "hostname": "PC-40", "user": "sam"}, ip="10.0.0.40").payload
    ra = report()
    ra["activity"] = {"recent": [
        {"when": at(clock, 5), "kind": "crash", "args": "doctor", "error": "UnboundLocalError: escape",
         "hint": "Update smartpm", "where": "cli.py:281 in doctor", "version": "0.1.6"},
        {"when": at(clock, 10), "kind": "ok", "args": "list"},
        {"when": at(clock, 60 * 24 * 30), "kind": "error", "args": "install old", "error": "too old to list"}]}
    ra["history"] = [{"when": at(clock, 20), "op": "install", "package": "winget:Zoom.Zoom", "status": "failed",
                      "detail": "installer exit 1603"}]
    rb = report(ips=("10.0.0.40",), packages=[{"package": "Google Chrome", "source": "registry", "cpu": 1.0,
                                                 "ram_mb": 300.0, "processes": 4}])
    rb["system"]["hostname"] = "PC-40"
    rb["installed"] = {"winget": [["Git.Git", "2.47"]], "pip": [["requests", "2.32.3"]]}
    rb["outdated"] = {}
    rb["activity"] = {"recent": [{"when": at(clock, 1), "kind": "blocked", "args": "install pip:reqeusts",
                                  "error": "BLOCK: typosquat of requests"}]}
    call(api, "POST", "/api/agent/report", {"report": ra}, ip="10.0.0.23", bearer=a["token"])
    call(api, "POST", "/api/agent/report", {"report": rb}, ip="10.0.0.40", bearer=b["token"])
    return api, store, admin_pw, a, b


def test_admin_sees_every_problem_and_users_only_their_own(fleet_with_two):
    api, store, admin_pw, a, b = fleet_with_two
    s_admin = sign_in(api, "admin", admin_pw)
    probs = call(api, "GET", "/api/problems", session=s_admin).payload["problems"]
    assert [(p["hostname"], p["kind"]) for p in probs] == [("PC-40", "blocked"), ("PC-23", "crash"), ("PC-23", "failed")]
    crash = probs[1]
    assert crash["where"] == "cli.py:281 in doctor" and crash["username"] == "alex" and crash["command"] == "smartpm doctor"
    assert probs[2]["error"] == "installer exit 1603"  # a failed change with no failed command recorded
    machines = {m["hostname"]: m for m in call(api, "GET", "/api/machines", session=s_admin).payload["machines"]}
    assert machines["PC-23"]["problems"] == 2 and machines["PC-40"]["problems"] == 1

    s_user = sign_in(api, "sam", b["password"])
    assert [p["hostname"] for p in call(api, "GET", "/api/problems", session=s_user).payload["problems"]] == ["PC-40"]
    assert call(api, "POST", "/api/problems/resolve", {"machine_id": b["machine_id"], "when": probs[0]["when"]},
                session=s_user).status == 403


def test_resolving_a_problem_hides_it_until_reopened(fleet_with_two):
    api, store, admin_pw, a, b = fleet_with_two
    s_admin = sign_in(api, "admin", admin_pw)
    crash = call(api, "GET", "/api/problems", session=s_admin).payload["problems"][1]
    ok = call(api, "POST", "/api/problems/resolve", {"machine_id": crash["machine_id"], "when": crash["when"],
                                                     "note": "told them to upgrade"}, session=s_admin)
    assert ok.status == 200
    open_now = call(api, "GET", "/api/problems", session=s_admin).payload["problems"]
    assert len(open_now) == 2 and all(p["kind"] != "crash" for p in open_now)
    every = call(api, "GET", "/api/problems", session=s_admin, query={"all": ["1"]}).payload["problems"]
    assert next(p for p in every if p["kind"] == "crash")["resolved"]["by"] == "admin"
    machine = call(api, "GET", f"/api/machines/{a['machine_id']}", session=s_admin).payload["machine"]
    assert machine["problems"] == 1 and len(machine["problem_list"]) == 2
    call(api, "POST", "/api/problems/resolve", {"machine_id": crash["machine_id"], "when": crash["when"], "undo": True},
         session=s_admin)
    assert len(call(api, "GET", "/api/problems", session=s_admin).payload["problems"]) == 3
    assert call(api, "POST", "/api/problems/resolve", {"machine_id": "nope", "when": "x"}, session=s_admin).status == 400


def test_packages_across_machines_with_versions_and_load(fleet_with_two):
    api, store, admin_pw, a, b = fleet_with_two
    s_admin = sign_in(api, "admin", admin_pw)
    data = call(api, "GET", "/api/packages", session=s_admin).payload
    by_ref = {p["ref"]: p for p in data["installed"]}
    git = by_ref["winget:Git.Git"]
    assert data["installed"][0]["ref"] == "winget:Git.Git" and git["count"] == 2
    assert git["versions"] == {"2.45": 1, "2.47": 1} and git["outdated"] == 1
    assert {m["hostname"] for m in git["machines"]} == {"PC-23", "PC-40"}
    assert by_ref["pip:requests"]["count"] == 1
    chrome = data["using"][0]
    assert chrome["package"] == "Google Chrome" and chrome["ram_mb"] == 1200.0 and chrome["cpu"] == 4.0
    assert len(chrome["machines"]) == 2

    s_user = sign_in(api, "alex", a["password"])
    mine = call(api, "GET", "/api/packages", session=s_user).payload
    assert mine["machines"] == 1 and {p["ref"] for p in mine["installed"]} == {"winget:Git.Git", "winget:7zip.7zip"}
    assert call(api, "GET", "/api/packages").status == 401


def test_removing_a_machine_forgets_its_resolved_marks(fleet_with_two):
    api, store, admin_pw, a, b = fleet_with_two
    store.resolve(b["machine_id"], "2027-01-01T00:00:00+00:00", "admin")
    assert store.remove_machine(b["machine_id"])
    assert not store._resolved()
