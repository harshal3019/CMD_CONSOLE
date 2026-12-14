"""``smartpm dashboard``: the browser page and the API endpoints it uses."""

from __future__ import annotations

import json
import re
import threading

import httpx
import pytest
from typer.testing import CliRunner

from conftest import FakeBackend, FakeHttp, FakeRunner
from smartpm import cli, serve
from smartpm.backends import Registry
from smartpm.db import StateDB
from smartpm.engine import Engine
from smartpm.readiness import Finding, Readiness
from smartpm.safety import SafetyChecker


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    from smartpm import spec

    monkeypatch.setitem(spec.ALIASES, "fake", "fake")
    registry = Registry(runner=FakeRunner(["fake"]), http=FakeHttp(), classes={"fake": FakeBackend})
    registry.default_order = lambda: [registry.get("fake")]  # type: ignore[method-assign]

    def factory() -> Engine:
        return Engine(registry, StateDB(tmp_path / "state.db"), SafetyChecker(FakeHttp(), popular={"fake": ["toolkit"]}))

    return serve.Api(factory), registry.get("fake"), factory


def test_overview_lists_managers_and_environment(api_env):
    api, _, _ = api_env
    status, body = api.handle("GET", "/v1/overview", None)
    assert status == 200 and body["pins"] == 0
    assert {"smartpm", "python", "os", "admin"} <= set(body["environment"])
    assert [(b["ecosystem"], b["available"]) for b in body["backends"]] == [("fake", True)]


def test_installed_outdated_search_and_pins(api_env):
    api, fake, factory = api_env
    fake.state = {"tool": "1.0", "lib": "0.1"}
    status, body = api.handle("GET", "/v1/installed?ecosystem=fake", None)
    assert status == 200 and [(p["name"], p["version"]) for p in body["packages"]] == [("lib", "0.1"), ("tool", "1.0")]
    factory().pin(cli.parse_ref("fake:tool"))
    status, body = api.handle("GET", "/v1/outdated?ecosystem=fake", None)
    assert status == 200 and [(p["name"], p["current"], p["latest"], p["pinned"]) for p in body["packages"]] == [("tool", "1.0", "3.0", True)]
    assert api.handle("GET", "/v1/pins", None)[1]["pins"][0]["name"] == "tool"
    status, body = api.handle("POST", "/v1/search", {"query": "too"})
    assert status == 200 and [(r["ecosystem"], r["name"]) for r in body["results"]] == [("fake", "tool")]
    assert api.handle("GET", "/v1/installed", None)[0] == 400
    assert api.handle("GET", "/v1/installed?ecosystem=nonsense", None)[0] == 404
    assert api.handle("POST", "/v1/search", {"query": "x", "limit": "many"})[0] == 400


def test_unavailable_manager_is_a_clear_409(api_env, monkeypatch):
    api, fake, _ = api_env
    monkeypatch.setattr(FakeBackend, "unavailable_reason", lambda self: ("Fake is not installed.", "install fake"))
    status, body = api.handle("GET", "/v1/outdated?ecosystem=fake", None)
    assert status == 409 and body["error"] == "Fake is not installed." and body["hint"] == "install fake"


def test_undo_from_history_is_planned_then_confirmed(api_env):
    api, fake, factory = api_env
    plan = api.plan({"action": "install", "refs": ["fake:tool"]})
    api.confirm({"plan_id": plan["plan_id"]})
    assert fake.state == {"tool": "3.0"}
    hid = factory().history(1)[0].id
    undo = api.plan({"action": "rollback", "history_id": hid})
    assert undo["items"][0]["will"] == "uninstall" and undo["plan_id"] and "undo change" in undo["say"]
    assert fake.state == {"tool": "3.0"}  # planning changes nothing
    done = api.confirm({"plan_id": undo["plan_id"]})
    assert done["ok"] and fake.state == {} and factory().history(1)[0].op == "rollback"
    again = api.plan({"action": "rollback", "history_id": hid})  # already absent
    assert again["plan_id"] is None and again["items"][0]["will"] == "refused"
    assert api.handle("POST", "/v1/plan", {"action": "rollback", "history_id": "1"})[0] == 400
    assert api.handle("POST", "/v1/plan", {"action": "rollback", "history_id": True})[0] == 400


def test_plan_refuses_what_does_not_fit_this_machine(api_env, monkeypatch):
    api, fake, _ = api_env
    blocked = Readiness("3.0", [Finding("block", "platform", "fake:tool only runs on macOS.", "Use another package.")])
    monkeypatch.setattr(Engine, "readiness", lambda self, *a, **k: blocked)
    plan = api.plan({"action": "install", "refs": ["fake:tool"]})
    item = plan["items"][0]
    assert item["will"] == "refused" and item["reasons"] == ["fake:tool only runs on macOS."]
    assert item["hint"] == "Use another package." and plan["plan_id"] is None
    warned = Readiness("3.0", [Finding("warn", "disk", "Disk is nearly full.")])
    monkeypatch.setattr(Engine, "readiness", lambda self, *a, **k: warned)
    plan = api.plan({"action": "install", "refs": ["fake:tool"]})
    assert plan["items"][0]["will"] == "install" and "WARNING: Disk is nearly full." in plan["items"][0]["notes"]
    assert fake.state == {}


def _running(api, page):
    server = serve.make_server(api, "t" * 43, port=0, page=page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_page_is_served_without_token_but_data_needs_it(api_env):
    api, _, _ = api_env
    page = serve.dashboard_page()
    server, base = _running(api, page)
    try:
        with httpx.Client(timeout=10, trust_env=False) as c:
            r = c.get(base + "/")
            assert r.status_code == 200 and r.content == page and r.headers["content-type"].startswith("text/html")
            assert "frame-ancestors 'none'" in r.headers["content-security-policy"] and r.headers["x-frame-options"] == "DENY"
            assert c.get(base + "/v1/overview").status_code == 401
            assert c.get(base + "/", headers={"Host": "evil.example"}).status_code == 403
            ok = c.get(base + "/v1/overview", headers={"Authorization": "Bearer " + "t" * 43})
            assert ok.status_code == 200 and ok.json()["backends"][0]["ecosystem"] == "fake"
    finally:
        server.shutdown()
        server.server_close()
    plain, base = _running(api, None)  # `smartpm serve` has no page
    try:
        with httpx.Client(timeout=10, trust_env=False) as c:
            assert c.get(base + "/").status_code == 401
    finally:
        plain.shutdown()
        plain.server_close()


def test_page_never_loads_outside_code_or_writes_raw_html():
    page = serve.dashboard_page().decode("utf-8")
    assert not re.search(r"(src|href)\s*=\s*[\"']?https?:", page)  # no CDN, no trackers
    assert "innerHTML" not in page and "eval(" not in page and "document.write" not in page
    for path in ("/v1/overview", "/v1/installed", "/v1/outdated", "/v1/search", "/v1/plan", "/v1/confirm", "/v1/history", "/v1/check", "/v1/recommend"):
        assert path in page


class FakeServer:
    server_address = ("127.0.0.1", 50123)
    closed = False

    def serve_forever(self):
        raise KeyboardInterrupt

    def server_close(self):
        FakeServer.closed = True


def test_dashboard_command_opens_a_private_link(engine, monkeypatch):
    opened, made = [], {}

    def make_server(api, token, port, page=None):
        made.update(token=token, port=port, page=page)
        return FakeServer()

    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(serve, "make_server", make_server)
    monkeypatch.setattr(cli, "open_browser", opened.append)
    res = CliRunner().invoke(cli.app, ["--json", "dashboard"])
    assert res.exit_code == 0, res.output
    url = json.loads(res.output)["url"]
    assert url == f"http://127.0.0.1:50123/#t={made['token']}" and opened == [url]
    assert len(made["token"]) >= 40 and made["port"] == 0 and made["page"].startswith(b"<!DOCTYPE html>")
    assert made["token"] != serve.get_token()  # a fresh token per run, not the voice-API one
    assert FakeServer.closed
    opened.clear()
    res = CliRunner().invoke(cli.app, ["dashboard", "--no-browser"])
    assert res.exit_code == 0 and opened == [] and "#t=" in res.output
