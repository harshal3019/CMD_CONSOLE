"""Unit tests: runner decoding, tables, spec parsing, versions, safety, recommend."""

from __future__ import annotations

from datetime import date

import pytest

from conftest import FakeHttp, FakeRunner
from smartpm.backends import Registry
from smartpm.backends.tables import (
    clean_version,
    complete_truncated,
    parse_key_values,
    parse_table,
)
from smartpm.errors import SmartpmError
from smartpm.http import HttpResult
from smartpm.models import PackageFacts, PackageRef, Verdict
from smartpm.recommend import match_tasks, recommend, load_catalog
from smartpm.runner import clean_output, decode_output, resolve_command
from smartpm.safety import OSV_URL, edit_distance, evaluate, load_popular, osv_vulnerabilities, typosquat_target
from smartpm.spec import parse_ref
from smartpm.versions import compare_versions

# ----- runner ----------------------------------------------------------------


@pytest.mark.parametrize(
    "data, expected",
    [
        (b"", ""),
        ("héllo".encode("utf-8"), "héllo"),
        (b"\xef\xbb\xbfbom", "bom"),
        ("wide".encode("utf-16"), "wide"),
        ("wide".encode("utf-16-le"), "wide"),
    ],
)
def test_decode_output(data, expected):
    assert decode_output(data) == expected


def test_decode_output_legacy_code_pages(monkeypatch):
    from smartpm import runner as r

    # Console tools (e.g. Chocolatey) write the OEM code page to pipes.
    monkeypatch.setattr(r, "_oem_encoding", lambda: "cp850")
    assert decode_output("café".encode("cp850")) == "café"
    # Without an OEM code page, the ANSI/locale code page is next.
    monkeypatch.setattr(r, "_oem_encoding", lambda: None)
    monkeypatch.setattr(r.locale, "getpreferredencoding", lambda _=False: "cp1252")
    assert decode_output("café".encode("cp1252")) == "café"


def test_clean_output_spinners_ansi_and_progress():
    raw = "\x1b[32mgreen\x1b[0m\r\n  - \r  \\ \r  | \r\nDownloading\r  ███▒▒  1.00 MB / 2.00 MB\r\nDone\r\n"
    assert clean_output(raw) == "green\nDone\n"


def test_clean_output_keeps_final_state_of_rewritten_line():
    assert clean_output("10%\r50%\r100% complete\n") == "100% complete\n"


def test_resolve_command_missing():
    assert resolve_command("definitely-not-a-real-tool-xyz") is None


# ----- tables ----------------------------------------------------------------


def test_table_dash_groups_define_columns():
    text = "A    Long Header B\n---- -------------\nx    two words\n"
    t = parse_table(text)
    assert t is not None
    assert t.headers == ["A", "Long Header B"]
    assert t.rows == [["x", "two words"]]


def test_table_none_when_absent():
    assert parse_table("no table here") is None


def test_key_values_continuations():
    kv = parse_key_values("Name : x\nNotes : line1\n        line2\nUrl: https://a.b/c\n")
    assert kv["notes"] == "line1\nline2"
    assert kv["url"] == "https://a.b/c"


def test_clean_version_and_truncation():
    assert clean_version("< 1.2.3") == "1.2.3"
    assert clean_version("Unknown") is None
    assert complete_truncated("Microsoft.VisualS…", ["Microsoft.VisualStudioCode", "Git.Git"]) == "Microsoft.VisualStudioCode"
    assert complete_truncated("Mic…", ["Microsoft.A", "Microsoft.B"]) is None


# ----- spec --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, ref",
    [
        ("git", PackageRef(None, "git")),
        ("winget:Git.Git", PackageRef("winget", "Git.Git")),
        ("pip:requests@2.31.0", PackageRef("pypi", "requests", "2.31.0")),
        ("npm:@types/node@20.1.0", PackageRef("npm", "@types/node", "20.1.0")),
        ("@types/node", PackageRef(None, "@types/node")),
        ("choco:nodejs-lts", PackageRef("chocolatey", "nodejs-lts")),
        ("scoop:extras/vscode", PackageRef("scoop", "extras/vscode")),
        ("winget:Notepad++.Notepad++", PackageRef("winget", "Notepad++.Notepad++")),
    ],
)
def test_parse_ref(text, ref):
    assert parse_ref(text) == ref


@pytest.mark.parametrize("bad", ["", "foo:bar", "git&calc", "a|b", "pip:x@1;rm", "npm:\"x\""])
def test_parse_ref_rejects(bad):
    with pytest.raises(SmartpmError):
        parse_ref(bad)


# ----- versions ----------------------------------------------------------------


@pytest.mark.parametrize(
    "a, b, expected",
    [("1.0", "1.0.0", 0), ("1.2", "1.10", -1), ("2.0", "1.9.9", 1), ("1.0rc1", "1.0", -1), ("v3", "3.0", 0), ("17.12-2", "17.12-3", -1)],
)
def test_compare_versions(a, b, expected):
    assert compare_versions(a, b) == expected


# ----- safety ------------------------------------------------------------------

TODAY = date(2026, 12, 11)


def test_nonexistent_is_blocked():
    r = evaluate("reqeusts-pro", PackageFacts(exists=False), [], TODAY)
    assert r.verdict is Verdict.BLOCK


def test_unknown_existence_is_caution():
    assert evaluate("x", PackageFacts(exists=None), [], TODAY).verdict is Verdict.CAUTION


def test_established_package_allowed():
    facts = PackageFacts(exists=True, first_release="2011-01-01", downloads=10**7, vulnerabilities=[])
    r = evaluate("requests", facts, ["requests"], TODAY)
    assert r.verdict is Verdict.ALLOW


def test_typosquat_new_package_blocked_old_one_caution():
    young = PackageFacts(exists=True, first_release="2026-12-01", vulnerabilities=[])
    assert evaluate("reqeusts", young, ["requests"], TODAY).verdict is Verdict.BLOCK
    old = PackageFacts(exists=True, first_release="2015-01-01", downloads=100_000, vulnerabilities=[])
    r = evaluate("reqeusts", old, ["requests"], TODAY)
    assert r.verdict is Verdict.CAUTION and "requests" in r.reasons[0]


def test_vulnerabilities_and_malicious():
    vuln = PackageFacts(exists=True, first_release="2015-01-01", vulnerabilities=["GHSA-1"])
    assert evaluate("x-lib", vuln, [], TODAY).verdict is Verdict.CAUTION
    mal = PackageFacts(exists=True, first_release="2015-01-01", vulnerabilities=["MAL-2024-1"])
    assert evaluate("x-lib", mal, [], TODAY).verdict is Verdict.BLOCK


def test_unknown_vuln_data_is_reported_not_assumed():
    r = evaluate("x-lib", PackageFacts(exists=True, first_release="2015-01-01"), [], TODAY)
    assert r.verdict is Verdict.ALLOW
    assert any("unknown" in reason for reason in r.reasons)


def test_typosquat_helpers():
    assert edit_distance("reqeusts", "requests") == 1
    assert typosquat_target("lodahs", ["lodash"]) == "lodash"
    assert typosquat_target("lodash", ["lodash"]) is None
    assert typosquat_target("abc", ["abd"]) is None  # too short to judge


def test_osv_lookup():
    http = FakeHttp({OSV_URL: HttpResult(200, {"vulns": [{"id": "GHSA-x"}]})})
    assert osv_vulnerabilities(http, "PyPI", "x", "1.0") == ["GHSA-x"]
    assert osv_vulnerabilities(FakeHttp(), "PyPI", "x", "1.0") is None  # network failure = unknown


def test_popular_list_loads():
    popular = load_popular()
    assert "requests" in popular["pypi"] and "lodash" in popular["npm"]


# ----- recommend ---------------------------------------------------------------


def test_catalog_ids_are_well_formed():
    for task, spec in load_catalog().items():
        assert spec["candidates"], task
        for cand in spec["candidates"]:
            parse_ref(f"{cand['ecosystem']}:{cand['id']}")


def test_recommend_prefers_available_manager(monkeypatch):
    from smartpm.backends import base

    from smartpm.backends.pypi import PypiBackend

    monkeypatch.setattr(base.sys, "platform", "win32")  # Scoop only exists on Windows
    # pip looks for the real python with shutil.which, which breaks on a real Linux host while
    # sys.platform pretends to be win32; keep it out of this test.
    monkeypatch.setattr(PypiBackend, "_python", lambda self: None)
    registry = Registry(runner=FakeRunner(["scoop"]), http=FakeHttp())
    recs = recommend("git", registry).recommendations
    assert recs[0].task == "version control"
    top = next(r for r in recs if r.available)
    assert top.ecosystem == "scoop"
    assert recs[0].ecosystem == "scoop"  # available manager outranks catalog order
    assert sum(recs[0].breakdown.values()) == recs[0].score


def test_match_tasks_fuzzy():
    tasks = [t for t, _ in match_tasks("docker", load_catalog())]
    assert tasks[0] == "containers"


def test_match_tasks_prefers_tasks_that_cover_every_word():
    def tasks(q):
        return [t for t, _ in match_tasks(q, load_catalog())]

    assert tasks("pdf editor") == ["pdf editor"]  # not the code editor
    assert tasks("merge pdf files") == ["pdf editor"]  # "files" says nothing
    assert tasks("a tool for pdf")[:2] == ["pdf viewer", "pdf editor"]
    assert tasks("edit json in terminal") == ["json processor"]
    assert tasks("editor")[0] == "code editor"  # one word: partial matches still listed
    assert tasks("screen recorder") == []  # nothing in the catalog: Claude or "no match"


def test_catalog_pdf_entries_are_winget_ids():
    cat = load_catalog()
    ids = {c["id"] for t in ("pdf viewer", "pdf editor") for c in cat[t]["candidates"]}
    assert {"SumatraPDF.SumatraPDF", "geeksoftwareGmbH.PDF24Creator", "PDFsam.PDFsam"} <= ids


def test_resolve_command_windows_shims(monkeypatch):
    from smartpm import runner as r

    monkeypatch.setattr(r.sys, "platform", "win32")
    found = {"scoop.ps1": "C:/Users/u/scoop/shims/scoop.ps1", "powershell": "C:/Windows/powershell.exe"}
    monkeypatch.setattr(r.shutil, "which", lambda name: found.get(name))
    argv = r.resolve_command("scoop")
    assert argv[0] == "C:/Windows/powershell.exe" and argv[-1].endswith("scoop.ps1")
    assert "Bypass" in argv
    found["scoop.cmd"] = "C:/Users/u/scoop/shims/scoop.cmd"
    assert r.resolve_command("scoop") == ["C:/Users/u/scoop/shims/scoop.cmd"]  # .cmd preferred over .ps1


def test_capture_raw_writes_files(tmp_path, monkeypatch):
    from smartpm.runner import capture_raw

    assert capture_raw("winget", ["list"], 0, b"x", b"") is None  # disabled by default
    monkeypatch.setenv("SMARTPM_CAPTURE_DIR", str(tmp_path))
    base = capture_raw("winget", ["install", "--id", "A.B"], -2146233088, b"out", b"err")
    assert base is not None and base.with_suffix(".out").read_bytes() == b"out"
    assert "0x" in base.with_suffix(".meta").read_text()
