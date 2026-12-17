"""Generates interview_cheat_sheet.md: every bullet → raw fact → how to defend it."""

from __future__ import annotations

from pathlib import Path

from .schemas import MasterProfile, StandoutRubric, TailoredResume
from .storage import atomic_write_text


def render_cheat_sheet(resume: TailoredResume, profile: MasterProfile, rubric: StandoutRubric | None = None) -> str:
    stretch = sum(b.is_stretch for _, b in resume.all_bullets())
    lines = [
        f"# Interview Cheat Sheet — {rubric.target_role if rubric else resume.target_slug}",
        "",
        f"Hype level **{resume.hype_level}/5** · {len(resume.all_bullets())} bullets · **{stretch} [STRETCH]**",
        "",
        "Every claim below maps to a real Brag Bank entry. Rehearse the [STRETCH] ones out loud first:",
        "an interviewer will push on exactly those numbers.",
        "",
    ]
    if rubric:
        lines += ["## What this role screens for", ""]
        lines += [f"- {s}" for s in rubric.top_5_percent_signals]
        lines += ["", f"**Framing angle:** {rubric.preferred_framing_angle}", ""]

    for kind, sections in (("Experience", resume.experience), ("Projects", resume.projects)):
        if not sections:
            continue
        lines += [f"## {kind}", ""]
        for sec in sections:
            lines += [f"### {sec.title} — {sec.organization} ({sec.start_date} – {sec.end_date})", ""]
            for i, b in enumerate(sec.bullets, 1):
                brag = profile.brag(b.source_brag_id)
                tag = " **[STRETCH]**" if b.is_stretch else ""
                lines.append(f"**{i}.{tag}** {b.text}")
                lines.append("")
                lines.append(f"- **Raw fact:** {b.source_quote}  _(source: `{b.source_brag_id}`)_")
                if b.is_stretch and b.stretch_reason:
                    lines.append(f"- **Why it's a stretch:** {b.stretch_reason}")
                lines.append(f"- **Defense:** {b.interview_defense or '_(add one before interviewing)_'}")
                if brag:
                    if brag.context_problem:
                        lines.append(f"- **Context:** {brag.context_problem}")
                    if brag.technical_mechanisms:
                        lines.append(f"- **Mechanisms:** {'; '.join(brag.technical_mechanisms)}")
                    for note in brag.defensibility_notes:
                        lines.append(f"- **Talking point:** {note}")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_cheat_sheet(resume: TailoredResume, profile: MasterProfile, rubric: StandoutRubric | None, path: Path) -> Path:
    atomic_write_text(Path(path), render_cheat_sheet(resume, profile, rubric))
    return Path(path)
