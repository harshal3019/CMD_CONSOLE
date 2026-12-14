"""``smartpm setup``: get a cloned repository ready to work on in one command.

Reads the project's own files (package.json, lockfiles, .nvmrc, .python-version,
pyproject.toml, requirements.txt, composer.json, Cargo.toml, go.mod, Gemfile,
.tool-versions, Dockerfile) and turns them into ordered steps:

1. tools    - uv (Python versions + venvs) and fnm (Node versions), installed through smartpm if missing
2. runtimes - ``uv python install <spec>`` / ``fnm install <version>``
3. deps     - the project's own installer with its lockfile (npm ci, uv sync, composer install, ...)

Every step knows how to tell that it is already done, so running ``setup`` again does nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from smartpm.paths import data_dir
from smartpm.runner import Runner

if TYPE_CHECKING:
    from smartpm.engine import Engine

#: smartpm refs used to bootstrap the version managers (GitHub releases: no admin, every OS).
TOOL_REFS = {"uv": "gh:astral-sh/uv", "fnm": "gh:Schniz/fnm"}
NODE_LOCKS = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"), ("package-lock.json", "npm"),
              ("npm-shrinkwrap.json", "npm"))


@dataclass
class Step:
    """One thing ``setup`` does."""

    id: str
    kind: str  # tool | runtime | deps
    title: str
    #: Command to run (tool first); None for tool installs done through smartpm (``ref``).
    command: list[str] | None = None
    ref: str | None = None
    #: Ecosystem whose policy rules apply (npm, pypi, composer, ...).
    ecosystem: str | None = None
    #: Files whose content decides whether the step must run again.
    inputs: list[str] = field(default_factory=list)
    #: Directory that exists once the step has run (``node_modules``, ``.venv``).
    marker: str | None = None
    #: Command that succeeds when the step is already done (runtimes).
    check: list[str] | None = None
    source: str = ""
    status: str = "todo"  # todo | done | blocked | missing-tool
    reason: str = ""


@dataclass
class SetupPlan:
    """Everything ``setup`` found and intends to do."""

    path: Path
    detected: dict[str, Any]
    steps: list[Step]
    notes: list[str] = field(default_factory=list)

    @property
    def todo(self) -> list[Step]:
        return [s for s in self.steps if s.status == "todo"]


@dataclass
class StepResult:
    id: str
    ok: bool
    skipped: bool = False
    message: str = ""


# ----- reading project files -------------------------------------------------------------------
def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _json(path: Path) -> dict:
    text = _read(path)
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _toml(path: Path) -> dict:
    text = _read(path)
    if not text:
        return {}
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover - 3.10
        return _toml_fallback(text)
    try:
        return tomllib.loads(text)
    except ValueError:
        return {}


def _toml_fallback(text: str) -> dict:
    """Enough of TOML for 3.10: ``[project]`` presence and ``requires-python``."""
    out: dict = {}
    section = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line.strip("[]").strip()
            out.setdefault(section, {})
        elif section == "project" and "=" in line:
            key, _, value = line.partition("=")
            out["project"][key.strip()] = value.strip().strip("\"'")
    return out


def tool_versions(text: str) -> dict[str, str]:
    """asdf/mise ``.tool-versions``: ``nodejs 20.11.0`` / ``python 3.12.1``."""
    out = {}
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) >= 2:
            out[parts[0].lower()] = parts[1]
    return out


def docker_hints(text: str) -> dict[str, Any]:
    """Runtime versions from ``FROM node:20-alpine`` / ``FROM python:3.12-slim``, and apt packages."""
    hints: dict[str, Any] = {"apt": []}
    for line in text.splitlines():
        m = re.match(r"\s*FROM\s+(?:--platform=\S+\s+)?(?:\S+/)?(node|python)(?::(\d+(?:\.\d+)*))?", line, re.I)
        if m and m.group(2):
            hints.setdefault(m.group(1).lower(), m.group(2))
    for m in re.finditer(r"apt-get\s+install\s+([^&;|\n]+)", text):
        hints["apt"] += [w for w in m.group(1).split() if not w.startswith("-") and re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", w)]
    return hints


def node_major(spec: str) -> str | None:
    """``>=18.17 <21`` -> ``18``; ``^20.1.0`` -> ``20``; ``*`` -> None."""
    m = re.search(r"(\d+)", spec)
    return m.group(1) if m else None


def detect(path: Path) -> dict[str, Any]:
    """What the project at ``path`` needs, from its own files. Keys are absent when unknown."""
    found: dict[str, Any] = {"files": []}

    def has(name: str) -> bool:
        if (path / name).is_file():
            found["files"].append(name)
            return True
        return False

    tv = tool_versions(_read(path / ".tool-versions") or "") if has(".tool-versions") else {}
    docker = docker_hints(_read(path / "Dockerfile") or "") if has("Dockerfile") else {}

    # Node
    pkg = _json(path / "package.json") if has("package.json") else None
    node: str | None = None
    for fname in (".nvmrc", ".node-version"):
        lines = [ln.strip() for ln in (_read(path / fname) or "").splitlines() if ln.strip() and not ln.startswith("#")] if has(fname) else []
        if lines:
            node, found["node_source"] = lines[0], fname
            break
    if not node and (tv.get("nodejs") or tv.get("node")):
        node, found["node_source"] = tv.get("nodejs") or tv.get("node"), ".tool-versions"
    if not node and pkg and isinstance(pkg.get("engines"), dict) and pkg["engines"].get("node"):
        node, found["node_source"] = node_major(str(pkg["engines"]["node"])), "package.json engines.node"
    if not node and docker.get("node"):
        node, found["node_source"] = docker["node"], "Dockerfile"
    if node:
        found["node"] = node.lstrip("v") if re.match(r"v\d", node) else node
    if pkg is not None:
        manager, version = None, None
        pm = str(pkg.get("packageManager") or "")
        if pm:
            manager, _, version = pm.partition("@")
            version = version.split("+")[0] or None
        lock = next((f for f, _ in NODE_LOCKS if has(f)), None)
        if manager is None:
            manager = dict(NODE_LOCKS).get(lock or "", "npm")
        found["node_deps"] = {"manager": manager, "version": version, "lock": lock}

    # Python
    py: str | None = None
    if has(".python-version"):
        lines = [ln.strip() for ln in (_read(path / ".python-version") or "").splitlines() if ln.strip() and not ln.startswith("#")]
        if lines:
            py, found["python_source"] = lines[0], ".python-version"
    if not py and tv.get("python"):
        py, found["python_source"] = tv["python"], ".tool-versions"
    pyproject = _toml(path / "pyproject.toml") if has("pyproject.toml") else {}
    project = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else None
    if not py and project and project.get("requires-python"):
        py, found["python_source"] = str(project["requires-python"]), "pyproject.toml requires-python"
    if not py and has("runtime.txt"):
        m = re.search(r"python-(\d+\.\d+(?:\.\d+)?)", _read(path / "runtime.txt") or "")
        if m:
            py, found["python_source"] = m.group(1), "runtime.txt"
    if not py and docker.get("python"):
        py, found["python_source"] = docker["python"], "Dockerfile"
    if py:
        found["python"] = py
    for lock, kind in (("uv.lock", "uv"), ("poetry.lock", "poetry"), ("Pipfile.lock", "pipenv"), ("Pipfile", "pipenv")):
        if has(lock):
            found["python_deps"] = {"kind": kind, "file": lock}
            break
    else:
        if project is not None:
            found["python_deps"] = {"kind": "pyproject", "file": "pyproject.toml"}
        elif has("requirements.txt"):
            found["python_deps"] = {"kind": "requirements", "file": "requirements.txt"}

    # Others
    if has("composer.json"):
        found["php_deps"] = {"lock": "composer.lock" if has("composer.lock") else None}
    if has("Cargo.toml"):
        found["rust_deps"] = {"toolchain": next((f for f in ("rust-toolchain.toml", "rust-toolchain") if has(f)), None)}
    if has("go.mod"):
        m = re.search(r"^go\s+(\d+\.\d+(?:\.\d+)?)", _read(path / "go.mod") or "", re.M)
        found["go_deps"] = {"go": m.group(1) if m else None}
    if has("Gemfile"):
        found["ruby_deps"] = {"lock": "Gemfile.lock" if has("Gemfile.lock") else None}
    if docker.get("apt"):
        found["docker_apt"] = sorted(set(docker["apt"]))
    return found


# ----- planning ---------------------------------------------------------------------------------
def _node_cmd(node: str | None, argv: list[str]) -> list[str]:
    """Run ``argv`` under the project's Node version (through fnm) when one is pinned.

    fnm starts the program directly, so on Windows the npm/npx launchers need their ``.cmd`` name.
    """
    if not node:
        return argv
    first = f"{argv[0]}.cmd" if sys.platform == "win32" and argv[0] in ("npm", "npx") else argv[0]
    return ["fnm", "exec", f"--using={node}", first, *argv[1:]]


def build_steps(found: dict[str, Any], node_scripts: bool = False) -> tuple[list[Step], list[str]]:
    """Ordered steps (tools, runtimes, deps) and notes, from :func:`detect` output.

    ``node_scripts`` False (the default) installs Node packages with ``--ignore-scripts``.
    """
    steps: list[Step] = []
    notes: list[str] = []
    node = found.get("node")
    py = found.get("python")
    uses_uv = bool(py) or "python_deps" in found
    uses_fnm = bool(node)
    if uses_uv:
        steps.append(Step("tool:uv", "tool", "uv (Python versions and virtual environments)", ref=TOOL_REFS["uv"], check=["uv", "--version"]))
    if uses_fnm:
        steps.append(Step("tool:fnm", "tool", "fnm (Node.js versions)", ref=TOOL_REFS["fnm"], check=["fnm", "--version"]))
    if py:
        steps.append(Step("runtime:python", "runtime", f"Python {py}", ["uv", "python", "install", py], source=found["python_source"],
                          check=["uv", "python", "find", py]))
    if node:
        steps.append(Step("runtime:node", "runtime", f"Node.js {node}", ["fnm", "install", node], source=found["node_source"],
                          check=["fnm", "exec", f"--using={node}", "node", "--version"]))

    deps = found.get("node_deps")
    if deps:
        manager, version, lock = deps["manager"], deps["version"], deps["lock"]
        tool = f"{manager}@{version}" if version else manager
        if manager == "npm":
            argv = ["npm", "ci"] if lock in ("package-lock.json", "npm-shrinkwrap.json") else ["npm", "install"]
        elif manager == "pnpm":
            argv = ["npx", "--yes", tool, "install", *(["--frozen-lockfile"] if lock == "pnpm-lock.yaml" else [])]
        elif manager == "yarn":
            argv = ["npx", "--yes", tool if version else "yarn@1", "install"]
        elif manager == "bun":
            argv = ["bun", "install", *(["--frozen-lockfile"] if lock and lock.startswith("bun.lock") else [])]
        else:
            argv = ["npm", "install"]
            notes.append(f"Unknown packageManager '{manager}'; using npm.")
        if not node_scripts:
            argv.append("--ignore-scripts")
            notes.append("npm install scripts are not run (--ignore-scripts). If the project needs them (native modules, "
                         "prepare hooks), run: smartpm setup --allow-scripts")
        steps.append(Step("deps:node", "deps", f"Node packages ({manager}{', ' + lock if lock else ''})", _node_cmd(node, argv),
                          ecosystem="npm", inputs=["package.json", *([lock] if lock else [])], marker="node_modules",
                          source=lock or "package.json"))

    pdeps = found.get("python_deps")
    if pdeps:
        kind, fname = pdeps["kind"], pdeps["file"]
        pyflag = ["--python", py] if py else []
        if kind == "uv":
            cmd = ["uv", "sync", "--frozen", *pyflag]
        elif kind == "poetry":
            cmd = ["uv", "tool", "run", "poetry", "install"]
        elif kind == "pipenv":
            cmd = ["uv", "tool", "run", "pipenv", "sync" if fname == "Pipfile.lock" else "install"]
        else:
            cmd = None
        if cmd:
            steps.append(Step("deps:python", "deps", "Python packages", cmd, ecosystem="pypi", inputs=[fname, "pyproject.toml"],
                              marker=".venv" if kind == "uv" else None, source=fname))
        else:
            steps.append(Step("venv:python", "deps", "Virtual environment .venv", ["uv", "venv", ".venv", "--allow-existing", *pyflag],
                              ecosystem="pypi", marker=".venv", source=fname, inputs=[".python-version"] if py else []))
            install = ["uv", "pip", "install", "--python", ".venv", *(["-e", "."] if kind == "pyproject" else ["-r", "requirements.txt"])]
            steps.append(Step("deps:python", "deps", "Python packages", install, ecosystem="pypi", inputs=[fname], marker=".venv",
                              source=fname))
        if kind == "poetry":
            notes.append("Poetry manages its own virtual environment; `poetry env info` shows where it is.")

    if "php_deps" in found:
        lock = found["php_deps"]["lock"]
        steps.append(Step("deps:php", "deps", f"PHP packages (composer{', ' + lock if lock else ''})", ["composer", "install", "--no-interaction"],
                          ecosystem="composer", inputs=["composer.json", *([lock] if lock else [])], marker="vendor", source="composer.json"))
    if "rust_deps" in found:
        steps.append(Step("deps:rust", "deps", "Rust crates (cargo fetch)", ["cargo", "fetch"], ecosystem="cargo",
                          inputs=["Cargo.toml", "Cargo.lock"], source="Cargo.toml"))
        if found["rust_deps"]["toolchain"]:
            notes.append(f"{found['rust_deps']['toolchain']} pins the Rust toolchain; rustup installs it automatically on the first cargo command.")
    if "go_deps" in found:
        steps.append(Step("deps:go", "deps", "Go modules (go mod download)", ["go", "mod", "download"], ecosystem="go",
                          inputs=["go.mod", "go.sum"], source="go.mod"))
        if found["go_deps"]["go"]:
            notes.append(f"go.mod asks for Go {found['go_deps']['go']}; Go 1.21+ downloads that toolchain itself when needed.")
    if "ruby_deps" in found:
        steps.append(Step("deps:ruby", "deps", "Ruby gems (bundle install)", ["bundle", "install"], ecosystem="gem",
                          inputs=["Gemfile", "Gemfile.lock"], source="Gemfile"))
    if found.get("docker_apt"):
        notes.append("The Dockerfile installs system packages (" + ", ".join(found["docker_apt"][:12]) +
                     "); setup does not install those on this machine. Use `smartpm install apt:<name>` where needed.")
    if not steps:
        notes.append("No project files found that smartpm knows how to set up.")
    return steps, notes


# ----- state: what was already done -------------------------------------------------------------
def _stamps_path() -> Path:
    return data_dir() / "setup-stamps.json"


def _load_stamps() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(_stamps_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_stamps(data: dict[str, dict[str, str]]) -> None:
    with open(_stamps_path(), "w", encoding="utf-8", newline="") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)


def fingerprint(path: Path, step: Step) -> str:
    """Hash of the step's command and input files: a change in either means "run again"."""
    h = hashlib.sha256(json.dumps(step.command or step.ref).encode())
    for name in step.inputs:
        p = path / name
        h.update(name.encode() + b"\0" + (p.read_bytes() if p.is_file() else b"<none>") + b"\0")
    return h.hexdigest()


# ----- running ----------------------------------------------------------------------------------
class ProjectSetup:
    """Plan and run ``smartpm setup`` for one directory."""

    def __init__(self, path: Path, engine: Engine, runner: Runner | None = None) -> None:
        self.path = path.resolve()
        self.engine = engine
        self.runner = runner or engine.registry.runner
        _add_smartpm_bin_to_path()

    def plan(self) -> SetupPlan:
        from smartpm.supply import scripts_allowed

        found = detect(self.path)
        pol = self.engine.policy
        allowed = scripts_allowed("npm", self.path.name, pol.npm_scripts, pol.allow_scripts, self.engine.allow_scripts_override)
        steps, notes = build_steps(found, node_scripts=allowed)
        stamps = _load_stamps().get(str(self.path), {})
        tools_missing: set[str] = set()
        for step in steps:
            if step.kind == "tool":
                if self.runner.which(step.check[0]):  # type: ignore[index]
                    step.status = "done"
                else:
                    tools_missing.add(step.check[0])  # type: ignore[index]
                continue
            reasons = self._policy(step)
            if reasons:
                step.status, step.reason = "blocked", " ".join(reasons)
                continue
            tool = step.command[0] if step.command else None
            if tool and tool not in tools_missing and not self.runner.which(tool):
                step.status, step.reason = "missing-tool", self._tool_hint(tool)
                continue
            if step.kind == "runtime":
                if tool not in tools_missing and step.check and self.runner.run(step.check[0], step.check[1:], timeout=120,
                                                                                cwd=self.path).ok:
                    step.status = "done"
                continue
            marker_ok = step.marker is None or (self.path / step.marker).exists()
            if marker_ok and stamps.get(step.id) == fingerprint(self.path, step):
                step.status = "done"
        return SetupPlan(self.path, found, steps, notes)

    def _policy(self, step: Step) -> list[str]:
        pol = self.engine.policy
        if not step.ecosystem:
            return []
        if pol.error:
            return [f"Policy unavailable ({pol.error})."]
        if pol.allow_ecosystems is not None and step.ecosystem not in pol.allow_ecosystems:
            return [f"Ecosystem '{step.ecosystem}' is not allowed by policy."]
        if step.ecosystem in pol.deny_ecosystems:
            return [f"Ecosystem '{step.ecosystem}' is denied by policy."]
        return []

    def _tool_hint(self, tool: str) -> str:
        eco = {"composer": "composer", "cargo": "cargo", "go": "go", "bundle": "gem", "npm": "npm", "npx": "npm", "bun": None}.get(tool)
        hint = None
        if eco:
            try:
                hint = self.engine.registry.get(eco).install_hint
            except Exception:  # noqa: BLE001 - unknown ecosystem: generic hint below
                hint = None
        return f"'{tool}' is not installed. Fix: {hint}" if hint else f"'{tool}' is not installed."

    def run(self, plan: SetupPlan, progress: Callable[[Step], None] | None = None) -> list[StepResult]:
        """Run every ``todo`` step in order; a failed tool or runtime step stops what depends on it."""
        from smartpm.spec import parse_ref

        results: list[StepResult] = []
        all_stamps = _load_stamps()
        stamps = all_stamps.setdefault(str(self.path), {})
        failed_tools: set[str] = set()
        for step in plan.steps:
            if step.status != "todo":
                results.append(StepResult(step.id, step.status == "done", skipped=True,
                                          message=step.reason or ("already done" if step.status == "done" else step.status)))
                continue
            tool = step.command[0] if step.command else None
            if tool in failed_tools:
                results.append(StepResult(step.id, False, message=f"skipped: {tool} could not be installed"))
                continue
            if progress:
                progress(step)
            if step.kind == "tool":
                name = step.check[0]  # type: ignore[index]
                try:
                    outcome = self.engine.install(parse_ref(step.ref))  # type: ignore[arg-type]
                    ok, msg = outcome.ok, outcome.message or f"installed {step.ref}"
                except Exception as exc:  # noqa: BLE001 - SmartpmError and friends: report, continue
                    ok, msg = False, getattr(exc, "message", str(exc))
                if ok and not self.runner.which(name):
                    ok, msg = False, f"{step.ref} installed, but '{name}' is not on PATH yet; open a new terminal and run setup again."
                if not ok:
                    failed_tools.add(name)
                results.append(StepResult(step.id, ok, message=msg))
                continue
            res = self.runner.run(step.command[0], step.command[1:], timeout=3600, cwd=self.path)  # type: ignore[index]
            ok = res.ok
            tail = (res.stderr.strip() or res.stdout.strip()).splitlines()
            msg = "" if ok else (tail[-1] if tail else f"exit code {res.returncode}")
            if step.kind == "runtime" and not ok:
                failed_tools.add({"runtime:python": "uv", "runtime:node": "fnm"}.get(step.id, ""))
            self.engine.record("setup", "setup", step.id, None, None, ok, f"{self.path}: {' '.join(step.command or [])}")
            if ok and step.kind == "deps":
                stamps[step.id] = fingerprint(self.path, step)
                _save_stamps(all_stamps)
            results.append(StepResult(step.id, ok, message=msg))
        return results


def _add_smartpm_bin_to_path() -> None:
    """Make tools that smartpm installs (uv, fnm) callable in this process right away."""
    bin_dir = str(data_dir() / "bin")
    parts = os.environ.get("PATH", "").split(os.pathsep)
    norm = (lambda p: os.path.normcase(os.path.normpath(p))) if sys.platform == "win32" else os.path.normpath
    if norm(bin_dir) not in {norm(p) for p in parts if p}:
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
