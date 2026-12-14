"""Phase 2 integration: registry, --project scope, epochs, brew names, PowerShell Gallery."""

from __future__ import annotations

import json
import sys
from urllib.parse import quote

import pytest
from typer.testing import CliRunner

from conftest import FakeHttp, FakeRunner, fixture_text
from smartpm import cli
from smartpm.backends import BACKEND_CLASSES, Registry
from smartpm.backends import psgallery
from smartpm.backends.psgallery import API, PsGalleryBackend
from smartpm.errors import SmartpmError
from smartpm.http import HttpResult
from smartpm.runner import RunResult
from smartpm.spec import parse_ref
from smartpm.versions import compare_versions


def rr(stdout: str = "", code: int = 0, stderr: str = "") -> RunResult:
    return RunResult([], code, stdout, stderr)


# ----- registry ----------------------------------------------------------------
def test_every_phase2_backend_is_registered():
    expected = {"winget", "scoop", "chocolatey", "pypi", "npm", "composer", "cargo", "dotnet", "psgallery",
                "go", "gem", "conda", "apt", "dnf", "pacman", "brew"}
    assert expected <= set(BACKEND_CLASSES)
    for key, cls in BACKEND_CLASSES.items():
        assert cls.name == key and cls.display and cls.kind in ("app", "library")


@pytest.mark.parametrize("plat, first", [("win32", "winget"), ("linux", "apt"), ("darwin", "brew")])
def test_default_app_order_per_platform(monkeypatch, plat, first):
    monkeypatch.setattr(sys, "platform", plat)
    order = [b.name for b in Registry(runner=FakeRunner(), http=FakeHttp()).default_order()]
    assert order[0] == first


# ----- versions and refs -------------------------------------------------------
@pytest.mark.parametrize("a, b, expected", [
    ("1:2.0", "3.0", 1),              # epoch wins
    ("2.43.0-1ubuntu7", "1:2.0", -1),
    ("1:2.43.0-1", "1:2.43.0-2", -1),
    ("1.0~rc1", "1.0", -1),
    ("2.4.5", "2.4.0-beta0", 1),
])
def test_compare_versions_epochs(a, b, expected):
    assert compare_versions(a, b) == expected


def test_brew_names_keep_at_sign():
    assert parse_ref("brew:python@3.12") == parse_ref("homebrew:python@3.12")
    ref = parse_ref("brew:python@3.12")
    assert (ref.name, ref.version) == ("python@3.12", None)
    assert parse_ref("pip:requests@2.31.0").version == "2.31.0"
    with pytest.raises(SmartpmError):
        parse_ref("brew:bad;name")


# ----- --project in the CLI ----------------------------------------------------
@pytest.fixture
def cli_engine(engine, monkeypatch):
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    return engine


def test_project_flag_installs_into_project_scope_and_rolls_back(cli_engine):
    runner = CliRunner()
    res = runner.invoke(cli.app, ["--json", "install", "--project", "fake:tool@2.0"])
    assert res.exit_code == 0, res.output
    project = cli_engine.registry.get("fake", "project")
    glob = cli_engine.registry.get("fake")
    assert project.state == {"tool": "2.0"} and glob.state == {}
    assert cli_engine.db.history(1)[0].scope == "project"
    listed = json.loads(runner.invoke(cli.app, ["--json", "list", "--project"]).stdout)
    assert [p["name"] for p in listed] == ["tool"]
    assert json.loads(runner.invoke(cli.app, ["--json", "list"]).stdout) == []
    # rollback finds the project-scoped backend from the history row
    assert runner.invoke(cli.app, ["--yes", "rollback"]).exit_code == 0
    assert project.state == {}


def test_project_flag_rejects_all_and_bare_refs(cli_engine):
    runner = CliRunner()
    assert runner.invoke(cli.app, ["upgrade", "--all", "--project"]).exit_code == 1
    res = runner.invoke(cli.app, ["install", "--project", "tool"])
    assert res.exit_code != 0


# ----- PowerShell Gallery ------------------------------------------------------
BYID = f"{API}/FindPackagesById()?id={quote(chr(39) + 'PSReadLine' + chr(39))}"
MISSING = f"{API}/FindPackagesById()?id={quote(chr(39) + 'nope' + chr(39))}"


def gallery(runner=None, routes=None) -> PsGalleryBackend:
    http = FakeHttp({
        BYID: HttpResult(200, fixture_text("psgallery/findbyid_psreadline.xml")),
        MISSING: HttpResult(200, fixture_text("psgallery/findbyid_missing.xml")),
        **(routes or {}),
    })
    return PsGalleryBackend(runner or FakeRunner(["powershell"]), http)


def test_psgallery_feed_info_and_facts():
    b = gallery()
    info = b.info("PSReadLine")
    assert info.name == "PSReadLine" and info.version == "2.4.5"
    assert info.versions == ["2.4.5", "2.4.0-beta0", "2.3.4", "1.2"]
    assert info.publisher == "Microsoft Corporation" and info.homepage == "https://github.com/PowerShell/PSReadLine"
    facts = b.facts("PSReadLine")
    assert facts.exists and facts.latest_version == "2.4.5" and facts.downloads > 1_000_000
    assert facts.first_release and facts.first_release <= facts.latest_release
    assert b.info("nope") is None and b.facts("nope").exists is False
    assert b.facts("offline").exists is None  # unreachable -> unknown, never "missing"


def test_psgallery_search():
    url = (f"{API}/Search()?searchTerm={quote(chr(39) + 'psreadline' + chr(39))}&targetFramework=%27%27"
           f"&includePrerelease=false&$filter=IsLatestVersion&$top=5")
    b = gallery(routes={url: HttpResult(200, fixture_text("psgallery/search_psreadline.xml"))})
    hits = b.search("psreadline", 5)
    assert hits[0].name == "PSReadLine" and hits[0].version == "2.4.5" and len(hits) == 5


def test_psgallery_installed_json_shapes():
    one = '{"Name":"Pester","Version":"5.5.0","Repository":"PSGallery"}'
    many = ('[{"Name":"Pester","Version":"5.5.0","Repository":"PSGallery"},'
            '{"Name":"Pester","Version":"6.3.0","Repository":"PSGallery"},'
            '{"Name":"PSReadLine","Version":"2.4.0-beta0","Repository":"PSGallery"}]')
    assert [(p.name, p.version) for p in psgallery.parse_installed_json(one)] == [("Pester", "5.5.0")]
    assert [(p.name, p.version) for p in psgallery.parse_installed_json("WARNING: x\n" + many)] == [
        ("Pester", "6.3.0"), ("PSReadLine", "2.4.0-beta0")]
    assert psgallery.parse_installed_json("[]") == [] and psgallery.parse_installed_json("garbage") == []


def test_psgallery_outdated_uses_one_batched_query(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    installed = '[{"Name":"Pester","Version":"5.5.0"},{"Name":"PSReadLine","Version":"2.4.5"}]'
    runner = FakeRunner(["powershell"], {("powershell",): rr(installed)})
    flt = "IsLatestVersion and (Id eq 'Pester' or Id eq 'PSReadLine')"
    batch = f"{API}/Packages()?$filter={quote(flt)}"
    b = gallery(runner, {batch: HttpResult(200, fixture_text("psgallery/latest_batch.xml"))})
    out = b.outdated()
    assert [(o.name, o.current, o.latest) for o in out] == [("Pester", "5.5.0", "6.3.0")]


def test_psgallery_install_script_and_hints(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    runner = FakeRunner(["powershell"])
    b = PsGalleryBackend(runner, FakeHttp())
    assert b.tool == "powershell"
    assert b.install("PSReadLine", "2.3.4").ok
    argv = runner.calls[-1]
    assert argv[:3] == ["powershell", "-NoProfile", "-NonInteractive"] and "-ExecutionPolicy" in argv
    script = argv[-1]
    assert "Install-PSResource -Name 'PSReadLine' -Scope CurrentUser" in script and "-Version '2.3.4'" in script
    assert "Install-Module -Name 'PSReadLine'" in script and "-RequiredVersion '2.3.4'" in script
    assert "Uninstall-Module" in script  # other versions removed so 2.3.4 is the one loaded
    b.install("PSReadLine", "2.4.0-beta0")
    assert "-AllowPrerelease" in runner.calls[-1][-1] and "-Prerelease" in runner.calls[-1][-1]
    # invalid names never reach PowerShell
    calls = len(runner.calls)
    assert not b.install("x';Remove-Item C:\\").ok and len(runner.calls) == calls


def test_psgallery_nuget_bootstrap_hint(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    err = 'Exception calling "ShouldContinue" with "2" argument(s): "Windows PowerShell is in NonInteractive mode."'
    runner = FakeRunner(["powershell"], {("powershell",): rr(stderr=err, code=1)})
    result = PsGalleryBackend(runner, FakeHttp()).install("Pester")
    assert not result.ok and "Install-PackageProvider -Name NuGet" in result.hint


def test_psgallery_prefers_pwsh(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert PsGalleryBackend(FakeRunner(["pwsh", "powershell"]), FakeHttp()).tool == "pwsh"


# ----- Microsoft Store (winget msstore source) -----------------------------------
from smartpm.backends.msstore import MsStoreBackend  # noqa: E402
from smartpm.backends.winget import WingetBackend  # noqa: E402
from conftest import FIXTURES  # noqa: E402


def _export_writer(argv):
    """FakeRunner response for `winget export -o <path>`: the real export plus one Store app.

    (The capture machine has no Store apps, so its msstore section is empty.)
    """
    data = json.loads((FIXTURES / "winget/export.json").read_text(encoding="utf-8-sig"))
    store = next(s for s in data["Sources"] if s["SourceDetails"]["Name"] == "msstore")
    store["Packages"] = [{"PackageIdentifier": "9NBLGGH4NNS1", "Version": "1.30.310.0"}]
    path = argv[argv.index("-o") + 1]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return rr()


def test_installed_split_between_winget_and_msstore():
    runner = FakeRunner(["winget"], {("winget", "export"): _export_writer})
    wg = WingetBackend(runner, FakeHttp()).installed()
    st = MsStoreBackend(runner, FakeHttp()).installed()
    assert wg and st
    assert all(p.ecosystem == "winget" and p.source != "msstore" for p in wg)
    assert all(p.ecosystem == "msstore" and p.source == "msstore" for p in st)


def test_outdated_store_apps_only_reported_by_msstore():
    runner = FakeRunner(["winget"], {
        ("winget", "upgrade", "--include-unknown"): rr(fixture_text("winget/upgrade_with_store.txt")),
        ("winget", "upgrade", "--source", "msstore"): rr(fixture_text("msstore/upgrade.txt")),
    })
    assert [p.name for p in WingetBackend(runner, FakeHttp()).outdated()] == ["Git.Git"]
    st = MsStoreBackend(runner, FakeHttp()).outdated()
    assert [(p.ecosystem, p.name, p.current, p.latest) for p in st] == [("msstore", "9NBLGGH4NNS1", "1.29.30.0", "1.30.310.0")]


def test_msstore_commands_use_store_source_and_never_a_version():
    runner = FakeRunner(["winget"])
    b = MsStoreBackend(runner, FakeHttp())
    b.install("9NBLGGH4NNS1", "1.0")
    argv = runner.calls[-1]
    assert argv[:4] == ["winget", "install", "--id", "9NBLGGH4NNS1"] and "--version" not in argv
    assert argv[argv.index("--source") + 1] == "msstore"
    assert b.supports_version_install is False and "current version" in b.version_install_hint


def test_engine_refuses_store_version_install(engine, monkeypatch):
    from smartpm.models import PackageRef

    monkeypatch.setattr(sys, "platform", "win32")
    engine.registry.classes["msstore"] = MsStoreBackend
    engine.registry.runner.tools.add("winget")
    with pytest.raises(SmartpmError, match="cannot install a specific version"):
        engine.install(PackageRef("msstore", "9NBLGGH4NNS1", "1.0"))


def test_cert_pinning_failure_is_unknown_not_missing():
    """Real capture: TLS-inspecting network breaks the Store source (0x8A15005E)."""
    err = RunResult([], 0x8A15005E - 2**32, fixture_text("msstore/source_cert_pinning_error.txt"), "")
    runner = FakeRunner(["winget"], {("winget", "show"): err, ("winget", "install"): err})
    b = MsStoreBackend(runner, FakeHttp())
    facts = b.facts("9NBLGGH4NNS1")
    assert facts.exists is None  # unknown -> CAUTION, not a false BLOCK
    assert sum(1 for c in runner.calls if c[1] == "show") == 1  # no pointless moniker retry
    result = b.install("9NBLGGH4NNS1")
    assert not result.ok and "BypassCertificatePinningForMicrosoftStore" in result.hint
