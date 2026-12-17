"""The match meter: how much of what a job names does its resume actually say? Deterministic, no model calls.

Different from the fit score: fit = how likely YOU get an interview (your real background vs the job). Match =
how well the DOCUMENT mirrors the job's own words. Tailoring raises match by phrasing real work the way the
employer does; it can't raise it for skills you don't have (those show as gaps, never as padding).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from ..schemas import MasterProfile
from .market import _ALIAS_GROUPS, _skill_rx, canonical, evidence_for, load_market, profile_corpus


def _strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _strings(v)]
    return []


def resume_text(build_dir: Path) -> str:
    p = Path(build_dir) / "tailored.json"
    if not p.exists():
        return ""
    try:
        return " ".join(_strings(json.loads(p.read_text())))
    except ValueError:
        return ""


def track_keywords(data_dir: Path, track: Optional[str]) -> list[str]:
    mp = load_market(data_dir, track) if track else None
    names = [s.name for s in mp.skills] if mp else []
    return list(dict.fromkeys(names + list(_ALIAS_GROUPS)))


def keyword_coverage(description: str, resume: str, keywords: list[str], profile: Optional[MasterProfile]) -> dict[str, Any]:
    corpus = profile_corpus(profile) if profile else {}
    asked = []
    for k in keywords:
        c = canonical(k)
        if c and c not in asked and _skill_rx(c).search(description or ""):
            asked.append(c)
    covered, mine, gaps = [], [], []
    for c in asked:
        if _skill_rx(c).search(resume or ""):
            covered.append(c)
        elif corpus and evidence_for(c, corpus):
            mine.append(c)   # you have it, the resume just doesn't say it: a tailoring could add it
        else:
            gaps.append(c)   # not in your Brag Bank: a gap, never padding
    pct = round(100 * len(covered) / len(asked)) if asked else None
    return {"pct": pct, "asked": len(asked), "covered": covered, "missing_but_yours": mine, "missing_not_yours": gaps}


def compute_and_store(store: Any, key: str, build_dir: Optional[str], data_dir: Path, profile: Optional[MasterProfile]) -> Optional[dict]:
    row = store.get(key)
    if not row or not build_dir:
        return None
    m = keyword_coverage(row.description, resume_text(Path(build_dir)), track_keywords(data_dir, row.track), profile)
    store.set_match(key, json.dumps(m))
    return m
