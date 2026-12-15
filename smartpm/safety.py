"""ALLOW / CAUTION / BLOCK verdicts before installing.

Signals: the package must exist (catches hallucinated names), must not look
like a typo of a popular package, should not be brand new or barely used, and
should have no known vulnerabilities (OSV). Missing data is reported as
"unknown", never treated as good or bad on its own.

Known vulnerabilities (details in smartpm.vulns):

* reported as MALWARE                     -> BLOCK
* a CRITICAL advisory (CVSS 9.0 or more)  -> BLOCK, with the version that fixes it
* any other advisory (high/medium/low)    -> CAUTION, with the version that fixes it

``--force`` overrides a BLOCK; a policy (``block_vulnerabilities``) cannot be
overridden. Every report also says how much the problems can affect this machine
(``impact``: none / low / medium / high / severe, with reasons) and a 0-100 ``risk``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib import resources

from smartpm import vulns
from smartpm.backends.base import Backend
from smartpm.http import Http
from smartpm.models import PackageFacts, Verdict
from smartpm.vulns import Advisory

OSV_URL = "https://api.osv.dev/v1/query"
NEW_PACKAGE_DAYS = 30
LOW_DOWNLOADS = 500


@dataclass
class SafetyReport:
    """Result of a safety check."""

    verdict: Verdict
    reasons: list[str] = field(default_factory=list)
    facts: PackageFacts = field(default_factory=PackageFacts)
    #: Why the organisation policy refuses this package (empty = allowed). Not overridable by --force.
    policy: list[str] = field(default_factory=list)
    #: Known vulnerabilities of the version that would be installed, merged and worst first (OSV).
    advisories: list[Advisory] = field(default_factory=list)
    #: How much they can affect this machine: {"level": none|low|medium|high|severe, "points": [...]}.
    impact: dict | None = None
    #: 0-100: the worst advisory's CVSS (x10) plus the other risk signals.
    risk: int = 0
    #: Maintainer risk (smartpm.maintainers.assess): publisher, repository, signals.
    maintainer: dict | None = None


def load_popular() -> dict[str, list[str]]:
    """Popular package names per ecosystem (typosquat reference list)."""
    text = resources.files("smartpm").joinpath("data/popular.json").read_text(encoding="utf-8")
    return {k: v for k, v in json.loads(text).items() if not k.startswith("_")}


def _norm(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def edit_distance(a: str, b: str) -> int:
    """Damerau-Levenshtein (optimal string alignment) distance."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def typosquat_target(name: str, popular: list[str]) -> str | None:
    """Popular name that ``name`` is suspiciously close to (None if none)."""
    n = _norm(name)
    normed = {_norm(p): p for p in popular}
    if n in normed or len(n) < 4:
        return None
    limit = 1 if len(n) <= 6 else 2
    for pn, original in normed.items():
        if abs(len(pn) - len(n)) <= limit and edit_distance(n, pn) <= limit:
            return original
    return None


def _days_since(iso: str | None, today: date) -> int | None:
    if not iso:
        return None
    try:
        return (today - datetime.fromisoformat(iso[:10]).date()).days
    except ValueError:
        return None


def osv_vulnerabilities(http: Http, ecosystem: str, name: str, version: str | None) -> list[str] | None:
    """Advisory ids from OSV for a package/version (None if the lookup failed)."""
    body: dict = {"package": {"name": name, "ecosystem": ecosystem}}
    if version:
        body["version"] = version
    res = http.post_json(OSV_URL, body)
    if not res.ok or not isinstance(res.data, dict):
        return None
    return [v["id"] for v in res.data.get("vulns") or [] if v.get("id")]


def evaluate(
    name: str,
    facts: PackageFacts,
    popular: list[str],
    today: date | None = None,
    advisories: list[Advisory] | None = None,
    context: dict | None = None,
    ref: str | None = None,
    maintainer: dict | None = None,
) -> SafetyReport:
    """Pure verdict logic over already-collected facts.

    ``advisories``: the OSV advisories of the version to install (None = only the ids in
    ``facts.vulnerabilities`` are known). ``context``: {"kind", "scope", "admin"} of this machine,
    for the impact. ``ref``: "eco:name" for fix commands.
    """
    today = today or date.today()
    reasons: list[str] = []
    verdict = Verdict.ALLOW
    extra = 0  # risk points from non-vulnerability signals

    def raise_to(v: Verdict) -> None:
        nonlocal verdict
        order = [Verdict.ALLOW, Verdict.CAUTION, Verdict.BLOCK]
        if order.index(v) > order.index(verdict):
            verdict = v

    if facts.exists is False:
        return SafetyReport(Verdict.BLOCK, ["Package does not exist in the registry (typo or hallucinated name)."], facts,
                            risk=100)
    if facts.exists is None:
        raise_to(Verdict.CAUTION)
        reasons.append("Could not reach the registry; existence is unknown.")
        extra += 20

    age = _days_since(facts.first_release, today)
    young = age is not None and age < NEW_PACKAGE_DAYS
    unpopular = facts.downloads is not None and facts.downloads < LOW_DOWNLOADS

    target = typosquat_target(name, popular)
    if target:
        if young or unpopular:
            raise_to(Verdict.BLOCK)
            reasons.append(f"Name is very close to popular package '{target}' and is new or rarely used (likely typosquat).")
            extra += 70
        else:
            raise_to(Verdict.CAUTION)
            reasons.append(f"Name is very close to popular package '{target}'. Did you mean '{target}'?")
            extra += 30

    if young:
        raise_to(Verdict.CAUTION)
        reasons.append(f"First published {age} days ago.")
        extra += 15
    if unpopular:
        raise_to(Verdict.CAUTION)
        reasons.append(f"Only {facts.downloads} downloads last week.")
        extra += 10
    if young and unpopular and facts.install_scripts:
        raise_to(Verdict.CAUTION)
        reasons.append("New, rarely used and runs install scripts: a common pattern of malicious packages.")
        extra += 20
    if facts.deprecated:
        raise_to(Verdict.CAUTION)
        reasons.append("Package or latest release is deprecated/yanked.")
        extra += 10

    if advisories:
        _vulnerability_reasons(advisories, ref or name, raise_to, reasons)
    elif facts.vulnerabilities:
        malicious = [v for v in facts.vulnerabilities if v.startswith("MAL-")]
        if malicious:
            raise_to(Verdict.BLOCK)
            reasons.append("Reported as MALICIOUS: " + ", ".join(malicious[:5]))
        others = [v for v in facts.vulnerabilities if not v.startswith("MAL-")]
        if others:
            raise_to(Verdict.CAUTION)
            reasons.append(f"{len(others)} known vulnerabilities: " + ", ".join(others[:5]))
    elif facts.vulnerabilities is None and facts.exists:
        reasons.append("Vulnerability data: unknown.")

    for signal in (maintainer or {}).get("signals", []):
        if signal["level"] == "caution":
            raise_to(Verdict.CAUTION)
            reasons.append(signal["text"])
            extra += 25 if signal["key"] == "new-publisher" else 15

    if verdict is Verdict.ALLOW and not [r for r in reasons if "unknown" not in r]:
        reasons.insert(0, "Exists in registry; no risk signals found.")
    ctx = context or {}
    advs = advisories or []
    effect = vulns.impact(advs, ctx.get("kind", "app"), ctx.get("scope", "global"), bool(ctx.get("admin"))) \
        if advisories is not None else None
    risk = vulns.risk_score(advs, extra)
    if not advs and facts.vulnerabilities:
        risk = max(risk, 100 if any(v.startswith("MAL-") for v in facts.vulnerabilities) else 50)
    return SafetyReport(verdict, reasons, facts, advisories=advs, impact=effect, risk=risk, maintainer=maintainer)


def _vulnerability_reasons(advisories: list[Advisory], ref: str, raise_to, reasons: list[str]) -> None:
    malware = [a for a in advisories if a.malicious]
    if malware:
        raise_to(Verdict.BLOCK)
        reasons.append("Reported as MALICIOUS: " + ", ".join(a.id for a in malware[:5]))
    others = [a for a in advisories if not a.malicious]
    if not others:
        return
    fix, unfixed = vulns.fix_for_all(others)
    top = others[0]
    score = f", CVSS {top.score}" if top.score is not None else ""
    worst = f"Worst: {top.id} ({top.severity.lower()}{score}){': ' + top.summary if top.summary else ''}."
    if fix:
        fix_text = f" Fixed in {fix}: smartpm install {ref}@{fix}" + (f" ({unfixed} still unfixed)." if unfixed else ".")
    else:
        fix_text = " No fixed version is published yet."
    critical = [a for a in others if a.severity == "CRITICAL"]
    if critical:
        raise_to(Verdict.BLOCK)
        reasons.append(f"{len(critical)} CRITICAL known vulnerabilit{'y' if len(critical) == 1 else 'ies'} "
                       f"({len(others)} in all: {vulns.counts(others)}). {worst}{fix_text}")
    else:
        raise_to(Verdict.CAUTION)
        reasons.append(f"{len(others)} known vulnerabilit{'y' if len(others) == 1 else 'ies'} ({vulns.counts(others)}). "
                       f"{worst}{fix_text}")


class SafetyChecker:
    """Collects facts from a backend (+ OSV) and evaluates them."""

    def __init__(self, http: Http | None = None, popular: dict[str, list[str]] | None = None) -> None:
        self.http = http or Http()
        self.popular = popular if popular is not None else load_popular()

    def check(self, backend: Backend, name: str, version: str | None = None) -> SafetyReport:
        """Run the full safety check for one package.

        Vulnerabilities are looked up for the version that would actually be
        installed (``version`` or the latest). Without a known version OSV is
        not queried, since a version-less query returns every historical advisory.
        """
        facts = backend.facts(name)
        target = version or facts.latest_version
        if version and version != facts.latest_version:
            # Registry-provided vulns describe the latest release, not this one.
            facts.vulnerabilities = None
        advisories = None
        if facts.exists and backend.osv_ecosystem and target:
            advisories = vulns.query(self.http, backend.osv_ecosystem, name, target)
            if advisories is not None:
                ids = [i for a in advisories for i in [a.id, *a.aliases]]
                facts.vulnerabilities = sorted(set((facts.vulnerabilities or []) + ids))
        elif facts.exists and backend.osv_ecosystem:
            facts.vulnerabilities = None
        maintainer = None
        if facts.exists:
            from smartpm import maintainers

            try:
                maintainer = maintainers.assess(self.http, facts, target)
            except Exception:
                maintainer = None
        return evaluate(name, facts, self.popular.get(backend.name, []), advisories=advisories,
                        context=self.context(backend), ref=f"{backend.name}:{name}", maintainer=maintainer)

    @staticmethod
    def context(backend: Backend) -> dict:
        """What about this machine changes the impact: kind of package, who it is installed for, admin."""
        from smartpm.platform import is_admin

        try:
            admin = is_admin()
        except Exception:
            admin = False
        return {"kind": "library" if backend.kind == "library" else "app", "scope": backend.scope, "admin": admin}
