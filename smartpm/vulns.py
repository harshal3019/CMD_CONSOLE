"""Known vulnerabilities (OSV): how severe they are, what fixes them, and what they can do here.

OSV (https://osv.dev) returns one record per advisory; the same problem often appears twice (a
GitHub advisory and a PyPI advisory listing each other as aliases), so records are merged by
alias. Severity comes from the advisory's own rating (GitHub: LOW / MODERATE / HIGH / CRITICAL)
or, without one, from its CVSS v3 vector (base score computed here). The vector also says how an
attacker gets in (network or local, login needed, user must click) and what they get (read data,
change data or run code, crash it) - the basis of the plain-language impact for this machine.

Everything here is deterministic: no model guesses, only the published advisory data plus facts
about this machine (what kind of package, installed for whom, admin terminal).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from smartpm.versions import compare_versions

OSV_QUERY = "https://api.osv.dev/v1/query"
OSV_BATCH = "https://api.osv.dev/v1/querybatch"
LEVELS = ["UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"]
IMPACT_LEVELS = ["none", "low", "medium", "high", "severe"]


@dataclass
class Advisory:
    id: str
    aliases: list[str] = field(default_factory=list)
    summary: str = ""
    severity: str = "UNKNOWN"  # LOW | MEDIUM | HIGH | CRITICAL | UNKNOWN
    score: float | None = None  # CVSS base score (v3) when known
    vector: str | None = None
    fixed: str | None = None  # first version above the checked one that fixes it; None = no fix known
    malicious: bool = False
    url: str = ""

    @property
    def rank(self) -> int:
        return LEVELS.index(self.severity)


# --- CVSS v3 ---------------------------------------------------------------------------------

_W = {
    "AV": {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2},
    "AC": {"L": 0.77, "H": 0.44},
    "UI": {"N": 0.85, "R": 0.62},
    "CIA": {"H": 0.56, "L": 0.22, "N": 0.0},
}


def parse_vector(vector: str | None) -> dict[str, str]:
    """``CVSS:3.1/AV:N/AC:L/...`` -> {"AV": "N", "AC": "L", ...} (also CVSS v4 metrics)."""
    out: dict[str, str] = {}
    for part in (vector or "").split("/"):
        if ":" in part and not part.startswith("CVSS"):
            k, v = part.split(":", 1)
            out[k] = v
    return out


def _roundup(x: float) -> float:
    n = int(round(x * 100000))
    return n / 100000.0 if n % 10000 == 0 else (math.floor(n / 10000) + 1) / 10.0


def cvss3_score(vector: str | None) -> float | None:
    """The CVSS v3.x base score of a vector (None for v2/v4 or a malformed vector)."""
    if not vector or not vector.startswith("CVSS:3"):
        return None
    m = parse_vector(vector)
    try:
        scope_changed = m["S"] == "C"
        pr = {"N": 0.85, "L": 0.68 if scope_changed else 0.62, "H": 0.5 if scope_changed else 0.27}[m["PR"]]
        c, i, a = (_W["CIA"][m[k]] for k in ("C", "I", "A"))
        iss = 1 - (1 - c) * (1 - i) * (1 - a)
        impact = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15 if scope_changed else 6.42 * iss
        exploit = 8.22 * _W["AV"][m["AV"]] * _W["AC"][m["AC"]] * pr * _W["UI"][m["UI"]]
    except KeyError:
        return None
    if impact <= 0:
        return 0.0
    return _roundup(min(1.08 * (impact + exploit), 10)) if scope_changed else _roundup(min(impact + exploit, 10))


def level_of(score: float | None) -> str:
    if score is None:
        return "UNKNOWN"
    if score >= 9.0:
        return "CRITICAL"
    if score >= 7.0:
        return "HIGH"
    if score >= 4.0:
        return "MEDIUM"
    return "LOW" if score > 0 else "UNKNOWN"


# --- OSV records -----------------------------------------------------------------------------

def _norm(ecosystem: str, name: str) -> str:
    import re

    n = name.lower()
    return re.sub(r"[-_.]+", "-", n) if ecosystem == "PyPI" else n


def fixed_version(record: dict[str, Any], ecosystem: str, name: str, version: str | None) -> str | None:
    """The lowest version that fixes ``record`` and is newer than ``version`` (None = unknown/no fix)."""
    want = _norm(ecosystem, name)
    found: list[str] = []
    for aff in record.get("affected") or []:
        pkg = aff.get("package") or {}
        if _norm(ecosystem, str(pkg.get("name") or "")) != want:
            continue
        for rng in aff.get("ranges") or []:
            if rng.get("type") not in ("ECOSYSTEM", "SEMVER"):
                continue  # GIT ranges name commits, not versions
            for ev in rng.get("events") or []:
                fix = ev.get("fixed")
                if fix and (version is None or _newer(fix, version)):
                    found.append(fix)
    if not found:
        return None
    best = found[0]
    for f in found[1:]:
        if _newer(best, f):
            best = f
    return best


def _newer(a: str, b: str) -> bool:
    try:
        return compare_versions(a, b) > 0
    except Exception:
        return False


def _severity(record: dict[str, Any]) -> tuple[str, float | None, str | None]:
    vector = None
    for s in record.get("severity") or []:
        if s.get("type") == "CVSS_V3":
            vector = s.get("score")
            break
    if vector is None:
        for s in record.get("severity") or []:
            if str(s.get("type", "")).startswith("CVSS"):
                vector = s.get("score")
                break
    score = cvss3_score(vector)
    label = str((record.get("database_specific") or {}).get("severity") or "").upper()
    label = {"MODERATE": "MEDIUM"}.get(label, label)
    level = label if label in LEVELS else level_of(score)
    return level, score, vector


def _preferred_id(ids: list[str]) -> str:
    for prefix in ("GHSA-", "CVE-", "MAL-"):
        for i in sorted(ids):
            if i.startswith(prefix):
                return i
    return sorted(ids)[0]


def advisories_from_osv(records: list[dict[str, Any]], ecosystem: str, name: str,
                        version: str | None) -> list[Advisory]:
    """Merge OSV records that describe the same problem; worst first."""
    groups: list[tuple[set[str], list[dict[str, Any]]]] = []
    for rec in records:
        ids = {rec.get("id", "")} | set(rec.get("aliases") or [])
        ids.discard("")
        for g in groups:
            if g[0] & ids:
                g[0].update(ids)
                g[1].append(rec)
                break
        else:
            groups.append((ids, [rec]))
    out = []
    for ids, recs in groups:
        sev = max((_severity(r) for r in recs), key=lambda s: (LEVELS.index(s[0]), s[1] or 0))
        fixes = [f for f in (fixed_version(r, ecosystem, name, version) for r in recs) if f]
        fixed = None
        for f in fixes:
            fixed = f if fixed is None or _newer(fixed, f) else fixed
        summary = next((r.get("summary") for r in recs if r.get("summary")), "") or ""
        if not summary:
            summary = next((str(r.get("details") or "").strip().split("\n")[0][:160] for r in recs if r.get("details")), "")
        main = _preferred_id(list(ids))
        malicious = any(i.startswith("MAL-") for i in ids)
        out.append(Advisory(id=main, aliases=sorted(ids - {main}), summary=summary.strip(),
                            severity="CRITICAL" if malicious else sev[0], score=sev[1], vector=sev[2], fixed=fixed,
                            malicious=malicious, url=f"https://osv.dev/vulnerability/{main}"))
    out.sort(key=lambda a: (-a.rank, -(a.score or 0), a.id))
    return out


def query(http: Any, ecosystem: str, name: str, version: str | None) -> list[Advisory] | None:
    """Advisories for one package version (None when OSV could not be reached)."""
    body: dict[str, Any] = {"package": {"name": name, "ecosystem": ecosystem}}
    if version:
        body["version"] = version
    res = http.post_json(OSV_QUERY, body)
    if not res.ok or not isinstance(res.data, dict):
        return None
    return advisories_from_osv(res.data.get("vulns") or [], ecosystem, name, version)


def query_batch(http: Any, packages: list[tuple[str, str, str]]) -> list[bool] | None:
    """Which of [(ecosystem, name, version)] have any advisory (one request per 500). None = OSV unreachable."""
    hits: list[bool] = []
    for start in range(0, len(packages), 500):
        chunk = packages[start:start + 500]
        res = http.post_json(OSV_BATCH, {"queries": [{"package": {"name": n, "ecosystem": e}, "version": v}
                                                     for e, n, v in chunk]})
        if not res.ok or not isinstance(res.data, dict):
            return None
        results = res.data.get("results") or []
        hits += [bool((results[i] or {}).get("vulns")) if i < len(results) else False for i in range(len(chunk))]
    return hits


def worst(advisories: list[Advisory]) -> str:
    return max((a.severity for a in advisories), key=LEVELS.index, default="UNKNOWN")


def fix_for_all(advisories: list[Advisory]) -> tuple[str | None, int]:
    """(lowest version that fixes every advisory that has a fix, number of advisories without a fix)."""
    best = None
    unfixed = 0
    for a in advisories:
        if a.fixed is None:
            unfixed += 1
        elif best is None or _newer(a.fixed, best):
            best = a.fixed
    return best, unfixed


def counts(advisories: list[Advisory]) -> str:
    """"2 high, 1 medium"."""
    parts = []
    for lv in reversed(LEVELS):
        n = sum(1 for a in advisories if a.severity == lv)
        if n:
            parts.append(f"{n} {lv.lower()}")
    return ", ".join(parts)


# --- what it means for this machine ----------------------------------------------------------

def impact(advisories: list[Advisory], kind: str = "app", scope: str = "global", admin: bool = False) -> dict[str, Any]:
    """How much the known problems can affect this machine, in plain words.

    ``kind``: "app" (a program that runs here) or "library" (used by other programs);
    ``scope``: "global" (all programs / users of this install), "user" or "project";
    ``admin``: smartpm runs in an elevated terminal.
    """
    if not advisories:
        return {"level": "none", "points": ["No known vulnerabilities for this version."]}
    top = advisories[0]
    if top.malicious:
        return {"level": "severe", "points": [
            "Reported as MALWARE: installing it runs an attacker's code on this computer.",
            "It can read and send your files, passwords and tokens, and install other software" +
            (" with admin rights (this terminal is elevated)." if admin else ".")]}
    level = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}.get(top.severity, 2)
    points: list[str] = []
    vecs = [parse_vector(a.vector) for a in advisories if a.vector]  # most exposed route, strongest effect
    network = any(v.get("AV") == "N" for v in vecs)
    adjacent = any(v.get("AV") == "A" for v in vecs)
    no_click = any(v.get("UI") == "N" and v.get("AV") == "N" for v in vecs)
    no_login = any(v.get("PR") == "N" and v.get("AV") == "N" for v in vecs)

    def hit(*keys: str) -> bool:
        return any(v.get(k) == "H" for v in vecs for k in keys)

    if network:
        points.append("Can be attacked over the network" + (" without any login" if no_login else "")
                      + (" and without anyone clicking anything." if no_click else " (someone must open a crafted link, file or page)."))
    elif adjacent:
        points.append("Can be attacked only from the same local network.")
    elif vecs:
        points.append("Needs someone already working on this computer: not reachable from outside.")
        level -= 1
    effects = []
    if hit("C", "VC"):
        effects.append("expose data (files, passwords, tokens)")
    if hit("I", "VI"):
        effects.append("change data or run an attacker's code")
    if hit("A", "VA"):
        effects.append("crash or freeze the program")
    if effects:
        points.append("If exploited it can " + ", ".join(effects) + ".")
    if network and no_click and no_login and top.severity in ("CRITICAL", "HIGH"):
        level += 1
    if kind == "library":
        points.append("It is a library: only the programs and scripts on this machine that use it are affected.")
        level -= 1
    else:
        points.append("It is a program that runs on this computer.")
    if scope == "global":
        points.append("Installed for every program and user of this " + ("Python/Node.js install." if kind == "library" else "computer."))
    elif scope == "project":
        points.append("Installed only in this project.")
        level -= 1
    if admin:
        points.append("This terminal has admin rights, so a problem during install would have full control.")
    fix, unfixed = fix_for_all(advisories)
    if fix:
        points.append(f"Fixed in version {fix}" + (f" ({unfixed} still without a fix)." if unfixed else "."))
    elif unfixed:
        points.append("No fixed version is published yet.")
    level = max(1, min(4, level))
    return {"level": IMPACT_LEVELS[level], "points": points}


def risk_score(advisories: list[Advisory], extra: int = 0) -> int:
    """0-100: the worst advisory's CVSS (x10, or a value per level) plus other risk signals."""
    if any(a.malicious for a in advisories):
        return 100
    base = 0
    for a in advisories:
        s = a.score * 10 if a.score is not None else {"CRITICAL": 95, "HIGH": 80, "MEDIUM": 55, "LOW": 25}.get(a.severity, 50)
        base = max(base, int(round(s)))
    return max(0, min(100, base + extra))
