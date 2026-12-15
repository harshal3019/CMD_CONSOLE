"""Shared fakes: no test touches the network or a real package manager."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Sequence

import pytest

from smartpm.backends import Registry
from smartpm.backends.base import Backend
from smartpm.db import StateDB
from smartpm.engine import Engine
from smartpm.http import HttpResult
from smartpm.models import (
    InstalledPackage,
    OpResult,
    OutdatedPackage,
    PackageFacts,
    PackageInfo,
    SearchResult,
)
from smartpm.runner import RunResult, clean_output, decode_output
from smartpm.safety import SafetyChecker

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_text(rel: str) -> str:
    """Load a fixture exactly as Runner would deliver it (decoded + cleaned)."""
    return clean_output(decode_output((FIXTURES / rel).read_bytes()))


class FakeRunner:
    """Maps (tool, *args-prefix) to canned output; records every call."""

    def __init__(self, tools: Sequence[str] = (), responses: dict | None = None) -> None:
        self.tools = set(tools)
        self.responses: dict[tuple[str, ...], RunResult | Callable[[list[str]], RunResult]] = responses or {}
        self.calls: list[list[str]] = []

    def which(self, tool: str) -> list[str] | None:
        return [tool] if tool in self.tools else None

    def run(self, tool: str, args: Sequence[str], timeout=None, env=None, cwd=None) -> RunResult:
        argv = [tool, *args]
        self.calls.append(argv)
        self.cwds = getattr(self, "cwds", []) + [cwd]
        best = None
        for key, resp in self.responses.items():
            if tuple(argv[: len(key)]) == key and (best is None or len(key) > len(best[0])):
                best = (key, resp)
        if best is None:
            return RunResult(argv, 0, "", "")
        resp = best[1]
        return resp(argv) if callable(resp) else resp


class FakeHttp:
    """URL -> HttpResult; unknown URLs behave like a network failure."""

    def __init__(self, routes: dict[str, HttpResult] | None = None) -> None:
        self.routes = routes or {}
        self.calls: list[str] = []

    def get_json(self, url: str, headers=None) -> HttpResult:
        self.calls.append(url)
        return self.routes.get(url, HttpResult(None))

    def post_json(self, url: str, body, headers=None) -> HttpResult:
        self.calls.append(url)
        self.posted = getattr(self, "posted", []) + [(url, body, headers)]
        return self.routes.get(url, HttpResult(None))

    def get_text(self, url: str, headers=None) -> HttpResult:
        self.calls.append(url)
        return self.routes.get(url, HttpResult(None))


class FakeBackend(Backend):
    """In-memory ecosystem used to test the engine and CLI."""

    name = "fake"
    display = "Fake"
    tool = "fake"
    install_hint = "install fake"

    scopes = ("global", "project")

    def __init__(self, runner=None, http=None, scope: str = "global") -> None:
        super().__init__(runner or FakeRunner(["fake"]), http or FakeHttp(), scope)
        self.registry: dict[str, list[str]] = {"tool": ["1.0", "2.0", "3.0"], "lib": ["0.1"]}
        self.state: dict[str, str] = {}
        self.fail_next = False
        self.native_pins: dict[str, str | None] = {}

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        return [SearchResult(self.name, n, v[-1]) for n, v in self.registry.items() if query in n][:limit]

    def info(self, name: str) -> PackageInfo | None:
        if name not in self.registry:
            return None
        return PackageInfo(self.name, name, self.registry[name][-1], versions=list(self.registry[name]))

    def facts(self, name: str) -> PackageFacts:
        return PackageFacts(exists=name in self.registry, vulnerabilities=[], downloads=10_000, first_release="2020-01-01")

    def installed(self) -> list[InstalledPackage]:
        return [InstalledPackage(self.name, n, v) for n, v in self.state.items()]

    def outdated(self) -> list[OutdatedPackage]:
        return [
            OutdatedPackage(self.name, n, v, self.registry[n][-1])
            for n, v in self.state.items()
            if v != self.registry[n][-1]
        ]

    def _maybe_fail(self) -> OpResult | None:
        if self.fail_next:
            self.fail_next = False
            return OpResult(False, 1, "boom")
        return None

    def install(self, name: str, version: str | None = None) -> OpResult:
        if (r := self._maybe_fail()) is not None:
            return r
        self.state[name] = version or self.registry[name][-1]
        return OpResult(True, 0)

    def uninstall(self, name: str) -> OpResult:
        if (r := self._maybe_fail()) is not None:
            return r
        self.state.pop(name, None)
        return OpResult(True, 0)

    def upgrade(self, name: str) -> OpResult:
        return self.install(name)

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        self.native_pins[name] = version
        return OpResult(True, 0)

    def native_unpin(self, name: str) -> OpResult | None:
        self.native_pins.pop(name, None)
        return OpResult(True, 0)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Never touch the real %LOCALAPPDATA%\\smartpm.

    ``SMARTPM_TEST_PLATFORM=linux`` makes smartpm see another OS inside each
    test (after pytest's own fixtures exist), so Windows developers can check
    the ubuntu CI leg locally.
    """
    monkeypatch.setenv("SMARTPM_HOME", str(tmp_path / "home"))
    # Direct installs must never edit the real user PATH from a test.
    monkeypatch.setenv("SMARTPM_NO_PATH_UPDATE", "1")
    # No background update checks (they start a detached smartpm) unless a test enables them.
    monkeypatch.setenv("SMARTPM_NO_UPDATE_CHECK", "1")
    # No real before/after snapshots of this computer unless a test asks for them.
    monkeypatch.setenv("SMARTPM_NO_FOOTPRINT", "1")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "SMARTPM_LLM", "SMARTPM_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)  # never call the real Claude API from tests
    emulate = os.environ.get("SMARTPM_TEST_PLATFORM")
    if emulate:
        monkeypatch.setattr(sys, "platform", emulate)
    return tmp_path / "home"


@pytest.fixture
def engine(tmp_path, monkeypatch) -> Engine:
    """Engine over a single FakeBackend, with the fake as the default app backend."""
    from smartpm import spec

    monkeypatch.setitem(spec.ALIASES, "fake", "fake")
    registry = Registry(runner=FakeRunner(["fake"]), http=FakeHttp(), classes={"fake": FakeBackend})
    registry.default_order = lambda: [registry.get("fake")]  # type: ignore[method-assign]
    return Engine(registry, StateDB(tmp_path / "state.db"), SafetyChecker(FakeHttp(), popular={"fake": ["toolkit"]}))
