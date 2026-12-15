"""``smartpm find``: search every package manager and show the exact install command for each hit."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from smartpm.models import SearchResult

if TYPE_CHECKING:
    from smartpm.backends.base import Backend
    from smartpm.engine import Engine

#: Apps first (what most people look for), then language packages.
KIND_ORDER = {"app": 0, "library": 1}


@dataclass
class Hit:
    ecosystem: str
    name: str
    version: str | None
    about: str
    install: str
    score: int

    @property
    def ref(self) -> str:
        return f"{self.ecosystem}:{self.name}"

    def as_dict(self) -> dict:
        return {"ref": self.ref, "ecosystem": self.ecosystem, "name": self.name, "version": self.version,
                "about": self.about, "install": self.install, "score": self.score}


@dataclass
class FindResult:
    query: str
    hits: list[Hit] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: Managers that are not installed here, so they were not searched: (ecosystem, how to add it).
    not_searched: list[tuple[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"query": self.query, "results": [h.as_dict() for h in self.hits], "warnings": self.warnings,
                "not_searched": [{"ecosystem": e, "add_with": how} for e, how in self.not_searched]}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def score(query: str, r: SearchResult) -> int:
    """Higher is a better match: exact id > exact display name > starts with > contains > description only."""
    q = _norm(query)
    if not q:
        return 0
    name = _norm(r.name)
    last = _norm(re.split(r"[./:@]", r.name)[-1])  # 7zip.7zip -> 7zip, @types/node -> node
    display = _norm(r.display_name or "")
    if q in (name, last):
        return 100
    if q == display:
        return 95
    if name.startswith(q) or last.startswith(q) or display.startswith(q):
        return 80
    if q in name or q in display:
        return 60
    words = [w for w in re.split(r"\W+", query.lower()) if w]
    about = (r.description or "").lower()
    if words and all(w in about or w in (r.display_name or "").lower() for w in words):
        return 30
    return 10  # the manager's own search found it; keep it, rank it last


#: The prefix people type most often for an ecosystem (all are accepted by ``smartpm install``).
SHORT_PREFIX = {"pypi": "pip", "github": "gh", "chocolatey": "choco"}


def _short(text: str, width: int = 110) -> str:
    """Cut long descriptions at a word boundary."""
    if len(text) <= width:
        return text
    return text[:width].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "..."


def command_for(ecosystem: str, name: str) -> str:
    ref = f"{SHORT_PREFIX.get(ecosystem, ecosystem)}:{name}"
    return f'smartpm install "{ref}"' if re.search(r"\s", ref) else f"smartpm install {ref}"


def find(engine: Engine, query: str, ecosystems: list[str] | None = None, limit: int = 5, top: int = 25) -> FindResult:
    """Search the available managers in parallel; rank, and attach the install command to each hit."""
    from smartpm import bootstrap

    result = FindResult(query)
    backends: list[Backend] = []
    for b in engine.registry.all():
        if ecosystems and b.name not in ecosystems:
            continue
        if not b.supported_platform():
            continue
        if b.available():
            backends.append(b)
        elif b.kind == "library":  # an app manager the user lacks is rarely what they want to hear about
            boot = bootstrap.plan_for(engine, b.name)
            how = ("smartpm install " + " ".join(boot.refs)) if boot and boot.automatic else (b.install_hint or "")
            result.not_searched.append((b.name, how))

    def one(b: Backend) -> tuple[Backend, list[SearchResult] | Exception]:
        try:
            return b, b.search(query, limit)
        except Exception as exc:  # one broken manager must not hide the others
            return b, exc

    def group(bs: list[Backend]) -> list[tuple[Backend, list[SearchResult] | Exception]]:
        return [one(b) for b in bs]

    # Managers that share a tool (winget and msstore both run winget.exe) take turns: two winget
    # processes at once can make one of them come back empty. Different tools run in parallel.
    by_tool: dict[str, list[Backend]] = {}
    for b in backends:
        by_tool.setdefault(b.tool or b.name, []).append(b)
    order = {b.name: i for i, b in enumerate(backends)}
    found: list[tuple[Backend, SearchResult]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(6, len(by_tool)))) as pool:
        for outs in pool.map(group, by_tool.values()):
            for b, out in outs:
                if isinstance(out, Exception):
                    result.warnings.append(f"{b.name}: search failed ({out})")
                else:
                    found.extend((b, r) for r in out[:limit])
    hits = []
    seen = set()
    for b, r in found:
        key = (r.ecosystem, r.name.lower())
        if key in seen:
            continue
        seen.add(key)
        about = r.display_name or ""
        desc = (r.description or "").strip().splitlines()[0] if r.description else ""
        if desc and desc.lower() != about.lower():
            about = f"{about} - {desc}" if about else desc
        hits.append((score(query, r), KIND_ORDER.get(b.kind, 3), order[b.name],
                     Hit(r.ecosystem, r.name, r.version, _short(about), command_for(r.ecosystem, r.name), 0)))
    hits.sort(key=lambda t: (-t[0], t[1], t[2], t[3].name.lower()))
    for s, _, _, h in hits[:top]:
        h.score = s
        result.hits.append(h)
    return result
