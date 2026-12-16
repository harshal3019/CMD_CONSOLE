"""``recommend <task>``: rank verified options for this machine.

Candidates come from the bundled catalog (ids verified by hand) and, when an Anthropic key is
configured, from Claude (each id checked against its registry before it is shown; see llm.py).
Scores are additive and explainable (``recommend --explain-score``):

- task_match         up to 40: how well the task matches a catalog entry (Claude: fixed 30)
- manager_available  30 if that package manager is installed here
- already_installed  20 if the package is already installed
- rank               up to 10: position in the catalog entry / Claude's list
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Callable

from smartpm.backends import Registry
from smartpm.llm import Answer, ClaudeAdvisor

CLAUDE_TASK_MATCH = 30.0


@dataclass
class Recommendation:
    """One ranked option."""

    ecosystem: str
    id: str
    why: str
    task: str
    score: float
    breakdown: dict[str, float] = field(default_factory=dict)
    available: bool = False
    #: "catalog" (hand-verified) or "claude" (suggested by Claude, then verified in its registry).
    source: str = "catalog"


@dataclass
class RecommendResult:
    """Ranked options plus what happened with Claude, if it was asked."""

    recommendations: list[Recommendation]
    llm_used: bool = False
    llm_cached: bool = False
    llm_model: str | None = None
    llm_error: str | None = None
    #: Claude suggestions dropped because their registry could not confirm them: "eco:id: reason".
    rejected: list[str] = field(default_factory=list)


def load_catalog() -> dict:
    """The bundled task catalog."""
    text = resources.files("smartpm").joinpath("data/catalog.json").read_text(encoding="utf-8")
    return json.loads(text)["tasks"]


#: Words that say nothing about the task ("a tool for pdf" means "pdf").
STOPWORDS = {"a", "an", "the", "for", "to", "in", "on", "of", "and", "with", "my", "app", "tool", "tools",
             "software", "program", "something", "some", "file", "files", "using", "from"}


def match_tasks(query: str, catalog: dict) -> list[tuple[str, float]]:
    """Tasks matching a free-text query, with a match score in [0, 1].

    A task whose name and keywords contain every word of the query (ignoring words such as "a" or
    "tool") is a full match. When there is one, partial matches are left out: "pdf editor" must
    not suggest a code editor just because both are editors.
    """
    q = query.lower().strip()
    words = set(q.split())
    content = (words - STOPWORDS) or words
    hits: list[tuple[str, float, bool]] = []
    for task, spec in catalog.items():
        terms = {task, *spec.get("keywords", [])}
        if q == task or q in spec.get("keywords", []):
            hits.append((task, 1.0, True))
            continue
        vocab = {w for t in terms for w in t.split()}
        overlap = max((len(words & set(t.split())) / max(len(t.split()), 1) for t in terms), default=0.0)
        if overlap or any(q in t for t in terms):
            hits.append((task, max(overlap, 0.5), content <= vocab or any(q in t for t in terms)))
    if any(full for _, _, full in hits):
        hits = [h for h in hits if h[2]]
    return [(task, score) for task, score, _ in sorted(hits, key=lambda h: -h[1])]


def _rank_points(rank: int) -> float:
    return max(0.0, round(10 - 3 * rank, 1))


class _Installed:
    """Installed package ids per ecosystem, looked up lazily (only where a candidate needs it)."""

    def __init__(self, registry: Registry, available: set[str], preset: dict[str, set[str]] | None) -> None:
        self.registry, self.available = registry, available
        self.cache: dict[str, set[str]] = {k: {i.lower() for i in v} for k, v in (preset or {}).items()}

    def has(self, eco: str, pid: str) -> bool:
        if eco not in self.cache:
            ids: set[str] = set()
            if eco in self.available:
                try:
                    ids = {p.name.lower() for p in self.registry.get(eco).installed()}
                except Exception:  # noqa: BLE001 - a failing list only costs the bonus
                    ids = set()
            self.cache[eco] = ids
        return pid.lower() in self.cache[eco]


def _make(eco: str, pid: str, why: str, task: str, match: float, rank: int, available: set[str],
          installed: _Installed, source: str) -> Recommendation:
    breakdown = {
        "task_match": round(match, 1),
        "manager_available": 30.0 if eco in available else 0.0,
        "already_installed": 20.0 if installed.has(eco, pid) else 0.0,
        "rank": _rank_points(rank),
    }
    return Recommendation(eco, pid, why, task, round(sum(breakdown.values()), 1), breakdown, eco in available, source)


def verify_suggestion(registry: Registry, eco: str, pid: str) -> str | None:
    """None if the registry confirms ``eco:pid`` exists, else the reason it was dropped."""
    if eco not in registry.names():
        return "unknown ecosystem"
    try:
        facts = registry.get(eco).facts(pid)
    except Exception as exc:  # noqa: BLE001 - any failure means "not confirmed"
        return f"could not check ({type(exc).__name__})"
    if facts.exists is True:
        return None
    return "not found in its registry" if facts.exists is False else "registry could not confirm it"


def recommend(query: str, registry: Registry, catalog: dict | None = None, installed: dict[str, set[str]] | None = None,
              advisor: ClaudeAdvisor | None = None, ask_llm: bool = False, refresh: bool = False,
              os_name: str = "windows", progress: Callable[[str], Any] | None = None) -> RecommendResult:
    """Rank candidates for ``query`` on this machine.

    Claude is asked when ``advisor`` is set and either ``ask_llm`` is true or the catalog has no
    match. Its suggestions are kept only if their registry confirms they exist.
    """
    catalog = catalog if catalog is not None else load_catalog()
    available = {b.name for b in registry.available()}
    inst = _Installed(registry, available, installed)
    recs: list[Recommendation] = []
    for task, match in match_tasks(query, catalog):
        for rank, cand in enumerate(catalog[task]["candidates"]):
            recs.append(_make(cand["ecosystem"], cand["id"], cand["why"], task, 40 * match, rank, available, inst, "catalog"))
    result = RecommendResult(recs)
    if advisor is not None and (ask_llm or not recs):
        if progress:
            progress("Asking Claude for more options...")
        answer: Answer = advisor.suggest(query, os_name, sorted(available), refresh=refresh)
        result.llm_used, result.llm_cached, result.llm_model, result.llm_error = True, answer.cached, answer.model, answer.error
        seen = {(r.ecosystem, r.id.lower()) for r in recs}
        for rank, s in enumerate(answer.suggestions):
            if (s.ecosystem, s.id.lower()) in seen:
                continue
            reason = verify_suggestion(registry, s.ecosystem, s.id)
            if reason:
                result.rejected.append(f"{s.ecosystem}:{s.id}: {reason}")
                continue
            seen.add((s.ecosystem, s.id.lower()))
            recs.append(_make(s.ecosystem, s.id, s.why, query, CLAUDE_TASK_MATCH, rank, available, inst, "claude"))
    result.recommendations = sorted(recs, key=lambda r: -r.score)
    return result
