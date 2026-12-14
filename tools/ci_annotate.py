"""Turn pytest's JUnit XML into GitHub Actions error annotations.

Annotations are shown on a run's summary page without signing in, unlike the job logs, so a
failure on CI can be read (and fixed) from anywhere. Usage: python tools/ci_annotate.py junit.xml
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

MAX_ANNOTATIONS = 10  # GitHub shows at most 10 error annotations per step
MAX_CHARS = 3000


def escape(text: str) -> str:
    """Escape a value for a workflow command (newlines become %0A)."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Escape a property value such as title= (':' and ',' are separators there)."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def failures(path: str) -> list[tuple[str, str]]:
    root = ET.parse(path).getroot()
    found: list[tuple[str, str]] = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is None:
                continue
            name = f"{case.get('classname', '')}::{case.get('name', '')}"
            body = (node.get("message") or "") + "\n" + (node.text or "")
            # The end of the traceback holds the assertion and the error; keep that part.
            found.append((name, body.strip()[-MAX_CHARS:]))
    return found


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "junit.xml"
    try:
        items = failures(path)
    except (OSError, ET.ParseError) as exc:
        print(f"::error title=pytest::No JUnit report ({exc}); the test run crashed before writing it.")
        return 0
    platform = sys.platform
    for name, body in items[:MAX_ANNOTATIONS]:
        print(f"::error title={escape_property(platform + ' ' + name)}::{escape(body)}")
    if len(items) > MAX_ANNOTATIONS:
        rest = ", ".join(n for n, _ in items[MAX_ANNOTATIONS:])
        print(f"::error title=more failures ({len(items) - MAX_ANNOTATIONS})::{escape(rest[:MAX_CHARS])}")
    print(f"{len(items)} failing test(s) annotated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
