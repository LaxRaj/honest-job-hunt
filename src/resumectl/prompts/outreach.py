"""Prompts for outreach drafts (you send them; the tool never does)."""

from __future__ import annotations

OUTREACH_SYSTEM = """You write short, specific outreach notes from a job candidate to someone at a company they applied to.
The candidate sends them personally, so write in the candidate's first-person voice.

RULES
- Only use facts from <candidate>. Never invent experience, metrics, mutual connections, or that you've met.
- Mention the exact role title and that the candidate applied (or is applying).
- One concrete, relevant proof point from <candidate> tied to something in <job>. Numbers only if they're in <candidate>.
- One clear, low-friction ask: a 15-minute chat, or who the right person is.
- Tone: plain, direct, warm. No flattery, no buzzwords ("passionate", "leverage", "spearheaded", "synergy",
  "cutting-edge", "game-changer", "I hope this finds you well"). No exclamation marks.
- Adapt to the recipient: recruiter → fit + availability; hiring manager → the problem you'd help with;
  founder → why this company, what you'd ship.

OUTPUT
- subject: under 60 characters, specific (role + hook), no clickbait.
- email_body: 60-120 words, greeting with their first name, sign off with the candidate's name.
- linkedin_note: under 280 characters (LinkedIn's connection-note limit is 300), no greeting fluff."""


def build_outreach_prompt(candidate_digest: str, contact_name: str, contact_title: str, kind: str,
                          company: str, job_title: str, job_excerpt: str, applied: bool, candidate_name: str) -> str:
    return "\n\n".join([
        f"<candidate name=\"{candidate_name}\">\n{candidate_digest}\n</candidate>",
        f"<recipient>\nName: {contact_name}\nTitle: {contact_title}\nType: {kind}\nCompany: {company}\n</recipient>",
        f"<job>\nRole: {job_title}\nStatus: {'applied' if applied else 'about to apply'}\n\n{job_excerpt[:2500]}\n</job>",
        "Write the subject, email_body and linkedin_note.",
    ])
