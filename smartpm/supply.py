"""Supply-chain safety rules: update cooldown, license policy, npm install scripts.

* Cooldown: most malicious releases are found and pulled within days, so by default smartpm
  does not take a release younger than 7 days; it installs the newest release that is old
  enough instead. Only registries that publish per-version dates take part (PyPI, npm,
  crates.io, RubyGems, Packagist); for the rest the age is unknown and nothing changes.
* Licenses: SPDX-style expressions are checked against allow/deny globs. ``A OR B`` passes when
  either side passes; ``A AND B`` needs both.
* npm install scripts (preinstall/install/postinstall) run arbitrary code at install time;
  smartpm passes ``--ignore-scripts`` unless allowed.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

from smartpm.models import PackageFacts
from smartpm.versions import compare_versions

DEFAULT_COOLDOWN_DAYS = 7
PRERELEASE_RE = re.compile(r"(?i)(?:\d)(?:a|b|rc|alpha|beta|pre|dev|preview|canary|next|nightly)\.?\d*|[-+.](?:alpha|beta|rc|pre|dev|preview|canary|next|nightly|snapshot)")
UNKNOWN_LICENSES = {"", "unknown", "noassertion", "none", "other", "see license", "unlicensed"}


def is_prerelease(version: str) -> bool:
    return bool(PRERELEASE_RE.search(version))


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


@dataclass
class CooldownPick:
    """What the cooldown decided for "install/upgrade to the latest"."""

    #: Version to install instead of the latest (None = latest is fine or the age is unknown).
    version: str | None = None
    note: str | None = None
    #: Every release is younger than the cooldown: nothing may be installed yet.
    blocked: bool = False


def cooldown_pick(facts: PackageFacts, days: int, today: date | None = None) -> CooldownPick:
    """Apply the cooldown to the latest version in ``facts``."""
    latest = facts.latest_version
    dates = facts.release_dates
    if days <= 0 or not latest or not dates or latest not in dates:
        return CooldownPick()
    today = today or datetime.now(timezone.utc).date()
    published = _day(dates[latest])
    if published is None:
        return CooldownPick()
    age = (today - published).days
    if age >= days:
        return CooldownPick()
    old_enough = [v for v, d in dates.items()
                  if not is_prerelease(v) and (_day(d) is not None) and (today - _day(d)).days >= days  # type: ignore[operator]
                  and compare_versions(v, latest) < 0]
    if not old_enough:
        return CooldownPick(blocked=True, note=(
            f"Every release is younger than the {days}-day update cooldown (newest {latest}, published {age} day(s) ago)."))
    best = old_enough[0]
    for v in old_enough[1:]:
        if compare_versions(v, best) > 0:
            best = v
    return CooldownPick(best, f"Cooldown: {latest} was published {age} day(s) ago (less than {days}); using {best} instead. "
                              "Take the newest anyway with --cooldown 0.")


# ----- licenses --------------------------------------------------------------------------------
def license_alternatives(expr: str) -> list[list[str]]:
    """``(MIT OR Apache-2.0) AND BSD-3-Clause`` -> [[MIT, BSD-3-Clause], [Apache-2.0, BSD-3-Clause]].

    Commas and slashes (as some registries join lists) count as OR. Parentheses are expanded
    one level deep, which covers real-world package metadata.
    """
    text = expr.replace("/", " OR ").replace(",", " OR ")
    tokens = re.findall(r"\(|\)|[^\s()]+", text)

    def parse(pos: int) -> tuple[list[list[str]], int]:
        alts: list[list[str]] = [[]]
        while pos < len(tokens):
            tok = tokens[pos]
            if tok == "(":
                inner, pos = parse(pos + 1)
                alts = [a + b for a in alts for b in inner]
            elif tok == ")":
                return alts, pos + 1
            elif tok.upper() == "OR":
                rest, pos = parse(pos + 1)
                return alts + rest, pos
            elif tok.upper() in ("AND", "WITH"):
                pass
            else:
                alts = [a + [tok] for a in alts]
            pos += 1
        return alts, pos

    alts, _ = parse(0)
    return [a for a in alts if a]


def _hit(lic: str, patterns: list[str]) -> str | None:
    low = lic.lower()
    return next((p for p in patterns if fnmatch.fnmatchcase(low, p.lower())), None)


def license_problems(expr: str | None, allow: list[str] | None, deny: list[str], unknown: str = "allow") -> list[str]:
    """Reasons to refuse a package with license ``expr`` under the rules (empty = fine)."""
    if allow is None and not deny:
        return []
    if not expr or expr.strip().lower() in UNKNOWN_LICENSES:
        return ["License unknown; policy requires a known license."] if unknown == "block" else []
    alts = license_alternatives(expr)
    reasons: list[str] = []
    for alt in alts:
        bad = [f"{lic} (rule '{_hit(lic, deny)}')" for lic in alt if _hit(lic, deny)]
        if allow is not None:
            bad += [f"{lic} (not on the allow list)" for lic in alt if not _hit(lic, deny) and not _hit(lic, allow)]
        if not bad:
            return []  # one acceptable alternative is enough
        reasons.append(", ".join(bad))
    return [f"License {expr} is not allowed by policy: " + "; ".join(dict.fromkeys(reasons)) + "."]


def scripts_allowed(ecosystem: str, name: str, default: str, allow: list[str], override: bool = False) -> bool:
    """May ``ecosystem:name`` run install scripts?"""
    if override or default == "allow":
        return True
    ref = f"{ecosystem}:{name}".lower()
    return any(fnmatch.fnmatchcase(ref, p.lower()) or fnmatch.fnmatchcase(name.lower(), p.lower()) for p in allow)
