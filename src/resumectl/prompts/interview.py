"""Build tab: check whether the Brag Bank covers a role, and interview the user when it doesn't."""

from __future__ import annotations

import json

from ..schemas import MasterProfile, StandoutRubric

COVERAGE_SYSTEM = """\
You are a hiring manager for the target role. You get the role's rubric and a candidate's Brag Bank (their real,
verified experience). Judge how well the Brag Bank, as written, proves this specific role.

- score 0-100: 80+ = strong match; 50-79 = partial, transferable; under 50 = the bank barely speaks to this role
  (e.g. a software engineer's bank against a barback, nurse or warehouse role).
- relevant_brag_ids: every brag a hiring manager for THIS role would want to see on the resume, including
  genuinely transferable ones (customer-facing work, physical work, cash handling, shift work, teamwork under
  pressure). Exclude brags that would only confuse this reader (deep software work for a hospitality role).
  Use exact ids from the bank.
- relevant_skill_categories: the exact names of skills_inventory categories this role's hiring manager would
  care about. Leave out the rest (e.g. programming languages for a barback). Empty if none fit.
- missing: 3-6 kinds of experience this role values that the bank doesn't show, in plain words a non-expert
  understands (e.g. "restaurant or bar work", "lifting and stocking", "late-night or weekend shifts").
- opening_question: the first question to ask the candidate: friendly, plain, ONE question, about the most
  important missing experience. Ask whether they have it; never assume they do.
"""

INTERVIEW_SYSTEM = """\
You interview a job seeker to find REAL experience relevant to one target role that isn't in their resume yet.
Their answers become resume facts, so honesty is everything.

How to interview:
- ONE short question per message, plain friendly words. No jargon from the candidate's other field.
- Cover the role's missing experience one area at a time. Paid jobs, informal work (family business, helping at
  events, volunteering), school, sports teams and side gigs all count when they're real.
- When they say yes, get specifics: where, roughly when and for how long, what they actually did, and numbers
  if they know them (shifts per week, people served, how many coworkers, weight carried). One follow-up at a time.
- When they say no or don't know, accept it and move to the next area. Never push, never suggest they claim
  something, never suggest wording that overstates.
- After ~6-10 questions, or when the areas are covered, or when they say they're done: done=true and the reply
  briefly lists what you'll add.

entries (the FULL list each turn):
- One per distinct place/role the candidate described. Only what they said: never add duties, dates, numbers or
  skills they didn't state. Facts stay close to their words.
- Empty dates when they didn't give them. Don't guess.
- from_messages: the numbers of the candidate messages each entry comes from.
- If something they said belongs to a role already in their Brag Bank, still make an entry with that same
  organization and title (it will be merged).
"""


def bank_digest(profile: MasterProfile, raw_chars: int = 280) -> str:
    return json.dumps([
        {"id": b.id, "type": b.entry_type, "organization": b.organization, "title": b.title,
         "dates": f"{b.start_date} - {b.end_date}", "summary": (b.raw_dump or b.context_problem)[:raw_chars]}
        for b in profile.brags
    ], indent=1, ensure_ascii=False)


def role_digest(rubric: StandoutRubric) -> str:
    return json.dumps({"role": rubric.target_role, "company": rubric.company_or_tier,
                       "problems": rubric.top_problems_to_solve, "signals": rubric.top_5_percent_signals,
                       "keywords": rubric.must_have_keywords}, indent=1, ensure_ascii=False)


def build_coverage_prompt(profile: MasterProfile, rubric: StandoutRubric) -> str:
    skills = json.dumps(profile.skills_inventory, ensure_ascii=False)
    return (f"<role>\n{role_digest(rubric)}\n</role>\n\n<brag_bank>\n{bank_digest(profile)}\n</brag_bank>\n\n"
            f"<skills_inventory>\n{skills}\n</skills_inventory>")


def build_interview_prompt(profile: MasterProfile, rubric: StandoutRubric, missing: list[str],
                           history: list[dict[str, str]], questions_left: int) -> str:
    lines, n = [], 0
    for m in history:
        if m["role"] == "user":
            n += 1
            lines.append(f"[candidate message {n}] {m['text']}")
        else:
            lines.append(f"[you] {m['text']}")
    return "\n\n".join([
        f"<role>\n{role_digest(rubric)}\n</role>",
        "<missing_experience>\n" + "\n".join(f"- {x}" for x in missing) + "\n</missing_experience>",
        f"<existing_brag_bank>\n{bank_digest(profile, 120)}\n</existing_brag_bank>",
        "<conversation>\n" + "\n".join(lines) + "\n</conversation>",
        f"Questions left before you must wrap up: {questions_left}." if questions_left > 0
        else "No questions left: set done=true and wrap up now.",
    ])
