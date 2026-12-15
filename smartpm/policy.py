"""Organisation policy: which packages may be installed, enforced on every install.

Where the policy comes from (first that exists):

1. ``SMARTPM_POLICY``: a file path or an https URL;
2. the machine policy, ``%ProgramData%\\smartpm\\policy.yaml|.json`` (``/etc/smartpm/...``
   elsewhere); write-protected for normal users, so admins control it;
3. ``<data_dir>/policy.yaml|.json`` for a single user.

Rules (all optional)::

    version: 1
    ecosystems: {allow: [winget, scoop, pypi], deny: [msstore]}
    packages:
      allow: ["winget:*", "pypi:requests"]      # if present, only matching packages
      deny:  ["npm:event-stream", "*crypto*"]   # globs over "ecosystem:name" or "name"
    min_verdict: CAUTION      # refuse anything worse, even with --force (ALLOW: CAUTION is refused too)
    max_age_days: 730         # last release older than this -> refused (unmaintained)
    min_age_days: 14          # package first published less than this ago -> refused
    versions: {"pypi:requests": ">=2.31,<3"}

A policy that cannot be read refuses every install ("fail closed"), but read
operations keep working. A URL policy that is unreachable falls back to the
last copy fetched successfully. ``--force`` never overrides policy.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from smartpm.errors import SmartpmError
from smartpm.fileformat import parse
from smartpm.models import Verdict
from smartpm.paths import data_dir
from smartpm.spec import canonical_ecosystem
from smartpm.supply import license_problems
from smartpm.versions import compare_versions

KNOWN_KEYS = {"version", "ecosystems", "packages", "min_verdict", "max_age_days", "min_age_days", "versions", "sources", "description",
              "cooldown_days", "licenses", "npm_scripts", "dashboard", "block_vulnerabilities",
              "block_new_publisher"}
#: block_vulnerabilities values -> the lowest advisory severity that is refused.
VULN_THRESHOLDS = {"critical": "CRITICAL", "high": "HIGH", "medium": "MEDIUM", "low": "LOW", "any": "UNKNOWN"}
CONSTRAINT_RE = re.compile(r"^\s*(==|!=|>=|<=|>|<|=)?\s*([A-Za-z0-9][A-Za-z0-9._+\-~:]*)\s*$")
VERDICT_RANK = {Verdict.ALLOW: 0, Verdict.CAUTION: 1, Verdict.BLOCK: 2}


@dataclass
class Policy:
    """A parsed policy. ``error`` set = unusable: every install is refused with it."""

    source: str | None = None
    allow_ecosystems: set[str] | None = None
    deny_ecosystems: set[str] = field(default_factory=set)
    allow_packages: list[str] | None = None
    deny_packages: list[str] = field(default_factory=list)
    #: None = not set: the safety check alone decides (and --force can override its BLOCK).
    min_verdict: Verdict | None = None
    max_age_days: int | None = None
    min_age_days: int | None = None
    versions: dict[str, str] = field(default_factory=dict)
    #: Download origins for direct installs, as globs on "github.com/owner/repo" or "host/path".
    allow_sources: list[str] | None = None
    deny_sources: list[str] = field(default_factory=list)
    #: Skip releases younger than this many days (None = smartpm's default, 7).
    cooldown_days: int | None = None
    allow_licenses: list[str] | None = None
    deny_licenses: list[str] = field(default_factory=list)
    unknown_license: str = "allow"  # allow | block
    npm_scripts: str = "block"  # block | allow
    #: Refuse versions with a known vulnerability this severe or worse: critical | high | medium | low | any.
    block_vulnerabilities: str | None = None
    #: Refuse versions published by someone new to the package (npm), or from an archived repository.
    block_new_publisher: bool = False
    allow_scripts: list[str] = field(default_factory=list)
    #: Central dashboard every machine joins on its first smartpm command: {"server", "join_code", "cafile"}.
    dashboard: dict[str, str] | None = None
    error: str | None = None
    stale: bool = False  # URL unreachable; using the cached copy

    @property
    def active(self) -> bool:
        return self.source is not None

    # ----- checks ------------------------------------------------------
    def check_ref(self, ecosystem: str, name: str, version: str | None = None) -> list[str]:
        """Reasons to refuse, from what is known before contacting the registry."""
        if self.error:
            return [f"Policy unavailable ({self.error}); installs are refused until it can be read."]
        reasons = []
        if self.allow_ecosystems is not None and ecosystem not in self.allow_ecosystems:
            reasons.append(f"Ecosystem '{ecosystem}' is not allowed by policy (allowed: {', '.join(sorted(self.allow_ecosystems))}).")
        if ecosystem in self.deny_ecosystems:
            reasons.append(f"Ecosystem '{ecosystem}' is denied by policy.")
        hit = _first_match(self.deny_packages, ecosystem, name)
        if hit:
            reasons.append(f"{ecosystem}:{name} is denied by policy (rule '{hit}').")
        if self.allow_packages is not None and not _first_match(self.allow_packages, ecosystem, name):
            reasons.append(f"{ecosystem}:{name} is not on the policy's allow list.")
        origin = source_of(ecosystem, name)
        if origin:
            hit = next((p for p in self.deny_sources if fnmatch.fnmatchcase(origin, p.lower())), None)
            if hit:
                reasons.append(f"Source {origin} is denied by policy (rule '{hit}').")
            if self.allow_sources is not None and not any(fnmatch.fnmatchcase(origin, p.lower()) for p in self.allow_sources):
                reasons.append(f"Source {origin} is not on the policy's allowed sources.")
        if version:
            reasons += self.check_version(ecosystem, name, version)
        return reasons

    def check_version(self, ecosystem: str, name: str, version: str) -> list[str]:
        reasons = []
        for pattern, spec in self.versions.items():
            if _match(pattern, ecosystem, name) and not satisfies(version, spec):
                reasons.append(f"{ecosystem}:{name} {version} violates the policy version rule '{spec}'.")
        return reasons

    def check_report(self, ecosystem: str, name: str, version: str | None, report: Any, today: date | None = None) -> list[str]:
        """Reasons to refuse after the safety check (verdict, ages, target version)."""
        if self.error:
            return []  # already reported by check_ref
        reasons = []
        if self.min_verdict is not None and VERDICT_RANK[report.verdict] > VERDICT_RANK[self.min_verdict]:
            reasons.append(f"Safety verdict {report.verdict.value} is below the policy minimum ({self.min_verdict.value}).")
        facts = report.facts
        today = today or datetime.now(timezone.utc).date()
        if self.max_age_days is not None:
            last = _date(facts.latest_release)
            if last is None:
                reasons.append(f"Last release date unknown; policy requires a release within {self.max_age_days} days.")
            elif (today - last).days > self.max_age_days:
                reasons.append(f"Last release was {(today - last).days} days ago; policy allows at most {self.max_age_days}.")
        if self.min_age_days is not None:
            first = _date(facts.first_release)
            if first is None:
                reasons.append(f"First release date unknown; policy requires packages older than {self.min_age_days} days.")
            elif (today - first).days < self.min_age_days:
                reasons.append(f"First published {(today - first).days} days ago; policy requires at least {self.min_age_days}.")
        target = version or facts.latest_version
        if target and not version:
            reasons += self.check_version(ecosystem, name, target)
        reasons += license_problems(facts.license, self.allow_licenses, self.deny_licenses, self.unknown_license)
        reasons += self.vulnerability_problems(report)
        reasons += self.maintainer_problems(report)
        return reasons

    def maintainer_problems(self, report: Any) -> list[str]:
        """With ``block_new_publisher``: the maintainer CAUTION signals become refusals."""
        if not self.block_new_publisher:
            return []
        from smartpm.maintainers import cautions

        return [f"Policy block_new_publisher: {s['text']}" for s in cautions(getattr(report, 'maintainer', None))]

    def vulnerability_problems(self, report: Any) -> list[str]:
        """Known vulnerabilities at or above ``block_vulnerabilities`` (malware always counts)."""
        if not self.block_vulnerabilities:
            return []
        from smartpm.vulns import LEVELS

        floor = LEVELS.index(VULN_THRESHOLDS[self.block_vulnerabilities])
        bad = [a for a in getattr(report, "advisories", None) or [] if a.malicious or LEVELS.index(a.severity) >= floor]
        if not bad:
            return []
        fixes = [a.fixed for a in bad if a.fixed]
        return [f"Known vulnerabilities at or above the policy limit ({self.block_vulnerabilities}): "
                + ", ".join(f"{a.id} ({a.severity.lower()})" for a in bad[:5])
                + (f". A fixed version exists ({max(fixes, key=_vkey)}); install that version." if fixes else ".")]

    def describe(self) -> dict[str, Any]:
        return {
            "source": self.source, "error": self.error, "stale": self.stale,
            "ecosystems": {"allow": sorted(self.allow_ecosystems) if self.allow_ecosystems is not None else None,
                           "deny": sorted(self.deny_ecosystems)},
            "packages": {"allow": self.allow_packages, "deny": self.deny_packages},
            "min_verdict": self.min_verdict.value if self.min_verdict else None, "max_age_days": self.max_age_days,
            "min_age_days": self.min_age_days, "versions": self.versions,
            "sources": {"allow": self.allow_sources, "deny": self.deny_sources},
            "cooldown_days": self.cooldown_days,
            "licenses": {"allow": self.allow_licenses, "deny": self.deny_licenses, "unknown": self.unknown_license},
            "npm_scripts": {"default": self.npm_scripts, "allow": self.allow_scripts},
            "block_vulnerabilities": self.block_vulnerabilities,
            "block_new_publisher": self.block_new_publisher,
            "dashboard": {"server": self.dashboard["server"],
                          "join_code": "set" if self.dashboard.get("join_code") else "not set (joins by license)"}
                         if self.dashboard else None,
        }


def _vkey(version: str):
    from functools import cmp_to_key

    from smartpm.versions import compare_versions

    return cmp_to_key(compare_versions)(version)


def source_of(ecosystem: str, name: str) -> str | None:
    """Where a direct install downloads from, lower-cased ("github.com/owner/repo", "host/path"), else None.

    Registry ecosystems have one fixed source (their registry), controlled with ``ecosystems``.
    ``url:<app>`` (an already installed app named without its URL) has no checkable origin here.
    """
    if ecosystem == "github":
        return f"github.com/{name}".lower()
    if ecosystem == "url" and name.lower().startswith("https://"):
        return name[len("https://"):].lower()
    return None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value[:10]) if value else None
    except ValueError:
        return None


def _match(pattern: str, ecosystem: str, name: str) -> bool:
    p = pattern.lower()
    n = name.lower()
    if ":" in p and not p.startswith(("http", "*")):
        eco, _, rest = p.partition(":")
        try:
            eco = canonical_ecosystem(eco)
        except SmartpmError:
            return False
        return eco == ecosystem and fnmatch.fnmatchcase(n, rest)
    return fnmatch.fnmatchcase(n, p) or fnmatch.fnmatchcase(f"{ecosystem}:{n}", p)


def _first_match(patterns: list[str], ecosystem: str, name: str) -> str | None:
    return next((p for p in patterns if _match(p, ecosystem, name)), None)


def satisfies(version: str, spec: str) -> bool:
    """True if ``version`` meets every comma-separated clause of ``spec`` (``>=2.31,<3``)."""
    for clause in spec.split(","):
        if not clause.strip():
            continue
        m = CONSTRAINT_RE.match(clause)
        if not m:
            return False  # malformed clause: refuse rather than guess
        op, bound = m.group(1) or "==", m.group(2)
        c = compare_versions(version, bound)
        ok = {"==": c == 0, "=": c == 0, "!=": c != 0, ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0}[op]
        if not ok:
            return False
    return True


# ----- loading -----------------------------------------------------------------------
def from_data(data: Any, source: str) -> Policy:
    """Validate parsed policy data. Unknown keys are errors: a typo must not weaken a policy."""
    if not isinstance(data, dict):
        raise SmartpmError(f"Policy {source} must be a mapping of rules.")
    unknown = set(data) - KNOWN_KEYS
    if unknown:
        raise SmartpmError(f"Policy {source} has unknown keys: {', '.join(sorted(unknown))}.")
    p = Policy(source=source)
    ecos = data.get("ecosystems") or {}
    if not isinstance(ecos, dict) or set(ecos) - {"allow", "deny"}:
        raise SmartpmError(f"Policy {source}: 'ecosystems' takes 'allow' and 'deny' lists.")
    if ecos.get("allow") is not None:
        p.allow_ecosystems = {canonical_ecosystem(e) for e in _list(ecos["allow"], "ecosystems.allow")}
    p.deny_ecosystems = {canonical_ecosystem(e) for e in _list(ecos.get("deny") or [], "ecosystems.deny")}
    pk = data.get("packages") or {}
    if not isinstance(pk, dict) or set(pk) - {"allow", "deny"}:
        raise SmartpmError(f"Policy {source}: 'packages' takes 'allow' and 'deny' lists.")
    if pk.get("allow") is not None:
        p.allow_packages = [str(x) for x in _list(pk["allow"], "packages.allow")]
    p.deny_packages = [str(x) for x in _list(pk.get("deny") or [], "packages.deny")]
    if data.get("min_verdict") is not None:
        try:
            p.min_verdict = Verdict(str(data["min_verdict"]).upper())
        except ValueError:
            raise SmartpmError(f"Policy {source}: min_verdict must be ALLOW, CAUTION or BLOCK.") from None
    for key in ("max_age_days", "min_age_days", "cooldown_days"):
        if data.get(key) is not None:
            if not isinstance(data[key], int) or data[key] < 0:
                raise SmartpmError(f"Policy {source}: {key} must be a whole number of days.")
            setattr(p, key, data[key])
    src = data.get("sources") or {}
    if not isinstance(src, dict) or set(src) - {"allow", "deny"}:
        raise SmartpmError(f"Policy {source}: 'sources' takes 'allow' and 'deny' lists.")
    if src.get("allow") is not None:
        p.allow_sources = [str(x) for x in _list(src["allow"], "sources.allow")]
    p.deny_sources = [str(x) for x in _list(src.get("deny") or [], "sources.deny")]
    lic = data.get("licenses") or {}
    if not isinstance(lic, dict) or set(lic) - {"allow", "deny", "unknown"}:
        raise SmartpmError(f"Policy {source}: 'licenses' takes 'allow' and 'deny' lists and 'unknown: allow|block'.")
    if lic.get("allow") is not None:
        p.allow_licenses = [str(x) for x in _list(lic["allow"], "licenses.allow")]
    p.deny_licenses = [str(x) for x in _list(lic.get("deny") or [], "licenses.deny")]
    if str(lic.get("unknown", "allow")).lower() not in ("allow", "block"):
        raise SmartpmError(f"Policy {source}: licenses.unknown must be 'allow' or 'block'.")
    p.unknown_license = str(lic.get("unknown", "allow")).lower()
    scripts = data.get("npm_scripts", "block")
    if isinstance(scripts, str):
        scripts = {"default": scripts}
    if not isinstance(scripts, dict) or set(scripts) - {"default", "allow"} or str(scripts.get("default", "block")).lower() not in ("allow", "block"):
        raise SmartpmError(f"Policy {source}: npm_scripts is 'block', 'allow', or {{default: block, allow: [npm:esbuild]}}.")
    p.npm_scripts = str(scripts.get("default", "block")).lower()
    newpub = data.get("block_new_publisher")
    if newpub is not None:
        if not isinstance(newpub, bool):
            raise SmartpmError(f"Policy {source}: block_new_publisher is true or false.")
        p.block_new_publisher = newpub
    block = data.get("block_vulnerabilities")
    if block is not None:
        if str(block).lower() not in VULN_THRESHOLDS:
            raise SmartpmError(f"Policy {source}: block_vulnerabilities is one of: {', '.join(VULN_THRESHOLDS)}.")
        p.block_vulnerabilities = str(block).lower()
    p.allow_scripts = [str(x) for x in _list(scripts.get("allow") or [], "npm_scripts.allow")]
    versions = data.get("versions") or {}
    if not isinstance(versions, dict):
        raise SmartpmError(f"Policy {source}: 'versions' maps package patterns to constraints.")
    for pattern, spec in versions.items():
        for clause in str(spec).split(","):
            if clause.strip() and not CONSTRAINT_RE.match(clause):
                raise SmartpmError(f"Policy {source}: bad version constraint '{spec}' for {pattern}.")
    p.versions = {str(k): str(v) for k, v in versions.items()}
    board = data.get("dashboard")
    if board is not None:
        if (not isinstance(board, dict) or set(board) - {"server", "join_code", "cafile"}
                or not str(board.get("server") or "").lower().startswith(("http://", "https://"))):
            raise SmartpmError(f"Policy {source}: 'dashboard' takes server (http:// or https:// address), "
                               "and optionally join_code and cafile.")
        p.dashboard = {k: str(v).strip() for k, v in board.items() if v is not None}
    return p


def _list(value: Any, key: str) -> list:
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        raise SmartpmError(f"Policy: '{key}' must be a list.")
    return value


def machine_policy_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "smartpm"
    return Path("/etc/smartpm")


def _candidates() -> list[Path]:
    dirs = [machine_policy_dir(), data_dir()]
    return [d / f"policy.{ext}" for d in dirs for ext in ("yaml", "yml", "json")]


def load_policy(http=None) -> Policy:
    """The effective policy (an empty Policy when none is configured)."""
    configured = os.environ.get("SMARTPM_POLICY", "").strip()
    try:
        if configured.lower().startswith("https://"):
            return _load_url(configured, http)
        if configured.lower().startswith("http://"):
            return Policy(source=configured, error="policy URLs must use https")
        if configured:
            path = Path(configured)
            if not path.is_file():
                return Policy(source=configured, error="file not found")
            return _load_file(path)
        for path in _candidates():
            if path.is_file():
                return _load_file(path)
    except SmartpmError as exc:
        return Policy(source=configured or "policy file", error=exc.message)
    return Policy()


def _load_file(path: Path) -> Policy:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return Policy(source=str(path), error=f"cannot read: {exc.strerror or exc}")
    try:
        return from_data(parse(text, str(path)), str(path))
    except SmartpmError as exc:
        return Policy(source=str(path), error=exc.message)


def _cache_path(url: str) -> Path:
    import hashlib

    return data_dir() / "policy-cache" / (hashlib.sha256(url.encode()).hexdigest()[:16] + ".txt")


def _load_url(url: str, http=None) -> Policy:
    from smartpm.http import Http

    http = http or Http()
    res = http.get_text(url)
    cache = _cache_path(url)
    if res.ok and isinstance(res.data, str):
        policy = from_data(parse(res.data, url), url)  # invalid content: error, cache untouched
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(res.data, encoding="utf-8")
        return policy
    if cache.is_file():
        policy = from_data(parse(cache.read_text(encoding="utf-8"), url), url)
        policy.stale = True
        return policy
    status = f"HTTP {res.status}" if res.status else "unreachable"
    return Policy(source=url, error=f"{status} and no cached copy")
