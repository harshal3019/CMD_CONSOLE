"""Parser for fixed-width text tables printed by winget, Scoop and friends.

A table is a header line directly above a line of dashes. Column boundaries
come from the dash groups when the separator has gaps (PowerShell
``Format-Table``, used by Scoop) or from the header words otherwise (winget).
Widths are measured in terminal cells so CJK/full-width names do not shift
columns. Rows end at a blank line. Preambles (e.g. winget's msstore agreement
text) and footers ("17 upgrades available.") are ignored.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

DASH_LINE_RE = re.compile(r"^\s*-{3,}[-\s]*$")
# "<additional entries truncated…>" and "17 upgrades available." style footers.
# Localised footers are not matched here; backends drop rows without an id.
FOOTER_RE = re.compile(r"^\s*(<[^>]*>|\d+\s+(upgrades?|packages?)\b.*)\s*$", re.IGNORECASE)
TRUNCATION_MARKS = ("…", "...")


@dataclass
class Table:
    """A parsed table: header labels and rows of cell strings."""

    headers: list[str]
    rows: list[list[str]]

    def dicts(self, keys: list[str] | None = None) -> list[dict[str, str]]:
        """Rows as dicts keyed by ``keys`` (positional) or by lowercase headers."""
        names = keys or [h.lower() for h in self.headers]
        return [dict(zip(names, row)) for row in self.rows]


def cell_width(ch: str) -> int:
    """Number of terminal cells a character occupies."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _slice_cells(line: str, start: int, end: int | None) -> str:
    """Return the text of ``line`` between terminal-cell offsets."""
    out: list[str] = []
    pos = 0
    for ch in line:
        w = cell_width(ch)
        if pos >= start and (end is None or pos < end):
            out.append(ch)
        pos += w
        if end is not None and pos >= end:
            break
    return "".join(out).strip()


def _column_starts(header: str, dashes: str) -> list[int]:
    groups = [m.start() for m in re.finditer(r"-+", dashes)]
    if len(groups) > 1:
        return groups
    starts: list[int] = []
    pos = 0
    prev_space = True
    for ch in header:
        if not ch.isspace() and prev_space:
            starts.append(pos)
        prev_space = ch.isspace()
        pos += cell_width(ch)
    return starts


def _header_labels(header: str, starts: list[int]) -> list[str]:
    bounds = starts[1:] + [None]
    return [_slice_cells(header, s, e) for s, e in zip(starts, bounds)]


def parse_tables(text: str) -> list[Table]:
    """Parse every header/dashes table found in ``text``."""
    lines = text.replace("\r\n", "\n").split("\n")
    tables: list[Table] = []
    i = 1
    while i < len(lines):
        if not DASH_LINE_RE.match(lines[i]) or not lines[i - 1].strip():
            i += 1
            continue
        header = lines[i - 1]
        starts = _column_starts(header, lines[i])
        bounds = starts[1:] + [None]
        rows: list[list[str]] = []
        i += 1
        while i < len(lines) and lines[i].strip():
            line = lines[i]
            if DASH_LINE_RE.match(line) or FOOTER_RE.match(line):
                break
            if line[:1].isspace() and rows and len(starts) > 1 and not line[: starts[1]].strip():
                # Continuation of a wrapped last column.
                rows[-1][-1] = (rows[-1][-1] + " " + line.strip()).strip()
            else:
                rows.append([_slice_cells(line, s, e) for s, e in zip(starts, bounds)])
            i += 1
        tables.append(Table(_header_labels(header, starts), rows))
    return tables


def parse_table(text: str) -> Table | None:
    """Parse the first table in ``text`` (None if there is none)."""
    tables = parse_tables(text)
    return tables[0] if tables else None


def is_truncated(value: str) -> bool:
    """True if a cell was cut short by the tool (ends with an ellipsis)."""
    return value.endswith(TRUNCATION_MARKS)


def strip_truncation(value: str) -> str:
    """Remove a trailing ellipsis from a truncated cell."""
    for mark in TRUNCATION_MARKS:
        if value.endswith(mark):
            return value[: -len(mark)]
    return value


def complete_truncated(prefix: str, candidates: list[str]) -> str | None:
    """Expand a truncated id using known full ids; None if not exactly one match."""
    base = strip_truncation(prefix).lower()
    matches = [c for c in candidates if c.lower().startswith(base)]
    return matches[0] if len(matches) == 1 else None


NESTED_KV_RE = re.compile(r"^\s+([A-Za-z][A-Za-z0-9 ]{0,30}):\s+(\S.*)$")


def parse_key_values(text: str, sep: str = ":") -> dict[str, str]:
    """Parse ``Key: value`` blocks; indented lines continue the previous key.

    Indented ``Sub Key: value`` lines (winget's ``Installer:`` section) are
    also exposed as their own keys, without overriding top-level keys.
    """
    result: dict[str, str] = {}
    last: str | None = None
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        if line[:1].isspace() and last is not None:
            result[last] = (result[last] + "\n" + line.strip()).strip()
            nested = NESTED_KV_RE.match(line)
            if nested and sep == ":":
                result.setdefault(nested.group(1).strip().lower(), nested.group(2).strip())
            continue
        if sep in line:
            key, _, value = line.partition(sep)
            key = key.strip()
            if key and len(key) < 40:
                last = key.lower()
                result[last] = value.strip()
                continue
        last = None
    return result


def clean_version(value: str | None) -> str | None:
    """Normalise a version cell: '< 1.2' -> '1.2'; 'Unknown'/'' -> None."""
    if value is None:
        return None
    v = value.strip().lstrip("<>").strip()
    if not v or v.lower() in {"unknown", "n/a", "-"}:
        return None
    return v
