"""smartpm.licp: created once, reused on reinstall, and used to join a dashboard without a code."""

from __future__ import annotations

import json
import re
import threading

import pytest
from typer.testing import CliRunner

from smartpm import agent, cli, fleet, licensefile, usage
from smartpm.fleet import FleetApi, Request, Store

FAST = 1000


def runner_split() -> CliRunner:
    try:
        return CliRunner(mix_stderr=False)  # click 8.1
    except TypeError:
        return CliRunner()  # click 8.2+: stderr is always separate


def test_license_is_created_once_and_reused():
    assert licensefile.read() is None
    lic, created, note = licensefile.ensure()
    assert created and note is None
    assert re.fullmatch(r"SPM(-[A-HJ-NP-Z2-9]{4}){4}", lic.key) and len(lic.secret) == 64
    path = licensefile.license_path()
    assert path.name == "smartpm.licp" and path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["format"] == "smartpm-license/1" and data["checksum"] == licensefile.checksum(data)

    again, created2, _ = licensefile.ensure()  # e.g. after pip uninstall + install
    assert not created2 and again == lic
    assert "secret" not in lic.public()


def test_damaged_license_is_kept_aside_and_replaced():
    lic, _, _ = licensefile.ensure()
    path = licensefile.license_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    data["key"] = "SPM-AAAA-AAAA-AAAA-AAAA"  # hand-edited: the checksum no longer matches
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        licensefile.read()
    new, created, note = licensefile.ensure()
    assert created and new.key != lic.key and "smartpm.licp.bad" in note
    assert path.with_name("smartpm.licp.bad").exists()


def test_first_command_creates_license_and_says_so_once(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    r = runner_split()
    res = r.invoke(cli.app, ["--json", "doctor"])
    assert res.exit_code == 0
    json.loads(res.stdout)  # --json output stays clean
    key = licensefile.read().key
    assert json.loads(res.stdout)["environment"]["license"] == key  # doctor shows it
    res = r.invoke(cli.app, ["history"])
    assert "license created" not in res.stderr  # already there: reused silently
    assert licensefile.read().key == key


def test_help_does_not_create_a_license():
    res = CliRunner().invoke(cli.app, ["help"])
    assert res.exit_code == 0 and licensefile.read() is None


def test_license_command_shows_key_and_local_tracking(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(usage, "snapshot", lambda sample=1.0, top=25: {
        "cpu_percent": 7.0, "ram_percent": 50.0, "process_count": 99,
        "packages": [{"package": "Google Chrome", "cpu": 3.0, "ram_mb": 900.0}]})
    assert CliRunner().invoke(cli.app, ["--yes", "install", "fake:tool"]).exit_code == 0
    res = CliRunner().invoke(cli.app, ["--json", "license"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["license"]["key"] == licensefile.read().key and "secret" not in out["license"]
    assert out["tracking"]["by_action"] == {"install": 1} and out["tracking"]["recent"][0]["package"] == "fake:tool"
    assert out["dashboard"] is None and out["load"]["packages"][0]["package"] == "Google Chrome"
    text = CliRunner().invoke(cli.app, ["license"]).output
    assert out["license"]["key"] in text and "install 1" in text and "not connected" in text


# --- server side ---------------------------------------------------------------------------

def call(api: FleetApi, path: str, body, ip="10.0.0.23", bearer=""):
    return api.handle(Request("POST", path, {}, body, ip, "", bearer))


LIC = {"key": "SPM-ABCD-EFGH-JKLM-NPQR", "secret": "s" * 64}


def test_register_by_license_needs_no_code_and_keeps_the_user():
    store = Store(":memory:", rounds=FAST)
    api = FleetApi(store)
    first = call(api, "/api/agent/register", {"license": LIC, "hostname": "PC-23", "user": "alex"})
    assert first.status == 200 and first.payload["password"] and first.payload["new"]
    again = call(api, "/api/agent/register", {"license": LIC, "hostname": "PC-23", "user": "alex"}, ip="10.0.0.99")
    assert again.status == 200 and again.payload["password"] is None  # old password still valid
    assert again.payload["machine_id"] == first.payload["machine_id"] and again.payload["username"] == "alex"
    assert store.machine_for_token(first.payload["token"]) is None  # the old token was replaced
    assert store.login("alex", first.payload["password"])
    assert store.machines()[0]["license"] == LIC["key"] and len(store.machines()) == 1


def test_register_with_someone_elses_key_is_refused_and_rate_limited():
    store = Store(":memory:", rounds=FAST)
    api = FleetApi(store)
    assert call(api, "/api/agent/register", {"license": LIC, "user": "alex"}).status == 200
    stolen = {"key": LIC["key"], "secret": "x" * 64}
    assert call(api, "/api/agent/register", {"license": stolen, "user": "sam"}, ip="10.0.0.5").status == 403
    assert call(api, "/api/agent/register", {"license": {"key": "bad", "secret": "x"}}, ip="10.0.0.5").status == 400
    for _ in range(10):
        call(api, "/api/agent/register", {"license": stolen}, ip="10.0.0.5")
    assert call(api, "/api/agent/register", {"license": stolen}, ip="10.0.0.5").status == 429


def test_server_can_require_join_codes():
    api = FleetApi(Store(":memory:", rounds=FAST), license_signup=False)
    reply = call(api, "/api/agent/register", {"license": LIC})
    assert reply.status == 403 and "join code" in reply.payload["error"]


def test_join_with_code_records_the_license_and_reports_attach_it_later():
    store = Store(":memory:", rounds=FAST)
    api = FleetApi(store)
    got = call(api, "/api/agent/join", {"code": store.join_code(), "hostname": "PC-1", "user": "sam", "license": LIC})
    assert got.status == 200 and store.machines()[0]["license"] == LIC["key"]
    # a machine that joined before licenses existed: its next report brings the license
    old = call(api, "/api/agent/join", {"code": store.join_code(), "hostname": "PC-2", "user": "alex"})
    other = {"key": "SPM-WXYZ-WXYZ-WXYZ-WXYZ", "secret": "t" * 64}
    rep = call(api, "/api/agent/report", {"report": {"system": {}}, "license": other}, bearer=old.payload["token"])
    assert rep.status == 200
    assert {m["hostname"]: m["license"] for m in store.machines()} == {"PC-1": LIC["key"], "PC-2": other["key"]}


def test_old_server_database_gets_the_license_columns(tmp_path):
    import sqlite3

    db = tmp_path / "server.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE machines (id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, username TEXT NOT NULL,"
                " hostname TEXT, os_user TEXT, seen_ip TEXT, created INTEGER NOT NULL, last_seen INTEGER, report TEXT)")
    con.commit()
    con.close()
    store = Store(db, rounds=FAST)
    assert store.register(LIC["key"], LIC["secret"], "PC", "alex", "10.0.0.1")["new"]


@pytest.fixture
def running(tmp_path):
    store = Store(tmp_path / "server.db", rounds=FAST)
    store.ensure_admin()
    server = fleet.make_server(store, "127.0.0.1", 0, page=b"<!DOCTYPE html><p>page</p>")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", store
    server.shutdown()
    server.server_close()


def test_join_without_code_over_http_and_rejoin_after_reinstall(running, engine, monkeypatch):
    url, store = running
    monkeypatch.setattr(usage, "snapshot", lambda sample=1.0, top=25: {"hostname": "PC", "ips": []})
    got = agent.join(url)  # no --code: by license
    key = licensefile.read().key
    assert got["password"] and got["license"] == key and agent.load()["license"] == key
    assert "secret" not in agent.config_path().read_text()
    agent.send(engine)
    assert store.machines()[0]["license"] == key

    agent.config_path().unlink()  # join details lost (the license file stays, as after a reinstall)
    again = agent.join(url)
    assert again["password"] is None and again["username"] == got["username"] and len(store.machines()) == 1
    res = CliRunner().invoke(cli.app, ["join", url])
    assert res.exit_code == 0 and "unchanged" in res.output


def test_first_command_joins_by_license_when_only_the_server_is_set(running, engine, monkeypatch):
    url, store = running
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(agent, "report_in_background", lambda: True)
    monkeypatch.setenv("SMARTPM_SERVER", url)
    monkeypatch.delenv("SMARTPM_JOIN_CODE", raising=False)
    res = runner_split().invoke(cli.app, ["doctor"])
    assert res.exit_code == 0
    assert "license created" in res.stderr and "joined your organisation's smartpm dashboard" in res.stderr
    assert store.machines()[0]["license"] == licensefile.read().key
