"""Prompts for job fit scoring and application-form answers."""

from __future__ import annotations

import json

from ..schemas import MasterProfile

JD_LIMIT = 7000

FIT_SYSTEM = """You screen applicants for a hiring manager. Judge the candidate for THIS job's role family
(engineering, sales development, growth/marketing, etc.) using that field's standards, not an engineer's.
Score 0-100: how likely is THIS candidate to get a first-round interview for THIS job, using only the data given?
- 80-100: strong match on core skills, level and domain.
- 60-79: good match; a recruiter would plausibly advance them.
- 40-59: stretch but credible (some gaps, slightly senior, adjacent domain). Early-career candidates do get
  interviews for these, especially at startups.
- 0-39: different field, far too senior (e.g. 8+ years required for a new grad), or missing a core skill.

risks: uncertainties that lower the score but do NOT block. Put here: the JD not mentioning sponsorship,
experience gaps, location ambiguity, missing nice-to-haves.

dealbreakers: ONLY hard requirements the JD STATES EXPLICITLY that the candidate cannot meet, e.g. "we are unable
to sponsor visas" (candidate needs sponsorship), "must be a U.S. citizen", "active TS/SCI clearance required",
"must be currently enrolled", "fluent German required". For each one, copy the exact sentence from the JD into
dealbreaker_quotes (same order). If you cannot quote it, it is a risk, not a dealbreaker. Silence is never a dealbreaker.

reasons: 2-4 short, specific phrases citing the JD and the candidate's real experience."""


def candidate_digest(profile: MasterProfile) -> str:
    """Compact: enough to judge fit, cheap enough to send per job."""
    brags = [
        {
            "org": b.organization,
            "title": b.title,
            "dates": f"{b.start_date}–{b.end_date or 'Present'}",
            "type": b.entry_type,
            "did": (b.technical_mechanisms or [])[:4],
            "results": (b.metrics_and_proxies or [])[:3],
        }
        for b in profile.brags
    ]
    return json.dumps(
        {
            "narrative": profile.career_narrative,
            "skills": profile.skills_inventory,
            "education": [f"{e.degree} {e.field_of_study or ''}, {e.institution} ({e.end_date or ''})" for e in profile.education],
            "experience": brags,
        },
        ensure_ascii=False,
    )


def build_fit_prompt(profile: MasterProfile, title: str, company: str, location: str, description: str, prefs_note: str,
                     track: str | None = None) -> str:
    return "\n\n".join([
        f"Role family / track: {track or 'infer from the title'}",
        f"<candidate>\n{candidate_digest(profile)}\n</candidate>",
        f"Candidate constraints: {prefs_note}",
        f"<job>\nTitle: {title}\nCompany: {company}\nLocation: {location}\n\n{description[:JD_LIMIT]}\n</job>",
        "Score this job.",
    ])


ANSWER_SYSTEM = """You fill in a job application form for the candidate, truthfully.
You are given the form questions that still need answers, the candidate's own answer bank, their profile and the job.

HARD RULES (a wrong answer under the candidate's name is worse than none):
- Only answer from facts in <answer_bank> or <profile>. Never guess or invent: work authorization, sponsorship,
  citizenship, clearance, degrees, GPA, years of experience, salary history, start date, references, relocation,
  criminal history, or anything personal. If the facts don't settle it, return source="unanswerable".
- For select/radio questions, `value` must be EXACTLY one of the given options (copy it verbatim), else unanswerable.
- Years of experience may be computed only from the dated experience in <profile>; state the number plainly.
- Free-text motivation questions ("Why do you want to work here?", "Tell us about a project"): write 2-4 plain,
  specific sentences using only facts from <profile> and the job description. No buzzwords ("passionate",
  "leverage", "spearheaded", "cutting-edge", "synergy"), no flattery, no claims not in the profile.
  Use source="generated".
- Optional questions you cannot answer: return value=null, source="unanswerable" (they will be left blank).
- Return one answer per question key you were given, nothing else."""


def build_answer_prompt(fields_json: str, bank_json: str, profile: MasterProfile, title: str, company: str, description: str) -> str:
    return "\n\n".join([
        f"<questions>\n{fields_json}\n</questions>",
        f"<answer_bank>\n{bank_json}\n</answer_bank>",
        f"<profile>\n{candidate_digest(profile)}\n</profile>",
        f"<job>\nTitle: {title}\nCompany: {company}\n\n{description[:4000]}\n</job>",
    ])


FACT_MATCH_SYSTEM = """You match new job-application questions to questions the candidate has already answered, so their own
answer can be reused. A wrong match puts a false answer under their name, so be strict.

For each new question return the id of an already-answered question ONLY if it asks exactly the same thing, so the
same answer is equally true for both. Set same_question=false and list differing_details whenever anything that
could change the answer differs: city or office, company, number of days or hours, money amount, currency or pay
period, language, time frame, degree, technology, or the meaning of the answer options. Different wording alone is
fine. If none fits, return fact=null. Return one entry per new question key."""


def build_fact_match_prompt(new_questions_json: str, known_json: str) -> str:
    return f"<new_questions>\n{new_questions_json}\n</new_questions>\n\n<already_answered>\n{known_json}\n</already_answered>"
