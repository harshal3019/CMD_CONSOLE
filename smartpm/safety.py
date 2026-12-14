"""ALLOW / CAUTION / BLOCK verdicts before installing.

Signals: the package must exist (catches hallucinated names), must not look
like a typo of a popular package, should not be brand new or barely used, and
should have no known vulnerabilities (OSV). Missing data is reported as
"unknown", never treated as good or bad on its own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib import resources

from smartpm.backends.base import Backend
from smartpm.http import Http
from smartpm.models import PackageFacts, Verdict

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
) -> SafetyReport:
    """Pure verdict logic over already-collected facts."""
    today = today or date.today()
    reasons: list[str] = []
    verdict = Verdict.ALLOW

    def raise_to(v: Verdict) -> None:
        nonlocal verdict
        order = [Verdict.ALLOW, Verdict.CAUTION, Verdict.BLOCK]
        if order.index(v) > order.index(verdict):
            verdict = v

    if facts.exists is False:
        return SafetyReport(Verdict.BLOCK, ["Package does not exist in the registry (typo or hallucinated name)."], facts)
    if facts.exists is None:
        raise_to(Verdict.CAUTION)
        reasons.append("Could not reach the registry; existence is unknown.")

    age = _days_since(facts.first_release, today)
    young = age is not None and age < NEW_PACKAGE_DAYS
    unpopular = facts.downloads is not None and facts.downloads < LOW_DOWNLOADS

    target = typosquat_target(name, popular)
    if target:
        if young or unpopular:
            raise_to(Verdict.BLOCK)
            reasons.append(f"Name is very close to popular package '{target}' and is new or rarely used (likely typosquat).")
        else:
            raise_to(Verdict.CAUTION)
            reasons.append(f"Name is very close to popular package '{target}'. Did you mean '{target}'?")

    if young:
        raise_to(Verdict.CAUTION)
        reasons.append(f"First published {age} days ago.")
    if unpopular:
        raise_to(Verdict.CAUTION)
        reasons.append(f"Only {facts.downloads} downloads last week.")
    if facts.deprecated:
        raise_to(Verdict.CAUTION)
        reasons.append("Package or latest release is deprecated/yanked.")

    if facts.vulnerabilities:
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

    if verdict is Verdict.ALLOW and not [r for r in reasons if "unknown" not in r]:
        reasons.insert(0, "Exists in registry; no risk signals found.")
    return SafetyReport(verdict, reasons, facts)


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
        if facts.exists and backend.osv_ecosystem and target:
            osv = osv_vulnerabilities(self.http, backend.osv_ecosystem, name, target)
            if osv is not None:
                facts.vulnerabilities = sorted(set((facts.vulnerabilities or []) + osv))
        elif facts.exists and backend.osv_ecosystem:
            facts.vulnerabilities = None
        return evaluate(name, facts, self.popular.get(backend.name, []))
