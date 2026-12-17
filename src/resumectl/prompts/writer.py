"""System prompts for `build` (Hype Engine, levels 1-5) + rewrite/compression passes."""

from __future__ import annotations

import json

from ..schemas import BulletDraft, MasterProfile, StandoutRubric
from ..validator import BANNED_TERMS, MAX_CHARS, MIN_CHARS

HYPE_LEVEL_GUIDE: dict[int, str] = {
    1: "Conservative & strictly factual. Google XYZ: 'Accomplished X, measured by Y, by doing Z'. No estimates beyond "
       "what the source states. Plain verbs.",
    2: "Factual Google XYZ with crisp verbs. Light keyword mirroring. Only metrics stated in the source; "
       "no inferred scope.",
    3: "Strong ownership & crisp outcomes. Lead with the result. Tight mirroring of the rubric's must_have_keywords "
       "where the source truthfully supports them.",
    4: "AGGRESSIVE STANDOUT POSITIONING. Lead every bullet with the highest-leverage outcome or scale number. "
       "Elevate technical depth: name the exact bottleneck, protocol, data structure or trade-off. Maximize "
       "legitimate ownership framing ('sole architect', 'owned end-to-end'). Order sections and bullets strictly "
       "against top_5_percent_signals.",
    5: "MAXIMUM founder/executive intensity: frame every bullet as business outcome + scale + ownership, as if "
       "pitching to a founder. STILL strictly anchored to source facts — aggressive proxies or derived numbers "
       "MUST set is_stretch=true with a stretch_reason.",
}

WRITER_SYSTEM = f"""\
You are an elite resume writer for any field. You turn a candidate's REAL, verified Brag Bank into a tailored,
high-signal resume for one target role. Output must survive a skeptical interviewer.

ABSOLUTE GROUNDING RULES (violations are rejected):
- Every bullet's source_brag_id MUST be the id of a brag in the Brag Bank. One bullet = facts from that ONE brag.
- Never invent employers, titles, dates, degrees, tools/technologies never mentioned, users, revenue or numbers.
- source_quote: a short verbatim-ish excerpt of the real fact the bullet rests on.
- If you estimate a proxy, derive a percentage, round up scope, or reframe aggressively: is_stretch=true and
  stretch_reason explains exactly what was derived. Otherwise is_stretch=false.
- interview_defense: 1-2 sentences on how the candidate backs the bullet up in an interview (mechanism + evidence).

STYLE RULES (checked by a deterministic validator):
- Each bullet {MIN_CHARS}-{MAX_CHARS} characters (1-2 lines). Count carefully.
- Start with a strong past-tense action verb (present tense allowed only for current roles, end_date Present).
- Never reuse the same opening verb within one role/project; at most twice across the whole resume.
- BANNED words/phrases (never use, any case): {", ".join(BANNED_TERMS)}.
- No first person, no fluff adjectives, no buzzwords. Numbers as digits.
- priority_score 1-10: how strongly the bullet proves the rubric's top_5_percent_signals (10 = strongest).
  Low-priority bullets are cut first when the page overflows.

STRUCTURE:
- experience: one section per role (brag_id = the main brag for that role; merge brags that share organization
  and title into ONE section). projects: side/open-source/academic brags. 2-5 bullets per section; the most
  relevant roles get more. Skip brags irrelevant to the target.
- skills: 2-4 categories, ordered by JD relevance, ONLY skills present in the Brag Bank / skills inventory, using
  the rubric's exact keyword phrasing where it matches.
- summary: optional, max 2 lines (~200 chars); omit (null) unless it sharpens positioning.
"""


def profile_digest(profile: MasterProfile) -> str:
    data = {
        "career_narrative": profile.career_narrative,
        "skills_inventory": profile.skills_inventory,
        "brags": [
            b.model_dump(exclude={"signal_completeness", "location"}) for b in profile.brags
        ],
    }
    return json.dumps(data, indent=1, ensure_ascii=False)


def rubric_digest(rubric: StandoutRubric) -> str:
    return json.dumps(rubric.model_dump(exclude={"raw_jd", "slug"}), indent=1, ensure_ascii=False)


def writer_instructions(profile: MasterProfile) -> str:
    """System prompt + Brag Bank. Identical for every job, so it's cached (90% off input on repeat calls)."""
    return f"{WRITER_SYSTEM}\n\n<brag_bank>\n{profile_digest(profile)}\n</brag_bank>"


def build_writer_prompt(profile: MasterProfile, rubric: StandoutRubric, hype: int, target_pages: int) -> str:
    """Job-specific part only; the Brag Bank lives in writer_instructions()."""
    return "\n\n".join([
        f"HYPE LEVEL {hype}/5: {HYPE_LEVEL_GUIDE[hype]}",
        "FIELD: write in the vocabulary of the target role's field. For a non-technical role (hospitality, retail, "
        "trades, care, operations) use the plain words a hiring manager there uses, no software jargon; 'technical "
        "depth' then means the craft of that job. A bullet still needs a real fact, never padding.",
        f"Target length: {target_pages} page(s) US Letter — roughly {14 * target_pages}-{18 * target_pages} bullets total. "
        "If the Brag Bank is small, write fewer bullets: a short honest page beats padding. Never split one fact into "
        "several bullets or restate it.",
        f"<standout_rubric>\n{rubric_digest(rubric)}\n</standout_rubric>",
        "Write the tailored resume now from the <brag_bank> in your instructions.",
    ])


def build_retry_prompt(base_prompt: str, previous_json: str, feedback: str) -> str:
    return "\n\n".join([
        base_prompt,
        f"<previous_draft>\n{previous_json}\n</previous_draft>",
        feedback,
        "Return the full corrected resume. Change only what is needed to pass the checks.",
    ])


REWRITE_SYSTEM = WRITER_SYSTEM + """
You are now rewriting ONE bullet at a new hype level. Keep the same source_brag_id facts. Return the new text,
is_stretch/stretch_reason, and an updated interview_defense.
"""


def build_rewrite_prompt(bullet: BulletDraft, brag_json: str, rubric: StandoutRubric, hype: int, direction: str) -> str:
    return "\n\n".join([
        f"Rewrite this bullet to HYPE LEVEL {hype}/5 ({direction}): {HYPE_LEVEL_GUIDE[hype]}",
        f"Current bullet: {bullet.text}",
        f"Source fact: {bullet.source_quote}",
        f"<source_brag>\n{brag_json}\n</source_brag>",
        f"Rubric keywords: {', '.join(rubric.must_have_keywords)}",
    ])


SHORTEN_SYSTEM = f"""\
You compress resume bullets to save vertical space. For each bullet, cut ~20-30 characters.
Keep EVERY number, metric, and technical keyword. Keep the opening verb. Remove filler words and redundant
clauses only. Never go below {MIN_CHARS} characters. Never use: {", ".join(BANNED_TERMS)}.
Return the shortened texts in the same order.
"""


def build_shorten_prompt(bullets: list[BulletDraft]) -> str:
    return "Shorten these bullets:\n" + "\n".join(f"{i + 1}. {b.text}" for i, b in enumerate(bullets))
