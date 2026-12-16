"""Command-line interface. Thin: no ecosystem-specific code lives here."""

from __future__ import annotations

import dataclasses
import functools
import json
import sys
import time
from typing import Any, Callable, Optional

import typer
from rich.console import Console
from rich.table import Table
from rich.markup import escape

from smartpm import __version__
from smartpm.audit import AuditLog, read_events
from smartpm.backends import Registry
from smartpm.db import StateDB
from smartpm.engine import ActionOutcome, Engine
from smartpm.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_PARTIAL, BlockedError, SmartpmError
from smartpm import fileformat, setupfile
from smartpm.policy import load_policy
from smartpm.models import Verdict, to_dict
from smartpm.paths import db_path
from smartpm import insight, selfupdate
from smartpm.llm import ClaudeAdvisor
from smartpm.recommend import recommend as rank
from smartpm.safety import SafetyChecker, SafetyReport
from smartpm.spec import canonical_ecosystem, parse_ref

app = typer.Typer(
    help="smartpm - one safe, reversible CLI for every package ecosystem.",
    epilog="New to smartpm? Start with: smartpm help   (step-by-step guides; smartpm help commands lists everything)",
    no_args_is_help=True,
    add_completion=True,  # --install-completion / --show-completion (bash, zsh, fish, PowerShell)
)
snapshot_app = typer.Typer(help="Save and compare machine snapshots.", no_args_is_help=True)
app.add_typer(snapshot_app, name="snapshot")
policy_app = typer.Typer(help="Show the organisation policy smartpm enforces.", no_args_is_help=True)
app.add_typer(policy_app, name="policy")
bundle_app = typer.Typer(help="Offline installs: download a setup file's packages into a folder, install them without internet.",
                         no_args_is_help=True)
app.add_typer(bundle_app, name="bundle")
server_app = typer.Typer(help="Central dashboard for many machines: start it, show the join code, manage sign-ins.",
                         no_args_is_help=True)
app.add_typer(server_app, name="server")

console = Console(highlight=False, soft_wrap=False)
err_console = Console(stderr=True, highlight=False)
STATE: dict[str, Any] = {"json": False, "yes": False, "silent": False}

def make_table(*headers: str) -> Table:
    """A table whose long cells wrap instead of ending in "...", so redirected output and old
    consoles never show a replacement character for the ellipsis."""
    table = Table()
    for header in headers:
        table.add_column(header, overflow="fold")
    return table


def short_ts(ts: str) -> str:
    """"2026-12-14T06:46:12+00:00" -> "2026-12-14 06:46:12" (tables say UTC in the header)."""
    return (ts or "")[:19].replace("T", " ")


VERDICT_STYLE = {Verdict.ALLOW: "green", Verdict.CAUTION: "yellow", Verdict.BLOCK: "red"}


def default_engine() -> Engine:
    """Build the real engine (tests replace ``engine_factory``)."""
    import os

    registry = Registry()
    engine = Engine(registry, StateDB(db_path()), SafetyChecker(registry.http),
                    policy=load_policy(registry.http), audit=AuditLog())
    engine.footprints = not os.environ.get("SMARTPM_NO_FOOTPRINT")
    return engine


engine_factory: Callable[[], Engine] = default_engine


# ----- helpers -------------------------------------------------------------
def emit_json(data: Any) -> None:
    """Write JSON to stdout (no Rich markup)."""
    sys.stdout.write(json.dumps(to_dict(data), indent=2, default=str) + "\n")


def dashboard_after(outcomes: list) -> dict[str, Any] | None:
    """After a change: send a fresh report to the central dashboard (in the background) and show its link."""
    from smartpm import agent

    done = [o for o in outcomes if getattr(o, "ok", False) and not getattr(o, "skipped", False)]
    if not done:
        return None
    from smartpm import updatecheck

    updatecheck.forget({f"{o.ecosystem}:{o.name}" for o in done if o.op in ("upgrade", "uninstall")})
    cfg = agent.load()
    if not cfg:
        return None
    sent = agent.report_in_background()
    board = {"link": agent.link_for(cfg), "username": cfg.get("username"), "report_sent": sent}
    if not STATE["json"]:
        console.print(f"Your dashboard: {board['link']}  (sign in as {board['username']})", markup=False, soft_wrap=True)
    return board


def handle_errors(func: Callable[..., Any]) -> Callable[..., Any]:
    """Turn SmartpmError into a clear message, a fix hint and an exit code."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        STATE["ran"] = True
        try:
            return func(*args, **kwargs)
        except SmartpmError as exc:
            STATE["error"] = (exc.message, exc.hint, "blocked" if exc.exit_code == EXIT_BLOCKED else "error")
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


COOLDOWN_OPT = typer.Option(None, "--cooldown", min=0, help="Skip releases younger than N days (default 7, or the policy's cooldown_days; 0 = off).")
SCRIPTS_OPT = typer.Option(False, "--allow-scripts", help="Let npm run install scripts (blocked by default).")


def supply_options(engine: Engine, cooldown: int | None, allow_scripts: bool) -> Engine:
    """Apply --cooldown / --allow-scripts to this command's engine."""
    engine.cooldown_override = cooldown
    engine.allow_scripts_override = allow_scripts
    return engine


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


IMPACT_STYLE = {"none": "green", "low": "green", "medium": "yellow", "high": "red", "severe": "bold red"}


def print_safety(name: str, report: SafetyReport, details: bool = False) -> None:
    """Human-readable safety report. ``details``: every advisory (``smartpm check``), else the worst 3."""
    style = VERDICT_STYLE[report.verdict]
    console.print(f"[{style}]{report.verdict.value}[/{style}]  {name}   risk {report.risk}/100")
    for reason in report.reasons:
        console.print(f"  - {reason}", markup=False)
    if report.advisories:
        shown = report.advisories if details else report.advisories[:3]
        table = make_table("Advisory", "Severity", "CVSS", "Fixed in", "What it is")
        for a in shown:
            table.add_row(a.id, "MALWARE" if a.malicious else a.severity.lower(), "" if a.score is None else str(a.score),
                          a.fixed or "no fix yet", a.summary or "-")
        console.print(table)
        if len(shown) < len(report.advisories):
            console.print(f"  ... {len(report.advisories) - len(shown)} more: smartpm check {name}", style="dim", markup=False)
    if report.impact and report.advisories:
        lvl = report.impact["level"]
        console.print(f"  Impact on this machine: [{IMPACT_STYLE.get(lvl, 'yellow')}]{lvl.upper()}[/{IMPACT_STYLE.get(lvl, 'yellow')}]")
        for point in report.impact["points"]:
            console.print(f"    - {point}", markup=False)
    notes = [sig for sig in (report.maintainer or {}).get("signals", []) if sig["level"] == "note"]
    m = report.maintainer or {}
    if details and (m.get("publisher") or m.get("repo") or notes):
        who = f"published by {m['publisher']}" if m.get("publisher") else ""
        repo = m.get("repo") or {}
        state = "archived" if repo.get("archived") else "gone" if repo.get("missing") else "active" if repo else ""
        bits = [b for b in (who, f"repository {repo.get('repo')} ({state})" if repo else "") if b]
        console.print("  Maintainers: " + ("; ".join(bits) if bits else "no publisher data"), markup=False)
        for sig in notes:
            console.print(f"    - {sig['text']}", markup=False, style="dim")
    if report.policy:
        console.print("[red]POLICY BLOCK[/red]")
        for reason in report.policy:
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
        for note in o.notes:
            console.print(f"      {note}", markup=False, style="yellow")
    else:
        last = o.message.strip().splitlines()[-1] if o.message.strip() else ""
        label = "[yellow]UNDO[/yellow]" if o.rolled_back else "[red]FAIL[/red]"
        console.print(f"{label}  {ref}  ", markup=True, end="")
        console.print(last, markup=False)
        if o.hint:
            console.print("      [cyan]Fix:[/cyan] ", markup=True, end="")
            console.print(o.hint, markup=False)
    if o.verify is not None:
        for c in o.verify.checks:
            mark, style = ("ok", "dim") if c.ok else ("FAILED", "red") if c.ok is False else ("not checked", "dim")
            console.print(f"      check {mark}: {c.name}: {c.detail}", markup=False, style=style, soft_wrap=True)


VERIFY_OPT = typer.Option(True, "--verify/--no-verify",
                          help="Check the package still works after the upgrade (Python: import it; npm: its commands "
                               "parse) and put the old version back if it broke.")
TEST_OPT = typer.Option(None, "--test", help='Also run your own tests before and after, e.g. --test "pytest -q"; '
                                              "a failure after the upgrade undoes it.")
NO_ROLLBACK_OPT = typer.Option(False, "--no-rollback", help="When a check fails, keep the new version (report only).")


def supply_verifier(engine: Engine, verify: bool, test: str | None, no_rollback: bool) -> Engine:
    """--verify / --test / --no-rollback for this command's engine."""
    from pathlib import Path

    from smartpm.verify import Verifier

    engine.verifier = Verifier(test, str(Path.cwd()), rollback=not no_rollback) if verify or test else None
    return engine


def outcomes_exit(outcomes: list[ActionOutcome]) -> int:
    """0 all ok; 3 some ok, some not; 2 nothing ok and every failure a refusal (policy/safety); else 1."""
    failed = [o for o in outcomes if not o.ok]
    if not failed:
        return 0
    STATE["failures"] = [(o.message if f"{o.ecosystem}:{o.name}" in (o.message or "") else
                          f"{o.ecosystem}:{o.name}: {o.message}".strip(), o.hint) for o in failed]
    if len(failed) < len(outcomes):
        return EXIT_PARTIAL
    return EXIT_BLOCKED if all(o.blocked for o in failed) else EXIT_FAILED


# ----- global options ------------------------------------------------------
@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="Machine-readable JSON output."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Answer yes to prompts (unattended)."),
    silent: bool = typer.Option(False, "--silent", "-s", help="Print only errors (and --json output). For scripts and scheduled tasks."),
    no_color: bool = typer.Option(False, "--no-color", help="Plain text without colours (also: NO_COLOR=1)."),
    version: bool = typer.Option(False, "--version", help="Show version and exit.", is_eager=True),
) -> None:
    """Global options."""
    if version:
        console.print(f"smartpm {__version__}")
        raise typer.Exit()
    STATE["json"] = json_out
    STATE["yes"] = yes
    STATE["silent"] = silent
    console.quiet = silent
    if no_color:
        console.no_color = err_console.no_color = True
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help(), markup=False)
        raise typer.Exit()
    if ctx.invoked_subcommand not in NO_LICENSE:
        license_notice()
    if ctx.invoked_subcommand not in NO_AUTO_JOIN:
        auto_join_notice()
    if ctx.invoked_subcommand not in NO_UPDATE_NOTICE:
        update_notice()


#: Commands that never join the dashboard by themselves (they manage it, or only explain).
NO_AUTO_JOIN = {"server", "join", "link", "report", "help", "completion", "self-update"}
#: Commands that do not create this machine's license file (they only explain).
NO_LICENSE = {"help", "completion"}
#: Commands that do not print the "updates available" line (they show updates themselves, or run unattended).
NO_UPDATE_NOTICE = {"help", "completion", "updates", "outdated", "upgrade", "self-update", "report", "server", "serve"}


def update_notice() -> None:
    """One line when updates are waiting (from the daily background check), at most every few hours."""
    from smartpm import updatecheck

    try:
        if STATE["silent"] or STATE["json"]:  # scripts: keep the daily check going, print nothing
            updatecheck.refresh_in_background()
            return
        text = updatecheck.notice()
    except Exception:  # the notice must never break the command
        return
    if text:
        err_console.print(text, style="yellow", markup=False, soft_wrap=True)


def license_notice() -> None:
    """Create this machine's ``smartpm.licp`` on its first smartpm command, and say so once.

    An existing license file is always reused (reinstalling smartpm keeps it), so this prints
    nothing on later commands.
    """
    from smartpm import licensefile

    try:
        lic, created, note = licensefile.ensure()
    except OSError as exc:
        if not STATE["silent"] and not STATE["json"]:
            err_console.print(f"Could not create the smartpm license file: {exc}", style="dim", markup=False)
        return
    if STATE["silent"] or STATE["json"]:
        return
    if note:
        err_console.print(note, style="yellow", markup=False, soft_wrap=True)
    if created:
        err_console.print(f"smartpm license created for this machine: {lic.key}", markup=False)
        err_console.print(f"  Saved in {licensefile.license_path()}. Reinstalling smartpm reuses it. "
                          "Details and usage: smartpm license", style="dim", markup=False, soft_wrap=True)


def auto_join_notice() -> None:
    """Join the admin's dashboard on this machine's first smartpm command, and say so once."""
    from smartpm import agent

    got = agent.auto_join()
    if not got or STATE["silent"]:
        return
    if "error" in got:
        err_console.print(f"Could not join the smartpm dashboard ({got.get('server') or 'server'}): {got['error']} "
                          "smartpm tries again later; or run: smartpm join <server> --code <code>",
                          style="dim", markup=False, soft_wrap=True)
        return
    print_login("This machine joined your organisation's smartpm dashboard.", got["username"], got["password"],
                got["link"], out=err_console)


# ----- commands ------------------------------------------------------------
@app.command()
@handle_errors
def doctor(
    fix_path: bool = typer.Option(False, "--fix-path", help="Add the folder holding the smartpm command to your user PATH (no admin)."),
) -> None:
    """Check which package managers are available and how to install missing ones."""
    from smartpm import selfpath

    me = selfpath.find_self()
    if fix_path:
        note = selfpath.fix_path(me)
        now = selfpath.this_window(me)
        if STATE["json"]:
            emit_json({"command": me.as_dict(), "result": note, "this_window": now})
        else:
            console.print(note, markup=False)
            if now:
                console.print("Or, to use it in THIS window right away, paste:", markup=False)
                for shell, line in now.items():
                    console.print(f"  {shell:11} {line}", markup=False, soft_wrap=True)
        return
    from smartpm import status

    engine = engine_factory()
    rows = status.backend_rows(engine)
    env = status.environment()
    if STATE["json"]:
        emit_json({"environment": env, "command": me.as_dict(), "backends": rows})
        return
    for k, v in env.items():
        console.print(f"{k:17} {v if v is not None else 'unknown'}", markup=False)
    if me.problem:
        err_console.print(f"[yellow]warning:[/yellow] {escape(me.hint() or '')}")
    if env["execution_policy"] in ("Restricted", "AllSigned"):
        console.print("[yellow]PowerShell scripts are blocked; Scoop needs:[/yellow] Set-ExecutionPolicy -Scope CurrentUser RemoteSigned")
    table = make_table("Ecosystem", "Status", "Version / how to install")
    for r in rows:
        if not r["supported"]:
            table.add_row(r["ecosystem"], "[dim]n/a on this OS[/dim]", "")
        elif r["available"] and r["hint"]:
            table.add_row(r["ecosystem"], "[yellow]ok (PATH)[/yellow]", f"{r['version'] or 'unknown'} - {r['hint']}")
        elif r["available"]:
            table.add_row(r["ecosystem"], "[green]ok[/green]", r["version"] or "unknown")
        else:
            fix = r["smartpm_fix"] or r["hint"] or ""
            table.add_row(r["ecosystem"], "[yellow]missing[/yellow]", escape(fix))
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
    table = make_table("Ref", "Version", "Name / description")
    for r in results:
        desc = r.display_name or next(iter((r.description or "").strip().splitlines()), "")
        table.add_row(f"{r.ecosystem}:{r.name}", r.version or "", desc[:70] + ("..." if len(desc) > 70 else ""))
    console.print(table)
    for w in warnings:
        err_console.print(f"[yellow]warning:[/yellow] {w}")


def print_markdown(text: str) -> None:
    """Rich Markdown, with plain '-' bullets when the console can't show '•' (old code pages, redirects)."""
    from rich.markdown import Markdown

    if "utf" in (console.encoding or "").lower():
        console.print(Markdown(text))
        return
    with console.capture() as cap:
        console.print(Markdown(text))
    console.out(cap.get().replace("\u2022", "-"), end="", highlight=False)


@app.command("help")
@handle_errors
def help_cmd(topic: Optional[str] = typer.Argument(None, help="A topic (start, find, install, ...), a command name, or 'commands'.")) -> None:
    """Step-by-step guide: how to find packages, install, update, undo, and what every command does."""
    import textwrap

    from smartpm import guide

    topics = [{"topic": t.key, "title": t.title, "summary": t.summary} for t in guide.TOPICS]
    groups = [{"group": g, "commands": [{"command": c, "purpose": p} for c, p in cmds]} for g, cmds in guide.COMMAND_GROUPS]
    if topic is None:
        if STATE["json"]:
            emit_json({"topics": topics, "commands": groups})
            return
        print_markdown(textwrap.dedent("""
            # smartpm help

            One safe, reversible tool for every package manager. Pick a topic:
            """))
        table = make_table("Type this", "To learn")
        for t in guide.TOPICS:
            table.add_row(f"smartpm help {t.key}", f"{t.title}: {t.summary}")
        table.add_row("smartpm help commands", "Every command, grouped by what it does")
        console.print(table)
        print_markdown(textwrap.dedent("""
            **Quick start**

                smartpm doctor                          # what this computer has
                smartpm find 7zip                       # find a package + its install command
                smartpm install winget:7zip.7zip --dry-run
                smartpm install winget:7zip.7zip
                smartpm rollback                        # undo the last change

            Every command also has its own options: `smartpm <command> --help`.
            """))
        return
    key = topic.strip().lower()
    if key in ("commands", "command", "all", "list-commands"):
        if STATE["json"]:
            emit_json({"commands": groups})
            return
        for g, cmds in guide.COMMAND_GROUPS:
            table = make_table(g, "What it does")
            for c, p in cmds:
                table.add_row(f"smartpm {c}", p)
            console.print(table)
        console.print("Options of one command: smartpm <command> --help    Guides: smartpm help <topic>", markup=False)
        return
    found = guide.topic(key)
    command_purpose = next((p for _, cmds in guide.COMMAND_GROUPS for c, p in cmds if c == key), None)
    if found is None and command_purpose is not None:
        if STATE["json"]:
            emit_json({"command": key, "purpose": command_purpose, "options": f"smartpm {key} --help"})
            return
        console.print(f"smartpm {key}: {command_purpose}", markup=False)
        console.print(f"Its options: smartpm {key} --help", markup=False)
        return
    if found is None:
        raise SmartpmError(f"No help topic '{topic}'.",
                           hint="Topics: " + ", ".join(t.key for t in guide.TOPICS) + ", commands  (or just: smartpm help)")
    body = textwrap.dedent(found.body).strip()
    if STATE["json"]:
        emit_json({"topic": found.key, "title": found.title, "summary": found.summary, "text": body})
        return
    print_markdown(f"# {found.title}\n\n{body}")
    others = [t.key for t in guide.TOPICS if t.key != found.key]
    console.print(f"\nMore: smartpm help <{'|'.join(others)}|commands>", markup=False, soft_wrap=True)


#: True when a person is at the keyboard (find then offers to install a hit). Tests replace it.
def interactive() -> bool:
    return bool(sys.stdin and sys.stdin.isatty() and sys.stdout.isatty())


@app.command("find")
@handle_errors
def find_cmd(
    query: list[str] = typer.Argument(..., help="What to look for, e.g. 7zip  or  pdf reader"),
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Only these package managers."),
    limit: int = typer.Option(5, "--limit", min=1, max=50, help="Results per package manager."),
) -> None:
    """Find a package by name and show the exact command to install it (best matches first)."""
    from smartpm import find

    text = " ".join(query).strip()
    if not text:
        raise SmartpmError("Tell smartpm what to find.", hint="e.g. smartpm find 7zip")
    engine = engine_factory()
    result = find.find(engine, text, ecos(eco), limit)
    if STATE["json"]:
        emit_json(result.as_dict())
        return
    if not result.hits:
        console.print(f"Nothing found for '{text}'.", markup=False)
        console.print(f'Try another word, or find software by what it does: smartpm recommend "{text}"', markup=False)
    else:
        table = make_table("#", "Install command", "Version", "About")
        for i, h in enumerate(result.hits, 1):
            table.add_row(str(i), escape(h.install), escape(h.version or ""), escape(h.about))
        console.print(table)
        console.print("Copy a command to install it. Check one first: smartpm install <ref> --dry-run", markup=False)
    for w in result.warnings:
        err_console.print(f"[yellow]warning:[/yellow] {escape(w)}")
    if result.not_searched:
        names = ", ".join(e for e, _ in result.not_searched)
        console.print(f"[dim]Not searched (not installed here): {escape(names)}. "
                      f"smartpm doctor shows how to add them.[/dim]")
    if result.hits and interactive():
        answer = typer.prompt("Install one now? Type its number, or press Enter to skip", default="", show_default=False).strip()
        if answer:
            if not answer.isdigit() or not 1 <= int(answer) <= len(result.hits):
                raise SmartpmError(f"'{answer}' is not one of the numbers above.", hint=f"Pick 1-{len(result.hits)}, or press Enter to skip.")
            hit = result.hits[int(answer) - 1]
            install([hit.install.split(" ", 2)[2].strip('"')], force=False, dry_run=False, project=False,
                    cooldown=None, allow_scripts=False)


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
        emit_json({"ref": f"{backend.name}:{name}", "verdict": report.verdict, "reasons": report.reasons,
                   "policy": report.policy, "risk": report.risk, "impact": report.impact,
                   "advisories": report.advisories, "maintainer": report.maintainer, "facts": report.facts})
    else:
        print_safety(f"{backend.name}:{name}", report, details=True)
    if report.verdict is Verdict.BLOCK or report.policy:
        raise typer.Exit(EXIT_BLOCKED)


def bootstrap_missing(engine: Engine, refs: list, dry_run: bool, force: bool, outcomes: list[ActionOutcome]) -> dict[str, str]:
    """Offer to install a missing package manager (Node.js for npm:, Python for pip:, ...) first.

    Returns {ecosystem: reason} for ecosystems whose packages must be skipped in this run
    (dry-run, declined, the runtime install failed, or it needs a new terminal).
    """
    from smartpm import bootstrap

    skip: dict[str, str] = {}
    seen: set[str] = set()
    for ref in refs:
        if not ref.ecosystem:
            continue
        try:
            eco = canonical_ecosystem(ref.ecosystem)
        except SmartpmError:
            continue
        if eco in seen:
            continue
        seen.add(eco)
        boot = bootstrap.plan_for(engine, eco)
        if boot is None or not boot.automatic:
            continue  # works already, or no automatic way: the normal error explains the fix
        what = " ".join(boot.refs)
        if not STATE["json"]:
            console.print(f"[yellow]{escape(boot.problem)}[/yellow] {eco} packages need {escape(boot.needs)}.")
            console.print(f"  smartpm can install it first: {escape(what)}", markup=False)
        if dry_run:
            for r in boot.refs:
                outcomes.append(ActionOutcome(r.split(":", 1)[0], r.split(":", 1)[1], "install", True,
                                              message=f"dry-run: would install first ({boot.needs}, needed for {eco})", skipped=True))
            skip[eco] = f"dry-run: needs {boot.needs} first ({what}); the plan for this package appears once it is installed."
            if not STATE["json"]:
                console.print(f"  dry-run: would install {what} first, then your {eco} packages. Nothing was changed.", markup=False)
            continue
        if not confirm(f"Install {boot.needs} first ({what})?"):
            skip[eco] = f"{boot.needs} is needed for {eco} packages. Install it: smartpm install {what}"
            continue
        ok = True
        for r in boot.refs:
            try:
                outcome = engine.install(parse_ref(r), force=force)
            except SmartpmError as exc:
                outcome = ActionOutcome(r.split(":", 1)[0], r.split(":", 1)[1], "install", False, message=exc.message,
                                        hint=exc.hint, blocked=exc.exit_code == EXIT_BLOCKED)
            outcomes.append(outcome)
            if not STATE["json"]:
                print_outcome(outcome)
            ok = ok and outcome.ok
        if not ok:
            skip[eco] = f"{boot.needs} could not be installed, so {eco} packages were skipped."
            continue
        bootstrap.refresh_path()
        if engine.registry.get(eco).unavailable_reason() is not None:
            step = bootstrap.follow_up(eco)
            skip[eco] = (f"{boot.needs} is installed; open a new terminal and run the same command again."
                         + (f" {step}" if step else ""))
        elif not STATE["json"]:
            console.print(f"{boot.needs} is ready; continuing.", markup=False)
    return skip


@app.command()
@handle_errors
def install(
    refs: list[str],
    force: bool = typer.Option(False, help="Install even if the safety check says BLOCK."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan only."),
    project: bool = PROJECT_OPT,
    cooldown: Optional[int] = COOLDOWN_OPT,
    allow_scripts: bool = SCRIPTS_OPT,
) -> None:
    """Install packages: smartpm install git npm:typescript pip:requests@2.31.0"""
    engine = supply_options(engine_factory(), cooldown, allow_scripts)
    outcomes: list[ActionOutcome] = []
    blocked = False
    wait_for = bootstrap_missing(engine, [ref_of(raw, project) for raw in refs], dry_run, force, outcomes)
    for raw in refs:
        ref = ref_of(raw, project)
        if ref.ecosystem and canonical_ecosystem(ref.ecosystem) in wait_for:
            reason = wait_for[canonical_ecosystem(ref.ecosystem)]
            outcomes.append(ActionOutcome(canonical_ecosystem(ref.ecosystem), ref.name, "install", dry_run,
                                          message=reason, skipped=dry_run))
            if not STATE["json"] and not dry_run:
                err_console.print(f"[yellow]Skipped {escape(raw)}:[/yellow] {escape(reason)}")
            continue
        backend, name, report = engine.check(ref)
        plan = backend.plan(name, ref.version)
        chosen = ref.version
        if ref.version is None and plan.action == "install":
            pick = engine.cooldown(backend, report.facts)
            if pick.version:
                chosen = pick.version
                plan = backend.plan(name, pick.version)
            if pick.note:
                plan.notes.append(("WARNING: " if pick.blocked else "") + pick.note)
        ready = None
        if plan.action != "noop":
            ready = engine.readiness(backend, name, chosen, report.facts, explicit=ref.version is not None)
            if ready.version and ready.version != chosen:
                notes_so_far = plan.notes
                plan = backend.plan(name, ready.version)
                plan.notes[:0] = notes_so_far
            plan.notes.extend(ready.notes())
        would_block = bool(ready and ready.blocked and not force)
        script_note = None if would_block else engine.script_note(backend, name, report.facts)
        if script_note:
            plan.notes.append(script_note)
        label = f"{backend.name}:{name}"
        if not STATE["json"]:
            print_safety(label, report)
            console.print(f"  plan: {plan.action} {plan.from_version or '-'} -> {plan.to_version or 'latest'}", markup=False)
            for note in plan.notes:
                if note.startswith("BLOCKED"):
                    if dry_run or not would_block:
                        console.print(f"  [red]{escape(note)}[/red]")
                else:
                    console.print(f"  [yellow]{escape(note)}[/yellow]" if note.startswith("WARNING") else f"  note: {escape(note)}")
        if dry_run:
            if would_block:
                message, _fix = ready.block_message()  # type: ignore[union-attr]
                outcomes.append(ActionOutcome(backend.name, name, "install", False, plan.from_version, plan.to_version,
                                              f"dry-run: would not install: {message}", safety=report, blocked=True, notes=plan.notes))
            else:
                outcomes.append(ActionOutcome(backend.name, name, "install", True, plan.from_version, plan.to_version, f"dry-run: {plan.action}",
                                              safety=report, skipped=True, notes=plan.notes))
            continue
        if report.policy:
            blocked = True
            outcomes.append(ActionOutcome(backend.name, name, "install", False, message="Blocked by policy: " + " ".join(report.policy),
                                          safety=report, blocked=True))
            try:  # records the refusal in history and the audit log
                engine.install(ref, force=force, safety=report)
            except SmartpmError:
                pass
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
            outcomes.append(ActionOutcome(backend.name, name, "install", False, message=exc.message, safety=report,
                                          hint=exc.hint, blocked=exc.exit_code == EXIT_BLOCKED))
            continue
        outcome.notes = [n for n in plan.notes if n not in outcome.notes] + outcome.notes
        outcomes.append(outcome)
        if not STATE["json"]:
            print_outcome(outcome)
    board = dashboard_after(outcomes)
    if STATE["json"]:
        emit_json({"results": outcomes, **({"dashboard": board} if board else {})})
    code = outcomes_exit(outcomes)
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
            outcomes.append(ActionOutcome(ref.ecosystem or "?", ref.name, "uninstall", False, message=exc.message,
                                          hint=exc.hint))
        if not STATE["json"]:
            print_outcome(outcomes[-1])
    board = dashboard_after(outcomes)
    if STATE["json"]:
        emit_json({"results": outcomes, **({"dashboard": board} if board else {})})
    raise typer.Exit(outcomes_exit(outcomes))


@app.command()
@handle_errors
def upgrade(
    refs: Optional[list[str]] = typer.Argument(None),
    all_: bool = typer.Option(False, "--all", help="Upgrade everything outdated in every ecosystem."),
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="With --all: limit to ecosystem(s)."),
    project: bool = PROJECT_OPT,
    cooldown: Optional[int] = COOLDOWN_OPT,
    allow_scripts: bool = SCRIPTS_OPT,
    explain: bool = typer.Option(False, "--explain", help="First summarise the changelog, breaking changes and affected project files."),
    verify: bool = VERIFY_OPT,
    test: Optional[str] = TEST_OPT,
    no_rollback: bool = NO_ROLLBACK_OPT,
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be upgraded; change nothing."),
) -> None:
    """Upgrade packages to their latest version (pins are respected); a package that breaks is put back."""
    engine = supply_verifier(supply_options(engine_factory(), cooldown, allow_scripts), verify, test, no_rollback)
    if dry_run:
        upgrade_preview(engine, refs or [], all_, ecos(eco), project)
        return
    explanations: list = []
    if explain:
        if all_ or not refs:
            raise SmartpmError("--explain works on named packages.", hint="smartpm upgrade pip:requests --explain")
        explanations = explain_refs(engine, [ref_of(r, project) for r in refs])
        if not STATE["json"]:
            for exp in explanations:
                print_explanation(exp)
        if not confirm("Upgrade now?"):
            if STATE["json"]:
                emit_json({"explanations": explanations, "results": []})
            else:
                console.print("Not upgraded.", markup=False)
            raise typer.Exit(0)
    if all_ and project:
        raise SmartpmError("--all cannot be combined with --project yet.", hint="smartpm outdated --project, then smartpm upgrade --project <ref>...")
    if all_:
        notify = None if STATE["json"] else (lambda m: console.print(m, markup=False))
        outcomes = engine.upgrade_all(ecos(eco), notify).outcomes
    elif refs:
        outcomes = []
        for raw in refs:
            ref = ref_of(raw, project)
            try:
                outcomes.append(engine.upgrade(ref))
            except SmartpmError as exc:
                outcomes.append(ActionOutcome(ref.ecosystem or "?", ref.name, "upgrade", False, message=exc.message,
                                              hint=exc.hint, blocked=isinstance(exc, BlockedError)))
    else:
        raise SmartpmError("Nothing to upgrade.", hint="smartpm upgrade <pkg>   or   smartpm upgrade --all")
    summary = {"upgraded": sum(1 for o in outcomes if o.ok and not o.skipped), "skipped": sum(1 for o in outcomes if o.skipped),
               "blocked": sum(1 for o in outcomes if o.blocked), "rolled_back": sum(1 for o in outcomes if o.rolled_back),
               "failed": sum(1 for o in outcomes if not o.ok and not o.blocked and not o.rolled_back)}
    if not STATE["json"]:
        for o in outcomes:
            print_outcome(o)
        console.print(f"{summary['upgraded']} upgraded, {summary['skipped']} skipped, {summary['blocked']} blocked, "
                      f"{summary['rolled_back']} rolled back, {summary['failed']} failed.")
    board = dashboard_after(outcomes)
    if STATE["json"]:
        emit_json({"results": outcomes, "summary": summary, **({"explanations": explanations} if explanations else {}),
                   **({"dashboard": board} if board else {})})
    raise typer.Exit(outcomes_exit(outcomes))


def upgrade_preview(engine: Engine, refs: list[str], all_: bool, eco: list[str] | None, project: bool) -> None:
    """``upgrade --dry-run``: what would be upgraded, without changing anything."""
    rows: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    if all_:
        for backend in engine.registry.available():
            if eco and backend.name not in eco:
                continue
            try:
                for pkg in backend.outdated():
                    pinned = bool(pkg.pinned or engine.db.get_pin(backend.name, pkg.name))
                    rows.append({"ref": f"{backend.name}:{pkg.name}", "current": pkg.current, "latest": pkg.latest,
                                 "action": "skip (pinned)" if pinned else "upgrade"})
            except Exception as exc:
                errors[backend.name] = str(exc)
    elif refs:
        for raw in refs:
            backend, name = engine.resolve_installed(ref_of(raw, project))
            current = backend.installed_version(name)
            pinned = engine.db.get_pin(backend.name, name)
            plan = backend.plan(name) if current else None
            latest = plan.to_version if plan else None
            action = ("not installed" if current is None else "skip (pinned)" if pinned
                      else "up to date" if latest in (None, current) else "upgrade")
            rows.append({"ref": f"{backend.name}:{name}", "current": current, "latest": latest, "action": action})
    else:
        raise SmartpmError("Nothing to upgrade.", hint="smartpm upgrade <pkg> --dry-run   or   smartpm upgrade --all --dry-run")
    todo = sum(1 for r in rows if r["action"] == "upgrade")
    checked = "checked after each upgrade and put back if it breaks" if engine.verifier else "not checked (--no-verify)"
    if STATE["json"]:
        emit_json({"dry_run": True, "plan": rows, "upgrades": todo, "verify": bool(engine.verifier), "errors": errors})
        return
    if rows:
        table = make_table("Ref", "Installed", "Newest", "Would")
        for r in rows:
            table.add_row(r["ref"], r["current"] or "-", r["latest"] or "?", r["action"])
        console.print(table)
    for name, err in errors.items():
        console.print(f"{name}: could not check ({err})", style="dim", markup=False, soft_wrap=True)
    console.print(f"Dry run: {todo} package(s) would be upgraded ({checked}); the update cooldown may pick a slightly "
                  "older release. Nothing was changed.", markup=False, soft_wrap=True)


def explain_refs(engine: Engine, refs: list) -> list:
    """An Explanation per installed package: release notes, project usages, Claude's summary."""
    from pathlib import Path

    from smartpm import explain as explain_mod

    advisor = ClaudeAdvisor.from_env()
    out = []
    for ref in refs:
        backend, name = engine.resolve_installed(ref)
        current = backend.installed_version(name)
        if current is None:
            raise SmartpmError(f"{backend.name}:{name} is not installed.", hint=f"smartpm install {backend.name}:{name}")
        facts = backend.facts(name)
        pick = engine.cooldown(backend, facts)
        target = pick.version or facts.latest_version
        if target is None:
            raise SmartpmError(f"Could not find the latest version of {backend.name}:{name}.")
        info = backend.info(name)
        if not STATE["json"]:
            console.print(f"Reading release notes for {backend.name}:{name} {current} -> {target}...", markup=False, style="dim")
        exp = explain_mod.explain(backend.http, backend.name, name, current, target, info.repository if info else None,
                                  Path.cwd(), advisor)
        if advisor is None:
            exp.error = ("No summary: Claude is not configured. Run `ant auth login` and set ANTHROPIC_AUTH_TOKEN, "
                         "or set ANTHROPIC_API_KEY. Release notes and usages are shown as found.")
        out.append(exp)
    return out


def print_explanation(exp) -> None:
    """Human-readable --explain output."""
    console.print(f"\n{exp.ecosystem}:{exp.name}  {exp.current} -> {exp.target}", markup=False, style="bold")
    if exp.current == exp.target:
        console.print("  Already the newest version (after the cooldown).", markup=False)
        return
    if exp.summary:
        risk = {"low": "green", "medium": "yellow", "high": "red"}.get(exp.risk or "", "white")
        console.print(f"  Risk: [{risk}]{exp.risk or 'unknown'}[/{risk}]" + ("  (cached)" if exp.cached else ""))
        console.print(f"  {exp.summary}", markup=False)
        for b in exp.breaking_changes:
            console.print(f"  - {b['change']}", markup=False, style="yellow")
            if b.get("action"):
                console.print(f"    do: {b['action']}", markup=False)
        if exp.affected_files:
            console.print("  Files that may need changes:", markup=False)
            for f in exp.affected_files:
                console.print(f"    {f['path']}: {f['why']}", markup=False)
    if exp.error:
        console.print(f"  {exp.error}", markup=False, style="dim")
    if not exp.summary:
        if exp.notes:
            lines = exp.notes.splitlines()
            console.print(f"  Release notes ({exp.notes_source}):", markup=False)
            for line in lines[:40]:
                console.print(f"    {line}", markup=False)
            if len(lines) > 40:
                console.print(f"    ... {len(lines) - 40} more lines", markup=False, style="dim")
        else:
            console.print("  No release notes found for this range.", markup=False)
        if exp.usages:
            console.print("  Used in this project:", markup=False)
            for u in exp.usages[:20]:
                console.print(f"    {u.path}:{u.line}  {u.text}", markup=False)
    elif exp.notes_source:
        console.print(f"  Source: {exp.notes_source}", markup=False, style="dim")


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
    table = make_table("Ref", "Version")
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
    table = make_table("Ref", "Installed", "Latest", "Pinned")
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
    table = make_table("Ref", "Version", "Since")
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
    table = make_table("#", "When (UTC)", "Op", "Ref", "From", "To", "Status")
    for e in entries:
        table.add_row(str(e.id), short_ts(e.ts), e.op, f"{e.ecosystem}:{e.name}", e.from_version or "-", e.to_version or "-", e.status)
    console.print(table)


@app.command()
@handle_errors
def activity(
    limit: int = typer.Option(30, help="Number of commands."),
    problems: bool = typer.Option(False, "--problems", help="Only commands that failed, were blocked or crashed."),
) -> None:
    """Show the smartpm commands run on this machine and the errors they hit (newest first)."""
    from smartpm import activity as act

    entries = act.recent(act.KEEP)
    if problems:
        entries = act.problems(entries)
    entries = entries[:limit]
    if STATE["json"]:
        emit_json({"activity": entries, "log": str(act.log_path())})
        return
    if not entries:
        console.print("No problems recorded." if problems else "No commands recorded yet.")
        return
    table = make_table("When (UTC)", "Result", "Command", "Error / fix")
    style = {"ok": "green", "blocked": "yellow", "usage": "yellow", "cancelled": "dim"}
    for e in entries:
        kind = e.get("kind") or "?"
        detail = "\n".join(x for x in (e.get("error"), ("Fix: " + e["hint"]) if e.get("hint") else None,
                                         ("At: " + e["where"]) if e.get("where") else None) if x)
        table.add_row(short_ts(e.get("when") or ""), f"[{style.get(kind, 'red')}]{kind}[/]",
                      escape("smartpm " + (e.get("args") or "")), escape(detail or "-"))
    console.print(table)
    if any(e.get("kind") not in ("ok", None) for e in entries) and agent_joined():
        console.print("Problems are also shown to your admin on the dashboard.", style="dim")


def agent_joined() -> bool:
    from smartpm import agent

    try:
        return agent.load() is not None
    except Exception:
        return False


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


#: Builds the optional Claude advisor (None when no key is set). Tests replace it.
advisor_factory: Callable[[], Optional[ClaudeAdvisor]] = ClaudeAdvisor.from_env


@app.command("recommend")
@handle_errors
def recommend_cmd(
    task: str,
    limit: int = typer.Option(5, help="Max options."),
    explain_score: bool = typer.Option(False, "--explain-score", help="Show how each score is made up."),
    ai: bool = typer.Option(False, "--ai", help="Also ask Claude (needs ANTHROPIC_API_KEY), even when the catalog has matches."),
    refresh: bool = typer.Option(False, "--refresh", help="Ask Claude again instead of using the cached answer."),
) -> None:
    """Recommend verified packages for a task, ranked for this machine."""
    engine = engine_factory()
    advisor = advisor_factory()
    if ai and advisor is None:
        raise SmartpmError("--ai needs Claude credentials.",
                           hint="Set a key: $env:ANTHROPIC_API_KEY = '<key>'  (export ANTHROPIC_API_KEY=... on Linux/macOS)")
    result = rank(task, engine.registry, advisor=advisor, ask_llm=ai, refresh=refresh, os_name=setupfile.current_os(),
                  progress=None if STATE["json"] else (lambda m: console.print(m, style="dim", markup=False)))
    recs = result.recommendations[:limit]
    if STATE["json"]:
        emit_json({"task": task, "recommendations": recs, "claude": {
            "used": result.llm_used, "cached": result.llm_cached, "model": result.llm_model, "error": result.llm_error},
            "rejected": result.rejected})
        if not recs:
            raise typer.Exit(EXIT_FAILED)
        return
    if result.llm_error:
        console.print(f"Claude: {result.llm_error}", style="yellow", markup=False)
    if not recs:
        hint = f"Try: smartpm search {task}"
        if advisor is None:
            hint += "   (or set ANTHROPIC_API_KEY so smartpm can ask Claude)"
        raise SmartpmError(f"No verified recommendation for '{task}'.", hint=hint)
    cols = ["Score", "Ref", "Why", "Manager", "Source"]
    if explain_score:
        cols += ["Task", "Mgr", "Inst", "Rank"]
    table = make_table(*cols)
    for r in recs:
        row = [f"{r.score:.0f}", f"{r.ecosystem}:{r.id}", r.why, "ok" if r.available else "missing",
               "catalog" if r.source == "catalog" else "Claude (verified)"]
        if explain_score:
            b = r.breakdown
            row += [f"{b['task_match']:g}", f"{b['manager_available']:g}", f"{b['already_installed']:g}", f"{b['rank']:g}"]
        table.add_row(*row)
    console.print(table)
    if explain_score:
        console.print("Score = Task (task match, up to 40; Claude suggestions 30) + Mgr (manager installed, 30) "
                      "+ Inst (already installed, 20) + Rank (list position, up to 10).", style="dim", markup=False)
        for line in result.rejected:
            console.print(f"Dropped Claude suggestion {line}", style="dim", markup=False)
    if result.llm_used and not result.llm_error:
        console.print(f"Claude ({result.llm_model}){' - cached answer' if result.llm_cached else ''}; "
                      "every suggestion was checked against its registry.", style="dim", markup=False)


REMOVAL_LABEL = {"safe": "SAFE TO REMOVE", "not_safe": "NOT SAFE TO REMOVE", "unknown": "UNKNOWN"}
REMOVAL_STYLE = {"safe": "green", "not_safe": "red", "unknown": "yellow"}


@app.command("why")
@handle_errors
def why_cmd(package: str, project: bool = PROJECT_OPT) -> None:
    """Who depends on PACKAGE (per ecosystem) and whether removing it is safe."""
    engine = engine_factory()
    reports = insight.why(engine.registry, engine.db, ref_of(package, project))
    if STATE["json"]:
        emit_json(reports)
        return
    for r in reports:
        console.print(f"{r.ecosystem}:{r.name} {r.installed_version or ''}".rstrip(), style="bold", markup=False)
        if r.dependents is None:
            console.print("  Depended on by: unknown", markup=False)
        else:
            console.print("  Depended on by: " + (", ".join(r.dependents) if r.dependents else "nothing"), markup=False)
        console.print(f"  {REMOVAL_LABEL[r.removal]}", style=REMOVAL_STYLE[r.removal], markup=False)
        for reason in r.reasons:
            console.print(f"  - {reason}", markup=False)


@app.command("duplicates")
@handle_errors
def duplicates_cmd(eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Only these ecosystems (two or more).")) -> None:
    """Find software installed through more than one package manager (e.g. git via winget AND scoop)."""
    engine = engine_factory()
    wanted = ecos(eco)
    installed = None
    if wanted:
        installed = {}
        for name in wanted:
            backend = engine.backend_for(name)
            installed[name] = backend.installed()
    groups = insight.find_duplicates(engine.registry, installed)
    if STATE["json"]:
        emit_json([{"software": g.software, "ecosystems": g.ecosystems, "packages": g.packages} for g in groups])
        return
    if not groups:
        console.print("No duplicates: no software is installed through more than one package manager.", markup=False)
        return
    table = make_table("Software", "Installed via", "Remove one with")
    for g in groups:
        via = "\n".join(f"{p.ecosystem}:{p.name} {p.version or ''}".rstrip() for p in g.packages)
        table.add_row(g.software, via, f"smartpm uninstall {g.packages[-1].ecosystem}:{g.packages[-1].name}")
    console.print(table)
    console.print(f"{len(groups)} duplicate(s). Two copies can shadow each other on PATH and update separately; "
                  "check `smartpm why <ref>` before removing one.", style="dim", markup=False)


@app.command("hardware")
@handle_errors
def hardware_cmd(advice: bool = typer.Option(True, "--advice/--no-advice", help="Also say which GPU build smartpm picks for PyTorch, TensorFlow and Ollama.")) -> None:
    """Show this machine's GPUs, driver, CUDA/ROCm/Vulkan support, and which builds smartpm will pick."""
    from smartpm import accel, hardware

    engine = engine_factory()
    pypi = engine.registry.get("pypi")
    hw = pypi._hardware()
    picks: dict[str, dict] = {}
    if advice:
        if pypi.available():
            for pkg in ("torch", "tensorflow"):
                choice = pypi.gpu_choice(pkg)
                if choice:
                    picks[f"pypi:{pkg}"] = {"build": choice.variant or "default", "args": choice.args, "notes": choice.notes, "warning": choice.warning}
        oll = accel.ollama_notes(hw)
        picks["ollama"] = {"build": "default", "args": [], "notes": oll.notes, "warning": oll.warning}
    if STATE["json"]:
        emit_json({**hardware.summary(hw), "advice": picks})
        return
    console.print(f"OS: {hw.os} {hw.arch}" + ("  (Apple Silicon)" if hw.apple_silicon else ""), markup=False)
    if hw.gpus:
        table = make_table("GPU", "Vendor", "Driver", "Memory", "Compute")
        for g in hw.gpus:
            table.add_row(g.name, g.vendor, g.driver or "unknown", f"{g.memory_mb} MB" if g.memory_mb else "unknown",
                          g.compute_capability or "-")
        console.print(table)
    else:
        console.print("GPU: none found", markup=False)
    unknown = "unknown / not installed"
    for label, value in (("CUDA (driver supports)", hw.cuda_driver), ("CUDA toolkit (nvcc)", hw.cuda_toolkit), ("ROCm", hw.rocm)):
        console.print(f"{label}: {value or unknown}", markup=False)
    console.print(f"Vulkan: {'yes' if hw.vulkan else 'no' if hw.vulkan is False else 'unknown'}", markup=False)
    for ref, pick in picks.items():
        console.print(f"\n{ref}: build {pick['build']}", markup=False, style="bold")
        for note in pick["notes"]:
            console.print(f"  {note}", markup=False, style="yellow" if pick["warning"] else None)


@app.command("sbom")
@handle_errors
def sbom_cmd(
    file: Optional[str] = typer.Argument(None, help="Write the SBOM here (default: print it)."),
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Only these ecosystems."),
    licenses: bool = typer.Option(False, "--licenses", help="Look up each package's license in its registry (slower)."),
) -> None:
    """Export everything installed, across all ecosystems, as a CycloneDX 1.6 JSON SBOM."""
    from pathlib import Path

    from smartpm import sbom

    engine = engine_factory()
    wanted = ecos(eco)
    backends = [engine.backend_for(n) for n in wanted] if wanted else engine.registry.available()
    notify = None if (STATE["json"] or not file) else (lambda m: err_console.print(m, style="dim"))
    doc = sbom.build(backends, with_licenses=licenses, notify=notify)
    text = json.dumps(doc, indent=2)
    if file:
        with open(Path(file), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text + "\n")
        if STATE["json"]:
            emit_json({"file": str(Path(file).resolve()), "components": len(doc["components"])})
        else:
            console.print(f"Wrote {len(doc['components'])} components to {file} (CycloneDX {sbom.SPEC_VERSION}).", markup=False)
    else:
        sys.stdout.write(text + "\n")


@app.command("clean")
@handle_errors
def clean_cmd(
    caches: bool = typer.Option(False, "--caches", help="Only package-manager download caches."),
    orphans: bool = typer.Option(False, "--orphans", help="Only unused dependencies (apt, dnf, pacman, Homebrew)."),
    duplicates: bool = typer.Option(False, "--duplicates", help="Only software installed through two managers."),
    keep: Optional[str] = typer.Option(None, "--keep", help="For duplicates: the manager whose copy stays; the other copies are removed."),
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Only these managers (\"smartpm\" = smartpm's own downloads)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be cleaned only."),
) -> None:
    """Show and remove package-manager caches, unused dependencies, and duplicate software."""
    from smartpm import clean, disk

    kinds = tuple(k for k, on in (("caches", caches), ("orphans", orphans), ("duplicates", duplicates)) if on) or clean.KINDS
    keep_eco = canonical_ecosystem(keep) if keep else None
    engine = engine_factory()
    wanted = [e if e == "smartpm" else canonical_ecosystem(e) for e in eco] if eco else None
    notify = None if STATE["json"] else (lambda m: console.print(m, markup=False, style="dim"))
    report = clean.scan(engine, kinds, wanted, keep_eco, notify)
    removing = [d for d in report.duplicates if d.remove]
    todo = [c for c in report.caches if c.command and c.size] + report.orphans + removing
    if not STATE["json"]:
        if "caches" in kinds:
            table = make_table("Cache", "Where", "Size", "Cleaned with")
            for c in report.caches:
                table.add_row(c.ecosystem, c.path or "-", disk.human(c.size), c.command or "(not cleanable by smartpm)")
            console.print(table)
            console.print(f"Reclaimable: {disk.human(report.reclaimable)}", markup=False)
        if "orphans" in kinds:
            if report.orphans:
                console.print("Unused dependencies: " + ", ".join(f"{o.ecosystem}:{o.name}" for o in report.orphans), markup=False)
            else:
                console.print("Unused dependencies: none found.", markup=False)
            if report.orphans_unknown:
                console.print(f"  (not available for {', '.join(report.orphans_unknown)}: those managers do not track why a package was installed)",
                              markup=False, style="dim")
        if "duplicates" in kinds:
            if report.duplicates:
                table = make_table("Software", "Copy", "Version", "Action")
                for d in report.duplicates:
                    table.add_row(d.software, f"{d.ecosystem}:{d.name}", d.version or "-", "remove" if d.remove else "keep")
                console.print(table)
                if keep_eco is None:
                    console.print("Duplicates are only listed. Choose the copy to keep: smartpm clean --duplicates --keep <manager>",
                                  markup=False, style="dim")
            else:
                console.print("Duplicates: none.", markup=False)
    results: list = []
    if todo and not dry_run:
        what = []
        if any(c in todo for c in report.caches):
            what.append(f"empty {sum(1 for c in report.caches if c in todo)} cache(s) ({disk.human(report.reclaimable)})")
        if report.orphans or removing:
            what.append(f"remove {len(report.orphans) + len(removing)} package(s)")
        if confirm(" and ".join(what).capitalize() + "?"):
            results = clean.run(engine, report, kinds, notify)
            if not STATE["json"]:
                for o in results:
                    print_outcome(o)
        elif not STATE["json"]:
            console.print("Nothing cleaned.", markup=False)
    elif not STATE["json"]:
        console.print("Dry run: nothing changed." if dry_run else "Nothing to clean.", markup=False)
    if STATE["json"]:
        emit_json({"caches": report.caches, "reclaimable": report.reclaimable, "orphans": report.orphans,
                   "orphans_unknown": report.orphans_unknown, "duplicates": report.duplicates, "results": results, "dry_run": dry_run})
    raise typer.Exit(outcomes_exit(results) if results else 0)


@app.command("serve")
@handle_errors
def serve_cmd(
    port: int = typer.Option(8765, "--port", min=0, max=65535, help="Port on 127.0.0.1 (0 = any free port)."),
    show_token: bool = typer.Option(False, "--show-token", help="Print the API token and exit."),
    new_token: bool = typer.Option(False, "--new-token", help="Replace the API token (old clients stop working)."),
) -> None:
    """Local HTTP/JSON API for voice assistants: recommend, check, plan, confirm (127.0.0.1 + bearer token)."""
    from smartpm import serve

    token = serve.get_token(renew=new_token)
    if show_token:
        if STATE["json"]:
            emit_json({"token": token, "file": str(serve.token_path())})
        else:
            sys.stdout.write(token + "\n")
        return
    api = serve.Api(engine_factory)
    server = serve.make_server(api, token, port)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    if STATE["json"]:
        emit_json({"url": url, "token_file": str(serve.token_path())})
        sys.stdout.flush()
    else:
        console.print(f"smartpm API on {url}  (token: smartpm serve --show-token; Ctrl+C stops)", markup=False)
        if new_token:
            console.print("A new token was created; update your clients.", markup=False, style="yellow")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


#: Opens the dashboard in the default browser. Tests replace it.
open_browser: Callable[[str], Any] = lambda url: __import__("webbrowser").open(url)


@app.command("dashboard")
@handle_errors
def dashboard_cmd(
    port: int = typer.Option(0, "--port", min=0, max=65535, help="Port on 127.0.0.1 (0 = any free port)."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Only print the link; don't open a browser."),
) -> None:
    """Open a dashboard in your browser: package managers, installed, updates, history; install with a confirm step."""
    import secrets

    from smartpm import serve

    token = secrets.token_urlsafe(32)  # new for every run; nothing to steal once smartpm stops
    server = serve.make_server(serve.Api(engine_factory), token, port, page=serve.dashboard_page())
    url = f"http://127.0.0.1:{server.server_address[1]}/#t={token}"
    if STATE["json"]:
        emit_json({"url": url})
        sys.stdout.flush()
    else:
        console.print("smartpm dashboard (only this computer can open it; Ctrl+C stops it):", markup=False)
        console.print(url, markup=False, soft_wrap=True)
    if not no_browser:
        try:
            open_browser(url)
        except Exception:  # no browser: the printed link still works
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def print_login(title: str, username: str, password: str | None, link: str, out: Console | None = None) -> None:
    out = out or console
    out.print(title, markup=False)
    out.print(f"  Dashboard: {link}", markup=False, soft_wrap=True)
    out.print(f"  Username:  {username}", markup=False)
    if password is None:  # the server already knew this machine's license
        out.print("  Password:  unchanged (your earlier password). Forgot it? smartpm link --new-password",
                  markup=False, soft_wrap=True)
        return
    out.print(f"  Password:  {password}", markup=False)
    out.print("  Save the password now: smartpm shows it only once and does not keep it.", style="yellow", markup=False)


@server_app.command("start")
@handle_errors
def server_start(
    host: str = typer.Option("0.0.0.0", "--host", help="Address to listen on (0.0.0.0 = every network adapter)."),
    port: int = typer.Option(8800, "--port", min=1, max=65535),
    tls_cert: Optional[str] = typer.Option(None, "--tls-cert", help="Certificate file (PEM) for HTTPS."),
    tls_key: Optional[str] = typer.Option(None, "--tls-key", help="Private key file (PEM) for HTTPS."),
    public_host: Optional[list[str]] = typer.Option(None, "--public-host", help="A DNS name people use to open the server (repeatable)."),
    require_join_code: bool = typer.Option(False, "--require-join-code",
                                           help="Refuse machines that come with only their smartpm license (no join code)."),
) -> None:
    """Run the central dashboard. Machines join with their smartpm license (smartpm join <address>) or a join code."""
    from smartpm import fleet

    if bool(tls_cert) != bool(tls_key):
        raise SmartpmError("Give both --tls-cert and --tls-key, or neither.")
    store = fleet.Store(fleet.server_db_path())
    admin_pw = store.ensure_admin()
    try:
        server = fleet.make_server(store, host, port, (tls_cert, tls_key) if tls_cert else None, public_host,
                                   license_signup=not require_join_code)
    except OSError as exc:
        raise SmartpmError(f"Cannot listen on {host}:{port}: {exc}", hint="Another program uses the port? Try --port 8801.") from exc
    scheme = "https" if tls_cert else "http"
    urls = [f"{scheme}://127.0.0.1:{port}"] if host in ("127.0.0.1", "localhost") else fleet.lan_urls(port, scheme)
    code = store.join_code()
    if STATE["json"]:
        emit_json({"urls": urls, "join_code": code, "license_signup": not require_join_code,
                   **({"admin": {"username": fleet.ADMIN, "password": admin_pw}} if admin_pw else {})})
        sys.stdout.flush()
    else:
        console.print("smartpm central dashboard is running (Ctrl+C stops it).", markup=False)
        for u in urls:
            console.print(f"  Open: {u}", markup=False)
        console.print(f"  Join code: {code}", markup=False)
        if require_join_code:
            console.print(f"  On each machine: smartpm join {urls[0]} --code {code}", markup=False, soft_wrap=True)
        else:
            console.print(f"  On each machine: smartpm join {urls[0]}   (joins by its smartpm license; "
                          f"or set SMARTPM_SERVER={urls[0]})", markup=False, soft_wrap=True)
            console.print("  Any machine that can reach this address can join by license. "
                          "Only join codes: --require-join-code", style="dim", markup=False, soft_wrap=True)
        if admin_pw:
            print_login("Admin sign-in (first start):", fleet.ADMIN, admin_pw, urls[0])
        else:
            console.print(f"  Admin sign-in: {fleet.ADMIN} (password shown at the first start; forgot it? "
                          f"smartpm server reset-password {fleet.ADMIN})", markup=False, soft_wrap=True)
        if not store.machines():
            local = f"{scheme}://127.0.0.1:{port}"
            console.print("  No machine has joined yet, so the dashboard is empty: it shows the machines that "
                          "joined, not the admin.", style="yellow", markup=False, soft_wrap=True)
            console.print(f"  To show this computer too, in another terminal: smartpm join {local}"
                          + (f" --code {code}" if require_join_code else ""), style="yellow", markup=False, soft_wrap=True)
        if not tls_cert:
            console.print("  Plain HTTP: anyone on this network can read the traffic. Use --tls-cert/--tls-key on shared networks.",
                          style="dim", markup=False)
        if host not in ("127.0.0.1", "localhost"):
            console.print(f"  Other machines need port {port} open in this computer's firewall.", style="dim", markup=False)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@server_app.command("join-code")
@handle_errors
def server_join_code(new: bool = typer.Option(False, "--new", help="Make a new code; the old one stops working.")) -> None:
    """Show the code machines need to join this server."""
    from smartpm import fleet

    code = fleet.Store(fleet.server_db_path()).join_code(renew=new)
    if STATE["json"]:
        emit_json({"join_code": code})
    else:
        console.print(code, markup=False)


@server_app.command("users")
@handle_errors
def server_users() -> None:
    """List sign-ins and the machine each one sees."""
    from smartpm import fleet

    rows = fleet.Store(fleet.server_db_path()).users()
    if STATE["json"]:
        emit_json({"users": rows})
        return
    from datetime import datetime

    import time

    table = make_table("User", "Role", "Machine", "IP address", "Last report")
    for r in rows:
        last = datetime.fromtimestamp(r["last_seen"]).strftime("%Y-%m-%d %H:%M") if r["last_seen"] else "-"
        if r["role"] == "user" and not r["last_seen"]:
            last = "no report yet"
        elif r["role"] == "user" and time.time() - r["last_seen"] > fleet.OFFLINE_DAYS * 86400:
            last += " (offline)"
        table.add_row(r["username"], r["role"], r["hostname"] or ("all" if r["role"] == "admin" else "-"), r["seen_ip"] or "-", last)
    console.print(table)


@server_app.command("remove")
@handle_errors
def server_remove(machine: str = typer.Argument(..., help="The machine's name, user, IP address or id.")) -> None:
    """Remove a machine (and its sign-in) from the dashboard, e.g. after smartpm was uninstalled there."""
    from smartpm import fleet

    store = fleet.Store(fleet.server_db_path())
    found = store.find(machine)
    if not found:
        raise SmartpmError(f"No machine matches {machine!r}.", hint="smartpm server users lists them.")
    if len(found) > 1:
        raise SmartpmError(f"{len(found)} machines match {machine!r}: " + ", ".join(f"{m['hostname']} ({m['id']})" for m in found),
                           hint="Use the id.")
    m = found[0]
    if not confirm(f"Remove {m['hostname']} (user {m['username']}, {m['ip']}) from the dashboard?"):
        raise typer.Exit(EXIT_FAILED)
    store.remove_machine(m["id"])
    if STATE["json"]:
        emit_json({"removed": m})
    else:
        console.print(f"Removed {m['hostname']}. If smartpm still runs there, it will report again only after: smartpm join",
                      markup=False)


@server_app.command("reset-password")
@handle_errors
def server_reset_password(username: str = typer.Argument(..., help="admin, or a machine's user.")) -> None:
    """Give a user a new password (shown once). Their open sessions end."""
    from smartpm import fleet

    pw = fleet.Store(fleet.server_db_path()).reset_password(username)
    if STATE["json"]:
        emit_json({"username": username, "password": pw})
    else:
        console.print(f"New password for {username}: {pw}", markup=False)
        console.print("Save it now: smartpm shows it only once.", style="yellow", markup=False)


@app.command("join")
@handle_errors
def join_cmd(
    url: str = typer.Argument(..., help="The server address, e.g. http://10.0.0.5:8800"),
    code: Optional[str] = typer.Option(None, "--code", help="Join code (the admin runs: smartpm server join-code). "
                                                           "Without it the machine joins by its smartpm license."),
    cafile: Optional[str] = typer.Option(None, "--cafile", help="CA certificate to trust, for a server with its own HTTPS certificate."),
) -> None:
    """Connect this machine to a central smartpm dashboard; shows your link, username and password."""
    from smartpm import agent

    got = agent.join(url, code, cafile)
    sent = None
    try:
        sent = agent.send(engine_factory())
        got["link"] = sent["link"]
    except SmartpmError as exc:
        got["report_error"] = exc.message
    if STATE["json"]:
        emit_json(got)
        return
    print_login("This machine joined the smartpm dashboard.", got["username"], got["password"], got["link"])
    if sent is None:
        console.print(f"  First report failed: {got.get('report_error')}. Run: smartpm report", style="yellow", markup=False)
    console.print("  From now on every install, upgrade and uninstall updates it. Show the link again: smartpm link",
                  style="dim", markup=False)


@app.command("report")
@handle_errors
def report_cmd(
    every: int = typer.Option(0, "--every", min=0, help="Keep sending every N minutes (0 = once)."),
    quiet: bool = typer.Option(False, "--quiet", help="Print nothing (used after installs)."),
) -> None:
    """Send this machine's system, load and packages to the central dashboard now."""
    import time

    from smartpm import agent

    while True:
        try:
            got = agent.send(engine_factory())
            if STATE["json"] and not quiet:
                emit_json(got)
            elif not quiet:
                console.print(f"Report sent ({got['installed']} packages). Dashboard: {got['link']}", markup=False, soft_wrap=True)
                for eco, msg in got["errors"].items():
                    console.print(f"  {eco}: {msg}", style="yellow", markup=False)
        except SmartpmError:
            if not every:
                if quiet:
                    raise typer.Exit(EXIT_FAILED)
                raise
        if not every:
            return
        time.sleep(every * 60)


@app.command("link")
@handle_errors
def link_cmd(
    new_password: bool = typer.Option(False, "--new-password", help="Get a new password from the server (the old one stops working)."),
    leave: bool = typer.Option(False, "--leave", help="Disconnect this machine from the server."),
) -> None:
    """Show this machine's dashboard link and username."""
    from smartpm import agent

    if leave:
        if not confirm("Disconnect this machine from the dashboard (its page and sign-in are removed)?"):
            raise typer.Exit(EXIT_FAILED)
        out = agent.leave()
        if STATE["json"]:
            emit_json(out)
        elif not out["left"]:
            console.print("This machine had not joined a dashboard. It will not join one automatically now; "
                          "smartpm join <server> --code <code> connects it.", markup=False)
        else:
            console.print("This machine left the dashboard" + (" and the server removed it." if out["server_removed"] else "."),
                          markup=False)
            if out["note"]:
                console.print(f"  {out['note']}", style="yellow", markup=False, soft_wrap=True)
            console.print("  It will not join again by itself; smartpm join <server> --code <code> reconnects it.",
                          style="dim", markup=False)
        return
    if new_password:
        got = agent.new_password()
        if STATE["json"]:
            emit_json(got)
        else:
            print_login("New sign-in for your dashboard:", got["username"], got["password"], got["link"])
        return
    cfg = agent.load()
    if not cfg:
        raise SmartpmError("This machine has not joined a smartpm dashboard.", hint="smartpm join <server address> --code <join code>")
    out = {"link": agent.link_for(cfg), "username": cfg.get("username"), "server": cfg["url"]}
    if STATE["json"]:
        emit_json(out)
    else:
        console.print(f"Dashboard: {out['link']}", markup=False, soft_wrap=True)
        console.print(f"Username:  {out['username']}   (forgot the password? smartpm link --new-password)", markup=False)


@app.command("usage")
@handle_errors
def usage_cmd(top: int = typer.Option(15, "--top", min=1, max=100, help="How many packages to list.")) -> None:
    """What is using this machine: CPU, memory, disks, and the load of each installed package."""
    from smartpm import usage

    snap = usage.snapshot(top=top)
    if STATE["json"]:
        emit_json(snap)
        return
    console.print(f"{snap['hostname']}  ({', '.join(snap['ips']) or 'no network'})  {snap['os']}", markup=False)
    console.print(f"CPU {snap['cpu_percent']}% of {snap['cpu_count']} cores   memory {snap['ram_percent']}% "
                  f"({snap['ram_used_mb'] // 1024} of {snap['ram_total_mb'] // 1024} GB)   {snap['process_count']} programs", markup=False)
    for d in snap["disks"]:
        console.print(f"disk {d['mount']}  {d['used_gb']} of {d['total_gb']} GB ({d['percent']}%)", markup=False)
    table = make_table("Package / program", "Found by", "CPU %", "Memory MB", "Processes")
    for p in snap["packages"]:
        table.add_row(p["package"], "program only" if p["source"] == "process" else p["source"], f"{p['cpu']}",
                      f"{p['ram_mb']}", str(p["processes"]))
    console.print(table)
    console.print("CPU is the share of the whole machine (all cores = 100%).", style="dim", markup=False)


SCAN_LEVELS = ("critical", "high", "medium", "low")


@app.command("scan")
@handle_errors
def scan_cmd(
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Limit to ecosystem(s)."),
    fail_on: Optional[str] = typer.Option(None, "--fail-on", help="Exit with code 2 when a vulnerability is this severe "
                                                                   "or worse: critical, high, medium or low (for scripts)."),
    fix: bool = typer.Option(False, "--fix", help="Upgrade every vulnerable package to its fixed version (shows the plan, "
                                                  "asks first; each one is checked and put back if it breaks)."),
    level: str = typer.Option("low", "--level", help="With --fix: only packages whose worst advisory is this severe or "
                                                     "worse: critical, high, medium or low."),
    dry_run: bool = typer.Option(False, "--dry-run", help="With --fix: show the plan only."),
    maintainers_: bool = typer.Option(False, "--maintainers", help="Instead: who publishes the installed npm and "
                                                                   "Python packages (new publisher, archived repository)."),
    verify: bool = VERIFY_OPT,
    test: Optional[str] = TEST_OPT,
    no_rollback: bool = NO_ROLLBACK_OPT,
) -> None:
    """Known vulnerabilities in the packages already installed here, how much they can affect this machine, and the fix."""
    from smartpm import updatecheck, vulns, vulnscan

    for opt, value in (("--fail-on", fail_on), ("--level", level)):
        if value and value.lower() not in SCAN_LEVELS:
            raise SmartpmError(f"{opt} takes one of: {', '.join(SCAN_LEVELS)}")
    engine = engine_factory()
    notify = None if STATE["json"] else (lambda m: err_console.print(m, style="dim", markup=False))
    if maintainers_:
        scan_maintainers(engine, ecos(eco), notify)
        return
    result = vulnscan.scan(engine, ecos(eco), notify)
    updatecheck.remember_scan(result)
    failed = bool(fail_on) and any(vulns.LEVELS.index(i["worst"]) >= vulns.LEVELS.index(fail_on.upper())
                                   for i in result["items"])
    if fix:
        scan_fix(supply_verifier(engine, verify, test, no_rollback), result, level, dry_run, failed)
        return
    if STATE["json"]:
        emit_json(result | {"failed": failed})
    else:
        if not result["items"]:
            console.print(f"[green]No known vulnerabilities[/green] in {result['scanned']} installed packages.")
        else:
            worst = ", ".join(f"{n} {lv}" for lv, n in result["by_worst"].items() if n)
            console.print(f"{result['vulnerable']} of {result['scanned']} installed packages have known vulnerabilities "
                          f"(worst per package: {worst}).", markup=False)
            table = make_table("Package", "Installed", "Worst", "Advisories", "Impact here", "Fix")
            for i in result["items"]:
                lvl = i["impact"]["level"]
                table.add_row(i["ref"], i["version"], "MALWARE" if i["malicious"] else i["worst"].lower(), i["counts"],
                              f"[{IMPACT_STYLE.get(lvl, 'yellow')}]{lvl}[/{IMPACT_STYLE.get(lvl, 'yellow')}]",
                              i["fix_command"] or "no fixed version yet")
            console.print(table)
            console.print("Details of one: smartpm check <ref>@<installed version>.  Upgrade all: smartpm upgrade --all --dry-run",
                          style="dim", markup=False)
        if result["not_scanned"]:
            console.print(f"Not scanned (no public vulnerability database for them): {', '.join(result['not_scanned'])}.",
                          style="dim", markup=False, soft_wrap=True)
        for e, err in result["errors"].items():
            console.print(f"{e}: {err}", style="dim", markup=False, soft_wrap=True)
    if failed:
        raise typer.Exit(EXIT_BLOCKED)


def scan_maintainers(engine: Engine, eco: list[str] | None, notify) -> None:
    """``smartpm scan --maintainers``: installed packages with a maintainer CAUTION signal."""
    from smartpm import maintainers

    result = maintainers.scan(engine, eco, notify)
    if STATE["json"]:
        emit_json(result)
        return
    if not result["items"]:
        console.print(f"[green]No maintainer warnings[/green] in {result['scanned']} installed npm and Python packages.")
    else:
        console.print(f"{result['flagged']} of {result['scanned']} installed packages have maintainer warnings:", markup=False)
        table = make_table("Package", "Installed", "Why")
        for i in result["items"]:
            table.add_row(i["ref"], i["version"], " ".join(s["text"] for s in i["signals"]))
        console.print(table)
        console.print("These are warning signs, not proof. Details of one: smartpm check <ref>@<installed version>",
                      style="dim", markup=False)
    if result["github_skipped"]:
        console.print(f"{result['github_skipped']} repositories were not checked (GitHub allows 60 requests an hour "
                      "without a token). Set GITHUB_TOKEN to check them all.", style="dim", markup=False, soft_wrap=True)
    for e, err in result["errors"].items():
        console.print(f"{e}: {err}", style="dim", markup=False, soft_wrap=True)


def scan_fix(engine: Engine, result: dict, level: str, dry_run: bool, failed: bool) -> None:
    """``smartpm scan --fix``: install the fixed version of each vulnerable package, checked and undone if it breaks."""
    from smartpm import updatecheck, vulns, vulnscan

    floor = vulns.LEVELS.index(level.upper())
    chosen = [i for i in result["items"] if vulns.LEVELS.index(i["worst"]) >= floor]
    todo = [i for i in chosen if i["fixed"]]
    no_fix = [i for i in chosen if not i["fixed"]]
    plan = [{"ref": i["ref"], "from": i["version"], "to": i["fixed"], "worst": i["worst"].lower(),
             "malicious": i["malicious"]} for i in todo]
    stuck = [{"ref": i["ref"], "version": i["version"], "worst": i["worst"].lower(), "malicious": i["malicious"],
              "unfixed": i["unfixed"]} for i in no_fix]
    if not STATE["json"]:
        console.print(f"{result['vulnerable']} of {result['scanned']} installed packages have known vulnerabilities.",
                      markup=False)
        if plan:
            table = make_table("Package", "Installed", "Fixed version", "Worst")
            for p in plan:
                table.add_row(p["ref"], p["from"], p["to"], "MALWARE" if p["malicious"] else p["worst"])
            console.print(f"Fix plan ({len(plan)}):", markup=False)
            console.print(table)
        for p in stuck:
            what = "known MALWARE: remove it" if p["malicious"] else "no fixed version published yet"
            console.print(f"  {p['ref']} {p['version']} ({p['worst']}): {what}. smartpm uninstall {p['ref']}",
                          markup=False, style="yellow", soft_wrap=True)
    base = {"scanned": result["scanned"], "vulnerable": result["vulnerable"], "plan": plan, "no_fix": stuck, "failed": failed}
    if not plan or dry_run:
        if STATE["json"]:
            emit_json(base | {"dry_run": dry_run, "results": []})
        elif not plan:
            console.print("Nothing to fix automatically." if not chosen else "None of them has a fixed version yet.",
                          markup=False)
        else:
            console.print("Dry run: nothing was changed.", markup=False)
        raise typer.Exit(EXIT_BLOCKED if failed else 0)
    if not confirm(f"Upgrade {len(plan)} package(s) to their fixed versions?"):
        if STATE["json"]:
            emit_json(base | {"dry_run": False, "results": []})
        else:
            console.print("Nothing changed.", markup=False)
        raise typer.Exit(0)
    outcomes: list[ActionOutcome] = []
    for p in plan:
        if not STATE["json"]:
            console.print(f"Fixing {p['ref']} {p['from']} -> {p['to']}...", markup=False, style="dim")
        ref = parse_ref(f"{p['ref']}@{p['to']}")
        try:
            outcomes.append(engine.install(ref))
        except SmartpmError as exc:
            outcomes.append(ActionOutcome(ref.ecosystem or "?", ref.name, "install", False, p["from"], message=exc.message,
                                          hint=exc.hint, blocked=isinstance(exc, BlockedError)))
    done = {f"{o.ecosystem}:{o.name}" for o in outcomes if o.ok}
    updatecheck.remember_scan(vulnscan.without(result, done))
    summary = {"fixed": sum(1 for o in outcomes if o.ok and not o.skipped), "rolled_back": sum(1 for o in outcomes if o.rolled_back),
               "blocked": sum(1 for o in outcomes if o.blocked),
               "failed": sum(1 for o in outcomes if not o.ok and not o.blocked and not o.rolled_back),
               "left": result["vulnerable"] - len(done)}
    if not STATE["json"]:
        for o in outcomes:
            print_outcome(o)
        console.print(f"{summary['fixed']} fixed, {summary['rolled_back']} rolled back (broke after the upgrade), "
                      f"{summary['blocked']} blocked, {summary['failed']} failed; {summary['left']} vulnerable package(s) left.",
                      markup=False)
        if summary["rolled_back"]:
            console.print("Rolled back = the fixed version broke the package here; the old version is back. "
                          "See the check above, then decide: smartpm install <ref>@<version> --force.", style="dim",
                          markup=False, soft_wrap=True)
    board = dashboard_after(outcomes)
    if STATE["json"]:
        emit_json(base | {"dry_run": False, "results": outcomes, "summary": summary, **({"dashboard": board} if board else {})})
    raise typer.Exit(outcomes_exit(outcomes))


@app.command("footprint")
@handle_errors
def footprint_cmd(
    ref: Optional[str] = typer.Argument(None, help="A package installed with smartpm (omit: every recorded one)."),
    clean: bool = typer.Option(False, "--clean", help="After an uninstall: remove what it left behind (asks first)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="With --clean: show what would be removed."),
) -> None:
    """What an app install changed on this computer (startup items, services, tasks, ports, folders) and what an uninstall left."""
    from smartpm import footprint

    if ref is None:
        if clean:
            raise SmartpmError("Which package?", hint="smartpm footprint <ref> --clean")
        recs = footprint.all_records()
        if STATE["json"]:
            emit_json({"records": [{"ref": r["ref"], "installed": r["installed"], "uninstalled": r.get("uninstalled"),
                                    "counts": footprint.counts(r["footprint"]), "summary": footprint.summary(r["footprint"]),
                                    "leftovers": len(r.get("leftovers") or [])} for r in recs]})
            return
        if not recs:
            console.print("No footprints recorded yet. smartpm records one for every app it installs from now on.",
                          markup=False)
            return
        table = make_table("Ref", "Installed (UTC)", "What the install added", "Now")
        for r in recs:
            left = r.get("leftovers")
            now = "installed" if r.get("uninstalled") is None else f"removed, {len(left)} left behind" if left else "removed, clean"
            table.add_row(r["ref"], short_ts(r["installed"]), footprint.summary(r["footprint"]), now)
        console.print(table)
        console.print("Details: smartpm footprint <ref>", style="dim", markup=False)
        return
    rec = footprint.load(ref)
    if rec is None:
        try:
            parsed = parse_ref(ref)
            if parsed.ecosystem:
                rec = footprint.load(f"{canonical_ecosystem(parsed.ecosystem)}:{parsed.name}")
        except SmartpmError:
            pass
    if rec is None:
        raise SmartpmError(f"No footprint recorded for {ref}.",
                           hint="Footprints are recorded for apps smartpm installs (winget, Chocolatey, Scoop, ...). "
                                "Reinstall it with smartpm to get one. All recorded: smartpm footprint")
    fp = rec["footprint"]
    removed = rec.get("uninstalled") is not None
    items = [{"category": cat, **i} for cat in footprint.CATEGORIES for i in fp.get(cat) or []]
    present = {(i["category"], i["key"]): footprint.exists(i["category"], i["key"]) for i in items if i["category"] != "ports"}
    if clean:
        if not removed:
            raise SmartpmError(f"{rec['ref']} is still installed; --clean is for what an uninstall left behind.",
                               hint=f"Uninstall it first: smartpm uninstall {rec['ref']}")
        left = [i for i in items if present.get((i["category"], i["key"]))]
        todo = [i for i in left if footprint.removable(i) is None]
        keep = [(i, footprint.removable(i)) for i in left if footprint.removable(i)]
        if not STATE["json"]:
            if not left:
                console.print(f"Nothing left behind by {rec['ref']}.", markup=False)
            for i in todo:
                console.print(f"  remove {footprint.LABELS[i['category']]}: {i['key'].removeprefix('file:')}  {i.get('info') or ''}",
                              markup=False, soft_wrap=True)
            for i, why in keep:
                console.print(f"  keep   {footprint.LABELS[i['category']]}: {i['key'].removeprefix('file:')}  ({why})",
                              markup=False, style="yellow", soft_wrap=True)
        results = []
        if todo and not dry_run and confirm(f"Remove {len(todo)} leftover item(s) of {rec['ref']}?"):
            for i in todo:
                ok, msg = footprint.remove(i)
                results.append({"category": i["category"], "key": i["key"], "ok": ok, "message": msg})
                if not STATE["json"]:
                    console.print(f"  {'ok  ' if ok else 'FAIL'} {i['key'].removeprefix('file:')}: {msg}", markup=False,
                                  style=None if ok else "red", soft_wrap=True)
            rec["leftovers"] = footprint.leftovers(fp)
            footprint.update(rec)
        elif todo and not STATE["json"]:
            console.print("Dry run: nothing was removed." if dry_run else "Nothing removed.", markup=False)
        if STATE["json"]:
            emit_json({"ref": rec["ref"], "dry_run": dry_run, "remove": todo,
                       "keep": [{**i, "why": why} for i, why in keep], "results": results})
        raise typer.Exit(EXIT_FAILED if any(not r["ok"] for r in results) else 0)
    if STATE["json"]:
        emit_json(rec | {"items": [i | {"present": present.get((i["category"], i["key"]))} for i in items]})
        return
    console.print(f"{rec['ref']}: installed {short_ts(rec['installed'])} UTC"
                  + (" (since uninstalled)" if removed else ""), markup=False)
    console.print(f"Changed during the install: {footprint.summary(fp)}.", markup=False, soft_wrap=True)
    if items:
        table = make_table("What", "Item", "Detail", "Now")
        for i in items:
            p = present.get((i["category"], i["key"]))
            now = "-" if i["category"] == "ports" else "present" if p else "gone" if p is False else "?"
            table.add_row(footprint.LABELS[i["category"]], i["key"].removeprefix("file:"), i.get("info") or "", now)
        console.print(table)
    if removed and any(present.values()):
        console.print(f"Left behind after the uninstall. Remove: smartpm footprint {rec['ref']} --clean", markup=False,
                      style="yellow")
    console.print("Everything that changed on this computer during the install is listed, so another program can "
                  "show up here too.", style="dim", markup=False, soft_wrap=True)


@app.command("updates")
@handle_errors
def updates_cmd(
    refresh: bool = typer.Option(False, "--refresh", help="Check now instead of showing the last daily check."),
    quiet: bool = typer.Option(False, "--quiet", help="Print nothing (used by the background check)."),
) -> None:
    """Waiting updates, and which of them would not run on this machine (checked once a day)."""
    from smartpm import updatecheck

    data = None if refresh else updatecheck.load()
    if data is None:
        if not quiet and not STATE["json"]:
            err_console.print("Checking every package manager for updates (this can take a minute)...",
                              style="dim", markup=False)
        data = updatecheck.check(engine_factory())
    if quiet:
        return
    if STATE["json"]:
        emit_json(data)
        return
    me = data.get("smartpm") or {}
    console.print(f"Checked {str(data.get('checked', '?')).replace('T', ' ')[:16]} UTC: {data['updates']} update(s) waiting, "
                  f"{data['issues']} won't run on this machine, {data['pinned']} pinned.", markup=False)
    if data["items"]:
        table = make_table("Ref", "Installed", "Newest", "On this machine")
        order = sorted(data["items"], key=lambda i: (not i["issue"], i["pinned"], i["ref"].lower()))
        for i in order:
            status = ("won't run: " + i["issue"] + (f" Fix: {i['fix']}" if i.get("fix") else "")) if i["issue"] else \
                "pinned (kept)" if i["pinned"] else "ready" if i["checked"] else "not checked"
            table.add_row(i["ref"], i["current"] or "?", i["latest"] or "?", status)
        console.print(table)
        console.print("Upgrade: smartpm upgrade <ref>   All: smartpm upgrade --all --dry-run first. "
                      "\"not checked\": only Python and Node.js packages are checked ahead.", style="dim", markup=False, soft_wrap=True)
    if me.get("newer"):
        console.print(f"smartpm {me['latest']} is available (you have {me['current']}): smartpm self-update", markup=False)
    for eco, err in (data.get("errors") or {}).items():
        console.print(f"{eco}: could not check ({err})", style="dim", markup=False, soft_wrap=True)
    if not refresh:
        console.print("smartpm checks once a day in the background. Check now: smartpm updates --refresh", style="dim", markup=False)


@app.command("license")
@handle_errors
def license_cmd(
    top: int = typer.Option(5, "--top", min=0, max=50, help="How many busy packages to show (0 = skip the load sample)."),
) -> None:
    """This machine's smartpm license (smartpm.licp) and what smartpm tracked here: changes and current load."""
    from smartpm import agent, licensefile

    lic, _, note = licensefile.ensure()
    tracking = licensefile.local_tracking(engine_factory().history(100000))
    cfg = agent.load()
    board = {"url": cfg["url"], "username": cfg.get("username"), "link": agent.link_for(cfg)} if cfg else None
    snap = None
    if top:
        from smartpm import usage

        snap = usage.snapshot(sample=0.5, top=top)
    if STATE["json"]:
        emit_json({"license": lic.public(), "file": str(licensefile.license_path()), "note": note,
                   "tracking": tracking, "dashboard": board,
                   "load": {k: snap[k] for k in ("cpu_percent", "ram_percent", "process_count", "packages")} if snap else None})
        return
    if note:
        console.print(note, style="yellow", markup=False, soft_wrap=True)
    table = make_table("License", "")
    for label, value in (("Key", lic.key), ("File", str(licensefile.license_path())), ("Created", lic.created),
                         ("Computer", lic.hostname), ("User", lic.os_user), ("Created by", f"smartpm {lic.smartpm}"),
                         ("Dashboard", f"{board['link']} (sign in as {board['username']})" if board
                          else "not connected (tracking stays on this machine)")):
        table.add_row(label, value)
    console.print(table)
    by = ", ".join(f"{op} {n}" for op, n in tracking["by_action"].items()) or "none yet"
    console.print(f"Changes made with smartpm here: {tracking['changes']} ({by})"
                  + (f", {tracking['failed']} failed" if tracking["failed"] else ""), markup=False)
    if tracking["last"]:
        console.print(f"  First: {tracking['first']}   Last: {tracking['last']}", style="dim", markup=False)
    for r in tracking["recent"]:
        console.print(f"  {r['when']}  {r['op']:<9} {r['package']} {r['to'] or ''}  {r['status']}", markup=False)
    if snap:
        console.print(f"Load now: CPU {snap['cpu_percent']}%, memory {snap['ram_percent']}%, "
                      f"{snap['process_count']} programs. Busiest:", markup=False)
        for p in snap["packages"]:
            console.print(f"  {p['package']:<40} CPU {p['cpu']}%  {p['ram_mb']} MB", markup=False)
    console.print("Reinstalling smartpm keeps this license. Keep the file: deleting it creates a new key.",
                  style="dim", markup=False)


COMPLETION_SHELLS = ("powershell", "pwsh", "bash", "zsh", "fish")


@app.command("completion")
@handle_errors
def completion_cmd(shell: str = typer.Argument(..., help="powershell, pwsh, bash, zsh or fish.")) -> None:
    """Print the tab-completion script for SHELL (or run: smartpm --install-completion).

    PowerShell:  smartpm completion powershell | Out-String | Invoke-Expression
    (add that line to $PROFILE to keep it). bash:  eval "$(smartpm completion bash)"
    """
    from typer._completion_shared import get_completion_script  # Typer's own generator

    shell = shell.lower()
    if shell not in COMPLETION_SHELLS:
        raise SmartpmError(f"Unknown shell '{shell}'.", hint=f"Use one of: {', '.join(COMPLETION_SHELLS)}")
    sys.stdout.write(get_completion_script(prog_name="smartpm", complete_var="_SMARTPM_COMPLETE", shell=shell))


@app.command("self-update")
@handle_errors
def self_update_cmd(check: bool = typer.Option(False, "--check", help="Only report whether a newer smartpm exists.")) -> None:
    """Upgrade smartpm itself, the same way it was installed (winget, pipx or pip)."""
    engine = engine_factory()
    method = selfupdate.detect_install()
    latest = selfupdate.latest_version(engine.registry.http)
    newer = latest is not None and selfupdate.is_newer(latest)
    if STATE["json"] and (check or not newer or latest is None):
        emit_json({"current": __version__, "latest": latest, "update_available": newer, "installed_with": method.kind,
                   "command": method.command, "hint": method.hint or None})
        raise typer.Exit(EXIT_FAILED if latest is None else 0)
    if latest is None:
        raise SmartpmError("Could not find the newest smartpm version on PyPI (offline, or not published yet).",
                           hint=f"Check {selfupdate.RELEASES_URL}")
    if not newer:
        console.print(f"smartpm {__version__} is up to date.", markup=False)
        return
    console.print(f"smartpm {latest} is available (installed: {__version__}, via {method.kind}).", markup=False)
    if check:
        if method.command:
            console.print("Update with: smartpm self-update", markup=False)
        return
    if method.command is None:
        raise SmartpmError(f"smartpm cannot update this copy itself ({method.kind} install).", hint=method.hint)
    if not confirm(f"Run: {' '.join(method.command)} ?"):
        raise typer.Exit(EXIT_FAILED)
    res = engine.registry.runner.run(method.command[0], method.command[1:], timeout=900)
    status = "ok" if res.ok else "failed"
    if engine.audit is not None:
        engine.audit.write("self-update", method.kind, "smartpm", __version__, latest if res.ok else __version__, status,
                           None if res.ok else res.output[-500:])
    if STATE["json"]:
        emit_json({"current": __version__, "latest": latest, "updated": res.ok, "installed_with": method.kind,
                   "command": method.command, "output": res.output[-2000:]})
    elif res.ok:
        console.print(f"Updated smartpm {__version__} -> {latest}.", style="green", markup=False)
    if not res.ok:
        raise SmartpmError(f"Self-update failed (exit {res.returncode}).",
                           hint=f"Run it yourself: {' '.join(method.command)}")


@bundle_app.command("create")
@handle_errors
def bundle_create(
    file: str = typer.Argument(..., help="Setup file (YAML or JSON), local path or https URL."),
    folder: str = typer.Argument(..., help="New, empty folder to fill (e.g. a USB drive or a share)."),
    force: bool = typer.Option(False, "--force", help="Include packages the safety check BLOCKs (never policy refusals)."),
    cooldown: Optional[int] = COOLDOWN_OPT,
) -> None:
    """Download everything a setup file installs on this OS (with dependencies) into FOLDER."""
    from pathlib import Path

    from smartpm import bundle

    engine = supply_options(engine_factory(), cooldown, False)
    setup = setupfile.parse_setup(_read_setup(file))
    notify = None if STATE["json"] else (lambda m: console.print(m, markup=False, style="dim"))
    result = bundle.create(engine, setup, Path(folder), force=force, notify=notify)
    if STATE["json"]:
        emit_json({"folder": str(result.folder.resolve()), "items": result.items, "skipped": result.skipped,
                   "files": result.files, "bytes": result.size})
    else:
        table = make_table("Package", "Version", "Files in")
        for it in result.items:
            table.add_row(f"{it.ecosystem}:{it.name}", it.version or "-", it.folder)
        console.print(table)
        for sk in result.skipped:
            console.print(f"skipped {sk['ref']}: {sk['reason']}", markup=False, style="yellow")
        console.print(f"Bundle ready: {len(result.items)} package(s), {result.files} files, {result.size / 1048576:.1f} MB in {folder}. "
                      f"On the offline machine: smartpm bundle install {folder}", markup=False)
    raise typer.Exit(0 if not result.skipped else EXIT_PARTIAL if result.items else EXIT_FAILED)


@bundle_app.command("install")
@handle_errors
def bundle_install(
    folder: str = typer.Argument(..., help="A folder made by `smartpm bundle create`."),
    any_platform: bool = typer.Option(False, "--any-platform", help="Install even if the bundle was made for another OS/CPU."),
    allow_scripts: bool = SCRIPTS_OPT,
) -> None:
    """Install a bundle without internet (files are checked against bundle.json first)."""
    from pathlib import Path

    from smartpm import bundle

    engine = supply_options(engine_factory(), None, allow_scripts)
    data = bundle.load(Path(folder))
    names = ", ".join(f"{i['ecosystem']}:{i['name']}" for i in data.get("items") or [])
    if not names:
        raise SmartpmError("The bundle contains no packages.")
    if not confirm(f"Install {names}?"):
        raise typer.Exit(EXIT_FAILED)
    notify = None if STATE["json"] else (lambda m: console.print(m, markup=False, style="dim"))
    outcomes = bundle.install(engine, Path(folder), force_platform=any_platform, notify=notify)
    if STATE["json"]:
        emit_json({"results": outcomes})
    else:
        for o in outcomes:
            print_outcome(o)
    raise typer.Exit(outcomes_exit(outcomes))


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
    table = make_table("Change", "Ref", "Snapshot", "Current")
    for d in diff:
        table.add_row(d["change"], f"{d['ecosystem']}:{d['name']}", d["snapshot"] or "-", d["current"] or "-")
    console.print(table)


# ----- sysadmin: apply / export / policy / audit --------------------------------
PLAN_STYLE = {"install": "green", "upgrade": "green", "downgrade": "yellow", "pin": "cyan", "remove": "red",
              "noop": "dim", "blocked": "red", "error": "red"}


def _read_setup(file: str) -> Any:
    """A setup document from a local file or an https URL."""
    if file.lower().startswith("https://"):
        from smartpm.http import Http

        res = Http(timeout=30).get_text(file)
        if not res.ok or not isinstance(res.data, str):
            raise SmartpmError(f"Could not download {file} (HTTP {res.status or 'unreachable'}).")
        return fileformat.parse(res.data, file)
    from pathlib import Path

    return fileformat.load(Path(file))


@app.command("setup")
@handle_errors
def setup_cmd(
    path: str = typer.Argument(".", help="Project directory (default: the current one)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan only."),
    allow_scripts: bool = SCRIPTS_OPT,
) -> None:
    """Get a cloned repo ready: the right Python/Node versions, then its dependencies (idempotent)."""
    from pathlib import Path

    from smartpm import project

    root = Path(path)
    if not root.is_dir():
        raise SmartpmError(f"{path} is not a directory.", "Run `smartpm setup` inside the project, or pass its folder.")
    engine = supply_options(engine_factory(), None, allow_scripts)
    ps = project.ProjectSetup(root, engine)
    plan = ps.plan()
    if not STATE["json"]:
        console.print(f"Project: {plan.path}", markup=False)
        if plan.steps:
            table = make_table("Step", "What", "Command", "Status")
            for st in plan.steps:
                cmd = " ".join(st.command) if st.command else f"smartpm install {st.ref}"
                table.add_row(st.kind, st.title + (f"\n({st.source})" if st.source else ""), cmd, st.status + (f": {st.reason}" if st.reason else ""))
            console.print(table)
        for note in plan.notes:
            console.print(f"note: {note}", markup=False, style="dim")
    results: list = []
    todo = plan.todo
    if dry_run or not todo:
        if not STATE["json"]:
            console.print("Dry run: nothing changed." if dry_run else "Nothing to do: the project is already set up.", markup=False)
    elif confirm(f"Run {len(todo)} step(s)?"):
        progress = None if STATE["json"] else (lambda st: console.print(f"-> {st.title}", markup=False))
        results = ps.run(plan, progress)
        if not STATE["json"]:
            for r in results:
                if not r.skipped:
                    console.print(f"[green]ok[/green]    {r.id}" if r.ok else f"[red]fail[/red]  {r.id}  {escape(r.message)}")
    else:
        raise typer.Exit(EXIT_FAILED)
    if STATE["json"]:
        emit_json({"project": str(plan.path), "detected": plan.detected, "notes": plan.notes,
                   "steps": [dataclasses.asdict(st) for st in plan.steps], "results": results, "dry_run": dry_run})
    ran = [r for r in results if not r.skipped]
    bad = [st for st in plan.steps if st.status in ("blocked", "missing-tool")]
    failed = [r for r in ran if not r.ok]
    if not failed and not bad:
        raise typer.Exit(0)
    if ran and len(failed) < len(ran):
        raise typer.Exit(EXIT_PARTIAL)
    raise typer.Exit(EXIT_BLOCKED if bad and all(st.status == "blocked" for st in bad) and not failed else EXIT_FAILED)


@app.command()
@handle_errors
def apply(
    file: str = typer.Argument(..., help="Setup file (YAML or JSON), local path or https URL."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan only."),
    cooldown: Optional[int] = COOLDOWN_OPT,
    allow_scripts: bool = SCRIPTS_OPT,
) -> None:
    """Bring this machine to the state a setup file describes (idempotent)."""
    engine = supply_options(engine_factory(), cooldown, allow_scripts)
    setup = setupfile.parse_setup(_read_setup(file))
    plan = setupfile.plan_setup(engine, setup)
    changes = [p for p in plan if p.changes]
    problems = [p for p in plan if p.action in ("blocked", "error")]
    if not STATE["json"]:
        table = make_table("Action", "Ref", "From", "To", "Why")
        for p in plan:
            style = PLAN_STYLE.get(p.action, "")
            table.add_row(f"[{style}]{p.action}[/{style}]", p.ref if not p.ecosystem or p.name is None else f"{p.ecosystem}:{p.name}",
                          p.from_version or "-", p.to_version or ("latest" if p.action == "install" else "-"), p.reason)
        console.print(table)
        console.print(f"{len(changes)} change(s), {sum(p.action == 'noop' for p in plan)} already as wanted, {len(problems)} problem(s).")
    if dry_run or (not changes and not problems):
        if STATE["json"]:
            emit_json({"plan": plan, "results": [], "dry_run": dry_run})
        elif not changes and not problems:
            console.print("Nothing to do: the machine already matches the file.")
        raise typer.Exit(0 if not problems else outcomes_exit(setupfile.apply_plan(engine, problems)))
    if changes and not confirm(f"Apply {len(changes)} change(s)?"):
        raise typer.Exit(EXIT_FAILED)
    notify = None if STATE["json"] else (lambda m: console.print(m, markup=False))
    outcomes = setupfile.apply_plan(engine, plan, notify)
    if STATE["json"]:
        emit_json({"plan": plan, "results": outcomes})
    else:
        for o in outcomes:
            print_outcome(o)
        ok = sum(1 for o in outcomes if o.ok and not o.skipped)
        console.print(f"{ok} applied, {sum(o.blocked for o in outcomes)} blocked, {sum(not o.ok and not o.blocked for o in outcomes)} failed.")
    raise typer.Exit(outcomes_exit(outcomes))


@app.command()
@handle_errors
def export(
    file: Optional[str] = typer.Argument(None, help="Write here (.yaml/.yml or .json); default: print to stdout."),
    eco: Optional[list[str]] = typer.Option(None, "--eco", "-e", help="Limit to ecosystem(s)."),
    versions: bool = typer.Option(True, "--versions/--no-versions", help="Record exact versions (default) or only names."),
) -> None:
    """Write this machine's packages as a setup file for `smartpm apply`."""
    engine = engine_factory()
    data = setupfile.export_machine(engine, ecos(eco), versions)
    count = sum(len(s["packages"]) for s in data["os"].values())
    if STATE["json"] and not file:
        emit_json(data)
        return
    as_json = bool(file and file.lower().endswith(".json"))
    text = fileformat.dump(data, as_json, header="" if as_json else setupfile.export_header())
    if not file:
        sys.stdout.write(text)
        return
    from pathlib import Path

    Path(file).write_text(text, encoding="utf-8")
    if STATE["json"]:
        emit_json({"file": file, "packages": count})
    else:
        console.print(f"Wrote {count} packages to {file}.", markup=False)


@policy_app.command("show")
@handle_errors
def policy_show() -> None:
    """Show the effective policy and where it comes from."""
    policy = engine_factory().policy
    data = policy.describe()
    if STATE["json"]:
        emit_json(data)
        return
    if not policy.active:
        console.print("No policy configured (set SMARTPM_POLICY, or create policy.yaml in the machine or user folder).")
        return
    console.print(f"Source: {policy.source}" + (" (cached copy; URL unreachable)" if policy.stale else ""), markup=False)
    if policy.error:
        console.print(f"[red]Unusable: {policy.error}. Every install is refused until it is fixed.[/red]")
        return
    for key, value in data.items():
        if key not in ("source", "error", "stale") and value not in (None, {}, [], {"allow": None, "deny": []}):
            console.print(f"  {key:13} {value}", markup=False)


@app.command()
@handle_errors
def audit(limit: int = typer.Option(30, help="Number of events (newest last).")) -> None:
    """Show the audit log (who changed what, on which machine, with which command)."""
    events = read_events(limit=limit)
    if STATE["json"]:
        emit_json(events)
        return
    table = make_table("When (UTC)", "User@host", "Op", "Ref", "Before", "After", "Status")
    for e in events:
        table.add_row(short_ts(e.get("ts", "")), f"{e.get('user')}@{e.get('host')}", e.get("op", ""), f"{e.get('ecosystem')}:{e.get('name')}",
                      e.get("before") or "-", e.get("after") or "-", e.get("status", ""))
    console.print(table)


def safe_streams() -> None:
    """Never crash on a character the output encoding lacks (old consoles, redirected output in a
    legacy code page): print a replacement character instead."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def main() -> None:
    """Console-script entry point; every command is also written to the local activity log."""
    safe_streams()
    argv = sys.argv[1:]
    started = time.monotonic()
    try:
        app()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        log_activity(argv, code, time.monotonic() - started)
        raise
    except KeyboardInterrupt:
        log_activity(argv, 130, time.monotonic() - started, kind="cancelled", error="Stopped with Ctrl+C.")
        raise
    except Exception as exc:  # a smartpm bug: record it for the admin, then show the traceback as usual
        from smartpm import activity

        log_activity(argv, 1, time.monotonic() - started, kind="crash",
                     error=f"{type(exc).__name__}: {exc}", where=activity.crash_where(exc),
                     hint="This is a smartpm bug. Update smartpm (python -m pip install --upgrade smartpm); "
                          "if it stays, report this error.")
        raise
    log_activity(argv, 0, time.monotonic() - started)


def log_activity(argv: list[str], code: int, seconds: float, kind: str | None = None, error: str | None = None,
                 where: str | None = None, hint: str | None = None) -> None:
    """Write the finished command to the activity log; send failures to the dashboard soon."""
    try:
        from smartpm import activity

        if error is None and STATE.get("error"):
            error, hint, kind = STATE["error"]
        elif error is None and STATE.get("failures"):
            fails = STATE["failures"]
            error = "; ".join(m for m, _ in fails)
            hint = hint or next((h for _, h in fails if h), None)
        if code == 2 and kind is None and error is None and not STATE.get("ran"):
            kind, error = "usage", "The command line was not understood (unknown command or option)."
            hint = "smartpm help commands"
        if code and kind is None and error is None and "--help" not in argv:
            error = f"Ended with exit code {code}."
        entry = activity.record(argv, code, error=error, hint=hint, kind=kind, where=where, seconds=seconds,
                                version=__version__)
        if entry and entry["kind"] not in ("ok", "usage", "cancelled"):
            activity.report_soon()
        elif entry and entry["command"] not in ("report", "join", "leave", "server", "") and \
                not entry["command"].startswith("server "):
            activity.report_soon(activity.REFRESH_GAP)
    except Exception:  # the log must never change how a command ends
        pass
