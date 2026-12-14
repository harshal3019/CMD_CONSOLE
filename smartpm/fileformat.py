"""Reading and writing smartpm's YAML/JSON files (setup files, policies)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from smartpm.errors import SmartpmError


def parse(text: str, source: str = "") -> Any:
    """Parse JSON or YAML (JSON is valid YAML, but JSON errors read better)."""
    stripped = text.lstrip("﻿").strip()
    if source.lower().endswith(".json") or stripped.startswith(("{", "[")):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError as exc:
            if source.lower().endswith(".json"):
                raise SmartpmError(f"{source or 'File'} is not valid JSON: {exc}") from None
    try:
        return yaml.safe_load(stripped)  # safe_load: never constructs Python objects
    except yaml.YAMLError as exc:
        raise SmartpmError(f"{source or 'File'} is not valid YAML: {exc}") from None


def load(path: Path) -> Any:
    """Read and parse a local YAML/JSON file."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise SmartpmError(f"Cannot read {path}: {exc.strerror or exc}") from None
    return parse(text, str(path))


def dump(data: Any, as_json: bool, header: str = "") -> str:
    """Serialise for a file: JSON, or YAML with an optional comment header."""
    if as_json:
        return json.dumps(data, indent=2) + "\n"
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    comments = "".join(f"# {line}\n" for line in header.splitlines()) if header else ""
    return comments + body
