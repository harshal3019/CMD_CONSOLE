"""Does a package version fit this machine? Pure functions, no I/O.

* ``python_satisfies`` evaluates a PEP 440 specifier such as ``>=3.10,!=3.11.*`` (PyPI's
  ``requires_python``).
* ``node_satisfies`` evaluates an npm semver range such as ``^20.19.0 || >=24`` (``engines.node``).
* ``wheel_fits`` / ``pypi_build`` decide whether PyPI has a ready-made build (wheel) for this Python
  and OS, or only source code that pip must compile.

Every function returns ``None`` when it cannot tell (unusual syntax), so a check never blocks an
install on a guess.
"""

from __future__ import annotations

import re
from typing import Optional

from smartpm.versions import compare_versions

_NUM_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")


def _nums(version: str) -> Optional[list[int]]:
    m = _NUM_RE.match(version or "")
    return [int(p) for p in m.group(1).split(".")] if m else None


def _cmp(a: list[int], b: list[int]) -> int:
    width = max(len(a), len(b))
    a, b = a + [0] * (width - len(a)), b + [0] * (width - len(b))
    return (a > b) - (a < b)


# ----- PEP 440 (requires_python) ---------------------------------------------------------------
_PEP440_CLAUSE = re.compile(r"^\s*(~=|===|==|!=|<=|>=|<|>)\s*([0-9][0-9A-Za-z.*+!-]*)\s*$")


def python_satisfies(version: str, spec: Optional[str]) -> Optional[bool]:
    """True/False if ``version`` (e.g. ``3.12.4``) meets ``spec``; None if ``spec`` can't be read."""
    if not spec or not spec.strip():
        return True
    have = _nums(version)
    if have is None:
        return None
    for clause in spec.split(","):
        if not clause.strip():
            continue
        m = _PEP440_CLAUSE.match(clause)
        if not m:
            return None
        op, target = m.group(1), m.group(2)
        if target.endswith(".*"):
            prefix = _nums(target[:-2])
            if prefix is None or op not in ("==", "!="):
                return None
            same = have[: len(prefix)] == prefix
            if (op == "==") != same:
                return False
            continue
        want = _nums(target)
        if want is None:
            return None
        c = _cmp(have, want)
        if op == "~=":
            if len(want) < 2:
                return None
            ok = c >= 0 and have[: len(want) - 1] == want[: len(want) - 1]
        else:
            ok = {"==": c == 0, "===": c == 0, "!=": c != 0, "<=": c <= 0, ">=": c >= 0, "<": c < 0, ">": c > 0}[op]
        if not ok:
            return False
    return True


# ----- npm semver ranges (engines.node) --------------------------------------------------------
_COMPARATOR = re.compile(r"^(\^|~|>=|<=|>|<|=)?\s*v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?(?:[-+][0-9A-Za-z.-]*)?$")


def _partial(m: "re.Match[str]") -> list[Optional[int]]:
    parts: list[Optional[int]] = []
    for g in m.group(2, 3, 4):
        parts.append(None if g is None or g in "xX*" else int(g))
    return parts


def _comparator_ok(have: list[int], text: str) -> Optional[bool]:
    if text in ("*", "", "x", "X", "latest"):
        return True
    m = _COMPARATOR.match(text)
    if not m:
        return None
    op = m.group(1) or "="
    parts = _partial(m)
    known = [p for p in parts if p is not None]
    # Number of leading parts given (x-ranges stop at the first wildcard or missing part).
    given = 0
    for p in parts:
        if p is None:
            break
        given += 1
    base = known[:given] + [0] * (3 - given)
    if op == "^":
        # ^1.2.3 := >=1.2.3 <2.0.0 ; ^0.2.3 := >=0.2.3 <0.3.0 ; ^0.0.3 := >=0.0.3 <0.0.4
        lead = next((i for i, p in enumerate(base[:given]) if p != 0), max(given - 1, 0))
        upper = base[: lead + 1]
        upper[-1] += 1
        return _cmp(have, base) >= 0 and _cmp(have, upper + [0] * (3 - len(upper))) < 0
    if op == "~":
        # ~1.2.3 := >=1.2.3 <1.3.0 ; ~1 := >=1.0.0 <2.0.0
        keep = 2 if given >= 2 else 1
        upper = base[:keep]
        upper[-1] += 1
        return _cmp(have, base) >= 0 and _cmp(have, upper + [0] * (3 - len(upper))) < 0
    if op == "=":
        if given == 0:
            return True
        return have[:given] == base[:given]
    c = _cmp(have, base)
    if given < 3 and op in ("<=", ">"):
        # <=1.2 means <1.3.0 ; >1.2 means >=1.3.0
        upper = base[:given]
        upper[-1] += 1
        cu = _cmp(have, upper + [0] * (3 - given))
        return cu < 0 if op == "<=" else cu >= 0
    return {">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0}[op]


def node_satisfies(version: str, spec: Optional[str]) -> Optional[bool]:
    """True/False if Node ``version`` (``v22.11.0`` or ``22.11.0``) meets an npm range; None if unreadable."""
    if not spec or not spec.strip():
        return True
    have = _nums(version)
    if have is None:
        return None
    have = (have + [0, 0, 0])[:3]
    unknown = False
    for alternative in spec.split("||"):
        alternative = alternative.strip()
        hyphen = re.match(r"^(\S+)\s+-\s+(\S+)$", alternative)
        comparators = [f">={hyphen.group(1)}", f"<={hyphen.group(2)}"] if hyphen else \
            re.sub(r"(>=|<=|>|<|=|\^|~)\s+", r"\1", alternative).split()
        results = [_comparator_ok(have, c) for c in (comparators or ["*"])]
        if None in results:
            unknown = True
            continue
        if all(results):
            return True
    return None if unknown else False


# ----- PyPI builds ------------------------------------------------------------------------------
def _platform_keys(platform: str) -> tuple[str, str]:
    """(os, arch) from sysconfig.get_platform(): ``win-amd64``, ``linux-x86_64``, ``macosx-14.0-arm64``."""
    p = platform.lower()
    os_name = "windows" if p.startswith("win") else "macos" if p.startswith("macosx") else "linux" if p.startswith("linux") else p
    if p in ("win32",):
        arch = "x86"
    elif "amd64" in p or "x86_64" in p:
        arch = "x86_64"
    elif "arm64" in p or "aarch64" in p:
        arch = "arm64"
    elif "universal2" in p:
        arch = "universal2"
    else:
        arch = p.rsplit("-", 1)[-1]
    return os_name, arch


def wheel_fits(filename: str, py_tag: str, platform: str) -> Optional[bool]:
    """Whether a wheel file installs on Python ``py_tag`` (``cp313``) and ``platform``; None if unreadable."""
    if not filename.endswith(".whl"):
        return None
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return None
    pythons, abis, plats = parts[-3].split("."), parts[-2].split("."), parts[-1].split(".")
    m = re.match(r"cp(\d)(\d+)", py_tag)
    if not m:
        return None
    major, minor = int(m.group(1)), int(m.group(2))

    def python_ok(tag: str) -> bool:
        if tag in (f"py{major}", "py2.py3"):
            return True
        mt = re.match(r"(?:cp|py)(\d)(\d+)$", tag)
        if not mt or int(mt.group(1)) != major:
            return False
        tag_minor = int(mt.group(2))
        if tag.startswith("py"):
            return tag_minor <= minor
        return tag_minor == minor or ("abi3" in abis and tag_minor <= minor)

    if not any(python_ok(t) for t in pythons):
        return False
    want_os, want_arch = _platform_keys(platform)

    def plat_ok(tag: str) -> bool:
        if tag == "any":
            return True
        t = tag.lower()
        if want_os == "windows":
            return (t == "win_amd64" and want_arch == "x86_64") or (t == "win_arm64" and want_arch == "arm64") or \
                (t == "win32" and want_arch == "x86")
        if want_os == "linux":
            return (t.startswith(("manylinux", "linux_", "musllinux"))) and t.endswith(
                "x86_64" if want_arch == "x86_64" else "aarch64" if want_arch == "arm64" else want_arch)
        if want_os == "macos":
            return t.startswith("macosx") and (t.endswith(("universal2", "universal")) or t.endswith(
                "x86_64" if want_arch == "x86_64" else "arm64" if want_arch == "arm64" else want_arch))
        return False

    return any(plat_ok(t) for t in plats)


def pypi_build(files: list[str], py_tag: str, platform: str) -> Optional[str]:
    """``"wheel"`` (ready-made build fits), ``"sdist"`` (pip must compile), ``"none"``, or None if unknown."""
    if not files:
        return None
    fits = [wheel_fits(f, py_tag, platform) for f in files if f.endswith(".whl")]
    if any(f is True for f in fits):
        return "wheel"
    if any(f.endswith((".tar.gz", ".zip", ".tar.bz2")) for f in files):
        return "sdist"
    if any(f is None for f in fits):
        return None
    return "none"


def newest_matching(versions: list[str], ok: "callable[[str], Optional[bool]]", below: Optional[str] = None) -> Optional[str]:  # type: ignore[valid-type]
    """Newest stable version (optionally older than ``below``) for which ``ok`` is True."""
    stable = [v for v in versions if not re.search(r"[A-Za-z]", v.lstrip("vV"))]
    for v in sorted(stable, key=_SortKey, reverse=True):
        if below is not None and compare_versions(v, below) >= 0:
            continue
        if ok(v) is True:
            return v
    return None


class _SortKey:
    """Sort key wrapper around compare_versions."""

    def __init__(self, v: str) -> None:
        self.v = v

    def __lt__(self, other: "_SortKey") -> bool:
        return compare_versions(self.v, other.v) < 0
