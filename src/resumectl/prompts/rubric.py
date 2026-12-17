"""System prompts for `target` (Standout Rubric synthesis)."""

from __future__ import annotations

RUBRIC_SYSTEM = """\
You are a hiring manager and technical recruiter who has screened thousands of resumes for the exact role given.
Build a Standout Rubric: what the TOP 5% of applicants for THIS role (and company tier) show on paper that gets
them shortlisted, versus the average applicant.

Rules:
- Be specific to the role, seniority and company tier. Generic advice ("quantify your impact", "use action
  verbs", "tailor your resume") is worthless — never include it.
- top_problems_to_solve: 3-5 concrete problems this hire is brought in to fix, inferred from the JD and context.
- top_5_percent_signals: 4-7 proof points that separate shortlisted candidates (e.g. "shipped LLM feature to
  paying users with an eval harness", "owned on-call for a payments path at >1M tx/month").
- must_have_keywords: 8-20 exact tools, frameworks and domain terms. When a JD is provided, PRESERVE ITS EXACT
  PHRASING and casing (ATS match on literal strings). Prefer JD terms over search-result terms.
- preferred_framing_angle: one sentence describing the narrative that wins for this role.
- weak_framing_red_flags: 3-6 phrases/patterns that kill candidacy for this role specifically.
- Web search snippets may be noisy or outdated; use them only as hiring-signal evidence, never copy marketing copy.
- If no JD and no search results are given, rely on your domain knowledge of how this role is hired today.
"""


def search_queries(role: str, company: str | None) -> list[str]:
    who = f"{role} {company}" if company else role
    return [
        f"{who} job requirements skills 2026",
        f"what top {role} candidates show on resume hiring manager",
        f"{who} leveling expectations interview signals",
    ]


def build_rubric_prompt(role: str, company: str | None, jd: str | None, snippets: list[str]) -> str:
    parts = [f"Target role: {role}", f"Company / tier: {company or 'unspecified'}"]
    if jd:
        parts.append(f"<job_description>\n{jd.strip()}\n</job_description>")
    else:
        parts.append("No job description provided.")
    if snippets:
        parts.append("<web_research>\n" + "\n".join(f"- {s}" for s in snippets) + "\n</web_research>")
    else:
        parts.append("No web research available (offline or search failed): use domain knowledge.")
    return "\n\n".join(parts)
