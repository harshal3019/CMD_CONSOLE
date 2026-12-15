"""Does the package still work after an upgrade? If not, smartpm puts the old version back.

Before the change smartpm records a baseline, after it runs the same checks again. Only a check
that passed before and fails after counts against the upgrade, so a package that was already
broken, or one that cannot be imported without extra setup, is never blamed on it.

- Python packages: import the package's top-level modules in the user's Python (no network), and
  ``pip check``: a new broken requirement (another package needs an older version) also counts.
- npm packages: ``node --check`` on the package's command files: a syntax check that runs nothing.
- Your own tests (``--test "pytest -q"``), run in the current folder before and after.
- Every manager: smartpm already checks that the new version is really installed.
"""

from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from smartpm.backends.base import Backend
    from smartpm.runner import Runner

MARK = "SMARTPM-VERIFY:"

#: Imports a distribution's top-level modules and prints one JSON line after MARK.
PY_SMOKE = r'''
import importlib, json, os, sys
import importlib.metadata as md
sys.path = [p for p in sys.path if p not in ("", ".", os.getcwd())]
name = sys.argv[1]
try:
    dist = md.distribution(name)
except md.PackageNotFoundError:
    print("MARK" + json.dumps({"missing": True})); sys.exit(0)
mods = []
top = dist.read_text("top_level.txt")
if top:
    mods = [m.strip() for m in top.splitlines() if m.strip()]
else:
    for f in dist.files or []:
        parts = f.parts
        if not parts or parts[0] in ("..", "bin", "Scripts") or parts[0].endswith((".dist-info", ".egg-info", ".data")):
            continue
        if len(parts) == 1 and parts[0].endswith(".py"):
            mods.append(parts[0][:-3])
        elif len(parts) == 2 and parts[1] == "__init__.py":
            mods.append(parts[0])
skip = {"test", "tests", "testing", "doc", "docs", "example", "examples", "benchmarks", "scripts"}
mods = [m for m in dict.fromkeys(mods) if m.isidentifier() and not m.startswith("_") and m not in skip][:5]
errors = {}
for m in mods:
    try:
        importlib.import_module(m)
    except BaseException as exc:
        errors[m] = (type(exc).__name__ + ": " + str(exc))[:300]
print("MARK" + json.dumps({"modules": mods, "errors": errors}))
'''.replace("MARK", MARK)


@dataclass
class Check:
    """One check; ``ok`` is None when it could not be run (never counts as a failure)."""

    name: str
    ok: bool | None
    detail: str = ""


@dataclass
class VerifyResult:
    checks: list[Check] = field(default_factory=list)

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.ok is False]

    @property
    def ok(self) -> bool:
        return not self.failed

    def reason(self) -> str:
        return "; ".join(f"{c.name}: {c.detail}" for c in self.failed)


def _last_line(text: str) -> str:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    return lines[-1][:300] if lines else ""


def _pypi(backend: Backend, name: str) -> Check:
    label = "import"
    python = backend._python()  # type: ignore[attr-defined]
    if not python:
        return Check(label, None, "Python not found")
    res = backend.runner.run(python, ["-E", "-c", PY_SMOKE, name], timeout=180, cwd=tempfile.gettempdir())
    line = next((ln for ln in reversed(res.stdout.splitlines()) if ln.startswith(MARK)), None)
    if line is None:
        return Check(label, None, "could not run the import check: " + (_last_line(res.stderr) or f"exit {res.returncode}"))
    try:
        data = json.loads(line[len(MARK):])
    except ValueError:
        return Check(label, None, "could not read the import check")
    if data.get("missing"):
        return Check(label, None, "Python does not see this package")
    mods, errors = data.get("modules") or [], data.get("errors") or {}
    if not mods:
        return Check(label, None, "nothing to import (a tool or plugin)")
    if errors:
        mod, err = next(iter(errors.items()))
        return Check(label, False, f"import {mod} failed: {err}")
    return Check(label, True, "imported " + ", ".join(mods))


def pip_conflicts(backend: Backend) -> set[str] | None:
    """``pip check`` lines (one per broken requirement); None when it could not run."""
    python = backend._python()  # type: ignore[attr-defined]
    if not python:
        return None
    res = backend.runner.run(python, ["-m", "pip", "check", "--disable-pip-version-check"], timeout=180)
    lines = {ln.strip() for ln in res.stdout.splitlines() if ln.strip()}
    if res.ok:
        return set()
    found = {ln for ln in lines if " requires " in ln or " has requirement " in ln}
    return found or None


def _npm(backend: Backend, name: str) -> Check:
    label = "commands parse"
    if backend.runner.which("node") is None:
        return Check(label, None, "Node.js not found")
    res = backend.run(["root", "-g"], timeout=60)
    root = _last_line(res.stdout) if res.ok else ""
    pkg = Path(root) / name if root else None
    if pkg is None or not (pkg / "package.json").is_file():
        return Check(label, None, "package folder not found")
    try:
        meta = json.loads((pkg / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Check(label, False, "package.json cannot be read")
    bins = meta.get("bin")
    files = [bins] if isinstance(bins, str) else list(bins.values()) if isinstance(bins, dict) else []
    if not files and isinstance(meta.get("main"), str):
        files = [meta["main"]]
    files = [f for f in files if isinstance(f, str)][:5]
    if not files:
        return Check(label, None, "no command files to check")
    for rel in files:
        path = pkg / rel
        if not path.is_file():
            return Check(label, False, f"{rel} is missing")
        check = backend.runner.run("node", ["--check", str(path)], timeout=60)
        if not check.ok:
            return Check(label, False, f"{rel}: " + (_last_line(check.stderr) or f"exit {check.returncode}"))
    return Check(label, True, f"{len(files)} file(s) parse")


def smoke(backend: Backend, name: str) -> Check | None:
    """The built-in check for this manager, or None when it has none."""
    try:
        if backend.name == "pypi":
            return _pypi(backend, name)
        if backend.name == "npm":
            return _npm(backend, name)
    except Exception as exc:  # a check must never break an upgrade
        return Check("check", None, f"could not run: {exc}")
    return None


def conflicts(backend: Backend) -> set[str] | None:
    try:
        return pip_conflicts(backend) if backend.name == "pypi" else None
    except Exception:
        return None


def run_tests(runner: Runner, command: str, cwd: str | None) -> Check:
    if sys.platform == "win32":
        res = runner.run("cmd", ["/d", "/s", "/c", command], timeout=1800, cwd=cwd)
    else:
        res = runner.run("sh", ["-c", command], timeout=1800, cwd=cwd)
    out = _last_line(res.stdout + "\n" + res.stderr)
    return Check("your tests", res.ok, out if out else f"exit {res.returncode}")


class Verifier:
    """Baseline before a change, comparison after it; one per command."""

    def __init__(self, test_command: str | None = None, cwd: str | None = None, rollback: bool = True) -> None:
        self.test_command = test_command
        self.cwd = cwd
        self.rollback = rollback
        self._tests_before: Check | None = None

    def _tests_baseline(self, runner: Runner) -> Check | None:
        if self.test_command and self._tests_before is None:
            self._tests_before = run_tests(runner, self.test_command, self.cwd)
        return self._tests_before

    def baseline(self, backend: Backend, name: str) -> dict[str, Any]:
        return {"smoke": smoke(backend, name), "tests": self._tests_baseline(backend.runner),
                "conflicts": conflicts(backend)}

    def after(self, backend: Backend, name: str, base: dict[str, Any]) -> VerifyResult:
        out = VerifyResult()
        now = smoke(backend, name)
        if now is not None:
            before = base.get("smoke")
            if now.ok is False and not (before and before.ok):
                now = Check(now.name, None, "already failing before the upgrade: " + now.detail)
            out.checks.append(now)
        before_c = base.get("conflicts")
        if before_c is not None:
            after_c = conflicts(backend)
            if after_c is not None:
                new = sorted(after_c - before_c)
                out.checks.append(Check("dependencies", not new, new[0][:300] + (f" (+{len(new) - 1} more)" if len(new) > 1 else "")
                                        if new else "no new conflicts"))
        if self.test_command:
            before = base.get("tests")
            now = run_tests(backend.runner, self.test_command, self.cwd)
            if now.ok is False and not (before and before.ok):
                now = Check(now.name, None, "your tests already failed before the upgrade, so they were not used to judge it")
            elif now.ok:
                self._tests_before = now  # still passing: the next package is judged against this
            out.checks.append(now)
        return out
