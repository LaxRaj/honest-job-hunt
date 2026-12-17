"""Pydantic v2 data contracts. Every LLM call returns one of these typed models."""

from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

def slugify(text: str, max_words: int = 8) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())[:max_words]
    return "-".join(words) or "entry"


def unique_slug(base: str, existing: set[str]) -> str:
    slug, n = base, 2
    while slug in existing:
        slug, n = f"{base}-{n}", n + 1
    return slug


SIGNAL_SLOTS: tuple[str, ...] = ("problem", "mechanisms", "metrics_or_proxy", "impact", "ownership")


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore", validate_assignment=True)


# --------------------------------------------------------------------------- metadata


class ContactInfo(_Base):
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    location: Optional[str] = None
    links: dict[str, str] = Field(default_factory=dict, description="label -> URL, e.g. github -> https://github.com/me")


class EducationEntry(_Base):
    institution: str
    degree: str
    field_of_study: Optional[str] = None
    location: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    gpa: Optional[str] = None
    details: list[str] = Field(default_factory=list, description="Honors, relevant coursework, etc.")


class SkillCategory(_Base):
    category: str
    skills: list[str]


# --------------------------------------------------------------------------- brag bank


class BragEntry(_Base):
    id: str = Field(description="Stable slug, e.g. acme-checkout-2025")
    entry_type: Literal["experience", "project", "leadership", "other"] = "experience"
    organization: str
    title: str
    location: Optional[str] = None
    start_date: str = ""
    end_date: str = "Present"
    raw_dump: str = Field("", description="User's original description, preserved verbatim")
    context_problem: str = ""
    technical_mechanisms: list[str] = Field(default_factory=list)
    metrics_and_proxies: list[str] = Field(default_factory=list)
    business_impact: str = ""
    ownership_level: str = ""
    defensibility_notes: list[str] = Field(default_factory=list)
    signal_completeness: dict[str, bool] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", v):
            raise ValueError(f"id must be a lowercase slug (a-z, 0-9, -): {v!r}")
        return v

    @property
    def is_current(self) -> bool:
        return self.end_date.strip().lower() in {"present", "current", "now", ""}

    def compute_signal_completeness(self) -> dict[str, bool]:
        return {
            "problem": bool(self.context_problem.strip()),
            "mechanisms": bool(self.technical_mechanisms),
            "metrics_or_proxy": bool(self.metrics_and_proxies),
            "impact": bool(self.business_impact.strip()),
            "ownership": bool(self.ownership_level.strip()),
        }

    def refresh_completeness(self) -> "BragEntry":
        self.signal_completeness = self.compute_signal_completeness()
        return self

    @property
    def missing_slots(self) -> list[str]:
        comp = self.compute_signal_completeness()
        return [s for s in SIGNAL_SLOTS if not comp[s]]


class MasterProfile(_Base):
    contact: ContactInfo
    career_narrative: str = ""
    skills_inventory: dict[str, list[str]] = Field(default_factory=dict)
    education: list[EducationEntry] = Field(default_factory=list)
    brags: list[BragEntry] = Field(default_factory=list)

    def brag(self, brag_id: str) -> BragEntry | None:
        return next((b for b in self.brags if b.id == brag_id), None)

    @property
    def brag_ids(self) -> set[str]:
        return {b.id for b in self.brags}


# --------------------------------------------------------------------------- targeting


class StandoutRubric(_Base):
    slug: str
    target_role: str
    company_or_tier: Optional[str] = None
    raw_jd: Optional[str] = None
    top_problems_to_solve: list[str] = Field(default_factory=list, description="3-5 core problems this hire fixes")
    top_5_percent_signals: list[str] = Field(default_factory=list)
    must_have_keywords: list[str] = Field(default_factory=list, description="Exact JD phrasing")
    preferred_framing_angle: str = ""
    weak_framing_red_flags: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- tailored output


class BulletDraft(_Base):
    text: str
    source_brag_id: str = Field(description="MUST match a real BragEntry.id")
    source_quote: str = Field(description="Short excerpt of the underlying real fact")
    priority_score: int = Field(5, ge=1, le=10)
    is_stretch: bool = False
    stretch_reason: Optional[str] = None
    interview_defense: str = ""


class TailoredSectionEntry(_Base):
    brag_id: Optional[str] = Field(None, description="BragEntry this section is built from")
    organization: str
    title: str
    location: Optional[str] = None
    start_date: str = ""
    end_date: str = ""
    bullets: list[BulletDraft] = Field(default_factory=list)

    @property
    def is_current(self) -> bool:
        return self.end_date.strip().lower() in {"present", "current", "now"}


class TailoredResume(_Base):
    target_slug: str
    hype_level: int = Field(4, ge=1, le=5)
    contact: ContactInfo
    summary: Optional[str] = None
    skills: list[SkillCategory] = Field(default_factory=list)
    experience: list[TailoredSectionEntry] = Field(default_factory=list)
    projects: list[TailoredSectionEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)

    def sections(self) -> list[TailoredSectionEntry]:
        return [*self.experience, *self.projects]

    def all_bullets(self) -> list[tuple[TailoredSectionEntry, BulletDraft]]:
        return [(s, b) for s in self.sections() for b in s.bullets]


# --------------------------------------------------------------------------- LLM helper outputs


class BragUpdate(_Base):
    """Partial update to a BragEntry extracted from one interview answer. Empty = no new info."""

    context_problem: Optional[str] = None
    technical_mechanisms: list[str] = Field(default_factory=list)
    metrics_and_proxies: list[str] = Field(default_factory=list)
    business_impact: Optional[str] = None
    ownership_level: Optional[str] = None
    defensibility_notes: list[str] = Field(default_factory=list)


class GrillTurn(_Base):
    """One interrogator step: fold the latest answer into the entry and pick the next question."""

    update: BragUpdate = Field(default_factory=BragUpdate)
    answer_was_vague: bool = False
    target_slot: Optional[Literal["problem", "mechanisms", "metrics_or_proxy", "impact", "ownership"]] = None
    next_question: Optional[str] = Field(None, description="ONE sharp question, or null when nothing high-leverage remains")
    done: bool = False


class IngestResult(_Base):
    contact: Optional[ContactInfo] = None
    career_narrative: str = ""
    skills_inventory: dict[str, list[str]] = Field(default_factory=dict)
    education: list[EducationEntry] = Field(default_factory=list)
    brags: list[BragEntry] = Field(default_factory=list)


class CoverageCheck(_Base):
    """How well the Brag Bank already proves one target role (Build tab, before writing)."""

    score: int = Field(0, ge=0, le=100, description="0-100: how strongly the Brag Bank, as written, proves this role")
    relevant_brag_ids: list[str] = Field(default_factory=list,
                                         description="Brag ids a hiring manager for THIS role would count, incl. transferable")
    relevant_skill_categories: list[str] = Field(default_factory=list,
                                                 description="Exact skills_inventory category names that fit this role")
    missing: list[str] = Field(default_factory=list, description="3-6 kinds of experience the role wants that the bank lacks")
    opening_question: str = Field("", description="First interview question, plain words, about the biggest gap")


class ProposedEntry(_Base):
    """One experience the user described in the interview, structured for the Brag Bank (user confirms first)."""

    entry_type: Literal["experience", "project", "leadership", "other"] = "experience"
    organization: str = Field(description="Where: employer, venue, family business, team, event. As the user said it")
    title: str = Field(description="The user's role there, as the user described it")
    start_date: str = Field("", description="YYYY-MM or YYYY if stated, else empty. Never guess")
    end_date: str = Field("", description="YYYY-MM, YYYY or Present if stated, else empty. Never guess")
    facts: list[str] = Field(default_factory=list, description="What the user said they did there, one fact each, "
                             "close to their words. Nothing the user didn't say")
    metrics: list[str] = Field(default_factory=list, description="Numbers the user stated (hours, covers, people, $)")
    from_messages: list[int] = Field(default_factory=list, description="1-based numbers of the user messages these facts come from")


class InterviewTurn(_Base):
    """One interviewer step: reply to the user, and the full current list of experiences heard so far."""

    reply: str = Field(description="Your next message: ONE short question, or a wrap-up when done")
    entries: list[ProposedEntry] = Field(default_factory=list, description="ALL experiences heard so far (full list, not a diff)")
    done: bool = False


class EditOp(_Base):
    """One change to a built resume, asked for in the Build tab's chat. Paths come from the resume listing."""

    op: Literal["rewrite_bullet", "delete_bullet", "add_bullet", "move_entry", "remove_entry", "set_summary",
                "add_skill", "remove_skill", "set_layout", "set_pages"]
    path: str = Field("", description="experience.I.J / projects.I.J for a bullet; experience.I / projects.I for an entry")
    text: str = Field("", description="New bullet or summary text (set_summary with empty text removes the summary)")
    source_brag_id: str = Field("", description="add_bullet: the Brag Bank entry the fact comes from")
    source_quote: str = Field("", description="add_bullet: verbatim words from that entry or from the user's message")
    skill: str = ""
    category: str = Field("", description="add_skill: skills category heading, e.g. 'Bar & Service'")
    to_index: int = Field(0, description="move_entry: new 0-based position within its section")
    value: str = Field("", description="set_layout: auto|airy|spacious|roomy|standard|compact; set_pages: 1|2")


class EditPlan(_Base):
    reply: str = Field(description="Short plain-words answer to the user: what you changed, or what you need from them")
    ops: list[EditOp] = Field(default_factory=list)


class NewBullet(_Base):
    source_brag_id: str
    text: str
    source_quote: str = Field(description="Verbatim excerpt of the Brag Bank entry this bullet is built on")
    priority_score: int = Field(5, ge=1, le=10)


class SuggestedSkill(_Base):
    skill: str = Field(description="Short skill name as a recruiter would search it, e.g. 'Cash handling'")
    category: str = Field(description="Skills heading it belongs under, in this role's vocabulary")
    why: str = Field("", description="One line: why employers hiring for this role look for it")
    evidence_brag_id: str = Field("", description="Brag Bank entry that shows it, if any")
    evidence_quote: str = Field("", description="Verbatim words from that entry that show it; empty if none")


class ResumeExtras(_Base):
    """More real material for a resume with room left, and the skills this kind of role screens for."""

    bullets: list[NewBullet] = Field(default_factory=list)
    skills: list[SuggestedSkill] = Field(default_factory=list)


class RewriteResult(_Base):
    text: str
    is_stretch: bool = False
    stretch_reason: Optional[str] = None
    interview_defense: str = ""


class ShortenResult(_Base):
    shortened: list[str] = Field(description="Shortened bullet texts, same order as given")


class DraftResume(_Base):
    """What the writer LLM returns. Contact, education, slug and hype are filled deterministically from the
    profile afterwards, so the model has no chance to alter credentials."""

    summary: Optional[str] = None
    skills: list[SkillCategory] = Field(default_factory=list)
    experience: list[TailoredSectionEntry] = Field(default_factory=list)
    projects: list[TailoredSectionEntry] = Field(default_factory=list)
