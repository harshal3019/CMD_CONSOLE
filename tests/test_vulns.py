"""Known vulnerabilities: severity, fixed version, verdict rules, impact on this machine, scan."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from smartpm import cli, updatecheck, vulns, vulnscan
from smartpm.http import HttpResult
from smartpm.models import PackageFacts, Verdict
from smartpm.policy import from_data
from smartpm.safety import SafetyChecker, evaluate
from smartpm.vulns import Advisory

from conftest import FakeHttp

FIX = Path(__file__).parent / "fixtures" / "osv"


def osv(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_cvss3_scores_match_the_published_ones():
    assert vulns.cvss3_score("CVSS:3.1/AV:N/AC:H/PR:N/UI:R/S:C/C:H/I:N/A:N") == 6.1  # CVE-2023-32681
    assert vulns.cvss3_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") == 9.8
    assert vulns.cvss3_score("CVSS:3.1/AV:N/AC:L/PR:H/UI:N/S:U/C:H/I:H/A:H") == 7.2  # CVE-2021-23337
    assert vulns.cvss3_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:N") == 0.0
    assert vulns.cvss3_score("CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N") is None
    assert vulns.cvss3_score("garbage") is None
    assert [vulns.level_of(s) for s in (9.8, 7.0, 4.0, 0.1, None)] == ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]


def test_osv_records_are_merged_by_alias_with_severity_and_fix():
    # requests 2.25.0: 8 OSV records (GitHub + PyPI copies of 4 problems), captured from api.osv.dev
    advs = vulns.advisories_from_osv(osv("query_requests_2.25.0.json")["vulns"], "PyPI", "requests", "2.25.0")
    assert len(advs) == 4 and all(a.id.startswith("GHSA-") for a in advs)
    top = advs[0]
    assert top.id == "GHSA-j8r2-6x86-q33q" and top.severity == "MEDIUM" and top.score == 6.1 and top.fixed == "2.31.0"
    assert "CVE-2023-32681" in top.aliases and "PYSEC-2023-74" in top.aliases
    assert vulns.fix_for_all(advs) == ("2.33.0", 0)
    assert vulns.counts(advs) == "4 medium"


def test_fix_ignores_commits_and_other_packages():
    lodash = vulns.advisories_from_osv(osv("query_lodash_4.17.15.json")["vulns"], "npm", "lodash", "4.17.15")
    assert [a.severity for a in lodash] == ["HIGH", "HIGH", "HIGH", "MEDIUM", "MEDIUM"]
    assert {a.id: a.fixed for a in lodash}["GHSA-p6mc-m468-83gw"] == "4.17.19"
    assert vulns.fix_for_all(lodash) == ("4.18.0", 0)


def adv(severity="HIGH", vector="CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", fixed="2.0", malicious=False, id="GHSA-x"):
    return Advisory(id=id, severity=severity, score=vulns.cvss3_score(vector), vector=vector, fixed=fixed,
                    malicious=malicious, summary="Remote code execution")


FACTS = PackageFacts(exists=True, latest_version="1.0", first_release="2015-01-01", downloads=10**6)


def test_verdict_rules():
    ok = evaluate("thing", FACTS, [], advisories=[])
    assert ok.verdict is Verdict.ALLOW and ok.impact["level"] == "none" and ok.risk == 0
    high = evaluate("thing", FACTS, [], advisories=[adv("HIGH")], ref="pypi:thing")
    assert high.verdict is Verdict.CAUTION
    assert "Fixed in 2.0: smartpm install pypi:thing@2.0" in high.reasons[0] and high.risk == 98
    crit = evaluate("thing", FACTS, [], advisories=[adv("CRITICAL"), adv("LOW", id="GHSA-y", fixed=None)], ref="pypi:thing")
    assert crit.verdict is Verdict.BLOCK and "1 CRITICAL" in crit.reasons[0] and "1 still unfixed" in crit.reasons[0]
    mal = evaluate("thing", FACTS, [], advisories=[adv(malicious=True, id="MAL-2026-1")])
    assert mal.verdict is Verdict.BLOCK and mal.risk == 100 and mal.impact["level"] == "severe"
    nofix = evaluate("thing", FACTS, [], advisories=[adv("MEDIUM", fixed=None)])
    assert "No fixed version is published yet." in nofix.reasons[0]


def test_suspicious_new_package_with_install_scripts():
    facts = PackageFacts(exists=True, latest_version="1.0", first_release="2026-12-10", downloads=12, install_scripts=True)
    from datetime import date

    r = evaluate("brand-new-helper", facts, [], today=date(2026, 12, 15), advisories=[])
    assert r.verdict is Verdict.CAUTION and any("install scripts" in x for x in r.reasons) and r.risk == 45


def test_impact_depends_on_this_machine():
    remote = [adv("HIGH")]
    assert vulns.impact(remote, "app", "global")["level"] == "severe"  # network, no login, no click
    assert vulns.impact(remote, "library", "global")["level"] == "high"
    assert vulns.impact(remote, "library", "project")["level"] == "medium"
    local = [adv("HIGH", vector="CVSS:3.1/AV:L/AC:H/PR:H/UI:R/S:U/C:H/I:H/A:N")]
    pts = vulns.impact(local, "library", "global")
    assert pts["level"] == "low" and any("already working on this computer" in p for p in pts["points"])
    admin = vulns.impact(remote, "app", "global", admin=True)["points"]
    assert any("admin rights" in p for p in admin) and any("Fixed in version 2.0" in p for p in admin)


def test_checker_asks_osv_and_adds_context(engine):
    http = FakeHttp({vulns.OSV_QUERY: HttpResult(200, osv("query_requests_2.25.0.json"))})
    backend = engine.registry.get("fake")
    backend.osv_ecosystem = "PyPI"
    backend.kind = "library"
    backend.registry["requests"] = ["2.25.0"]
    report = SafetyChecker(http, popular={}).check(backend, "requests", "2.25.0")
    assert report.verdict is Verdict.CAUTION and len(report.advisories) == 4
    assert report.impact["level"] in ("low", "medium") and "GHSA-j8r2-6x86-q33q" in report.facts.vulnerabilities
    offline = SafetyChecker(FakeHttp(), popular={}).check(backend, "requests", "2.25.0")
    assert offline.advisories == [] and offline.impact is None and "Vulnerability data: unknown." in offline.reasons


def test_policy_blocks_from_a_severity_level():
    p = from_data({"block_vulnerabilities": "high"}, "t")
    report = evaluate("thing", FACTS, [], advisories=[adv("HIGH")])
    assert p.check_report("pypi", "thing", None, report) and "policy limit (high)" in p.check_report("pypi", "thing", None, report)[0]
    assert not from_data({"block_vulnerabilities": "critical"}, "t").check_report("pypi", "thing", None, report)
    assert not from_data({}, "t").check_report("pypi", "thing", None, report)
    with pytest.raises(cli.SmartpmError, match="block_vulnerabilities"):
        from_data({"block_vulnerabilities": "sometimes"}, "t")


def test_check_command_shows_table_impact_and_json(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    engine.safety.http = FakeHttp({vulns.OSV_QUERY: HttpResult(200, osv("query_lodash_4.17.15.json"))})
    engine.registry.get("fake").osv_ecosystem = "npm"
    res = CliRunner().invoke(cli.app, ["check", "fake:tool@1.0"])
    assert "GHSA-r5fr-rjxr-66jc" in res.output and "Impact on this machine" in res.output and "risk" in res.output
    out = json.loads(CliRunner().invoke(cli.app, ["--json", "check", "fake:tool@1.0"]).output)
    assert out["verdict"] == "CAUTION" and len(out["advisories"]) == 5 and out["impact"]["level"]


def test_scan_finds_vulnerable_installed_packages(engine, monkeypatch):
    fake = engine.registry.get("fake")
    fake.osv_ecosystem = "npm"
    fake.state = {"tool": "4.17.15", "toolkit": "1.0"}
    engine.registry.http = FakeHttp({
        vulns.OSV_BATCH: HttpResult(200, {"results": [{"vulns": [{"id": "GHSA-x"}]}, {}]}),
        vulns.OSV_QUERY: HttpResult(200, osv("query_lodash_4.17.15.json")),
    })
    # the fake's "tool" stands in for lodash: the captured records name lodash, so fixes are matched by that name
    monkeypatch.setattr(vulns, "fixed_version", lambda r, e, n, v: "4.18.0")
    result = vulnscan.scan(engine)
    assert result["scanned"] == 2 and result["vulnerable"] == 1
    item = result["items"][0]
    assert item["ref"] == "fake:tool" and item["worst"] == "HIGH" and item["fix_command"] == "smartpm install fake:tool@4.18.0"
    assert vulnscan.summary(result)["items"][0]["impact"] in vulns.IMPACT_LEVELS

    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    res = CliRunner().invoke(cli.app, ["scan", "--fail-on", "high"])
    assert res.exit_code == 2 and "fake:tool" in res.output
    assert CliRunner().invoke(cli.app, ["scan", "--fail-on", "critical"]).exit_code == 0


def test_scan_offline_is_a_clear_error(engine, monkeypatch):
    engine.registry.get("fake").osv_ecosystem = "npm"
    engine.registry.get("fake").state = {"tool": "1.0"}
    engine.registry.http = FakeHttp()
    with pytest.raises(cli.SmartpmError, match="OSV"):
        vulnscan.scan(engine)


def test_daily_line_and_dashboard_include_the_scan():
    data = {"checked": "x", "updates": 0, "issues": 0, "pinned": 0, "items": [], "errors": {},
            "smartpm": {"newer": False},
            "scan": {"checked": "x", "scanned": 10, "vulnerable": 3, "by_worst": {"critical": 1, "high": 1, "medium": 1, "low": 0},
                     "items": [{"ref": "pypi:a", "version": "1", "worst": "CRITICAL", "count": 1, "counts": "1 critical",
                                "fixed": "2", "fix_command": "smartpm install pypi:a@2", "malicious": False, "impact": "severe"}]}}
    assert updatecheck.line(data) == ("smartpm: 3 installed packages have known vulnerabilities (1 critical, 1 high) - "
                                      "smartpm scan. Details: smartpm updates")
    from smartpm.fleet import FleetApi, Request, Store

    store = Store(":memory:", rounds=1000)
    api = FleetApi(store)
    tok = api.handle(Request("POST", "/api/agent/join", {}, {"code": store.join_code(), "hostname": "PC", "user": "sam"},
                             "10.0.0.2")).payload["token"]
    api.handle(Request("POST", "/api/agent/report", {}, {"report": {"system": {}, "updates": {"scan": data["scan"]}}},
                       "10.0.0.2", "", tok))
    m = store.machines()[0]
    assert m["vulnerable"] == 3 and m["vulnerable_worst"] == "critical"
