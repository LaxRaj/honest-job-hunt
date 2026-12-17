"""Change a built resume by asking, fill leftover room, and scout the skills a role screens for.

The model only proposes ops. ``apply_ops`` enforces honesty in code before anything lands:
- a new or rewritten bullet may only use numbers found in its source fact or in what the user said in the chat;
- a new bullet's source_quote must be found word for word in its Brag Bank entry or in the user's own message;
- a skill is added only if the Brag Bank shows it, a quoted entry backs it, or the user said they have it.
Anything that fails is refused with a reason the page shows, and the rest still applies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..prompts.editor import EDITOR_SYSTEM, EXTRAS_SYSTEM, build_edit_prompt, build_extras_prompt
from ..render.layout import PRESETS
from ..schemas import (BragEntry, BulletDraft, EditOp, EditPlan, MasterProfile, ResumeExtras, SkillCategory,
                       StandoutRubric, TailoredResume, TailoredSectionEntry)
from ..validator import find_banned_terms
from .llm import ModelLike, run_structured

MIN_BULLETS = 2
MAX_SUMMARY = 300

# --------------------------------------------------------------------------- grounding helpers


def norm(s: str) -> str:
    s = (s or "").lower().replace("’", "'").replace("“", '"').replace("”", '"')
    s = re.sub(r"[^\w$%+#./' -]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def brag_text(b: BragEntry | None) -> str:
    if b is None:
        return ""
    return " \n ".join([b.organization, b.title, b.raw_dump, b.context_problem, b.business_impact, b.ownership_level,
                        *b.technical_mechanisms, *b.metrics_and_proxies])


def profile_text(p: MasterProfile) -> str:
    return " \n ".join([p.career_narrative, *(s for v in p.skills_inventory.values() for s in v),
                        *(f"{k} {' '.join(v)}" for k, v in p.skills_inventory.items()), *(brag_text(b) for b in p.brags)])


def numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text or "")}


def numbers_ok(text: str, corpus: str) -> list[str]:
    """Numbers in ``text`` that appear nowhere in ``corpus`` (empty list = fine)."""
    have = numbers(corpus)
    return sorted(n for n in numbers(text) if n not in have)


def quoted_in(quote: str, corpus: str) -> bool:
    q = norm(quote)
    return len(q) >= 8 and q in norm(corpus)


def mentions(term: str, corpus: str) -> bool:
    t = norm(term)
    return bool(t) and re.search(rf"(?<![\w]){re.escape(t)}(?![\w])", norm(corpus)) is not None


def bullet_problems(text: str) -> list[str]:
    from .build_agent import bullet_problems as bp

    return bp(text)


# --------------------------------------------------------------------------- applying ops


@dataclass
class Applied:
    applied: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    layout: str | None = None
    pages: int | None = None
    new_skills: list[tuple[str, str]] = field(default_factory=list)  # (category, skill) the user just said they have
    new_facts: list[tuple[str, str]] = field(default_factory=list)  # (brag_id, the user's words) to keep in the bank
    added_bullets: list[BulletDraft] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.applied)


def _target(resume: TailoredResume, path: str):
    """(kind, entry, bullet or None) for experience.I[.J] / projects.I[.J]; None when the path is wrong."""
    m = re.fullmatch(r"(experience|projects)\.(\d+)(?:\.(\d+))?", (path or "").strip())
    if not m:
        return None
    entries = getattr(resume, m.group(1))
    i = int(m.group(2))
    if i >= len(entries):
        return None
    e = entries[i]
    if m.group(3) is None:
        return m.group(1), e, None
    j = int(m.group(3))
    return (m.group(1), e, e.bullets[j]) if j < len(e.bullets) else None


def _where(e: TailoredSectionEntry) -> str:
    return f"{e.title} · {e.organization}" if e.organization else e.title


def _entry_for(resume: TailoredResume, brag: BragEntry) -> TailoredSectionEntry:
    for e in resume.sections():
        if e.brag_id == brag.id:
            return e
    for e in resume.sections():
        if norm(e.organization) == norm(brag.organization) and norm(e.title) == norm(brag.title):
            return e
    e = TailoredSectionEntry(brag_id=brag.id, organization=brag.organization, title=brag.title, location=brag.location,
                             start_date=brag.start_date, end_date=brag.end_date)
    (resume.projects if brag.entry_type == "project" else resume.experience).append(e)
    return e


def _skill_on(resume: TailoredResume, skill: str) -> bool:
    return any(norm(s) == norm(skill) for c in resume.skills for s in c.skills)


def add_skill(resume: TailoredResume, skill: str, category: str) -> None:
    category = (category or "Skills").strip()[:40]
    for c in resume.skills:
        if norm(c.category) == norm(category):
            c.skills.append(skill)
            return
    resume.skills.append(SkillCategory(category=category, skills=[skill]))


def remove_skill(resume: TailoredResume, skill: str) -> bool:
    hit = False
    for c in resume.skills:
        keep = [s for s in c.skills if norm(s) != norm(skill)]
        hit |= len(keep) != len(c.skills)
        c.skills = keep
    resume.skills = [c for c in resume.skills if c.skills]
    return hit


def apply_ops(resume: TailoredResume, profile: MasterProfile, ops: list[EditOp], said: list[str]) -> Applied:
    """Apply ops in order (mutates ``resume``). ``said`` = the user's own chat messages, which count as facts."""
    res = Applied()
    said_text = " \n ".join(said)
    # resolve every path against the resume as the model saw it, before anything moves
    targets = [_target(resume, op.path) if op.path else None for op in ops]

    for op, tgt in zip(ops, targets):
        kind = op.op
        if kind in ("rewrite_bullet", "delete_bullet", "move_entry", "remove_entry"):
            if tgt is None or (kind.endswith("bullet") and tgt[2] is None) or (kind.endswith("entry") and tgt[2] is not None):
                res.refused.append(f"{kind.replace('_', ' ')}: no such item '{op.path}'")
                continue
            sec_kind, entry, bullet = tgt
            entries = getattr(resume, sec_kind)
            if not any(x is entry for x in entries) or (bullet is not None and not any(x is bullet for x in entry.bullets)):
                res.refused.append(f"{kind.replace('_', ' ')}: '{op.path}' was already removed")
                continue

        if kind == "rewrite_bullet":
            text = re.sub(r"\s+", " ", op.text).strip()
            probs = bullet_problems(text)
            extra = numbers_ok(text, " ".join([bullet.text, bullet.source_quote, brag_text(profile.brag(bullet.source_brag_id)), said_text]))
            if probs or extra:
                res.refused.append(f"rewrite under {_where(entry)}: " + "; ".join(
                    probs + ([f"number(s) {', '.join(extra)} aren't in your facts"] if extra else [])))
                continue
            bullet.text = text
            res.applied.append(f"rewrote a bullet under {_where(entry)}")
        elif kind == "delete_bullet":
            if len(entry.bullets) <= MIN_BULLETS:
                res.refused.append(f"{_where(entry)} keeps at least {MIN_BULLETS} bullets (remove the whole entry instead?)")
                continue
            entry.bullets = [b for b in entry.bullets if b is not bullet]
            res.applied.append(f"deleted a bullet under {_where(entry)}")
        elif kind == "move_entry":
            rest = [x for x in entries if x is not entry]
            rest.insert(max(0, min(op.to_index, len(rest))), entry)
            entries[:] = rest
            res.applied.append(f"moved {_where(entry)} to position {rest.index(entry) + 1}")
        elif kind == "remove_entry":
            entries[:] = [x for x in entries if x is not entry]
            res.applied.append(f"removed {_where(entry)}")
        elif kind == "add_bullet":
            brag = profile.brag(op.source_brag_id)
            text = re.sub(r"\s+", " ", op.text).strip()
            if brag is None:
                res.refused.append(f"add bullet: '{op.source_brag_id}' isn't in your Brag Bank")
                continue
            src = brag_text(brag)
            from_user = not quoted_in(op.source_quote, src)
            if from_user and not quoted_in(op.source_quote, said_text):
                res.refused.append(f"add bullet under {brag.title}: its source isn't in your Brag Bank or your messages")
                continue
            probs = bullet_problems(text)
            extra = numbers_ok(text, src + " \n " + said_text)
            if probs or extra:
                res.refused.append(f"add bullet under {brag.title}: " + "; ".join(
                    probs + ([f"number(s) {', '.join(extra)} aren't in your facts"] if extra else [])))
                continue
            if any(norm(b.text) == norm(text) for _, b in resume.all_bullets()):
                continue
            entry = _entry_for(resume, brag)
            b = BulletDraft(text=text, source_brag_id=brag.id, source_quote=op.source_quote.strip()[:300], priority_score=5)
            entry.bullets.append(b)
            res.added_bullets.append(b)
            if from_user:
                msg = next((m for m in said if quoted_in(op.source_quote, m)), op.source_quote)
                res.new_facts.append((brag.id, msg))
            res.applied.append(f"added a bullet under {_where(entry)}")
        elif kind == "set_summary":
            text = re.sub(r"\s+", " ", op.text).strip()
            if not text:
                resume.summary = None
                res.applied.append("removed the summary")
                continue
            banned = find_banned_terms(text)
            extra = numbers_ok(text, profile_text(profile) + " \n " + said_text)
            if banned or extra or len(text) > MAX_SUMMARY:
                why = ([f"banned term(s) {', '.join(banned)}"] if banned else []) + \
                      ([f"number(s) {', '.join(extra)} aren't in your facts"] if extra else []) + \
                      ([f"{len(text)} chars (max {MAX_SUMMARY})"] if len(text) > MAX_SUMMARY else [])
                res.refused.append("summary: " + "; ".join(why))
                continue
            resume.summary = text
            res.applied.append("rewrote the summary")
        elif kind == "add_skill":
            skill = re.sub(r"\s+", " ", op.skill).strip()[:60]
            if not skill:
                continue
            if _skill_on(resume, skill):
                res.applied.append(f"'{skill}' is already listed")
                continue
            brag = profile.brag(op.source_brag_id) if op.source_brag_id else None
            backed = mentions(skill, profile_text(profile)) or (brag is not None and quoted_in(op.source_quote, brag_text(brag)))
            if not backed and not mentions(skill, said_text):
                res.refused.append(f"'{skill}': nothing you've told me shows it. Say you have it and I'll add it")
                continue
            add_skill(resume, skill, op.category)
            if not backed:
                res.new_skills.append(((op.category or "Skills").strip()[:40], skill))
            res.applied.append(f"added skill '{skill}'")
        elif kind == "remove_skill":
            if remove_skill(resume, op.skill):
                res.applied.append(f"removed skill '{op.skill}'")
            else:
                res.refused.append(f"'{op.skill}' isn't on the resume")
        elif kind == "set_layout":
            v = op.value.strip().lower()
            if v in PRESETS or v == "auto":
                res.layout = v
                res.applied.append(f"layout: {v}")
            else:
                res.refused.append(f"unknown layout '{op.value}'")
        elif kind == "set_pages":
            if op.value.strip() in ("1", "2"):
                res.pages = int(op.value.strip())
                res.applied.append(f"page target: {res.pages}")
            else:
                res.refused.append("page target must be 1 or 2")
    return res


# --------------------------------------------------------------------------- model calls


def plan_edit(resume: TailoredResume, profile: MasterProfile, rubric: StandoutRubric | None,
              history: list[dict[str, str]], page: dict, model: ModelLike) -> EditPlan:
    return run_structured(EditPlan, EDITOR_SYSTEM, build_edit_prompt(resume, profile, rubric, history, page), model,
                          effort="low")


def scout_extras(resume: TailoredResume, profile: MasterProfile, rubric: StandoutRubric, room_lines: int,
                 model: ModelLike) -> tuple[list[EditOp], list[dict[str, Any]]]:
    """(add_bullet ops for leftover room, skill suggestions). Suggestions carry status 'backed' (an entry shows it:
    safe to add) or 'ask' (employers look for it; only the user can say they have it)."""
    ex = run_structured(ResumeExtras, EXTRAS_SYSTEM, build_extras_prompt(resume, profile, rubric, room_lines), model,
                        effort="low")
    ops = [EditOp(op="add_bullet", source_brag_id=b.source_brag_id, text=b.text, source_quote=b.source_quote)
           for b in (ex.bullets if room_lines > 0 else [])]
    out, seen = [], set()
    ptext = profile_text(profile)
    for s in ex.skills:
        skill = re.sub(r"\s+", " ", s.skill).strip()[:60]
        if not skill or norm(skill) in seen or _skill_on(resume, skill):
            continue
        seen.add(norm(skill))
        brag = profile.brag(s.evidence_brag_id) if s.evidence_brag_id else None
        backed = mentions(skill, ptext) or (brag is not None and quoted_in(s.evidence_quote, brag_text(brag)))
        out.append({"skill": skill, "category": (s.category or "Skills").strip()[:40], "why": s.why.strip()[:200],
                    "status": "backed" if backed else "ask",
                    "evidence": s.evidence_quote.strip()[:200] if backed and brag else "",
                    "evidence_brag_id": brag.id if backed and brag else ""})
    return ops, out
