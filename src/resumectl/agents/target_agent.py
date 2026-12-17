"""JD + role standout-signal analyzer with pluggable web search and graceful offline fallback."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from ..prompts.rubric import RUBRIC_SYSTEM, build_rubric_prompt, search_queries
from ..schemas import StandoutRubric, slugify
from .llm import ModelLike, run_structured


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str


class SearchAdapter(Protocol):
    def search(self, query: str, max_results: int = 5) -> list[SearchHit]: ...


class DdgsSearch:
    """DuckDuckGo via the `ddgs` package (successor of `duckduckgo-search`). No API key required."""

    def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        from ddgs import DDGS

        rows = DDGS().text(query, max_results=max_results) or []
        return [SearchHit(r.get("title", ""), r.get("href", ""), r.get("body", "")) for r in rows]


@dataclass
class TargetResult:
    rubric: StandoutRubric
    queries: list[str] = field(default_factory=list)
    hits: list[SearchHit] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # e.g. "search failed: ...; used domain knowledge"


def research(role: str, company: str | None, adapter: SearchAdapter | None, offline: bool) -> tuple[list[str], list[SearchHit], list[str]]:
    queries = search_queries(role, company)
    if offline:
        return [], [], ["offline mode: skipped web research, using model domain knowledge"]
    adapter = adapter or DdgsSearch()
    hits: list[SearchHit] = []
    notes: list[str] = []
    for q in queries:
        try:
            hits.extend(adapter.search(q, max_results=5))
        except Exception as e:  # network down, rate limited, package missing...
            notes.append(f"search failed for {q!r} ({type(e).__name__}); continuing")
    if not hits:
        notes.append("no web results: falling back to model domain knowledge")
    return queries, hits, notes


def make_slug(role: str, company: str | None) -> str:
    return slugify(f"{role} {company or ''}", max_words=8)


def build_rubric(
    role: str,
    model: ModelLike,
    jd: str | None = None,
    company: str | None = None,
    offline: bool = False,
    adapter: SearchAdapter | None = None,
    effort: str | None = None,
) -> TargetResult:
    queries, hits, notes = research(role, company, adapter, offline)
    snippets = [f"{h.title}: {h.snippet}"[:400] for h in hits[:15]]
    rubric = run_structured(StandoutRubric, RUBRIC_SYSTEM, build_rubric_prompt(role, company, jd, snippets), model,
                            effort=effort, cache=True)
    # identity fields are ours, not the model's
    rubric.slug = make_slug(role, company)
    rubric.target_role = role
    rubric.company_or_tier = company or rubric.company_or_tier
    rubric.raw_jd = jd
    rubric.must_have_keywords = list(dict.fromkeys(k.strip() for k in rubric.must_have_keywords if k.strip()))
    return TargetResult(rubric, queries, hits, notes)
