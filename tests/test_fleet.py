"""Central dashboard: accounts, roles, machine reports, the HTTP server, join/report/link, usage."""

from __future__ import annotations

import json
import threading

import httpx
import pytest
from typer.testing import CliRunner

from smartpm import agent, cli, fleet, usage
from smartpm.fleet import FleetApi, Request, Store

FAST = 1000  # PBKDF2 rounds for tests (the real default is far higher)


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


def report(cpu: float = 12.5, ips=("10.0.0.23",), packages=None) -> dict:
    return {
        "system": {"hostname": "PC-23", "ips": list(ips), "os": "Windows-11", "cpu_percent": cpu, "ram_percent": 40.0,
                   "packages": packages or [{"package": "Google Chrome", "source": "registry", "cpu": 3.0, "ram_mb": 900.0,
                                             "processes": 12, "programs": ["chrome.exe"]}]},
        "installed": {"winget": [["Git.Git", "2.45"], ["7zip.7zip", "24.09"]]},
        "outdated": {"winget": [["Git.Git", "2.45", "2.47"]]},
        "smartpm": {"version": "0.1.5"}, "managers": [], "history": [], "errors": {},
    }


@pytest.fixture
def store():
    return Store(":memory:", clock=Clock(), rounds=FAST)


def call(api: FleetApi, method: str, path: str, body=None, ip="10.0.0.23", session="", bearer="", query=None):
    return api.handle(Request(method, path, query or {}, body, ip, session, bearer))


def sign_in(api: FleetApi, username: str, password: str) -> str:
    reply = call(api, "POST", "/api/login", {"username": username, "password": password})
    assert reply.status == 200, reply.payload
    assert "HttpOnly" in reply.cookie and "SameSite=Strict" in reply.cookie
    return reply.cookie.split(";")[0].split("=", 1)[1]


# --- passwords and accounts ----------------------------------------------------------------

def test_password_hash_round_trip_and_format():
    stored = fleet.hash_password("s3cret", rounds=FAST)
    assert stored.startswith("pbkdf2_sha256$1000$") and "s3cret" not in stored
    assert fleet.verify_password("s3cret", stored)
    assert not fleet.verify_password("S3cret", stored)
    assert not fleet.verify_password("s3cret", "garbage")
    pw = fleet.new_password()
    assert len(pw) == 14 and not set(pw) & set("0O1lI")


def test_usernames_are_cleaned_and_never_admin():
    assert fleet.clean_username("Alex.Smith") == "alex.smith"
    assert fleet.clean_username("DOMAIN\\Some User") == "domain-some-user"
    assert fleet.clean_username("admin") == "user"
    assert fleet.clean_username("") == "user"


def test_admin_password_is_returned_only_once(store):
    first = store.ensure_admin()
    assert first and store.ensure_admin() is None
    assert store.login("admin", first) is not None
    assert store.login("admin", "wrong") is None
    assert store.login("nobody", first) is None


def test_join_creates_one_user_per_machine_and_rejoin_keeps_it(store):
    a = store.join("PC-23", "alex", "10.0.0.23")
    b = store.join("PC-24", "alex", "10.0.0.24")  # same login on another machine: its own account
    assert (a["username"], b["username"]) == ("alex", "alex-2")
    again = store.join("PC-23", "alex", "10.0.0.99")  # reinstalled: same account, new token and password
    assert again["username"] == "alex" and again["machine_id"] == a["machine_id"]
    assert store.machine_for_token(a["token"]) is None and store.machine_for_token(again["token"]) is not None
    assert store.login("alex", a["password"]) is None and store.login("alex", again["password"]) is not None


def test_join_code_can_be_rotated(store):
    code = store.join_code()
    assert store.join_code() == code and store.check_join_code(code)
    new = store.join_code(renew=True)
    assert new != code and not store.check_join_code(code) and store.check_join_code(new)


# --- the API --------------------------------------------------------------------------------

def test_user_sees_only_own_machine_and_admin_sees_all(store):
    api = FleetApi(store)
    admin_pw = store.ensure_admin()
    code = store.join_code()
    a = call(api, "POST", "/api/agent/join", {"code": code, "hostname": "PC-23", "user": "alex"}, ip="10.0.0.23").payload
    b = call(api, "POST", "/api/agent/join", {"code": code, "hostname": "PC-40", "user": "sam"}, ip="10.0.0.40").payload
    assert a["ip"] == "10.0.0.23" and a["password"]
    assert call(api, "POST", "/api/agent/report", {"report": report()}, ip="10.0.0.23", bearer=a["token"]).status == 200
    assert call(api, "POST", "/api/agent/report", {"report": report(ips=("10.0.0.40",))}, ip="10.0.0.40", bearer=b["token"]).status == 200

    s_user = sign_in(api, "alex", a["password"])
    me = call(api, "GET", "/api/me", session=s_user).payload
    assert me["role"] == "user" and [m["id"] for m in me["machines"]] == [a["machine_id"]]
    assert [m["id"] for m in call(api, "GET", "/api/machines", session=s_user).payload["machines"]] == [a["machine_id"]]
    mine = call(api, "GET", f"/api/machines/{a['machine_id']}", session=s_user).payload["machine"]
    assert mine["report"]["system"]["packages"][0]["package"] == "Google Chrome"
    assert mine["installed"] == 2 and mine["outdated"] == 1 and len(mine["samples"]) == 1
    assert call(api, "GET", f"/api/machines/{b['machine_id']}", session=s_user).status == 403
    assert call(api, "GET", "/api/lookup", session=s_user, query={"ip": ["10.0.0.23"]}).payload["id"] == a["machine_id"]
    assert call(api, "GET", "/api/lookup", session=s_user, query={"ip": ["10.0.0.40"]}).status == 404

    s_admin = sign_in(api, "admin", admin_pw)
    assert len(call(api, "GET", "/api/machines", session=s_admin).payload["machines"]) == 2
    assert call(api, "GET", f"/api/machines/{b['machine_id']}", session=s_admin).status == 200
    assert call(api, "GET", "/api/lookup", session=s_admin, query={"ip": ["10.0.0.40"]}).payload["id"] == b["machine_id"]

    assert call(api, "GET", "/api/machines").status == 401
    call(api, "POST", "/api/logout", {}, session=s_user)
    assert call(api, "GET", "/api/me", session=s_user).status == 401


def test_sessions_expire(store):
    api = FleetApi(store)
    pw = store.ensure_admin()
    s = sign_in(api, "admin", pw)
    store.clock.t += fleet.SESSION_SECONDS + 1
    assert call(api, "GET", "/api/me", session=s).status == 401


def test_wrong_logins_and_join_codes_are_rate_limited(store):
    api = FleetApi(store)
    pw = store.ensure_admin()
    for _ in range(fleet.FAIL_LIMIT):
        assert call(api, "POST", "/api/login", {"username": "admin", "password": "nope"}).status == 401
    assert call(api, "POST", "/api/login", {"username": "admin", "password": pw}).status == 429
    assert call(api, "POST", "/api/login", {"username": "admin", "password": pw}, ip="10.0.0.9").status == 200
    store.clock.t += fleet.FAIL_WINDOW + 1
    assert call(api, "POST", "/api/login", {"username": "admin", "password": pw}).status == 200
    for _ in range(fleet.FAIL_LIMIT):
        assert call(api, "POST", "/api/agent/join", {"code": "bad"}).status == 403
    assert call(api, "POST", "/api/agent/join", {"code": store.join_code()}).status == 429


def test_reports_need_the_machine_token_and_new_password_ends_sessions(store):
    api = FleetApi(store)
    j = store.join("PC-23", "alex", "10.0.0.23")
    assert call(api, "POST", "/api/agent/report", {"report": report()}).status == 401
    assert call(api, "POST", "/api/agent/report", {"report": report()}, bearer="forged").status == 401
    assert call(api, "POST", "/api/agent/report", {"report": "x"}, bearer=j["token"]).status == 400
    s = sign_in(api, "alex", j["password"])
    got = call(api, "POST", "/api/agent/password", {}, bearer=j["token"]).payload
    assert got["username"] == "alex" and got["password"] != j["password"]
    assert call(api, "GET", "/api/me", session=s).status == 401
    assert store.login("alex", got["password"]) is not None


def test_load_history_is_capped(store, monkeypatch):
    monkeypatch.setattr(fleet, "SAMPLES_KEPT", 3)
    j = store.join("PC-23", "alex", "10.0.0.23")
    for i in range(5):
        store.clock.t += 60
        store.save_report(j["machine_id"], "10.0.0.23", report(cpu=float(i)))
    assert [s["cpu"] for s in store.machine(j["machine_id"])["samples"]] == [2.0, 3.0, 4.0]


def test_host_header_check():
    names = {"localhost", "srv01"}
    assert fleet.host_ok("10.0.0.5:8800", names) and fleet.host_ok("[::1]:8800", names)
    assert fleet.host_ok("srv01:8800", names) and fleet.host_ok("LOCALHOST", names)
    assert not fleet.host_ok("evil.example:8800", names) and not fleet.host_ok("", names)


# --- over real HTTP, with the agent ---------------------------------------------------------

@pytest.fixture
def running(tmp_path):
    store = Store(tmp_path / "server.db", rounds=FAST)
    admin_pw = store.ensure_admin()
    server = fleet.make_server(store, "127.0.0.1", 0, page=b"<!DOCTYPE html><p>page</p>")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", store, admin_pw
    server.shutdown()
    server.server_close()


def test_join_report_and_sign_in_over_http(running, engine, monkeypatch):
    url, store, admin_pw = running
    monkeypatch.setattr(usage, "snapshot", lambda sample=1.0, top=25: report()["system"])
    engine.registry.get("fake").state = {"tool": "1.0"}

    got = agent.join(url, store.join_code())
    assert got["link"] == f"{url}/machine/127.0.0.1" and got["password"]
    assert "password" not in agent.config_path().read_text()
    sent = agent.send(engine)
    assert sent["installed"] == 1 and sent["link"] == got["link"]

    with httpx.Client(base_url=url) as c:
        page = c.get("/machine/127.0.0.1")
        assert page.status_code == 200 and "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert c.post("/api/login", content=b"username=admin").status_code == 415
        assert c.get("/api/me", headers={"Host": "evil.example"}).status_code == 403
        r = c.post("/api/login", json={"username": got["username"], "password": got["password"]})
        assert r.status_code == 200 and "smartpm_session" in r.cookies
        machine = c.get("/api/machines/" + agent.load()["machine_id"]).json()["machine"]
        assert machine["report"]["installed"] == {"fake": [["tool", "1.0"]]}
        assert machine["report"]["outdated"] == {"fake": [["tool", "1.0", "3.0"]]}

    new = agent.new_password()
    assert new["password"] != got["password"] and store.login(got["username"], new["password"])
    with pytest.raises(cli.SmartpmError, match="said: Wrong join code"):
        agent.join(url, "nope")


def test_join_to_nowhere_is_a_clear_error():
    with pytest.raises(cli.SmartpmError, match="Cannot reach"):
        agent.join("http://127.0.0.1:9", "code")
    with pytest.raises(cli.SmartpmError, match="Not a server address"):
        agent.normalise_url("ftp://x")
    assert agent.normalise_url("10.0.0.5:8800/") == "http://10.0.0.5:8800"


# --- CLI --------------------------------------------------------------------------------------

def test_install_prints_dashboard_link_when_joined(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    sent = []
    monkeypatch.setattr(agent, "report_in_background", lambda: sent.append(1) or True)
    res = CliRunner().invoke(cli.app, ["--json", "install", "fake:lib"])
    assert res.exit_code == 0 and "dashboard" not in json.loads(res.stdout) and not sent  # not joined: nothing

    agent.save({"url": "http://10.0.0.5:8800", "token": "t", "machine_id": "m", "username": "alex", "ip": "10.0.0.23"})
    res = CliRunner().invoke(cli.app, ["--json", "install", "fake:tool"])
    out = json.loads(res.stdout)
    assert out["dashboard"] == {"link": "http://10.0.0.5:8800/machine/10.0.0.23", "username": "alex", "report_sent": True}
    assert sent == [1]
    res = CliRunner().invoke(cli.app, ["install", "fake:tool"])  # already installed: nothing changed, no link
    assert "Your dashboard" not in res.stdout
    res = CliRunner().invoke(cli.app, ["--yes", "uninstall", "fake:tool"])
    assert "Your dashboard: http://10.0.0.5:8800/machine/10.0.0.23" in res.stdout.replace("\n", "")
    res = CliRunner().invoke(cli.app, ["--json", "link"])
    assert json.loads(res.stdout)["username"] == "alex"
    def unreachable(*a, **k):
        raise cli.SmartpmError("Cannot reach the smartpm server.")

    monkeypatch.setattr(agent, "_post", unreachable)
    res = CliRunner().invoke(cli.app, ["--yes", "link", "--leave"])
    assert res.exit_code == 0 and agent.load() is None
    assert "smartpm server remove alex" in res.stdout.replace("\n", "")  # the admin can still remove it


def test_link_without_join_explains_how(engine, monkeypatch):
    res = CliRunner().invoke(cli.app, ["link"])
    assert res.exit_code == 1 and "smartpm join" in res.output


def test_usage_command(monkeypatch):
    monkeypatch.setattr(usage, "snapshot", lambda sample=1.0, top=25: {
        **report()["system"], "cpu_count": 8, "ram_used_mb": 8192, "ram_total_mb": 16384, "process_count": 120, "disks": []})
    res = CliRunner().invoke(cli.app, ["usage"])
    assert res.exit_code == 0 and "Google Chrome" in res.stdout and "120 programs" in res.stdout
    res = CliRunner().invoke(cli.app, ["--json", "usage"])
    assert json.loads(res.stdout)["packages"][0]["ram_mb"] == 900.0


def test_server_admin_commands(monkeypatch):
    res = CliRunner().invoke(cli.app, ["--json", "server", "join-code"])
    code = json.loads(res.stdout)["join_code"]
    assert json.loads(CliRunner().invoke(cli.app, ["--json", "server", "join-code"]).stdout)["join_code"] == code
    assert json.loads(CliRunner().invoke(cli.app, ["--json", "server", "join-code", "--new"]).stdout)["join_code"] != code
    store = Store(fleet.server_db_path())
    store.ensure_admin()
    res = CliRunner().invoke(cli.app, ["--json", "server", "reset-password", "admin"])
    assert store.login("admin", json.loads(res.stdout)["password"])
    assert CliRunner().invoke(cli.app, ["server", "reset-password", "nobody"]).exit_code != 0
    assert [u["username"] for u in json.loads(CliRunner().invoke(cli.app, ["--json", "server", "users"]).stdout)["users"]] == ["admin"]


# --- which package uses the load -------------------------------------------------------------

def test_locator_matches_install_folders_and_known_layouts():
    loc = usage.Locator([("C:\\Program Files\\Google\\Chrome\\Application", "Google Chrome", "registry"),
                         ("C:\\Program Files\\Google", "Google Update", "registry")])

    def owner(exe, name="x.exe"):
        o = loc.owner(usage.Proc(1, name, exe, 0, 0))
        return o.label, o.source

    assert owner("C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe") == ("Google Chrome", "registry")
    assert owner("C:\\Program Files\\Google\\Update\\GoogleUpdate.exe") == ("Google Update", "registry")
    assert owner("C:\\Program Files\\WindowsApps\\Microsoft.WindowsTerminal_1.21.0_x64__8wekyb3d8bbwe\\wt.exe") == ("Microsoft.WindowsTerminal", "msstore")
    assert owner("C:\\Users\\u\\scoop\\apps\\ripgrep\\current\\rg.exe") == ("ripgrep", "scoop")
    assert owner("/opt/homebrew/Cellar/node/22.1.0/bin/node") == ("node", "brew")
    assert owner("/Applications/Slack.app/Contents/MacOS/Slack") == ("Slack", "app")
    assert owner("C:\\Program Files\\Notepad++\\notepad++.exe") == ("Notepad++", "folder")
    assert owner("", "svchost.exe") == ("svchost", "process")


def test_by_package_sums_processes_and_ranks_busiest_first():
    procs = [usage.Proc(1, "chrome.exe", "C:/Program Files/Google/Chrome/Application/chrome.exe", 2.0, 300 * usage.MB),
             usage.Proc(2, "chrome.exe", "C:/Program Files/Google/Chrome/Application/chrome.exe", 1.5, 200 * usage.MB),
             usage.Proc(3, "Code.exe", "C:/Users/u/AppData/Local/Programs/Microsoft VS Code/Code.exe", 0.5, 900 * usage.MB),
             usage.Proc(4, "svchost.exe", "", 0.1, 10 * usage.MB)]
    loc = usage.Locator([("C:/Program Files/Google/Chrome", "Google Chrome", "registry"),
                         ("C:/Users/u/AppData/Local/Programs/Microsoft VS Code", "Microsoft Visual Studio Code", "registry")])
    rows = usage.by_package(procs, loc)
    assert [(r["package"], r["cpu"], r["ram_mb"], r["processes"]) for r in rows] == [
        ("Google Chrome", 3.5, 500.0, 2), ("Microsoft Visual Studio Code", 0.5, 900.0, 1), ("svchost", 0.1, 10.0, 1)]


def test_linux_owner_query_reads_dpkg_output(monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda t: "/usr/bin/dpkg" if t == "dpkg" else None)
    monkeypatch.setattr(usage, "_run", lambda cmd: "coreutils: /usr/bin/ls\nlibc-bin, libc6:amd64: /usr/bin/ldd\n"
                                                  "dpkg-query: no path found matching pattern /opt/x\n")
    got = usage.linux_query(["/usr/bin/ls", "/usr/bin/ldd", "/opt/x"])
    assert {k: v.label for k, v in got.items()} == {"/usr/bin/ls": "coreutils", "/usr/bin/ldd": "libc-bin"}


def test_snapshot_on_this_machine_has_the_expected_shape():
    snap = usage.snapshot(sample=0.05, top=5)
    assert snap["cpu_count"] >= 1 and snap["ram_total_mb"] > 0 and snap["process_count"] > 0
    assert len(snap["packages"]) <= 5 and all({"package", "cpu", "ram_mb"} <= set(p) for p in snap["packages"])


# --- joining by itself, leaving, offline machines --------------------------------------------

def test_policy_dashboard_setting_is_validated():
    from smartpm.policy import from_data

    p = from_data({"dashboard": {"server": "http://10.0.0.5:8800", "join_code": "AB-CD"}}, "test")
    assert p.dashboard == {"server": "http://10.0.0.5:8800", "join_code": "AB-CD"}
    assert p.describe()["dashboard"] == {"server": "http://10.0.0.5:8800", "join_code": "set"}  # code not echoed
    no_code = from_data({"dashboard": {"server": "http://x"}}, "test")  # joins by license
    assert no_code.dashboard == {"server": "http://x"}
    assert no_code.describe()["dashboard"]["join_code"].startswith("not set")
    for bad in ({"server": "10.0.0.5"}, {"server": "ftp://x", "join_code": "a"}, {"join_code": "a"},
                {"server": "http://x", "join_code": "a", "colour": "red"}, "http://x"):
        with pytest.raises(cli.SmartpmError, match="dashboard"):
            from_data({"dashboard": bad}, "test")


def test_first_command_joins_from_environment_and_only_once(running, engine, monkeypatch):
    url, store, _ = running
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(agent, "report_in_background", lambda: True)
    monkeypatch.setenv("SMARTPM_SERVER", url)
    monkeypatch.setenv("SMARTPM_JOIN_CODE", store.join_code())
    try:
        runner = CliRunner(mix_stderr=False)  # click 8.1
    except TypeError:
        runner = CliRunner()  # click 8.2+: stderr is always separate
    res = runner.invoke(cli.app, ["--json", "doctor"])
    assert res.exit_code == 0
    json.loads(res.stdout)  # the sign-in goes to stderr: --json output stays valid
    assert "joined your organisation's smartpm dashboard" in res.stderr and "Password:" in res.stderr
    cfg = agent.load()
    assert cfg and cfg["url"] == url and store.machine_for_token(cfg["token"]) is not None
    res = CliRunner().invoke(cli.app, ["doctor"])
    assert "Password:" not in res.output  # already joined: nothing more


def test_first_command_joins_from_policy_file(running, engine, monkeypatch, tmp_path):
    url, store, _ = running
    monkeypatch.setattr(agent, "report_in_background", lambda: True)
    policy = tmp_path / "policy.yaml"
    policy.write_text(f"dashboard:\n  server: {url}\n  join_code: {store.join_code()}\n", encoding="utf-8")
    monkeypatch.setenv("SMARTPM_POLICY", str(policy))
    got = agent.auto_join()
    assert got and got["password"] and agent.load()["username"] == got["username"]
    assert agent.auto_join() is None


def test_auto_join_skips_after_leave_and_retries_later_when_unreachable(monkeypatch):
    monkeypatch.setenv("SMARTPM_SERVER", "http://127.0.0.1:9")
    monkeypatch.setenv("SMARTPM_JOIN_CODE", "code")
    first = agent.auto_join()
    assert first and "Cannot reach" in first["error"]
    assert agent.auto_join() is None  # tried a moment ago: no 5-second wait on every command
    attempt = agent.data_dir() / "fleet-attempt"
    import os
    import time
    old = time.time() - agent.AUTO_RETRY_ENV - 1
    os.utime(attempt, (old, old))
    assert "error" in agent.auto_join()
    agent.leave()
    os.utime(attempt, (old, old))
    assert agent.auto_join() is None  # left on purpose: never rejoins by itself


def test_auto_join_never_runs_for_dashboard_commands(monkeypatch):
    called = []
    monkeypatch.setattr(agent, "auto_join", lambda *a, **k: called.append(1))
    CliRunner().invoke(cli.app, ["help"])
    CliRunner().invoke(cli.app, ["link"])
    CliRunner().invoke(cli.app, ["--json", "server", "join-code"])
    assert called == []


def test_leave_removes_machine_and_user_from_server(running, engine, monkeypatch):
    url, store, _ = running
    got = agent.join(url, store.join_code())
    assert store.login(got["username"], got["password"])
    out = agent.leave()
    assert out == {"left": True, "server_removed": True, "note": None}
    assert store.machines() == [] and store.login(got["username"], got["password"]) is None
    assert agent.load() is None and agent.left_marker().exists()
    agent.join(url, store.join_code())  # joining on purpose clears "left"
    assert not agent.left_marker().exists()


def test_offline_after_three_days_and_admin_remove(store, monkeypatch):
    j = store.join("PC-23", "alex", "10.0.0.23")
    assert store.machines()[0]["offline"] is True  # never reported
    store.save_report(j["machine_id"], "10.0.0.23", report())
    assert store.machines()[0]["offline"] is False
    store.clock.t += fleet.OFFLINE_DAYS * 86400 + 1
    assert store.machines()[0]["offline"] is True
    assert [m["id"] for m in store.find("pc-23")] == [j["machine_id"]]
    assert [m["id"] for m in store.find("10.0.0.23")] == [j["machine_id"]]
    assert store.find("nothing") == []
    assert store.remove_machine(j["machine_id"]) and not store.remove_machine(j["machine_id"])
    assert store.users() == []


def test_server_remove_command():
    store = Store(fleet.server_db_path(), rounds=FAST)
    store.join("PC-23", "alex", "10.0.0.23")
    store.join("PC-24", "sam", "10.0.0.24")
    assert CliRunner().invoke(cli.app, ["--yes", "server", "remove", "nobody"]).exit_code == 1
    res = CliRunner().invoke(cli.app, ["--json", "--yes", "server", "remove", "pc-23"])
    assert json.loads(res.stdout)["removed"]["username"] == "alex"
    assert [m["hostname"] for m in Store(fleet.server_db_path(), rounds=FAST).machines()] == ["PC-24"]
