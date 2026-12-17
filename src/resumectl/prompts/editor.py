"""Prompts for the Build tab's preview tools: the change chat, and the page filler / skill scout."""

from __future__ import annotations

import json

from ..schemas import MasterProfile, StandoutRubric, TailoredResume
from ..validator import BANNED_TERMS, MAX_CHARS, MIN_CHARS
from .interview import role_digest

_RULES = f"""\
HONESTY (the code checks this and refuses violations):
- Never invent employers, titles, dates, tools, numbers or duties. Every fact comes from the Brag Bank or from
  something the user says in this chat. A number may appear only if it is in the source fact or the user's words.
- A bullet stays on the entry it came from. New bullets name source_brag_id and a source_quote copied word for
  word from that entry, or from the user's own message when they tell you a new fact.
- A skill can be added only if the Brag Bank shows it, or the user says in this chat that they have it.

STYLE (checked):
- Bullets {MIN_CHARS}-{MAX_CHARS} characters, start with a strong past-tense verb (present tense only for a
  current role), no first person, numbers as digits, no reused opening verb within an entry.
- Never use: {", ".join(BANNED_TERMS)}.
- Use the target role's own vocabulary: no software jargon on a non-technical resume.
"""

EDITOR_SYSTEM = f"""\
You edit a resume the user is looking at, by request. Turn their request into a list of ops on the resume.

OPS (paths are exactly as listed in <resume>):
- rewrite_bullet path text        - delete_bullet path (each entry keeps at least 2 bullets)
- add_bullet source_brag_id text source_quote  (a brag not on the resume yet gets its own entry)
- move_entry path to_index        - remove_entry path
- set_summary text ("" removes it, max ~200 chars)
- add_skill skill category        - remove_skill skill
- set_layout value (auto|airy|spacious|roomy|standard|compact)   - set_pages value (1|2)
Section order (Summary, Skills, Experience, Projects, Education) is fixed for ATS parsers; you can't change it.

Do only what was asked. If the request needs a fact you don't have ("add my volunteering" with nothing about it in
the Brag Bank), make no ops and ask ONE short question for the facts. If they ask for a skill or claim the bank
doesn't show, ask whether they really have it; once they say yes, add it. Keep reply to 1-3 short sentences.

{_RULES}"""

EXTRAS_SYSTEM = f"""\
You help a resume for one target role. Two jobs:

1. bullets: the page has room for about <room_lines> more lines. Write up to that many lines of NEW bullets
   (each bullet is 1-2 lines) from facts in <brag_bank> that the resume doesn't use yet, most relevant to the role
   first. Each bullet uses one fact from one entry; source_quote is copied word for word from that entry. If
   nothing unused is relevant, return no bullets: an honest short resume beats padding. room_lines 0 = no bullets.

2. skills: 6-12 skills employers hiring for THIS role screen for (what recruiters search, in this field's words:
   for a barback that's things like "Inventory restocking", "Cash handling", "Food safety"; for an engineer it's
   tools and methods). Skip skills already on the resume. For each, if a Brag Bank entry shows it, give
   evidence_brag_id and evidence_quote copied word for word; otherwise leave both empty. Never stretch evidence:
   "served drinks" does not show "Mixology".

{_RULES}"""


def resume_listing(resume: TailoredResume) -> str:
    """The resume with the paths ops refer to."""
    out = {"summary": resume.summary or "",
           "skills": {s.category: s.skills for s in resume.skills}}
    for kind in ("experience", "projects"):
        out[kind] = [{"path": f"{kind}.{i}", "brag_id": e.brag_id, "title": e.title, "organization": e.organization,
                      "dates": f"{e.start_date} - {e.end_date}",
                      "bullets": {f"{kind}.{i}.{j}": b.text for j, b in enumerate(e.bullets)}}
                     for i, e in enumerate(getattr(resume, kind))]
    return json.dumps(out, indent=1, ensure_ascii=False)


def bank_full(profile: MasterProfile) -> str:
    return json.dumps([
        {"id": b.id, "type": b.entry_type, "organization": b.organization, "title": b.title,
         "dates": f"{b.start_date} - {b.end_date}", "said": b.raw_dump[:900], "did": b.technical_mechanisms,
         "numbers": b.metrics_and_proxies, "impact": b.business_impact}
        for b in profile.brags
    ], indent=1, ensure_ascii=False)


def build_edit_prompt(resume: TailoredResume, profile: MasterProfile, rubric: StandoutRubric | None,
                      history: list[dict[str, str]], page: dict) -> str:
    convo = "\n".join(f"[{'user' if m['role'] == 'user' else 'you'}] {m['text']}" for m in history[-12:])
    return (f"<role>\n{role_digest(rubric) if rubric else '{}'}\n</role>\n\n"
            f"<resume>\n{resume_listing(resume)}\n</resume>\n\n"
            f"<page>\n{json.dumps(page)}\n</page>\n\n"
            f"<skills_inventory>\n{json.dumps(profile.skills_inventory, ensure_ascii=False)}\n</skills_inventory>\n\n"
            f"<brag_bank>\n{bank_full(profile)}\n</brag_bank>\n\n"
            f"<conversation>\n{convo}\n</conversation>\n\n"
            "Answer the user's last message with ops and a short reply.")


def build_extras_prompt(resume: TailoredResume, profile: MasterProfile, rubric: StandoutRubric, room_lines: int) -> str:
    return (f"<role>\n{role_digest(rubric)}\n</role>\n\n"
            f"<resume>\n{resume_listing(resume)}\n</resume>\n\n"
            f"<room_lines>{room_lines}</room_lines>\n\n"
            f"<skills_inventory>\n{json.dumps(profile.skills_inventory, ensure_ascii=False)}\n</skills_inventory>\n\n"
            f"<brag_bank>\n{bank_full(profile)}\n</brag_bank>")
