"""apt, dnf, pacman and Homebrew backends: parsers and command construction (offline)."""

from __future__ import annotations

import sys

import pytest

from conftest import FakeHttp, FakeRunner, fixture_text
from smartpm import platform as plat
from smartpm.backends import apt, brew, dnf, pacman
from smartpm.backends.apt import DPKG_OPTS, AptBackend
from smartpm.backends.brew import BrewBackend
from smartpm.backends.dnf import DnfBackend
from smartpm.backends.pacman import PacmanBackend
from smartpm.runner import RunResult

APT_TOOLS = ["apt-get", "apt-cache", "apt", "apt-mark", "dpkg-query", "sudo"]


def rr(rel: str, code: int = 0) -> RunResult:
    return RunResult([], code, fixture_text(rel), "")


def text(stdout: str = "", code: int = 0) -> RunResult:
    return RunResult([], code, stdout, "")


@pytest.fixture
def linux_user(monkeypatch):
    """Running on Linux as a normal (non-root) user."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(plat, "is_admin", lambda: False)


@pytest.fixture
def linux_root(monkeypatch):
    """Running on Linux as root."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(plat, "is_admin", lambda: True)


# ===== apt ======================================================================


def test_apt_dpkg_query_skips_removed_and_keeps_epoch():
    pkgs = {p.name: p.version for p in apt.parse_dpkg_query(fixture_text("apt/dpkg_query.txt"))}
    assert pkgs == {"curl": "8.5.0-2ubuntu10.6", "git": "1:2.43.0-1ubuntu7.3", "libssl3t64": "3.0.13-0ubuntu3.5"}


def test_apt_search():
    results = apt.parse_search(fixture_text("apt/search_ripgrep.txt"))
    assert [r.name for r in results] == ["ripgrep", "ripgrep-all"]
    assert results[0].description.startswith("Recursively")


def test_apt_policy_and_madison():
    assert apt.parse_policy(fixture_text("apt/policy_git.txt")) == ("1:2.43.0-1ubuntu7", "1:2.43.0-1ubuntu7.3")
    assert apt.parse_policy(fixture_text("apt/policy_not_installed.txt")) == (None, "1:2.43.0-1ubuntu7.3")
    assert apt.parse_madison(fixture_text("apt/madison_git.txt")) == ["1:2.43.0-1ubuntu7.3", "1:2.43.0-1ubuntu7"]


def test_apt_upgradable_skips_warning_and_listing():
    out = apt.parse_upgradable(fixture_text("apt/list_upgradable.txt"))
    assert [(p.name, p.current, p.latest) for p in out] == [
        ("curl", "8.5.0-2ubuntu10.4", "8.5.0-2ubuntu10.6"),
        ("git", "1:2.43.0-1ubuntu7", "1:2.43.0-1ubuntu7.3"),
    ]


def test_apt_info_combines_show_policy_madison():
    runner = FakeRunner(APT_TOOLS, {
        ("apt-cache", "show"): rr("apt/show_git.txt"),
        ("apt-cache", "policy"): rr("apt/policy_git.txt"),
        ("apt-cache", "madison"): rr("apt/madison_git.txt"),
    })
    info = AptBackend(runner, FakeHttp()).info("git")
    assert info.version == "1:2.43.0-1ubuntu7.3"
    assert info.homepage == "https://git-scm.com/"
    assert info.description == "fast, scalable, distributed revision control system"
    assert info.versions == ["1:2.43.0-1ubuntu7.3", "1:2.43.0-1ubuntu7"]
    assert info.extra["installed"] == "1:2.43.0-1ubuntu7"


def test_apt_info_missing_package():
    runner = FakeRunner(APT_TOOLS, {("apt-cache", "show"): text("", 100)})
    assert AptBackend(runner, FakeHttp()).info("nope-xyz") is None


def test_apt_installed_version():
    runner = FakeRunner(APT_TOOLS, {("dpkg-query",): rr("apt/dpkg_query.txt")})
    assert AptBackend(runner, FakeHttp()).installed_version("git") == "1:2.43.0-1ubuntu7.3"


def test_apt_install_as_root_runs_directly(linux_root):
    runner = FakeRunner(APT_TOOLS)
    AptBackend(runner, FakeHttp()).install("git", "1:2.43.0-1ubuntu7")
    assert runner.calls[-1] == ["apt-get", "install", "-y", *DPKG_OPTS, "--allow-downgrades", "git=1:2.43.0-1ubuntu7"]


def test_apt_install_as_user_uses_sudo_n_with_noninteractive_env(linux_user):
    runner = FakeRunner(APT_TOOLS)
    AptBackend(runner, FakeHttp()).install("curl")
    assert runner.calls[-1] == ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", *DPKG_OPTS, "curl"]


def test_apt_sudo_password_gives_hint(linux_user):
    runner = FakeRunner(APT_TOOLS, {("sudo",): RunResult([], 1, "", fixture_text("apt/sudo_password_required.txt"))})
    res = AptBackend(runner, FakeHttp()).uninstall("curl")
    assert not res.ok and res.needs_admin and "sudo" in res.hint


def test_apt_pin_uses_apt_mark(linux_user):
    runner = FakeRunner(APT_TOOLS)
    b = AptBackend(runner, FakeHttp())
    b.native_pin("git")
    assert runner.calls[-1] == ["sudo", "-n", "apt-mark", "hold", "git"]
    b.native_unpin("git")
    assert runner.calls[-1][-2:] == ["unhold", "git"]
    b.upgrade("git")
    assert runner.calls[-1][-2:] == ["--only-upgrade", "git"]


def test_linux_backends_unavailable_on_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    for cls in (AptBackend, DnfBackend, PacmanBackend):
        problem = cls(FakeRunner(APT_TOOLS + ["dnf", "pacman"]), FakeHttp()).unavailable_reason()
        assert problem and "operating system" in problem[0]


# ===== dnf ======================================================================

DNF_TOOLS = ["dnf", "rpm", "sudo"]


def test_dnf_rpm_qa_epoch_and_pubkeys():
    pkgs = {p.name: p.version for p in dnf.parse_rpm_qa(fixture_text("dnf/rpm_qa.txt"))}
    assert pkgs == {"curl": "8.9.1-3.fc41", "ripgrep": "14.1.1-1.fc41", "perl-Error": "1:0.17029-16.fc41"}


@pytest.mark.parametrize("rel", ["dnf/search_ripgrep_dnf4.txt", "dnf/search_ripgrep_dnf5.txt"])
def test_dnf_search_dnf4_and_dnf5(rel):
    results = dnf.parse_search(fixture_text(rel))
    assert [r.name for r in results] == ["ripgrep", "rust-ripgrep-devel"]
    assert results[0].description.startswith("Line oriented search tool")


def test_dnf_info_prefers_available_stanza():
    info = dnf.info_from_stanzas(dnf.parse_info_stanzas(fixture_text("dnf/info_curl.txt")))
    assert (info.name, info.version, info.homepage, info.license) == ("curl", "8.9.1-3.fc41", "https://curl.se/", "curl")
    assert info.extra["repository"] == "updates"


def test_dnf_info_description_continuation():
    stanzas = dnf.parse_info_stanzas(fixture_text("dnf/info_curl.txt"))
    assert "SMTP, POP3 and RTSP." in stanzas[0]["description"]


def test_dnf_versions_from_showduplicates():
    runner = FakeRunner(DNF_TOOLS, {
        ("dnf", "info"): rr("dnf/info_curl.txt"),
        ("dnf", "list"): rr("dnf/list_showduplicates_curl.txt"),
    })
    assert DnfBackend(runner, FakeHttp()).info("curl").versions == ["8.9.1-2.fc41", "8.9.1-3.fc41"]


def test_dnf_check_update_exit_100_is_updates_not_error():
    runner = FakeRunner(DNF_TOOLS, {
        ("dnf", "check-update"): rr("dnf/check_update.txt", 100),
        ("rpm", "-qa"): text("curl\t0\t8.9.1-2.fc41\nripgrep\t0\t14.1.1-1.fc41\n"),
    })
    out = DnfBackend(runner, FakeHttp()).outdated()
    assert [(p.name, p.current, p.latest) for p in out] == [
        ("curl", "8.9.1-2.fc41", "8.9.1-3.fc41"),
        ("ripgrep", "14.1.1-1.fc41", "14.1.1-2.fc41"),
    ]  # obsoletes section ignored


def test_dnf_check_update_error_returns_empty():
    runner = FakeRunner(DNF_TOOLS, {("dnf", "check-update"): text("Error: Failed to download metadata", 1)})
    assert DnfBackend(runner, FakeHttp()).outdated() == []


def test_dnf_install_picks_downgrade_for_older_version(linux_root):
    runner = FakeRunner(DNF_TOOLS, {("rpm", "-q"): text("curl\t0\t8.9.1-3.fc41\n")})
    b = DnfBackend(runner, FakeHttp())
    b.install("curl", "8.9.1-2.fc41")
    assert runner.calls[-1] == ["dnf", "downgrade", "-y", "curl-8.9.1-2.fc41"]
    b.install("curl", "8.10.0-1.fc41")
    assert runner.calls[-1] == ["dnf", "install", "-y", "curl-8.10.0-1.fc41"]
    b.install("ripgrep")
    assert runner.calls[-1] == ["dnf", "install", "-y", "ripgrep"]


def test_dnf_sudo_wrapping(linux_user):
    runner = FakeRunner(DNF_TOOLS)
    DnfBackend(runner, FakeHttp()).uninstall("curl")
    assert runner.calls[-1] == ["sudo", "-n", "dnf", "remove", "-y", "curl"]


def test_dnf_versionlock_plugin_missing_hint(linux_root):
    runner = FakeRunner(DNF_TOOLS, {("dnf", "versionlock"): rr("dnf/versionlock_missing.txt", 1)})
    res = DnfBackend(runner, FakeHttp()).native_pin("curl", "8.9.1-3.fc41")
    assert not res.ok and "python3-dnf-plugin-versionlock" in res.hint
    assert runner.calls[-1] == ["dnf", "versionlock", "add", "curl-8.9.1-3.fc41"]


def test_dnf_format_evr():
    assert dnf.format_evr("0", "1.0-1") == "1.0-1"
    assert dnf.format_evr("2", "1.0-1") == "2:1.0-1"
    assert dnf.format_evr("(none)", "1.0-1") == "1.0-1"


# ===== pacman ===================================================================

PAC_TOOLS = ["pacman", "sudo"]


def test_pacman_search():
    results = pacman.parse_search(fixture_text("pacman/search_ripgrep.txt"))
    assert [(r.name, r.version, r.source) for r in results] == [("ripgrep", "16.0.0-1", "extra"), ("ripgrep-all", "0.10.9-1", "extra")]
    assert results[0].description.startswith("A search tool")


def test_pacman_info_and_not_found():
    info = pacman.parse_info(fixture_text("pacman/si_ripgrep.txt"))
    assert (info.name, info.version, info.license) == ("ripgrep", "16.0.0-1", "MIT OR Unlicense")
    assert info.homepage == "https://github.com/BurntSushi/ripgrep"
    assert info.extra["repository"] == "extra"
    assert pacman.parse_info(fixture_text("pacman/si_not_found.txt")) is None


def test_pacman_query_and_outdated_ignored_is_pinned():
    assert {p.name: p.version for p in pacman.parse_query(fixture_text("pacman/q.txt"))}["glibc"] == "2.42+r17+gd7274d718e6f-1"
    out = pacman.parse_outdated(fixture_text("pacman/qu.txt"))
    assert [(p.name, p.current, p.latest, p.pinned) for p in out] == [
        ("curl", "8.23.0-1", "8.24.0-1", False),
        ("ripgrep", "15.1.0-1", "16.0.0-1", True),
    ]


def test_pacman_version_banner():
    assert pacman.parse_version(fixture_text("pacman/version.txt")) == "7.0.0"


def test_pacman_install_old_version_from_cache(tmp_path, linux_root):
    (tmp_path / "ripgrep-15.1.0-1-x86_64.pkg.tar.zst").write_bytes(b"")
    (tmp_path / "ripgrep-15.1.0-1-x86_64.pkg.tar.zst.sig").write_bytes(b"")
    (tmp_path / "ripgrep-all-0.10.9-1-x86_64.pkg.tar.zst").write_bytes(b"")
    runner = FakeRunner(PAC_TOOLS)
    b = PacmanBackend(runner, FakeHttp())
    b.cache_dir = str(tmp_path)
    assert b.install("ripgrep", "15.1.0").ok
    assert runner.calls[-1][:3] == ["pacman", "-U", "--noconfirm"]
    assert runner.calls[-1][3].endswith("ripgrep-15.1.0-1-x86_64.pkg.tar.zst")
    missing = b.install("ripgrep", "13.0.0")
    assert not missing.ok and "Arch Linux Archive" in missing.hint


def test_pacman_install_latest_and_no_native_pin(linux_user):
    runner = FakeRunner(PAC_TOOLS)
    b = PacmanBackend(runner, FakeHttp())
    b.install("ripgrep")
    assert runner.calls[-1] == ["sudo", "-n", "pacman", "-S", "--noconfirm", "--needed", "ripgrep"]
    assert b.native_pin("ripgrep") is None and b.native_unpin("ripgrep") is None


# ===== brew =====================================================================


class EnvRunner(FakeRunner):
    """FakeRunner that also records the environment passed to each call."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.envs: list[dict | None] = []

    def run(self, tool, args, timeout=None, env=None):
        self.envs.append(dict(env) if env else None)
        return super().run(tool, args, timeout, env)


def test_brew_info_formula_and_cask():
    wget = brew.parse_info_json(fixture_text("brew/info_wget.json"))[0]
    assert (wget.name, wget.version, wget.extra["kind"], wget.extra["installed"]) == ("wget", "1.25.0", "formula", "1.24.5")
    assert wget.license == "GPL-3.0-or-later"
    ff = brew.parse_info_json(fixture_text("brew/info_firefox_cask.json"))[0]
    assert (ff.name, ff.extra["kind"], ff.display_name, ff.version) == ("firefox", "cask", "Mozilla Firefox", "162.0")


def test_brew_installed_formulae_and_casks():
    pkgs = {p.name: (p.version, p.source) for p in brew.parse_installed_json(fixture_text("brew/info_installed.json"))}
    assert pkgs["wget"] == ("1.24.5", "homebrew/core")
    assert pkgs["firefox"] == ("161.0", "cask")
    assert "python@3.13" in pkgs


def test_brew_outdated_formulae_and_casks():
    out = brew.parse_outdated_json(fixture_text("brew/outdated.json"))
    assert [(p.name, p.current, p.latest) for p in out] == [("wget", "1.24.5", "1.25.0"), ("firefox", "161.0", "162.0")]


def test_brew_search_sections_and_columns():
    results = brew.parse_search(fixture_text("brew/search_firefox.txt"))
    assert [(r.name, r.source) for r in results][:2] == [("firefoxpwa", "formula"), ("firefox", "cask")]
    assert "firefox@esr" in [r.name for r in results]


def test_brew_refuses_versioned_install():
    runner = FakeRunner(["brew"])
    b = BrewBackend(runner, FakeHttp())
    assert not b.supports_version_install
    res = b.install("wget", "1.21.0")
    assert not res.ok and "versioned formulae" in res.hint and runner.calls == []


def test_brew_readonly_queries_disable_auto_update():
    runner = EnvRunner(["brew"], {("brew", "outdated"): rr("brew/outdated.json")})
    b = BrewBackend(runner, FakeHttp())
    b.outdated()
    assert runner.envs[-1]["HOMEBREW_NO_AUTO_UPDATE"] == "1"
    b.install("wget")
    assert "HOMEBREW_NO_AUTO_UPDATE" not in runner.envs[-1]
    assert runner.calls[-1] == ["brew", "install", "wget"]


def test_brew_pin_cask_is_smartpm_only():
    runner = FakeRunner(["brew"], {("brew", "pin"): RunResult([], 1, "", fixture_text("brew/pin_cask_error.txt"))})
    assert BrewBackend(runner, FakeHttp()).native_pin("firefox") is None
    ok_runner = FakeRunner(["brew"])
    assert BrewBackend(ok_runner, FakeHttp()).native_pin("wget").ok
    assert ok_runner.calls[-1] == ["brew", "pin", "wget"]


def test_brew_installed_version_and_tool_version():
    runner = FakeRunner(["brew"], {("brew", "info"): rr("brew/info_wget.json"), ("brew", "--version"): rr("brew/version.txt")})
    b = BrewBackend(runner, FakeHttp())
    assert b.installed_version("wget") == "1.24.5"
    assert b.tool_version() == "4.6.3"


def test_brew_platforms():
    assert BrewBackend.platforms == ("darwin", "linux")
