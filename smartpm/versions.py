"""Lenient version comparison across ecosystems.

Native tools are authoritative for ordering; this is only used to label a plan
as upgrade vs downgrade, so it favours "good enough everywhere" over strict
semver/PEP 440 rules.
"""

from __future__ import annotations

import re

_TOKEN_RE = re.compile(r"\d+|[A-Za-z]+")


def _key(version: str) -> list[tuple[int, int | str]]:
    v = version.strip().lstrip("vV")
    key: list[tuple[int, int | str]] = []
    for tok in _TOKEN_RE.findall(v):
        # Numbers sort above words so 1.0 > 1.0rc1 and 1.0.1 > 1.0.
        key.append((2, int(tok)) if tok.isdigit() else (1, tok.lower()))
    return key


_EPOCH_RE = re.compile(r"^\s*(\d+):(.+)$")


def _split_epoch(version: str) -> tuple[int, str]:
    """Debian/RPM epoch: ``1:2.0-1`` -> (1, ``2.0-1``); no epoch means 0."""
    m = _EPOCH_RE.match(version)
    return (int(m.group(1)), m.group(2)) if m else (0, version)


def compare_versions(a: str, b: str) -> int:
    """Return -1, 0 or 1 like ``cmp(a, b)``.

    An epoch (``1:``) outranks everything after it, as in dpkg and rpm.
    """
    (ea, a), (eb, b) = _split_epoch(a), _split_epoch(b)
    if ea != eb:
        return (ea > eb) - (ea < eb)
    ka, kb = _key(a), _key(b)
    # Pad with "release" markers so 1.0 == 1.0.0 and 1.0 > 1.0-rc.
    width = max(len(ka), len(kb))
    ka += [(2, 0)] * (width - len(ka))
    kb += [(2, 0)] * (width - len(kb))
    return (ka > kb) - (ka < kb)
