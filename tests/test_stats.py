"""Download and usage statistics on the central dashboard: kept across reports, per user and over time."""

from __future__ import annotations

from datetime import datetime, timezone

from smartpm import activity, agent
from smartpm.fleet import STATS_KEPT_DAYS, FleetApi, Store
from test_fleet import FAST, Clock, call, report, sign_in

DAY = 86400


def at(clock: Clock, days_ago: float = 0, minutes_ago: float = 0) -> str:
    return datetime.fromtimestamp(clock.t - days_ago * DAY - minutes_ago * 60, timezone.utc).isoformat(timespec="seconds")


def change(clock, op, package, days_ago=0, status="ok", minutes_ago=0, to="1.0"):
    return {"when": at(clock, days_ago, minutes_ago), "op": op, "package": package, "from": None, "to": to, "status": status}


def setup():
    clock = Clock()
    store = Store(":memory:", clock=clock, rounds=FAST)
    api = FleetApi(store)
    admin_pw = store.ensure_admin()
    code = store.join_code()
    a = call(api, "POST", "/api/agent/join", {"code": code, "hostname": "PC-23", "user": "alex"}, ip="10.0.0.23").payload
    b = call(api, "POST", "/api/agent/join", {"code": code, "hostname": "PC-40", "user": "sam"}, ip="10.0.0.40").payload
    return clock, store, api, admin_pw, a, b


def send(api, machine, rep, ip):
    assert call(api, "POST", "/api/agent/report", {"report": rep}, ip=ip, bearer=machine["token"]).status == 200


def test_changes_add_up_across_reports_without_double_counting():
    clock, store, api, admin_pw, a, b = setup()
    r1 = report()
    r1["history"] = [change(clock, "install", "winget:Git.Git", 3), change(clock, "install", "pip:requests", 1)]
    send(api, a, r1, "10.0.0.23")
    clock.t += 3600
    r2 = report()  # the next report repeats the older history and adds a new change
    r2["history"] = [change(clock, "upgrade", "winget:Git.Git", 0), *r1["history"]]
    send(api, a, r2, "10.0.0.23")
    rb = report(ips=("10.0.0.40",))
    rb["system"]["hostname"] = "PC-40"
    rb["history"] = [change(clock, "install", "winget:git.git", 2), change(clock, "install", "npm:left-pad", 2, "failed"),
                     change(clock, "uninstall", "pip:requests", 0), change(clock, "install", "npm:fsevents", 0, "blocked")]
    send(api, b, rb, "10.0.0.40")

    st = call(api, "GET", "/api/stats", session=sign_in(api, "admin", admin_pw)).payload
    assert st["totals"]["install"] == 3 and st["totals"]["upgrade"] == 1 and st["totals"]["uninstall"] == 1
    assert st["totals"]["failed"] == 1 and st["totals"]["blocked"] == 1 and st["totals"]["packages"] == 4
    fsevents = next(p for p in st["top_installed"] if p["package"] == "npm:fsevents")
    assert fsevents["blocked"] == 1 and fsevents["failed"] == 0 and fsevents["install"] == 0
    assert st["by_day"][-1]["blocked"] == 1 and st["by_day"][-1]["failed"] == 0
    git = st["top_installed"][0]
    assert git["package"].lower() == "winget:git.git" and git["install"] == 2 and git["upgrade"] == 1
    assert git["machines"] == sorted([a["machine_id"], b["machine_id"]]) and git["users"] == ["alex", "sam"]
    assert len(st["by_day"]) == 30 and sum(d["install"] for d in st["by_day"]) == 3
    assert st["by_day"][-1]["upgrade"] == 1 and st["by_day"][-1]["uninstall"] == 1
    assert len(st["recent"]) == 7 and st["recent"][0]["hostname"] in ("PC-23", "PC-40")
    users = {u["username"]: u for u in st["users"]}
    assert users["alex"]["install"] == 2 and users["sam"]["failed"] == 1 and users["sam"]["blocked"] == 1

    mine = call(api, "GET", "/api/stats", session=sign_in(api, "sam", b["password"])).payload
    assert mine["machines"] == 1 and mine["totals"]["install"] == 1 and {u["username"] for u in mine["users"]} == {"sam"}
    assert call(api, "GET", "/api/stats").status == 401


def test_range_and_old_entries():
    clock, store, api, admin_pw, a, b = setup()
    r = report()
    r["history"] = [change(clock, "install", "winget:Old.Thing", 60), change(clock, "install", "winget:New.Thing", 2),
                    change(clock, "install", "winget:Ancient", STATS_KEPT_DAYS + 5)]
    send(api, a, r, "10.0.0.23")
    s = sign_in(api, "admin", admin_pw)
    assert call(api, "GET", "/api/stats", session=s).payload["totals"]["install"] == 1
    week = call(api, "GET", "/api/stats", session=s, query={"days": ["7"]}).payload
    assert week["days"] == 7 and len(week["by_day"]) == 7
    year = call(api, "GET", "/api/stats", session=s, query={"days": ["365"]}).payload
    assert {p["package"] for p in year["top_installed"]} == {"winget:Old.Thing", "winget:New.Thing"}  # Ancient pruned
    assert call(api, "GET", "/api/stats", session=s, query={"days": ["x"]}).payload["days"] == 30


def test_most_used_counts_machine_days_and_lookups():
    clock, store, api, admin_pw, a, b = setup()
    code_pkg = {"package": "VS Code", "source": "winget", "cpu": 6.0, "ram_mb": 800.0, "processes": 9}
    chrome = {"package": "Google Chrome", "source": "registry", "cpu": 2.0, "ram_mb": 1500.0, "processes": 20}
    for day in range(3):  # VS Code runs on 3 days, Chrome on 1
        r = report(packages=[code_pkg] + ([chrome] if day == 0 else []))
        r["activity"] = {"recent": [
            {"when": at(clock, 0, 2), "command": "info", "args": "info pip:requests", "kind": "ok"},
            {"when": at(clock, 0, 1), "command": "search", "args": "search --limit 5 zoom", "kind": "ok"},
            {"when": at(clock, 0, 0), "command": "install", "args": "install x", "kind": "failed"}]}
        send(api, a, r, "10.0.0.23")
        send(api, a, r, "10.0.0.23")  # same commands twice in a day: counted once
        clock.t += DAY
    st = call(api, "GET", "/api/stats", session=sign_in(api, "admin", admin_pw)).payload
    used = st["most_used"]
    assert [g["package"] for g in used][:2] == ["VS Code", "Google Chrome"]
    assert used[0]["machine_days"] == 3 and used[0]["avg_cpu"] == 6.0 and used[0]["avg_ram_mb"] == 800.0
    assert used[0]["machines"] == ["PC-23"] and used[0]["users"] == ["alex"]
    looked = {x["package"]: x["count"] for x in st["looked_up"]}
    assert looked == {"pip:requests": 3, "zoom": 3}
    cmds = {c["command"]: c for c in st["commands"]}
    assert cmds["install"]["count"] == 3 and cmds["install"]["problems"] == 3 and st["totals"]["commands"] == 9
    assert st["totals"]["lookups"] == 6 and {u["username"]: u["commands"] for u in st["users"]} == {"alex": 9}


def test_removing_a_machine_forgets_its_statistics():
    clock, store, api, admin_pw, a, b = setup()
    r = report()
    r["history"] = [change(clock, "install", "winget:Git.Git", 1)]
    send(api, a, r, "10.0.0.23")
    assert store.stats()["totals"]["install"] == 1
    assert store.remove_machine(a["machine_id"])
    st = store.stats()
    assert st["totals"]["install"] == 0 and not st["most_used"]
    for table in ("changes", "commands", "usage_days"):
        assert not store.db.execute(f"SELECT 1 FROM {table}").fetchone()


def test_bad_report_entries_are_skipped():
    clock, store, api, admin_pw, a, b = setup()
    r = report(packages=[{"package": "X", "cpu": "lots"}, "junk", {"cpu": 1}])
    r["history"] = ["junk", {"op": "install"}, change(clock, "install", "winget:Ok.Ok")]
    r["activity"] = {"recent": ["junk", {"when": at(clock), "args": ""}]}
    send(api, a, r, "10.0.0.23")
    st = store.stats()
    assert st["totals"]["install"] == 1 and st["totals"]["commands"] == 0 and not st["most_used"]


def test_commands_trigger_an_hourly_report_when_joined(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTPM_HOME", str(tmp_path))
    started = []
    monkeypatch.setattr(agent, "load", lambda: {"url": "http://x", "token": "t"})
    monkeypatch.setattr(agent, "spawn", lambda args: started.append(args) or True)
    monkeypatch.delenv("SMARTPM_NO_REPORT", raising=False)
    assert activity.report_soon(activity.REFRESH_GAP) and started == [["report", "--quiet"]]
    assert not activity.report_soon(activity.REFRESH_GAP)  # the mark is fresh
    assert not activity.report_soon()  # an error right after: within the 45 s gap too
    old = activity.mark_path().stat().st_mtime - 2 * activity.REFRESH_GAP
    import os
    os.utime(activity.mark_path(), (old, old))
    assert activity.report_soon(activity.REFRESH_GAP) and len(started) == 2
