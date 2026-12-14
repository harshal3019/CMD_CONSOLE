"""``recommend <task>``: rank verified catalog options for this machine.

Phase 0 is catalog-only (no LLM). Scores are additive and explainable:
task match + manager available + already installed + catalog order.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib import resources

from smartpm.backends import Registry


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


def load_catalog() -> dict:
    """The bundled task catalog."""
    text = resources.files("smartpm").joinpath("data/catalog.json").read_text(encoding="utf-8")
    return json.loads(text)["tasks"]


def match_tasks(query: str, catalog: dict) -> list[tuple[str, float]]:
    """Tasks matching a free-text query, with a match score in [0, 1]."""
    q = query.lower().strip()
    words = set(q.split())
    hits: list[tuple[str, float]] = []
    for task, spec in catalog.items():
        if q == task or q in spec.get("keywords", []):
            hits.append((task, 1.0))
            continue
        terms = {task, *spec.get("keywords", [])}
        overlap = max((len(words & set(t.split())) / max(len(t.split()), 1) for t in terms), default=0.0)
        if overlap or any(q in t for t in terms):
            hits.append((task, max(overlap, 0.5)))
    return sorted(hits, key=lambda h: -h[1])


def recommend(query: str, registry: Registry, catalog: dict | None = None, installed: dict[str, set[str]] | None = None) -> list[Recommendation]:
    """Rank catalog candidates for ``query`` on this machine."""
    catalog = catalog if catalog is not None else load_catalog()
    available = {b.name for b in registry.available()}
    installed = installed or {}
    recs: list[Recommendation] = []
    for task, match in match_tasks(query, catalog):
        for rank, cand in enumerate(catalog[task]["candidates"]):
            eco, pid = cand["ecosystem"], cand["id"]
            breakdown = {
                "task_match": round(40 * match, 1),
                "manager_available": 30.0 if eco in available else 0.0,
                "already_installed": 20.0 if pid.lower() in {i.lower() for i in installed.get(eco, set())} else 0.0,
                "catalog_rank": round(10 - 3 * rank, 1),
            }
            recs.append(Recommendation(eco, pid, cand["why"], task, round(sum(breakdown.values()), 1), breakdown, eco in available))
    return sorted(recs, key=lambda r: -r.score)
