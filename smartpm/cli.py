"""Command-line interface. Thin: no ecosystem-specific code lives here."""

from __future__ import annotations

import dataclasses
import functools
import json
import platform
import sys
from typing import Any, Callable, Optional

import typer
from rich.console import Console
from rich.table import Table

from smartpm import __version__
from smartpm.backends import Registry
from smartpm.db import StateDB
from smartpm.engine import ActionOutcome, Engine
from smartpm.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_PARTIAL, SmartpmError
from smartpm.models import Verdict, to_dict
from smartpm.paths import data_dir, db_path
from smartpm.platform import is_admin, powershell_execution_policy
from smartpm.recommend import recommend as rank
from smartpm.safety import SafetyChecker, SafetyReport
from smartpm.spec import canonical_ecosystem, parse_ref

app = typer.Typer(
    help="smartpm - one safe, reversible CLI for every package ecosystem.",
    no_args_is_help=True,
    add_completion=False,
)
snapshot_app = typer.Typer(help="Save and compare machine snapshots.", no_args_is_help=True)
app.add_typer(snapshot_app, name="snapshot")

console = Console(highlight=False, soft_wrap=False)
err_console = Console(stderr=True, highlight=False)
STATE: dict[str, Any] = {"json": False, "yes": False}

VERDICT_STYLE = {Verdict.ALLOW: "green", Verdict.CAUTION: "yellow", Verdict.BLOCK: "red"}


def default_engine() -> Engine:
    """Build the real engine (tests replace ``engine_factory``)."""
    registry = Registry()
    return Engine(registry, StateDB(db_path()), SafetyChecker(registry.http))


engine_factory: Callable[[], Engine] = default_engine


# ----- helpers -------------------------------------------------------------
def emit_json(data: Any) -> None:
    """Write JSON to stdout (no Rich markup)."""
    sys.stdout.write(json.dumps(to_dict(data), indent=2, default=str) + "\n")


def handle_errors(func: Callable[..., Any]) -> Callable[..., Any]:
    """Turn SmartpmError into a clear message, a fix hint and an exit code."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except SmartpmError as exc:
            if STATE["json"]:
                emit_json({"ok": False, "error": exc.message, "hint": exc.hint, "exit_code": exc.exit_code})
            else:
                err_console.print(f"[red]Error:[/red] {exc.message}", markup=True)
                if exc.hint:
                    err_console.print(f"[cyan]Fix:[/cyan] {exc.hint}", markup=True)
            raise typer.Exit(exc.exit_code) from None

    return wrapper


def confirm(question: str) -> bool:
    """Ask yes/no; --yes answers yes; non-interactive without --yes answers no."""
    if STATE["yes"]:
        return True
    if not sys.stdin or not sys.stdin.isatty():
        err_console.print(f"{question} Not confirmed (non-interactive). Re-run with --yes to proceed.")
        return False
    return typer.confirm(question, default=False)


PROJECT_OPT = typer.Option(
    False, "--project", "-p",
    help="Act on the project in the current directory (composer, dotnet tool manifest) instead of the user/machine.",
)


def ref_of(raw: str, project: bool = False):
    """parse_ref() plus the --project scope."""
    ref = parse_ref(raw)
    return dataclasses.replace(ref, scope="project") if project else ref


def scoped_backends(engine: Engine, project: bool) -> list:
    """Available backends for list/outdated: global ones, or the project scope of those that have one."""
    if not project:
        return engine.registry.available()
    return [engine.registry.get(b.name, "project") for b in engine.registry.available() if "project" in b.scopes]


def ecos(values: Optional[list[str]]) -> list[str] | None:
    """Normalise --eco options."""
    return [canonical_ecosystem(v) for v in values] if values else None


def print_safety(name: str, report: SafetyReport) -> None:
    """Human-readable safety report."""
    style = VERDICT_STYLE[report.verdict]
    console.print(f"[{style}]{report.verdict.value}[/{style}]  {name}")
    for reason in report.reasons:
        console.print(f"  - {reason}", markup=False)


def print_outcome(o: ActionOutcome) -> None:
    """One line per action result."""
    ref = f"{o.ecosystem}:{o.name}"
    if o.skipped:
        console.print(f"[dim]skip[/dim]  {ref}  {o.message}", markup=True)
    elif o.ok:
        console.print(f"[green]ok[/green]    {ref}  {o.from_version or '-'} -> {o.to_version or '-'}", markup=True)
        summary = o.message.strip()
        if summary and "\n" not in summary and len(summary) <= 300:
            # Short summaries only (e.g. "SHA256 verified"); raw native-tool output stays hidden.
            console.print(f"      {summary}", markup=False, style="dim")
        if o.hint:
            console.print("      [cyan]Note:[/cyan] ", markup=True, end="")
            console.print(o.hint, markup=False)
    else:
        last = o.message.strip().splitlines()[-1] if o.message.strip() else ""
        console.print(f"[red]FAIL[/red]  {ref}  ", markup=True, end="")
        console.print(last, markup=False)
        if o.hint:
            console.print("      [cyan]Fix:[/cyan] ", markup=True, end="")
            console.print(o.hint, markup=False)


def outcomes_exit(outcomes: list[ActionOutcome]) -> int:
    """0 all ok, 1 all failed, 3 partial."""
    failed = [o for o in outcomes if not o.ok]
    if not failed:
        return 0
    return EXIT_FAILED if len(failed) == len(outcomes) else EXIT_PARTIAL


# ----- global options ------------------------------------------------------
@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="Machine-readable JSON output."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Answer yes to prompts (unattended)."),
    version: bool = typer.Option(False, "--version", help="Show version and exit.", is_eager=True),
) -> None:
    """Global options."""
    if version:
        console.print(f"smartpm {__version__}")
        raise typer.Exit()
    STATE["json"] = json_out
    STATE["yes"] = yes
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help(), markup=False)
        raise typer.Exit()


# ----- commands ------------------------------------------------------------
@app.command()
@handle_errors
def doctor() -> None:
    """Check which package managers are available and how to install missing ones."""
    engine = engine_factory()
    rows = []
    for b in engine.registry.all():
        supported = b.supported_platform()
        avail = supported and b.available()
        stale_path = avail and not b.on_path()
        hint = None if avail or not supported else b.install_hint
        if stale_path:
            hint = f"Found at {b.tool_command()} but not on PATH. Open a new terminal (smartpm works meanwhile)."
        rows.append({
            "ecosystem": b.name, "display": b.display, "kind": b.kind,
            "supported": supported, "available": avail, "on_path": (not stale_path) if avail else None,
            "version": b.tool_version() if avail else None,
            "hint": hint,
        })
    env = {
        "smartpm": __version__, "python": platform.python_version(), "os": platform.platform(),
        "admin": is_admin(), "execution_policy": powershell_execution_policy(), "data_dir": str(data_dir()),
    }
    if STATE["json"]:
        emit_json({"environment": env, "backends": rows})
        return
    for k, v in env.items():
        console.print(f"{k:17} {v if v is not None else 'unknown'}", markup=False)
    if env["execution_policy"] in ("Restricted", "AllSigned"):
        console.print("[yellow]PowerShell scripts are blocked; Scoop needs:[/yellow] Set-ExecutionPolicy -Scope CurrentUser RemoteSigned")
    table = Table("Ecosystem", "Status", "Version / how to install")
    for r in rows:
        if not r["supported"]:
            table.add_row(r["ecosystem"], "[dim]n/a on this OS[/dim]", "")
        elif r["available"] and r["hint"]:
            table.add_row(r["ecosystem"], "[yellow]ok (PATH)[/yellow]", f"{r['version'] or 'unknown'} - {r['hint']}")
        elif r["available"]:
            table.add_row(r["ecosystem"], "[green]ok[/green]", r["version"] or "unknown")
        else:
            table.add_row(r["ecosystem"], "[yellow]missing[/yellow]", r["hint"] or "")
    console.print(table)


@app.command()
@handle_errors
def search(
    query: str,
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Limit to ecosystem(s)."),
    limit: int = typer.Option(10, help="Max results per ecosystem."),
) -> None:
    """Search every available ecosystem."""
    engine = engine_factory()
    wanted = ecos(eco)
    results, warnings = [], []
    for b in engine.registry.available():
        if wanted and b.name not in wanted:
            continue
        try:
            results.extend(b.search(query, limit))
        except Exception as exc:  # one broken backend must not hide the others
            warnings.append(f"{b.name}: search failed ({exc})")
    if STATE["json"]:
        emit_json({"results": results, "warnings": warnings})
        return
    table = Table("Ref", "Version", "Name / description")
    for r in results:
        desc = r.display_name or next(iter((r.description or "").strip().splitlines()), "")
        table.add_row(f"{r.ecosystem}:{r.name}", r.version or "", desc[:70] + ("..." if len(desc) > 70 else ""))
    console.print(table)
    for w in warnings:
        err_console.print(f"[yellow]warning:[/yellow] {w}")


@app.command()
@handle_errors
def info(ref: str, project: bool = PROJECT_OPT) -> None:
    """Show registry details for a package."""
    engine = engine_factory()
    backend, name = engine.resolve(ref_of(ref, project))
    data = backend.info(name)
    if data is None:
        raise SmartpmError(f"{backend.name}:{name} not found.", hint=f"smartpm search {name}")
    installed = backend.installed_version(name)
    if STATE["json"]:
        emit_json({**to_dict(data), "installed_version": installed})
        return
    for label, value in [
        ("Ref", f"{data.ecosystem}:{data.name}"), ("Name", data.display_name), ("Latest", data.version),
        ("Installed", installed), ("Publisher", data.publisher), ("License", data.license),
        ("Homepage", data.homepage), ("Description", data.description),
        ("Versions", ", ".join((data.versions or [])[:15]) or None),
    ]:
        if value:
            console.print(f"{label:12} {value}", markup=False)


@app.command()
@handle_errors
def check(ref: str, project: bool = PROJECT_OPT) -> None:
    """Safety check (ALLOW / CAUTION / BLOCK) without installing."""
    engine = engine_factory()
    backend, name, report = engine.check(ref_of(ref, project))
    if STATE["json"]:
        emit_json({"ref": f"{backend.name}:{name}", "verdict": report.verdict, "reasons": report.reasons, "facts": report.facts})
    else:
        print_safety(f"{backend.name}:{name}", report)
    if report.verdict is Verdict.BLOCK:
        raise typer.Exit(EXIT_BLOCKED)


@app.command()
@handle_errors
def install(
    refs: list[str],
    force: bool = typer.Option(False, help="Install even if the safety check says BLOCK."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan only."),
    project: bool = PROJECT_OPT,
) -> None:
    """Install packages: smartpm install git npm:typescript pip:requests@2.31.0"""
    engine = engine_factory()
    outcomes: list[ActionOutcome] = []
    blocked = False
    for raw in refs:
        ref = ref_of(raw, project)
        backend, name, report = engine.check(ref)
        plan = backend.plan(name, ref.version)
        label = f"{backend.name}:{name}"
        if not STATE["json"]:
            print_safety(label, report)
            console.print(f"  plan: {plan.action} {plan.from_version or '-'} -> {plan.to_version or 'latest'}", markup=False)
        if dry_run:
            outcomes.append(ActionOutcome(backend.name, name, "install", True, plan.from_version, plan.to_version, f"dry-run: {plan.action}", safety=report, skipped=True))
            continue
        if report.verdict is Verdict.CAUTION and not confirm(f"Install {label} despite CAUTION?"):
            outcomes.append(ActionOutcome(backend.name, name, "install", False, message="Not confirmed.", safety=report))
            continue
        try:
            outcome = engine.install(ref, force=force, safety=report)
        except SmartpmError as exc:
            blocked = blocked or exc.exit_code == EXIT_BLOCKED
            if not STATE["json"]:
                err_console.print(f"[red]{exc.message}[/red]")
                if exc.hint:
                    err_console.print(f"[cyan]Fix:[/cyan] {exc.hint}")
            outcomes.append(ActionOutcome(backend.name, name, "install", False, message=exc.message, safety=report))
            continue
        outcomes.append(outcome)
        if not STATE["json"]:
            print_outcome(outcome)
    if STATE["json"]:
        emit_json({"results": outcomes})
    code = EXIT_BLOCKED if blocked and all(not o.ok for o in outcomes) else outcomes_exit(outcomes)
    raise typer.Exit(code)


@app.command()
@handle_errors
def uninstall(refs: list[str], project: bool = PROJECT_OPT) -> None:
    """Remove packages."""
    engine = engine_factory()
    if not confirm(f"Uninstall {', '.join(refs)}?"):
        raise typer.Exit(EXIT_FAILED)
    outcomes = []
    for raw in refs:
        try:
            outcomes.append(engine.uninstall(ref_of(raw, project)))
        except SmartpmError as exc:
            ref = parse_ref(raw)
            outcomes.append(ActionOutcome(ref.ecosystem or "?", ref.name, "uninstall", False, message=exc.message))
        if not STATE["json"]:
            print_outcome(outcomes[-1])
    if STATE["json"]:
        emit_json({"results": outcomes})
    raise typer.Exit(outcomes_exit(outcomes))


@app.command()
@handle_errors
def upgrade(
    refs: Optional[list[str]] = typer.Argument(None),
    all_: bool = typer.Option(False, "--all", help="Upgrade everything outdated in every ecosystem."),
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="With --all: limit to ecosystem(s)."),
    project: bool = PROJECT_OPT,
) -> None:
    """Upgrade packages to their latest version (pins are respected)."""
    engine = engine_factory()
    if all_ and project:
        raise SmartpmError("--all cannot be combined with --project yet.", hint="smartpm outdated --project, then smartpm upgrade --project <ref>...")
    if all_:
        notify = None if STATE["json"] else (lambda m: console.print(m, markup=False))
        outcomes = engine.upgrade_all(ecos(eco), notify).outcomes
    elif refs:
        outcomes = [engine.upgrade(ref_of(r, project)) for r in refs]
    else:
        raise SmartpmError("Nothing to upgrade.", hint="smartpm upgrade <pkg>   or   smartpm upgrade --all")
    if STATE["json"]:
        emit_json({"results": outcomes})
    else:
        for o in outcomes:
            print_outcome(o)
        done = sum(1 for o in outcomes if o.ok and not o.skipped)
        console.print(f"{done} upgraded, {sum(o.skipped for o in outcomes)} skipped, {sum(not o.ok for o in outcomes)} failed.")
    raise typer.Exit(outcomes_exit(outcomes))


@app.command()
@handle_errors
def use(ref: str) -> None:
    """Switch to another installed version side by side: smartpm use gh:junegunn/fzf@0.74.5"""
    outcome = engine_factory().use(parse_ref(ref))
    if STATE["json"]:
        emit_json(outcome)
    else:
        print_outcome(outcome)
    raise typer.Exit(0 if outcome.ok else EXIT_FAILED)


@app.command("list")
@handle_errors
def list_cmd(
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Limit to ecosystem(s)."),
    project: bool = PROJECT_OPT,
) -> None:
    """List installed packages across ecosystems."""
    engine = engine_factory()
    wanted = ecos(eco)
    pkgs = [p for b in scoped_backends(engine, project) if not wanted or b.name in wanted for p in b.installed()]
    if STATE["json"]:
        emit_json(pkgs)
        return
    table = Table("Ref", "Version")
    for p in sorted(pkgs, key=lambda p: (p.ecosystem, p.name.lower())):
        table.add_row(f"{p.ecosystem}:{p.name}", p.version or "unknown")
    console.print(table)


@app.command()
@handle_errors
def outdated(
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Limit to ecosystem(s)."),
    project: bool = PROJECT_OPT,
) -> None:
    """Show packages with newer versions available."""
    engine = engine_factory()
    wanted = ecos(eco)
    pkgs = [p for b in scoped_backends(engine, project) if not wanted or b.name in wanted for p in b.outdated()]
    pins = {(p["ecosystem"], p["name"]) for p in engine.db.pins()}
    for p in pkgs:
        p.pinned = p.pinned or (p.ecosystem, p.name.lower()) in pins
    if STATE["json"]:
        emit_json(pkgs)
        return
    table = Table("Ref", "Installed", "Latest", "Pinned")
    for p in pkgs:
        table.add_row(f"{p.ecosystem}:{p.name}", p.current or "unknown", p.latest or "unknown", "yes" if p.pinned else "")
    console.print(table)


@app.command()
@handle_errors
def pin(ref: str) -> None:
    """Pin a package (to @version, or its installed version)."""
    engine = engine_factory()
    version, native = engine.pin(parse_ref(ref))
    if STATE["json"]:
        emit_json({"ref": ref, "version": version, "native": None if native is None else native.ok})
        return
    where = "smartpm + native tool" if native and native.ok else "smartpm only"
    console.print(f"Pinned {ref} at {version or 'installed version'} ({where}).", markup=False)


@app.command()
@handle_errors
def unpin(ref: str) -> None:
    """Remove a pin."""
    existed = engine_factory().unpin(parse_ref(ref))
    if STATE["json"]:
        emit_json({"ref": ref, "removed": existed})
    else:
        console.print(f"Unpinned {ref}." if existed else f"{ref} was not pinned.", markup=False)


@app.command()
@handle_errors
def pins() -> None:
    """List pins."""
    data = engine_factory().db.pins()
    if STATE["json"]:
        emit_json(data)
        return
    table = Table("Ref", "Version", "Since")
    for p in data:
        table.add_row(f"{p['ecosystem']}:{p['name']}", p["version"] or "installed", p["ts"])
    console.print(table)


@app.command()
@handle_errors
def history(limit: int = typer.Option(30, help="Number of entries.")) -> None:
    """Show recorded changes (newest first)."""
    entries = engine_factory().history(limit)
    if STATE["json"]:
        emit_json(entries)
        return
    table = Table("#", "When (UTC)", "Op", "Ref", "From", "To", "Status")
    for e in entries:
        table.add_row(str(e.id), e.ts, e.op, f"{e.ecosystem}:{e.name}", e.from_version or "-", e.to_version or "-", e.status)
    console.print(table)


@app.command()
@handle_errors
def rollback(entry_id: Optional[int] = typer.Argument(None, help="History id (default: last change).")) -> None:
    """Undo a change from history (reinstall the previous version or remove)."""
    engine = engine_factory()
    plan = engine.plan_rollback(entry_id)
    if not STATE["json"]:
        console.print(plan.describe(), markup=False)
    if not confirm("Proceed?"):
        raise typer.Exit(EXIT_FAILED)
    outcome = engine.rollback(plan=plan)
    if STATE["json"]:
        emit_json(outcome)
    else:
        print_outcome(outcome)
    raise typer.Exit(0 if outcome.ok else EXIT_FAILED)


@app.command("recommend")
@handle_errors
def recommend_cmd(task: str, limit: int = typer.Option(5, help="Max options.")) -> None:
    """Recommend verified packages for a task, ranked for this machine."""
    engine = engine_factory()
    recs = rank(task, engine.registry)[:limit]
    if not recs:
        raise SmartpmError(f"No catalog entry for '{task}'.", hint=f"Try: smartpm search {task}")
    if STATE["json"]:
        emit_json(recs)
        return
    table = Table("Score", "Ref", "Why", "Manager")
    for r in recs:
        table.add_row(f"{r.score:.0f}", f"{r.ecosystem}:{r.id}", r.why, "ok" if r.available else "missing")
    console.print(table)


@snapshot_app.command("save")
@handle_errors
def snapshot_save(name: str) -> None:
    """Save everything installed right now under NAME."""
    state = engine_factory().snapshot_save(name)
    total = sum(len(v) for v in state.values())
    if STATE["json"]:
        emit_json({"name": name, "packages": total, "ecosystems": list(state)})
    else:
        console.print(f"Saved snapshot '{name}': {total} packages across {len(state)} ecosystems.", markup=False)


@snapshot_app.command("list")
@handle_errors
def snapshot_list() -> None:
    """List saved snapshots."""
    data = engine_factory().db.snapshots()
    if STATE["json"]:
        emit_json(data)
        return
    for s in data:
        console.print(f"{s['name']:24} {s['ts']}", markup=False)


@snapshot_app.command("diff")
@handle_errors
def snapshot_diff(name: str) -> None:
    """Compare a snapshot with the current machine."""
    diff = engine_factory().snapshot_diff(name)
    if STATE["json"]:
        emit_json(diff)
        return
    if not diff:
        console.print("No differences.")
        return
    table = Table("Change", "Ref", "Snapshot", "Current")
    for d in diff:
        table.add_row(d["change"], f"{d['ecosystem']}:{d['name']}", d["snapshot"] or "-", d["current"] or "-")
    console.print(table)


def main() -> None:
    """Console-script entry point."""
    app()
