"""Fixture-based parser tests for native tool output."""

from __future__ import annotations

import json

import pytest

from conftest import FIXTURES, fixture_text
from smartpm.backends import choco, npm, pypi, scoop, winget
from smartpm.errors import SmartpmError

# ----- winget (real captures) ----------------------------------------------


def test_winget_search_skips_msstore_preamble_and_footer():
    results = winget.parse_search(fixture_text("winget/search_git.txt"))
    assert [r.name for r in results[:2]] == ["Git.Git", "Microsoft.Git"]
    assert results[0].version == "2.56.1.2"
    assert results[0].display_name == "Git"
    assert results[0].source == "winget"
    assert len(results) == 8  # "<additional entries truncated…>" is not a row
    assert results[2].name == "4nrry.OpenCherryDesktop"


def test_winget_show():
    info = winget.parse_show(fixture_text("winget/show_git.txt"))
    assert info is not None
    assert info.name == "Git.Git"
    assert info.display_name == "Git"
    assert info.version == "2.56.1.2"
    assert info.publisher == "The Git Development Community"
    assert info.license == "GPL-2.0"
    assert info.homepage == "https://gitforwindows.org/"
    assert info.description and info.description.startswith("Git is a free")
    assert info.extra["release date"] == "2026-11-30"


def test_winget_show_not_found():
    assert winget.parse_show("No package found matching input criteria.\n") is None


def test_winget_upgrade():
    pkgs = winget.parse_upgrade(fixture_text("winget/upgrade.txt"))
    assert len(pkgs) == 17
    git = next(p for p in pkgs if p.name == "Git.Git")
    assert (git.current, git.latest) == ("2.47.0.2", "2.56.1.2")
    vc = next(p for p in pkgs if p.name == "Microsoft.VCRedist.2013.x86")
    assert vc.current == "12.0.30501.0"
    assert not any(p.pinned for p in pkgs)


def test_winget_upgrade_second_table_is_explicit_targeting():
    text = fixture_text("winget/upgrade.txt") + (
        "\n\nThe following packages have an upgrade available, but require explicit targeting for upgrade:\n"
        "Name  Id          Version Available Source\n"
        "-----------------------------------------\n"
        "Foo   Foo.Bar     1.0     2.0       winget\n"
    )
    pkgs = winget.parse_upgrade(text)
    assert pkgs[-1].name == "Foo.Bar" and pkgs[-1].pinned


def test_winget_export():
    pkgs = winget.parse_export((FIXTURES / "winget/export.json").read_text(encoding="utf-8"))
    by_id = {p.name: p for p in pkgs}
    assert by_id["Git.Git"].version == "2.47.0.2"
    assert by_id["Git.Git"].source == "winget"
    assert "Docker.DockerDesktop" in by_id


def test_winget_export_bad_json():
    assert winget.parse_export("not json") == []


def test_winget_list_ids_with_spaces():
    table = winget.parse_tables(fixture_text("winget/list_sample.txt"))[0]
    rows = winget.table_rows(table)
    ids = [r["id"] for r in rows]
    assert "ARP\\User\\X64\\BraveSoftware Brave-Browser" in ids
    assert "Git.Git" in ids


def test_winget_localized_headers_positional_fallback():
    results = winget.parse_search(fixture_text("winget/search_localized_de.txt"))
    assert [r.name for r in results] == ["Git.Git", "GitHub.cli"]
    assert results[0].version == "2.56.1.2"
    assert results[0].source == "winget"


def test_winget_wide_characters():
    results = winget.parse_search(fixture_text("winget/search_cjk.txt"))
    assert results[0].display_name == "名前テスト"
    assert results[0].name == "Test.Cjk"
    assert results[0].version == "1.0"
    assert results[1].name == "Git.Git"


def test_winget_spinner_lines_removed():
    results = winget.parse_search(fixture_text("winget/search_spinner.txt"))
    assert [r.name for r in results] == ["sharkdp.fd"]


def test_winget_truncated_id_is_detected():
    results = winget.parse_search(fixture_text("winget/search_truncated.txt"))
    assert results[0].name == "Microsoft.VisualS…"
    assert winget.is_truncated(results[0].name)


def test_winget_versions_table():
    text = "Found Git [Git.Git]\nVersion\n--------\n2.56.1.2\n2.56.0\n"
    assert winget.parse_versions(text) == ["2.56.1.2", "2.56.0"]


# ----- scoop (real captures) -------------------------------------------------


def test_scoop_search():
    results = scoop.parse_search(fixture_text("scoop/search_ripgrep.txt"))
    assert [(r.name, r.version, r.source) for r in results] == [
        ("rga", "0.10.9", "main"),
        ("ripgrep", "16.0.0", "main"),
    ]


def test_scoop_info_with_continuations():
    info = scoop.parse_info(fixture_text("scoop/info_git.txt"))
    assert info is not None
    assert (info.name, info.version, info.license) == ("git", "2.56.1.2", "GPL-2.0-only")
    assert info.homepage == "https://gitforwindows.org"
    assert info.extra["bucket"] == "main"


def test_scoop_info_missing():
    assert scoop.parse_info("Could not find manifest for 'nope'.\n") is None


def test_scoop_export_json_empty_and_populated():
    assert scoop.parse_export(fixture_text("scoop/export_empty.json")) == []
    data = {"apps": [{"Name": "ripgrep", "Version": "16.0.0", "Source": "main", "Info": ""}]}
    pkgs = scoop.parse_export(json.dumps(data))
    assert (pkgs[0].name, pkgs[0].version, pkgs[0].source) == ("ripgrep", "16.0.0", "main")


def test_scoop_export_legacy_text():
    pkgs = scoop.parse_export("7zip (v:24.09) [main]\ngit (v:2.56.1) [main]\n")
    assert [(p.name, p.version, p.source) for p in pkgs] == [("7zip", "24.09", "main"), ("git", "2.56.1", "main")]


def test_scoop_status_all_ok_and_outdated():
    assert scoop.parse_status(fixture_text("scoop/status_ok.txt")) == []
    text = (
        "Name    Installed Version Latest Version Missing Dependencies Info\n"
        "----    ----------------- -------------- -------------------- ----\n"
        "ripgrep 15.0.0            16.0.0\n"
        "fd      10.1.0            10.2.0                              Held package\n"
    )
    pkgs = scoop.parse_status(text)
    assert [(p.name, p.current, p.latest, p.pinned) for p in pkgs] == [
        ("ripgrep", "15.0.0", "16.0.0", False),
        ("fd", "10.1.0", "10.2.0", True),
    ]


# ----- chocolatey (hand-written, documented --limit-output format) ----------


def test_choco_search_and_list():
    assert [r.name for r in choco.parse_search(fixture_text("choco/search_git.txt"))] == ["git", "git.install", "git-lfs"]
    names = {p.name: p.version for p in choco.parse_list(fixture_text("choco/list.txt"))}
    assert names["git"] == "2.47.0" and "Chocolatey" not in " ".join(names)


def test_choco_outdated_pinned_flag():
    pkgs = choco.parse_outdated(fixture_text("choco/outdated.txt"))
    assert [(p.name, p.current, p.latest, p.pinned) for p in pkgs] == [
        ("git", "2.47.0", "2.56.1", False),
        ("7zip", "24.9.0", "25.1.0", True),
    ]


def test_choco_info():
    info = choco.parse_info(fixture_text("choco/info_git.txt"), "git")
    assert info is not None
    assert (info.name, info.version, info.display_name) == ("git", "2.56.1", "Git")
    assert info.homepage == "https://gitforwindows.org/"
    assert choco.parse_info("0 packages found.\n", "nope") is None


# ----- pypi / npm (hand-written, documented JSON formats) --------------------


def test_pip_list_and_outdated_with_warning_prefix():
    assert [p["name"] for p in pypi.parse_pip_list(fixture_text("pypi/pip_list.json"))] == ["requests", "Typing_Extensions"]
    out = pypi.parse_pip_list(fixture_text("pypi/pip_outdated.txt"))
    assert out[0]["latest_version"] == "2.32.3"
    assert pypi.parse_pip_list("garbage") == []


def test_pypi_json_info_and_facts():
    data = json.loads((FIXTURES / "pypi/requests.json").read_text())
    info = pypi.info_from_json(data)
    assert (info.name, info.version) == ("requests", "2.32.3")
    facts = pypi.facts_from_json(data)
    assert facts.first_release == "2011-02-14"
    assert facts.latest_release == "2024-05-29"
    assert facts.vulnerabilities == ["GHSA-9wx4-h78v-vm56"]


def test_pypi_normalize():
    assert pypi.normalize("Typing_Extensions") == pypi.normalize("typing-extensions") == "typing-extensions"


def test_npm_outdated_error_object_is_not_a_package():
    # Real npm 10.9 output when the global folder does not exist yet (user path shortened).
    assert npm.parse_outdated(fixture_text("npm/outdated_error_enoent.json")) == []
    with pytest.raises(SmartpmError, match="npm outdated failed: EACCES"):
        npm.parse_outdated('{"error": {"code": "EACCES", "summary": "EACCES: permission denied"}}')


def test_npm_ls_outdated_packument():
    pkgs = npm.parse_ls(fixture_text("npm/ls_global.json"))
    assert {p.name: p.version for p in pkgs} == {"npm": "10.9.2", "typescript": "5.4.5"}
    out = npm.parse_outdated(fixture_text("npm/outdated_global.json"))
    assert (out[0].name, out[0].current, out[0].latest) == ("typescript", "5.4.5", "5.7.2")
    doc = json.loads((FIXTURES / "npm/packument_typescript.json").read_text())
    info = npm.info_from_doc(doc)
    assert (info.version, info.publisher) == ("5.7.2", "typescript-bot")
    facts = npm.facts_from_doc(doc, 50_000_000)
    assert facts.first_release == "2012-10-01" and facts.downloads == 50_000_000
    assert npm.parse_ls("") == [] and npm.parse_outdated("{}") == []
