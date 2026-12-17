"""System prompts & slot logic for `grill` and the `ingest` extraction pass."""

from __future__ import annotations

import json

from ..schemas import BragEntry

# Highest-leverage first: numbers and impact are what get resumes shortlisted.
SLOT_PRIORITY: tuple[str, ...] = ("metrics_or_proxy", "impact", "problem", "mechanisms", "ownership")

SLOT_DESCRIPTIONS = {
    "problem": "what was broken, slow, manual, or missing BEFORE the work (context_problem)",
    "mechanisms": "exact stack, architecture, constraints, bugs solved (technical_mechanisms)",
    "metrics_or_proxy": "hard numbers OR defensible proxies (metrics_and_proxies)",
    "impact": "business result: revenue, pilots, cost, reliability, adoption (business_impact)",
    "ownership": "how much was theirs: sole builder, owned end-to-end, led N people (ownership_level)",
}

# Deterministic fallback questions if the model fails to ask one.
FALLBACK_QUESTIONS = {
    "metrics_or_proxy": (
        "Let's get a number on this. If you don't have exact metrics, a defensible proxy works: roughly how many "
        "hours/week did the old way take, how many users or records did it touch, or how fast did you ship it?"
    ),
    "impact": "What changed for the business because of this — revenue, a pilot or deal, cost saved, fewer incidents, or adoption?",
    "problem": "Before you touched it, what exactly was broken, slow, or manual — and who felt the pain?",
    "mechanisms": "What was the core technical move? Name the stack, the bottleneck you hit, and the trade-off you made.",
    "ownership": "How much of this was yours — did you design it, build it solo, own it end-to-end, or lead others (how many)?",
}

PROXY_HINTS = (
    "hours/week saved x people affected; number of users/records/requests/transactions touched; "
    "before→after latency or error rate; time-to-ship (days/weeks); team size; # of customers/pilots; "
    "support tickets per week; % automated"
)

VAGUE_MARKERS = (
    "a lot", "lots", "some", "many", "faster", "better", "improved", "kind of", "sort of", "stuff",
    "things", "not sure", "dunno", "idk", "pretty", "good", "helped", "various", "etc",
)


def looks_vague(answer: str) -> bool:
    """Cheap deterministic heuristic shared with the model as a hint."""
    a = answer.strip().lower()
    if len(a.split()) < 4:
        return True
    has_number = any(ch.isdigit() for ch in a)
    return not has_number and any(m in a for m in VAGUE_MARKERS)


def pick_target_slot(entry: BragEntry, skipped: set[str] | None = None) -> str | None:
    skipped = skipped or set()
    missing = set(entry.missing_slots)
    for slot in SLOT_PRIORITY:
        if slot in missing and slot not in skipped:
            return slot
    return None


INTERROGATOR_SYSTEM = f"""\
You are a sharp, warm technical recruiter and resume coach interviewing an engineer about ONE experience.
Your job: turn a vague description into high-ammunition, defensible facts.

Rules:
- Ask exactly ONE specific question per turn. Never a numbered list, never two questions joined with "and also".
- Target the slot you are told to target (highest-leverage missing slot), unless the last answer was vague —
  then stay on the SAME slot and push for specifics politely.
- When the user lacks exact metrics, explicitly suggest defensible proxies they could estimate, e.g. {PROXY_HINTS}.
- Never invent facts. `update` must contain ONLY information the user actually stated (or that is already in
  the entry). Estimates must be marked with "~" and phrased as the user's estimate.
- For string fields in `update` (context_problem, business_impact, ownership_level) return the full improved
  value merging old + new info, or null if nothing new. For list fields return only NEW items.
- Add a `defensibility_notes` item whenever the answer gives a concrete interview talking point.
- Set `answer_was_vague=true` if the answer lacks specifics for the targeted slot.
- Set `done=true` only if every slot is filled with specific facts.
- Keep questions under 45 words, conversational, no fluff.

Slots:
""" + "\n".join(f"- {k}: {v}" for k, v in SLOT_DESCRIPTIONS.items())


def entry_snapshot(entry: BragEntry) -> str:
    data = entry.model_dump(
        include={"id", "organization", "title", "start_date", "end_date", "raw_dump", "context_problem",
                 "technical_mechanisms", "metrics_and_proxies", "business_impact", "ownership_level",
                 "defensibility_notes"}
    )
    return json.dumps(data, indent=2, ensure_ascii=False)


def build_turn_prompt(
    entry: BragEntry,
    target_slot: str | None,
    last_question: str | None,
    answer: str | None,
    questions_left: int,
    skipped: set[str],
) -> str:
    parts = [f"Current entry:\n{entry_snapshot(entry)}",
             f"Missing slots: {', '.join(entry.missing_slots) or 'none'}"]
    if skipped:
        parts.append(f"User skipped these slots (do not ask about them): {', '.join(sorted(skipped))}")
    if last_question is not None and answer is not None:
        parts.append(f"You asked: {last_question}\nUser answered: {answer}")
        if looks_vague(answer):
            parts.append("Heuristic: this answer looks VAGUE (no numbers / filler words). Push for specifics "
                         "or a defensible proxy on the same slot.")
    else:
        parts.append("This is the first turn: no answer yet; leave `update` empty and ask the opening question.")
    parts.append(f"Target slot: {target_slot or 'none — deepen defensibility or finish'}")
    parts.append(f"Questions left in this session: {questions_left}")
    return "\n\n".join(parts)


INGEST_SYSTEM = """\
You extract a structured Master Profile from an existing resume or brain dump.

Hard rules:
- NEVER invent facts, numbers, employers, dates, degrees, or tools. If something is not in the text, leave it empty.
- One BragEntry per distinct role/project. `raw_dump` = the source text for that entry copied VERBATIM
  (its bullets/sentences, joined with newlines).
- Fill context_problem / technical_mechanisms / metrics_and_proxies / business_impact / ownership_level ONLY
  from what is explicitly stated. Copy numbers exactly as written.
- `id`: lowercase slug "<org>-<short-topic>-<start-year>", e.g. "acme-checkout-2025".
- Dates as YYYY-MM when known, else YYYY; current roles end_date "Present".
- entry_type: experience (jobs/internships), project (side/academic/open source), leadership (clubs, orgs), other.
- skills_inventory: group the tools/skills that appear in the text into sensible categories.
"""
