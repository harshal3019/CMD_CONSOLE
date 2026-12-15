"""Engine: every state change goes through here so it is checked and recorded."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from smartpm.audit import AuditLog
from smartpm.backends import Backend, Registry
from smartpm.db import HistoryEntry, StateDB
from smartpm.errors import BlockedError, SmartpmError
from smartpm.models import OpResult, PackageRef, Plan, Verdict
from smartpm.policy import Policy
from smartpm.readiness import Readiness, assess
from smartpm.safety import SafetyChecker, SafetyReport
from smartpm.supply import DEFAULT_COOLDOWN_DAYS, CooldownPick, cooldown_pick, scripts_allowed
from smartpm.versions import compare_versions

#: Called with (backend_name, message) for progress output.
Notify = Callable[[str], None]


@dataclass
class ActionOutcome:
    """What happened for one package."""

    ecosystem: str
    name: str
    op: str
    ok: bool
    from_version: str | None = None
    to_version: str | None = None
    message: str = ""
    history_id: int | None = None
    safety: SafetyReport | None = None
    skipped: bool = False
    hint: str | None = None
    #: Refused by policy or the safety check (exit code 2 when nothing else failed).
    blocked: bool = False
    #: Hardware notes from the plan (GPU build chosen, warnings).
    notes: list[str] = field(default_factory=list)
    #: Checks after an upgrade (smartpm.verify.VerifyResult), when they ran.
    verify: Any = None
    #: The change failed its checks and was undone.
    rolled_back: bool = False
    #: What an app install changed on this computer (smartpm.footprint.diff), when recorded.
    footprint: Any = None
    #: Recorded footprint items still present after an uninstall.
    leftovers: Any = None


@dataclass
class RollbackPlan:
    """What ``rollback`` will do, shown to the user before confirming."""

    entry: HistoryEntry
    action: str  # "uninstall" or "install"
    version: str | None

    def describe(self) -> str:
        e = self.entry
        what = f"{e.op} {e.ecosystem}:{e.name} ({e.from_version or '-'} -> {e.to_version or '-'})"
        todo = (
            f"uninstall {e.ecosystem}:{e.name}"
            if self.action == "uninstall"
            else f"install {e.ecosystem}:{e.name}@{self.version}"
        )
        return f"Undo #{e.id} [{what}] by running: {todo}"


@dataclass
class UpgradeSummary:
    """Result of upgrading several packages."""

    outcomes: list[ActionOutcome] = field(default_factory=list)

    @property
    def failed(self) -> list[ActionOutcome]:
        return [o for o in self.outcomes if not o.ok]


class Engine:
    """Orchestrates backends, safety, pins and history."""

    def __init__(self, registry: Registry, db: StateDB, safety: SafetyChecker,
                 policy: Policy | None = None, audit: AuditLog | None = None) -> None:
        self.registry = registry
        self.db = db
        self.safety = safety
        self.policy = policy or Policy()
        self.audit = audit
        #: --cooldown N (None = the policy's cooldown_days, else 7).
        self.cooldown_override: int | None = None
        #: --allow-scripts: let npm run install scripts for this command.
        self.allow_scripts_override = False
        #: Free-space probe for the readiness check (tests replace it); None = the real disk.
        self.free_bytes = None
        #: smartpm.verify.Verifier: check upgrades and undo the ones that break (None = off).
        self.verifier = None
        #: Record what app installs change on this computer (startup items, services, ...).
        self.footprints = False

    # ----- supply-chain settings ----------------------------------------------------
    @property
    def cooldown_days(self) -> int:
        if self.cooldown_override is not None:
            return self.cooldown_override
        return self.policy.cooldown_days if self.policy.cooldown_days is not None else DEFAULT_COOLDOWN_DAYS

    def cooldown(self, backend: Backend, facts) -> CooldownPick:
        """The cooldown's decision for "the latest version" (registries with per-version dates only)."""
        if not backend.publishes_dates:
            return CooldownPick()
        return cooldown_pick(facts, self.cooldown_days)

    def readiness(self, backend: Backend, name: str, version: str | None, facts, explicit: bool) -> Readiness:
        """Does ``name`` (at ``version``; None = latest) fit this machine? See smartpm.readiness."""
        if self.free_bytes is not None:
            return assess(backend, name, version, facts, explicit, free_bytes=self.free_bytes)
        return assess(backend, name, version, facts, explicit)

    def scripts_allowed(self, backend: Backend, name: str) -> bool:
        return scripts_allowed(backend.name, name, self.policy.npm_scripts, self.policy.allow_scripts, self.allow_scripts_override)

    def _prepare(self, backend: Backend, name: str) -> None:
        """Per-package switches the backend reads while acting (npm install scripts)."""
        backend.allow_scripts = self.scripts_allowed(backend, name)

    def script_note(self, backend: Backend, name: str, facts) -> str | None:
        if backend.name == "npm" and facts is not None and facts.install_scripts and not self.scripts_allowed(backend, name):
            return (f"{name} declares install scripts; smartpm installs it with --ignore-scripts. If it does not work, "
                    f"reinstall with: smartpm install npm:{name} --allow-scripts")
        return None

    def _history(self, op: str, backend_name: str, name: str, before: str | None, after: str | None,
                 status: str, detail: str | None = None, scope: str = "global") -> int:
        """Write history and the audit log together (every state change and refusal goes through here)."""
        hid = self.db.record(op, backend_name, name, before, after, status, detail, scope=scope)
        if self.audit is not None:
            self.audit.write(op, backend_name, name, before, after, status, detail, scope=scope, history_id=hid,
                             policy=self.policy.source)
        return hid

    def record(self, op: str, ecosystem: str, name: str, before: str | None, after: str | None, ok: bool,
               detail: str | None = None, scope: str = "global") -> int:
        """Record an action smartpm ran outside a backend (e.g. ``setup`` running ``npm ci``)."""
        return self._history(op, ecosystem, name, before, after, "ok" if ok else "failed", detail, scope=scope)

    def _policy_block(self, op: str, backend: Backend, name: str, reasons: list[str], before: str | None = None) -> None:
        """Record and raise a policy refusal (exit 2; --force does not apply)."""
        if not reasons:
            return
        self._history(op, backend.name, name, before, before, "blocked", "policy: " + "; ".join(reasons), scope=backend.scope)
        raise BlockedError(
            f"Blocked by policy: {backend.name}:{name}: " + " ".join(reasons),
            hint=f"Policy: {self.policy.source}. Ask its owner to allow this package (--force does not override policy).",
        )

    # ----- resolution ----------------------------------------------------
    def backend_for(self, ecosystem: str, scope: str = "global") -> Backend:
        """Available backend for an ecosystem and scope, or an error with the exact fix."""
        try:
            backend = self.registry.get(ecosystem, scope)
        except KeyError:
            raise SmartpmError(f"Unknown ecosystem '{ecosystem}'.") from None
        if scope not in backend.scopes:
            raise SmartpmError(
                f"{backend.display} has no '{scope}' scope.",
                hint=f"Drop --project; supported scopes: {', '.join(backend.scopes)}",
            )
        problem = backend.unavailable_reason()
        if problem:
            raise SmartpmError(problem[0], hint=problem[1] or None)
        return backend

    def resolve(self, ref: PackageRef) -> tuple[Backend, str]:
        """Find the backend and canonical id for a ref.

        Without an ecosystem prefix, app backends are tried in priority order
        (winget, Scoop, Chocolatey on Windows); the first exact match wins.
        """
        if ref.ecosystem:
            backend = self.backend_for(ref.ecosystem, ref.scope or "global")
            return backend, backend.resolve(ref.name) or ref.name
        if ref.scope == "project":
            raise SmartpmError("--project needs an ecosystem prefix.", hint=f"e.g. smartpm install --project php:{ref.name}")
        for backend in self.registry.default_order():
            if not backend.available():
                continue
            resolved = backend.resolve(ref.name)
            if resolved:
                return backend, resolved
        raise SmartpmError(
            f"No package named '{ref.name}' found in any available app manager.",
            hint=f"Search first: smartpm search {ref.name}   or give an ecosystem, e.g. smartpm install pip:{ref.name}",
        )

    def resolve_installed(self, ref: PackageRef) -> tuple[Backend, str]:
        """Like resolve(), but for a bare ref prefers the manager that has it installed."""
        if ref.ecosystem:
            return self.backend_for(ref.ecosystem, ref.scope or "global"), ref.name
        for backend in self.registry.default_order():
            if backend.available() and backend.installed_version(ref.name) is not None:
                return backend, ref.name
        raise SmartpmError(
            f"'{ref.name}' is not installed by any available app manager.",
            hint="See what is installed: smartpm list",
        )

    # ----- checks --------------------------------------------------------
    def check(self, ref: PackageRef) -> tuple[Backend, str, SafetyReport]:
        """Safety-check a ref without installing."""
        backend, name = self.resolve(ref)
        self._refuse_unsupported_version(backend, name, ref)
        want = backend.canonical_version(ref.version) if ref.version else None
        early = self.policy.check_ref(backend.name, name, want)
        report = self.safety.check(backend, name, ref.version)
        report.policy = early + self.policy.check_report(backend.name, name, want, report)
        return backend, name, report

    @staticmethod
    def _refuse_unsupported_version(backend: Backend, name: str, ref: PackageRef) -> None:
        """name@version on a tool that only offers the latest (Store, Homebrew): refuse before asking anything."""
        if ref.version and not backend.supports_version_install:
            raise SmartpmError(
                f"{backend.display} cannot install a specific version of {name}.",
                hint=backend.version_install_hint or f"Install the latest: smartpm install {backend.name}:{name}",
            )

    def plan(self, ref: PackageRef) -> tuple[Backend, Plan]:
        """Compute what an install would do."""
        backend, name = self.resolve(ref)
        return backend, backend.plan(name, ref.version)

    def _enforce_pin(self, backend: Backend, name: str, version: str | None) -> None:
        pin = self.db.get_pin(backend.name, name)
        if pin and (version is None or pin["version"] not in (None, version)):
            held = pin["version"] or "its installed version"
            raise BlockedError(
                f"{backend.name}:{name} is pinned to {held}.",
                hint=f"Unpin first: smartpm unpin {backend.name}:{name}",
            )

    # ----- actions -------------------------------------------------------
    def _record(
        self,
        op: str,
        backend: Backend,
        name: str,
        before: str | None,
        result: OpResult,
        detail: str | None = None,
        expected: str | None = None,
    ) -> ActionOutcome:
        """Verify the real installed version, then write history.

        Native tools sometimes exit 0 without doing anything; if a specific
        ``expected`` version was requested and is not what is installed now,
        the action is recorded as failed.
        """
        after = backend.installed_version(name)
        if result.ok and expected is not None and (after is None or compare_versions(after, expected) != 0):
            result = OpResult(
                False, result.exit_code,
                f"{backend.name} reported success, but the installed version is {after or 'none'} (wanted {expected}).",
                hint=result.hint,
            )
        if result.ok and op == "upgrade" and before is not None and after == before:
            # Nothing changed: not a history entry (it would hijack 'rollback').
            return ActionOutcome(backend.name, name, op, True, before, after, "Already up to date.", skipped=True)
        status = "ok" if result.ok else "failed"
        hid = self._history(op, backend.name, name, before, after, status, detail or (result.message[-500:] or None), scope=backend.scope)
        return ActionOutcome(backend.name, name, op, result.ok, before, after, result.message, hid, hint=result.hint)

    def install(self, ref: PackageRef, force: bool = False, safety: SafetyReport | None = None) -> ActionOutcome:
        """Install (or change version of) a package after safety and pin checks.

        ``force`` overrides a BLOCK verdict. ``safety`` can pass a report the
        caller already computed (e.g. after asking the user to confirm).
        """
        backend, name = self.resolve(ref)
        self._refuse_unsupported_version(backend, name, ref)
        want = backend.canonical_version(ref.version) if ref.version else None
        # Policy first (no network needed), then again with the registry facts.
        self._policy_block("install", backend, name, self.policy.check_ref(backend.name, name, want))
        report = safety or self.safety.check(backend, name, ref.version)
        self._policy_block("install", backend, name, self.policy.check_report(backend.name, name, want, report))
        if report.verdict is Verdict.BLOCK and not force:
            self._history("install", backend.name, name, None, None, "blocked", "; ".join(report.reasons), scope=backend.scope)
            raise BlockedError(
                f"Blocked {backend.name}:{name}: " + " ".join(report.reasons),
                hint=f"If you are sure, re-run with --force: smartpm install {backend.name}:{name} --force",
            )
        before = backend.installed_version(name)
        if before is not None and want is None:
            return ActionOutcome(backend.name, name, "install", True, before, before, "Already installed.", safety=report, skipped=True)
        if before is not None and want is not None and before == want:
            return ActionOutcome(backend.name, name, "install", True, before, before, f"{want} is already installed.", safety=report, skipped=True)
        if before is not None:
            self._enforce_pin(backend, name, want)
        notes: list[str] = []
        version = ref.version
        if version is None:  # "the latest": the update cooldown may pick an older, settled release
            pick = self.cooldown(backend, report.facts)
            if pick.blocked:
                self._history("install", backend.name, name, None, None, "blocked", pick.note, scope=backend.scope)
                raise BlockedError(f"Blocked {backend.name}:{name}: {pick.note}",
                                   hint=f"Install it anyway: smartpm install {backend.name}:{name} --cooldown 0")
            if pick.version:
                version, want = pick.version, backend.canonical_version(pick.version)
                self._policy_block("install", backend, name, self.policy.check_ref(backend.name, name, want))
                notes.append(pick.note)  # type: ignore[arg-type]
        ready = self.readiness(backend, name, version, report.facts, explicit=ref.version is not None)
        if ready.version != version and ready.version is not None:
            version, want = ready.version, backend.canonical_version(ready.version)
            self._policy_block("install", backend, name, self.policy.check_ref(backend.name, name, want))
        notes.extend(n for n in ready.notes() if not n.startswith("BLOCKED"))
        if ready.blocked and not force:
            message, fix = ready.block_message()
            self._history("install", backend.name, name, before, None, "blocked", message, scope=backend.scope)
            raise BlockedError(f"Won't install {backend.name}:{name}: {message}",
                               hint=(f"{fix[0].upper()}{fix[1:]}" if fix else "") +
                               f" (or try anyway: smartpm install {backend.name}:{name} --force)")
        self._prepare(backend, name)
        watch = self.footprints and before is None and backend.kind == "app"
        snap = self._snapshot() if watch else None
        outcome = self._verified(backend, name, before, lambda: self._record(
            "install", backend, name, before, backend.install(name, version), expected=want))
        if snap is not None and outcome.ok and not outcome.skipped:
            self._footprint(backend, name, snap, outcome)
        outcome.safety = report
        note = self.script_note(backend, name, report.facts)
        outcome.notes = notes + ([note] if note else []) + outcome.notes
        return outcome

    def install_prepared(self, backend: Backend, name: str, version: str | None, action: Callable[[], OpResult],
                         detail: str) -> ActionOutcome:
        """Install from something already fetched (an offline bundle): policy, scripts and history still apply.

        The safety check needs the registry, so it ran when the files were fetched; the policy is
        checked again here because it may differ on this machine.
        """
        want = backend.canonical_version(version) if version else None
        self._policy_block("install", backend, name, self.policy.check_ref(backend.name, name, want))
        before = backend.installed_version(name)
        if before is not None and (want is None or before == want):
            return ActionOutcome(backend.name, name, "install", True, before, before, "Already installed.", skipped=True)
        if before is not None:
            self._enforce_pin(backend, name, want)
        self._prepare(backend, name)
        return self._record("install", backend, name, before, action(), detail=detail, expected=want)

    def use(self, ref: PackageRef) -> ActionOutcome:
        """Switch an app to another installed side-by-side version (direct backends)."""
        if not ref.version:
            raise SmartpmError("Which version?", hint=f"smartpm use {ref}@<version>   (see: smartpm info {ref})")
        backend, name = self.resolve_installed(ref)
        want = backend.canonical_version(ref.version)
        before = backend.installed_version(name)
        if before is None:
            raise SmartpmError(f"{backend.name}:{name} is not installed.", hint=f"smartpm install {backend.name}:{name}@{want}")
        if before == want:
            return ActionOutcome(backend.name, name, "use", True, before, before, f"Already using {want}.", skipped=True)
        self._policy_block("use", backend, name, self.policy.check_ref(backend.name, name, want), before)
        self._enforce_pin(backend, name, want)
        result = backend.use(name, ref.version)
        if result is None:
            raise SmartpmError(
                f"{backend.display} cannot keep several versions side by side.",
                hint=f"Install the version instead: smartpm install {backend.name}:{name}@{want}",
            )
        return self._record("use", backend, name, before, result, expected=want)

    def uninstall(self, ref: PackageRef) -> ActionOutcome:
        """Remove a package."""
        backend, name = self.resolve_installed(ref)
        before = backend.installed_version(name)
        if before is None:
            raise SmartpmError(f"{backend.name}:{name} is not installed.", hint="See what is installed: smartpm list")
        outcome = self._record("uninstall", backend, name, before, backend.uninstall(name))
        if outcome.ok and self.footprints:
            self._leftovers(backend, name, outcome)
        return outcome

    # ----- install footprint ---------------------------------------------------------------
    def _snapshot(self):
        from smartpm import footprint

        try:
            return footprint.collect(self.registry.runner)
        except Exception:
            return None

    def _footprint(self, backend: Backend, name: str, before, outcome: ActionOutcome) -> None:
        from smartpm import footprint

        try:
            fp = footprint.diff(before, footprint.collect(self.registry.runner))
            ref = f"{backend.name}:{name}"
            footprint.save(ref, outcome.history_id, fp)
        except Exception:
            return
        outcome.footprint = fp
        outcome.notes.append(f"Changed during the install: {footprint.summary(fp)}. Details: smartpm footprint {ref}")

    def _leftovers(self, backend: Backend, name: str, outcome: ActionOutcome) -> None:
        from smartpm import footprint

        ref = f"{backend.name}:{name}"
        rec = footprint.load(ref)
        if rec is None:
            return
        try:
            left = footprint.leftovers(rec["footprint"], self.registry.runner)
        except Exception:
            return
        rec["uninstalled"] = outcome.history_id
        rec["leftovers"] = left
        footprint.update(rec)
        outcome.leftovers = left
        if left:
            what = ", ".join(f"{footprint.LABELS[i['category']]} {i['key'].removeprefix('file:')}" for i in left[:3])
            outcome.notes.append(f"Left behind ({len(left)}): {what}{' ...' if len(left) > 3 else ''}. "
                                 f"Remove: smartpm footprint {ref} --clean")
        else:
            outcome.notes.append("Nothing left behind from what the install added.")

    def upgrade(self, ref: PackageRef) -> ActionOutcome:
        """Upgrade one package to its latest version (pins are respected)."""
        backend, name = self.resolve_installed(ref)
        if self.db.get_pin(backend.name, name):
            return ActionOutcome(backend.name, name, "upgrade", True, message="Pinned; skipped.", skipped=True)
        before = backend.installed_version(name)
        if before is None:
            raise SmartpmError(f"{backend.name}:{name} is not installed.", hint=f"Install it: smartpm install {backend.name}:{name}")
        if self.policy.active:
            target = backend.plan(name).to_version  # policy version rules need the target
            self._policy_block("upgrade", backend, name, self.policy.check_ref(backend.name, name, target), before)
        return self._upgrade_one(backend, name, before)

    def _upgrade_one(self, backend: Backend, name: str, before: str | None) -> ActionOutcome:
        """Upgrade to the latest release, or to the newest one past the cooldown."""
        self._prepare(backend, name)
        if backend.publishes_dates and self.cooldown_days > 0:
            facts = backend.facts(name)
            pick = self.cooldown(backend, facts)
            if pick.blocked or (pick.version and before and compare_versions(pick.version, before) <= 0):
                return ActionOutcome(backend.name, name, "upgrade", True, before, before, skipped=True, message=(
                    f"Skipped: {facts.latest_version} is younger than the {self.cooldown_days}-day update cooldown. "
                    "Upgrade anyway with --cooldown 0."))
            if pick.version:
                want = backend.canonical_version(pick.version)
                self._policy_block("upgrade", backend, name, self.policy.check_ref(backend.name, name, want), before)
                version = pick.version
                outcome = self._verified(backend, name, before, lambda: self._record(
                    "upgrade", backend, name, before, backend.install(name, version), expected=want))
                outcome.notes.insert(0, pick.note)  # type: ignore[arg-type]
                return outcome
        return self._verified(backend, name, before, lambda: self._record("upgrade", backend, name, before, backend.upgrade(name)))

    def _verified(self, backend: Backend, name: str, before: str | None,
                  change: Callable[[], ActionOutcome]) -> ActionOutcome:
        """Run a version change; with a verifier, check the package afterwards and undo it if it broke."""
        if self.verifier is None or before is None:
            return change()
        base = self.verifier.baseline(backend, name)
        outcome = change()
        if not outcome.ok or outcome.skipped or outcome.history_id is None:
            return outcome
        result = self.verifier.after(backend, name, base)
        outcome.verify = result
        if result.ok:
            return outcome
        ref, new = f"{backend.name}:{name}", outcome.to_version or "?"
        outcome.ok = False
        if not self.verifier.rollback:
            outcome.message = f"{new} is installed but failed its check ({result.reason()}); kept as asked."
            outcome.hint = f"Undo it: smartpm rollback {outcome.history_id}"
            return outcome
        try:
            undo = self.rollback(outcome.history_id)
            outcome.rolled_back = undo.ok
            problem = undo.message.strip()
        except SmartpmError as exc:
            problem = exc.message
        if outcome.rolled_back:
            outcome.message = f"{new} failed its check ({result.reason()}); rolled back to {before}."
            outcome.hint = f"Keep {new} anyway: smartpm install {ref}@{new} (or upgrade with --no-verify)"
        else:
            outcome.message = (f"{new} failed its check ({result.reason()}) and putting {before} back failed: "
                               + (problem.splitlines()[-1] if problem else "unknown error"))
            outcome.hint = f"Undo it by hand: smartpm rollback {outcome.history_id}"
        return outcome

    def upgrade_all(self, ecosystems: list[str] | None = None, notify: Notify | None = None) -> UpgradeSummary:
        """Upgrade every outdated, unpinned package across available backends."""
        summary = UpgradeSummary()
        for backend in self.registry.available():
            if ecosystems and backend.name not in ecosystems:
                continue
            for pkg in backend.outdated():
                if pkg.pinned or self.db.get_pin(backend.name, pkg.name):
                    summary.outcomes.append(ActionOutcome(backend.name, pkg.name, "upgrade", True, pkg.current, pkg.current, "Pinned; skipped.", skipped=True))
                    continue
                denied = self.policy.check_ref(backend.name, pkg.name, pkg.latest)
                if denied:
                    detail = "policy: " + "; ".join(denied)
                    self._history("upgrade", backend.name, pkg.name, pkg.current, pkg.current, "blocked", detail, scope=backend.scope)
                    summary.outcomes.append(ActionOutcome(backend.name, pkg.name, "upgrade", False, pkg.current, pkg.current,
                                                          "Blocked by policy: " + " ".join(denied), blocked=True))
                    continue
                if notify:
                    notify(f"Upgrading {backend.name}:{pkg.name} {pkg.current or '?'} -> {pkg.latest or '?'}")
                summary.outcomes.append(self._upgrade_one(backend, pkg.name, pkg.current))
        return summary

    def plan_rollback(self, entry_id: int | None = None) -> RollbackPlan:
        """Work out (without acting) how to undo a history entry.

        Default target is the most recent successful change. Note that undoing
        a ``rollback`` entry re-applies the change it undid.
        """
        entry = self.db.entry(entry_id) if entry_id else self.db.last_successful_change()
        if entry is None:
            raise SmartpmError("Nothing to roll back.", hint="See history: smartpm history")
        if entry.status != "ok" or entry.op not in ("install", "uninstall", "upgrade", "rollback", "use"):
            raise SmartpmError(f"History entry #{entry.id} ({entry.op}, {entry.status}) cannot be undone.", hint="See history: smartpm history")
        backend = self.backend_for(entry.ecosystem, entry.scope)
        current = backend.installed_version(entry.name)
        ref = f"{entry.ecosystem}:{entry.name}"
        if entry.from_version is None:
            if current is None:
                raise SmartpmError(f"{ref} is already absent; nothing to undo for #{entry.id}.")
            return RollbackPlan(entry, "uninstall", None)
        if current == entry.from_version:
            raise SmartpmError(f"{ref} is already at {entry.from_version}; nothing to undo for #{entry.id}.")
        return RollbackPlan(entry, "install", entry.from_version)

    def rollback(self, entry_id: int | None = None, plan: RollbackPlan | None = None) -> ActionOutcome:
        """Undo one history entry (default: the most recent successful change)."""
        plan = plan or self.plan_rollback(entry_id)
        entry = plan.entry
        backend = self.backend_for(entry.ecosystem, entry.scope)
        current = backend.installed_version(entry.name)
        if plan.action != "uninstall":
            self._policy_block("rollback", backend, entry.name, self.policy.check_ref(backend.name, entry.name, plan.version), current)
        if plan.action == "uninstall":
            result = backend.uninstall(entry.name)
        else:
            result = backend.install(entry.name, plan.version)
        return self._record("rollback", backend, entry.name, current, result, f"undo #{entry.id}", expected=plan.version)

    def pin(self, ref: PackageRef) -> tuple[str | None, OpResult | None]:
        """Pin a package (to ``ref.version`` or the installed version)."""
        backend, name = self.resolve_installed(ref) if ref.version is None else self.resolve(ref)
        version = ref.version or backend.installed_version(name)
        if version is None:
            raise SmartpmError(
                f"{backend.name}:{name} is not installed, so there is no version to pin.",
                hint=f"Pin an explicit version: smartpm pin {backend.name}:{name}@<version>",
            )
        self.db.set_pin(backend.name, name, version)
        native = backend.native_pin(name, version)
        self._history("pin", backend.name, name, None, version, "ok", "native" if native and native.ok else "smartpm-only")
        return version, native

    def unpin(self, ref: PackageRef) -> bool:
        """Remove a pin; True if one existed."""
        eco = ref.ecosystem
        if eco is None:
            matches = [p for p in self.db.pins() if p["name"] == ref.name.lower()]
            if len(matches) != 1:
                raise SmartpmError(f"Specify the ecosystem, e.g. smartpm unpin winget:{ref.name}")
            eco = matches[0]["ecosystem"]
        existed = self.db.remove_pin(eco, ref.name)
        backend = self.registry.get(eco)
        if backend.available():
            backend.native_unpin(ref.name)
        self._history("unpin", eco, ref.name, None, None, "ok")
        return existed

    def history(self, limit: int = 50) -> list[HistoryEntry]:
        """Recent history."""
        return self.db.history(limit)

    # ----- snapshots -----------------------------------------------------
    def current_state(self) -> dict[str, dict[str, str | None]]:
        """{ecosystem: {name: version}} for every available backend."""
        return {b.name: {p.name: p.version for p in b.installed()} for b in self.registry.available()}

    def snapshot_save(self, name: str) -> dict[str, dict[str, str | None]]:
        """Record the machine's installed packages under ``name``."""
        state = self.current_state()
        self.db.save_snapshot(name, state)
        return state

    def snapshot_diff(self, name: str) -> list[dict[str, str | None]]:
        """Differences between a snapshot and the current machine."""
        saved = self.db.get_snapshot(name)
        if saved is None:
            raise SmartpmError(f"No snapshot named '{name}'.", hint="List snapshots: smartpm snapshot list")
        current = self.current_state()
        diff: list[dict[str, str | None]] = []
        for eco in sorted(set(saved) | set(current)):
            old, new = saved.get(eco, {}), current.get(eco, {})
            for pkg in sorted(set(old) | set(new), key=str.lower):
                if old.get(pkg) != new.get(pkg) or (pkg in old) != (pkg in new):
                    change = "added" if pkg not in old else "removed" if pkg not in new else "changed"
                    diff.append({"ecosystem": eco, "name": pkg, "change": change, "snapshot": old.get(pkg), "current": new.get(pkg)})
        return diff
