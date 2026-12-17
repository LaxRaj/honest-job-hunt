"""Coverage check + gap interview for the Build tab.

What the user says becomes Brag Bank entries only after they confirm them. raw_dump is always the user's own
messages, verbatim. The model only structures them.
"""

from __future__ import annotations

from typing import Any

from ..prompts.interview import COVERAGE_SYSTEM, INTERVIEW_SYSTEM, build_coverage_prompt, build_interview_prompt
from ..schemas import BragEntry, CoverageCheck, InterviewTurn, MasterProfile, ProposedEntry, StandoutRubric
from .grill_agent import new_entry_id
from .llm import ModelLike, run_structured

LOW_COVERAGE = 60  # below this the Build tab interviews before writing
MAX_QUESTIONS = 10


def assess_coverage(profile: MasterProfile, rubric: StandoutRubric, model: ModelLike) -> CoverageCheck:
    cov = run_structured(CoverageCheck, COVERAGE_SYSTEM, build_coverage_prompt(profile, rubric), model, effort="low")
    cov.relevant_brag_ids = [i for i in dict.fromkeys(cov.relevant_brag_ids) if profile.brag(i)]
    cov.relevant_skill_categories = [c for c in dict.fromkeys(cov.relevant_skill_categories) if c in profile.skills_inventory]
    return cov


def interview_turn(profile: MasterProfile, rubric: StandoutRubric, missing: list[str], history: list[dict[str, str]],
                   model: ModelLike) -> InterviewTurn:
    asked = sum(1 for m in history if m["role"] == "assistant")
    prompt = build_interview_prompt(profile, rubric, missing, history, MAX_QUESTIONS - asked)
    turn = run_structured(InterviewTurn, INTERVIEW_SYSTEM, prompt, model, effort="low")
    if asked >= MAX_QUESTIONS:
        turn.done = True
    return turn


def user_messages(history: list[dict[str, str]]) -> list[str]:
    return [m["text"] for m in history if m["role"] == "user"]


def entry_view(e: ProposedEntry, history: list[dict[str, str]]) -> dict[str, Any]:
    """What the page shows (and lets you edit) for one proposed entry, with your own words attached."""
    said = user_messages(history)
    quotes = [said[i - 1] for i in e.from_messages if 1 <= i <= len(said)]
    return {**e.model_dump(), "your_words": quotes}


def to_brag(fields: dict[str, Any], profile: MasterProfile, history: list[dict[str, str]]) -> BragEntry:
    """A confirmed (possibly edited) entry → BragEntry. raw_dump = the user's own messages it came from, verbatim."""
    org = str(fields.get("organization") or "").strip()
    title = str(fields.get("title") or "").strip()
    if not org or not title:
        raise ValueError("each experience needs a place and a role")
    facts = [str(f).strip() for f in fields.get("facts") or [] if str(f).strip()]
    if not facts:
        raise ValueError(f"'{title} at {org}' has no facts; add what you did there or untick it")
    said = user_messages(history)
    idx = [int(i) for i in fields.get("from_messages") or [] if str(i).isdigit()]
    words = [said[i - 1] for i in idx if 1 <= i <= len(said)] or list(fields.get("your_words") or [])
    kind = fields.get("entry_type") if fields.get("entry_type") in ("experience", "project", "leadership", "other") else "experience"
    start, end = str(fields.get("start_date") or "").strip(), str(fields.get("end_date") or "").strip()
    entry = BragEntry(
        id=new_entry_id(org, title, start, profile.brag_ids), entry_type=kind, organization=org, title=title,
        start_date=start, end_date=end,  # never assume "Present"
        raw_dump="\n\n".join(words) or "; ".join(facts),
        technical_mechanisms=facts,  # "what you did": also lets skills named here ground on the resume
        metrics_and_proxies=[str(m).strip() for m in fields.get("metrics") or [] if str(m).strip()],
        defensibility_notes=["told to the Build tab interviewer in your own words"],
    )
    return entry.refresh_completeness()
