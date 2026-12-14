"""Optional Claude suggestions for ``recommend``, cached on disk.

Off unless ``ANTHROPIC_API_KEY`` (or ``ANTHROPIC_AUTH_TOKEN``) is set; ``SMARTPM_LLM=off``
turns it off even then. Claude only *suggests* package ids: ``recommend`` checks every one
against its real registry and drops any that cannot be confirmed, so an invented id is never
shown. Answers are cached per (task, OS, available managers, model) for 30 days, so asking the
same thing again costs nothing and works offline.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from smartpm.http import Http, HttpResult
from smartpm.paths import data_dir

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
DEFAULT_MODEL = "claude-opus-5-5"
#: Bump when the prompt or schema changes, so older cached answers are not reused.
PROMPT_VERSION = 1
CACHE_TTL_SECONDS = 30 * 24 * 3600
MAX_SUGGESTIONS = 8
TIMEOUT_SECONDS = 180.0

SYSTEM_PROMPT = """You recommend software packages for a universal package manager CLI.
Given a task, the user's operating system and the package managers available, suggest up to 8
well-established, widely used packages that do the task, best first.

Rules:
- Use the exact package id each manager uses (winget ids look like Publisher.Name; npm, PyPI,
  crates.io, RubyGems, Packagist names as published; GitHub releases as owner/repo).
- Prefer the managers listed as available. Suggest only ids you are confident exist; every id is
  checked against its registry and unknown ids are discarded.
- Prefer maintained, popular, reputable software. Never suggest something obscure just to fill
  the list; fewer good answers are better.
- "why" is one short phrase (at most 12 words) saying what makes it a good choice."""


@dataclass
class Suggestion:
    """One package Claude suggested (not yet verified)."""

    ecosystem: str
    id: str
    why: str


@dataclass
class Answer:
    """Claude's answer for one task. ``error`` set = no usable answer."""

    suggestions: list[Suggestion] = field(default_factory=list)
    model: str = DEFAULT_MODEL
    cached: bool = False
    error: str | None = None


def answer_schema(ecosystems: list[str]) -> dict[str, Any]:
    """JSON schema the reply must follow (structured outputs)."""
    item = {
        "type": "object",
        "properties": {
            "ecosystem": {"type": "string", "enum": sorted(ecosystems)},
            "id": {"type": "string"},
            "why": {"type": "string"},
        },
        "required": ["ecosystem", "id", "why"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"candidates": {"type": "array", "items": item}},
        "required": ["candidates"],
        "additionalProperties": False,
    }


def cache_path() -> Path:
    return data_dir() / "llm-cache.json"


class ClaudeAdvisor:
    """Asks Claude for candidate packages; caches answers on disk."""

    def __init__(self, http: Any, headers: dict[str, str], model: str = DEFAULT_MODEL, cache: Path | None = None) -> None:
        self.http = http
        self.headers = headers
        self.model = model
        self.cache = cache or cache_path()

    @classmethod
    def from_env(cls, http: Any = None) -> ClaudeAdvisor | None:
        """An advisor if credentials are configured and the LLM is not turned off, else None."""
        if os.environ.get("SMARTPM_LLM", "").strip().lower() in ("off", "0", "false", "no"):
            return None
        headers = {"anthropic-version": API_VERSION}
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()
        if key:
            headers["x-api-key"] = key
        elif token:
            headers["authorization"] = f"Bearer {token}"
        else:
            return None
        model = os.environ.get("SMARTPM_LLM_MODEL", "").strip() or DEFAULT_MODEL
        return cls(http or Http(timeout=TIMEOUT_SECONDS), headers, model)

    # ----- cache ----------------------------------------------------------------
    def _key(self, task: str, os_name: str, ecosystems: list[str]) -> str:
        raw = json.dumps([PROMPT_VERSION, self.model, " ".join(task.lower().split()), os_name, sorted(ecosystems)])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _store(self, key: str, task: str, answer: Answer) -> None:
        data = self._load()
        now = time.time()
        data = {k: v for k, v in data.items() if isinstance(v, dict) and now - v.get("ts", 0) < CACHE_TTL_SECONDS}
        data[key] = {"ts": now, "task": task, "model": answer.model, "suggestions": [asdict(s) for s in answer.suggestions]}
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, self.cache)

    def cached(self, task: str, os_name: str, ecosystems: list[str]) -> Answer | None:
        entry = self._load().get(self._key(task, os_name, ecosystems))
        if not isinstance(entry, dict) or time.time() - entry.get("ts", 0) >= CACHE_TTL_SECONDS:
            return None
        sugg = [Suggestion(**s) for s in entry.get("suggestions", []) if isinstance(s, dict) and set(s) == {"ecosystem", "id", "why"}]
        return Answer(sugg, entry.get("model", self.model), cached=True)

    # ----- asking ---------------------------------------------------------------
    def suggest(self, task: str, os_name: str, ecosystems: list[str], refresh: bool = False) -> Answer:
        """Claude's suggestions for ``task`` (from the cache unless ``refresh``)."""
        if not refresh:
            hit = self.cached(task, os_name, ecosystems)
            if hit is not None:
                return hit
        body = {
            "model": self.model,
            "max_tokens": 8000,
            "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": answer_schema(ecosystems)}},
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": (
                f"Task: {task}\nOperating system: {os_name}\n"
                f"Package managers available (use these ecosystem names): {', '.join(sorted(ecosystems))}"
            )}],
        }
        answer = parse_response(self.http.post_json(API_URL, body, headers=self.headers), self.model)
        if answer.error is None:
            self._store(self._key(task, os_name, ecosystems), task, answer)
        return answer


def reply_json(res: HttpResult, offline: str = "Catalog results only.") -> tuple[Any, str | None, str | None]:
    """(parsed JSON answer, error with the fix, model that answered) from a Messages API reply."""
    if res.status is None:
        return None, f"Could not reach the Claude API (network error). {offline}".strip(), None
    if res.status in (401, 403):
        return None, ("The Claude API rejected the credentials. Fix: set a valid key: $env:ANTHROPIC_API_KEY = '<key>' "
                      "(export ANTHROPIC_API_KEY=... on Linux/macOS), or turn the LLM off: SMARTPM_LLM=off"), None
    if res.status == 429:
        return None, "Claude API rate limit reached. Try again in a minute.", None
    if not res.ok or not isinstance(res.data, dict):
        detail = res.data.get("error", {}).get("message") if isinstance(res.data, dict) else None
        return None, f"Claude API error {res.status}" + (f": {detail}" if detail else "."), None
    data = res.data
    stop = data.get("stop_reason")
    if stop == "refusal":
        return None, "Claude declined to answer this request.", None
    if stop == "max_tokens":
        return None, "Claude's answer was cut off (max_tokens).", None
    text = next((b.get("text", "") for b in data.get("content", []) if isinstance(b, dict) and b.get("type") == "text"), "")
    try:
        return json.loads(text), None, data.get("model")
    except ValueError:
        return None, "Claude's answer was not valid JSON.", None


def parse_response(res: HttpResult, model: str) -> Answer:
    """Turn a Messages API reply into an Answer; every failure becomes ``error`` with the fix."""
    parsed, error, answered = reply_json(res)
    if error:
        return Answer(model=model, error=error.replace("(max_tokens).", "(max_tokens). Try a shorter task description."))
    data = {"model": answered}
    out: list[Suggestion] = []
    for c in parsed.get("candidates", []) if isinstance(parsed, dict) else []:
        if isinstance(c, dict) and all(isinstance(c.get(k), str) and c.get(k).strip() for k in ("ecosystem", "id", "why")):
            out.append(Suggestion(c["ecosystem"].strip(), c["id"].strip(), c["why"].strip()))
    return Answer(out[:MAX_SUGGESTIONS], data.get("model") or model)
