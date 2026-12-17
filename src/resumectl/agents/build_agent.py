"""Selection, hype rewriting, validation-retry loop, compression passes, and the full build pipeline."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..prompts.writer import (
    writer_instructions,
    REWRITE_SYSTEM,
    SHORTEN_SYSTEM,
    WRITER_SYSTEM,
    build_retry_prompt,
    build_rewrite_prompt,
    build_shorten_prompt,
    build_writer_prompt,
)
from ..schemas import (
    BulletDraft,
    DraftResume,
    MasterProfile,
    RewriteResult,
    ShortenResult,
    StandoutRubric,
    TailoredResume,
    TailoredSectionEntry,
)
from ..validator import (
    MAX_CHARS,
    MIN_CHARS,
    Issue,
    ValidationFailed,
    find_banned_terms,
    format_issues_for_llm,
    validate_resume,
)
from .llm import ModelLike, run_structured

MAX_ATTEMPTS = 3
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# --------------------------------------------------------------------------- deterministic grounding


def pretty_date(d: str | None) -> str:
    d = (d or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", d)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{_MONTHS[int(m.group(2)) - 1]} {m.group(1)}"
    if d.lower() in {"present", "current", "now"}:
        return "Present"
    return d


def _sort_key(sec: TailoredSectionEntry, profile: MasterProfile) -> tuple:
    b = profile.brag(sec.brag_id or "")
    end = "9999-99" if (b is None or b.is_current) else b.end_date
    return (end, b.start_date if b else "")


def ground_sections(sections: list[TailoredSectionEntry], profile: MasterProfile) -> list[TailoredSectionEntry]:
    """Overwrite org/title/dates/location from the Brag Bank so the model cannot alter credentials."""
    out = []
    for sec in sections:
        if not sec.bullets:
            continue
        brag = profile.brag(sec.brag_id or "") or profile.brag(sec.bullets[0].source_brag_id)
        if brag is not None:
            sec.brag_id = brag.id
            sec.organization, sec.title, sec.location = brag.organization, brag.title, brag.location
            sec.start_date, sec.end_date = pretty_date(brag.start_date), pretty_date(brag.end_date)
        out.append(sec)
    return out


def ground_skills(draft: DraftResume, profile: MasterProfile) -> list[str]:
    """Drop skills that appear nowhere in the profile. Returns dropped skills."""
    corpus = " ".join(
        [s for skills in profile.skills_inventory.values() for s in skills]
        + [" ".join(b.technical_mechanisms) + " " + b.raw_dump for b in profile.brags]
    ).lower()
    dropped = []
    for cat in draft.skills:
        keep = []
        for s in cat.skills:
            (keep if s.strip().lower() in corpus else dropped).append(s)
        cat.skills = keep
    draft.skills = [c for c in draft.skills if c.skills]
    return dropped


def assemble(draft: DraftResume, profile: MasterProfile, rubric: StandoutRubric, hype: int) -> tuple[TailoredResume, list[str]]:
    dropped_skills = ground_skills(draft, profile)
    experience = sorted(ground_sections(draft.experience, profile), key=lambda s: _sort_key(s, profile), reverse=True)
    resume = TailoredResume(
        target_slug=rubric.slug,
        hype_level=hype,
        contact=profile.contact.model_copy(deep=True),
        summary=(draft.summary or None),
        skills=draft.skills,
        experience=experience,
        projects=ground_sections(draft.projects, profile),
        education=[e.model_copy(deep=True, update={"start_date": pretty_date(e.start_date) or None,
                                                   "end_date": pretty_date(e.end_date) or None})
                   for e in profile.education],
    )
    notes = [f"dropped ungrounded skill: {s}" for s in dropped_skills]
    return resume, notes


# --------------------------------------------------------------------------- generation with retry


@dataclass
class GenerationResult:
    resume: TailoredResume
    attempts: int
    history: list[list[Issue]] = field(default_factory=list)  # issues per failed attempt
    notes: list[str] = field(default_factory=list)


def generate_resume(
    profile: MasterProfile,
    rubric: StandoutRubric,
    model: ModelLike,
    hype: int = 4,
    target_pages: int = 1,
    max_attempts: int = MAX_ATTEMPTS,
    on_attempt: Callable[[int, list[Issue]], None] | None = None,
    effort: str | None = None,
) -> GenerationResult:
    """Draft → assemble/ground → deterministic validation → targeted retry (max 3). Raises ValidationFailed."""
    instructions = writer_instructions(profile)
    base = build_writer_prompt(profile, rubric, hype, target_pages)
    prompt = base
    history: list[list[Issue]] = []
    for attempt in range(1, max_attempts + 1):
        draft = run_structured(DraftResume, instructions, prompt, model, effort=effort, cache=True)
        resume, notes = assemble(draft, profile, rubric, hype)
        issues = validate_resume(resume, profile)
        if not resume.sections():
            issues.append(Issue("empty", "draft contains no experience or project bullets", "resume"))
        if on_attempt:
            on_attempt(attempt, issues)
        if not issues:
            return GenerationResult(resume, attempt, history, notes)
        history.append(issues)
        prompt = build_retry_prompt(base, draft.model_dump_json(indent=1), format_issues_for_llm(issues))
    raise ValidationFailed(history[-1], max_attempts)


# --------------------------------------------------------------------------- single-bullet passes


def bullet_problems(text: str) -> list[str]:
    probs = [f"banned term '{t}'" for t in find_banned_terms(text)]
    if not MIN_CHARS <= len(text) <= MAX_CHARS:
        probs.append(f"{len(text)} chars (must be {MIN_CHARS}-{MAX_CHARS})")
    return probs


def rewrite_bullet(
    bullet: BulletDraft,
    profile: MasterProfile,
    rubric: StandoutRubric,
    model: ModelLike,
    hype: int,
    direction: str,
    effort: str | None = None,
) -> BulletDraft:
    """Return a NEW BulletDraft at `hype` (provenance preserved). Retries up to 3x on slop/length."""
    hype = max(1, min(5, hype))
    brag = profile.brag(bullet.source_brag_id)
    brag_json = brag.model_dump_json(indent=1) if brag else "{}"
    prompt = build_rewrite_prompt(bullet, brag_json, rubric, hype, direction)
    probs: list[str] = []
    for _ in range(MAX_ATTEMPTS):
        res = run_structured(RewriteResult, REWRITE_SYSTEM, prompt, model, effort=effort)
        probs = bullet_problems(res.text)
        if not probs:
            return bullet.model_copy(update={
                "text": res.text.strip(),
                "is_stretch": res.is_stretch,
                "stretch_reason": res.stretch_reason,
                "interview_defense": res.interview_defense or bullet.interview_defense,
            })
        prompt += f"\n\nYour last attempt '{res.text}' failed: {'; '.join(probs)}. Fix it."
    raise ValidationFailed([Issue("rewrite", p, "bullet", bullet.text) for p in probs], MAX_ATTEMPTS)


def make_shortener(model: ModelLike, effort: str | None = None) -> Callable[[list[BulletDraft]], list[str]]:
    """Page-fit pass-1 callback. Rejected (unsafe) shortenings fall back to the original text."""

    def shorten(bullets: list[BulletDraft]) -> list[str]:
        res = run_structured(ShortenResult, SHORTEN_SYSTEM, build_shorten_prompt(bullets), model, effort=effort)
        out = []
        for b, new in zip(bullets, res.shortened + [""] * len(bullets)):
            new = (new or "").strip()
            out.append(new if new and not bullet_problems(new) else b.text)
        return out

    return shorten


# --------------------------------------------------------------------------- pipeline


ReviewFn = Callable[[TailoredResume], TailoredResume]


@dataclass
class BuildResult:
    out_dir: Path
    resume: TailoredResume
    generation: GenerationResult
    fit: object  # FitReport
    audit: object  # AuditReport
    docx_issues: list[str]
    cheat_sheet: Path
    tailored_json: Path
    post_review_issues: list[Issue] = field(default_factory=list)


def default_out_dir(builds_dir: Path, slug: str) -> Path:
    return builds_dir / f"{slug}_{datetime.now().strftime('%Y%m%d_%H%M')}"


def run_build(
    profile: MasterProfile,
    rubric: StandoutRubric,
    model: ModelLike,
    out_dir: Path,
    hype: int = 4,
    target_pages: int = 1,
    review: ReviewFn | None = None,
    on_attempt: Callable[[int, list[Issue]], None] | None = None,
    effort: str | None = None,
    light_model: ModelLike | None = None,
) -> BuildResult:
    """effort / light_model are cost controls for bulk builds: writer effort, and a cheaper model for page-fit shortening."""
    from ..cheat_sheet import write_cheat_sheet
    from ..render.page_fit import ats_audit, docx_audit, fit_to_pages
    from ..storage import save_tailored

    gen = generate_resume(profile, rubric, model, hype, target_pages, on_attempt=on_attempt, effort=effort)
    resume = gen.resume
    if review is not None:
        resume = review(resume)
    post_issues = validate_resume(resume, profile)
    if any(i.code == "provenance" for i in post_issues):  # never ship ungrounded bullets
        raise ValidationFailed([i for i in post_issues if i.code == "provenance"], gen.attempts)

    out_dir = Path(out_dir)
    tailored_path = out_dir / "tailored.json"
    fit = fit_to_pages(
        resume, out_dir, target_pages, shorten_fn=make_shortener(light_model or model, effort="low" if light_model else None),
        on_render=lambda r: save_tailored(tailored_path, r),  # json always matches the rendered docs
    )
    audit = ats_audit(
        fit.output.pdf, rubric, target_pages=target_pages, expected_name=resume.contact.name,
        contact_markers=[m for m in (resume.contact.email, resume.contact.phone) if m],
    )
    cheat = write_cheat_sheet(resume, profile, rubric, out_dir / "interview_cheat_sheet.md")
    return BuildResult(out_dir, resume, gen, fit, audit, docx_audit(fit.output.docx), cheat, tailored_path, post_issues)
