"""One tailored, validated resume per job, reusing the single-target pipeline.

No human reviews bulk builds, so [STRETCH] bullets are toned down once; if still a stretch (or the
rewrite fails) they are dropped. Only bullets that are both validated and non-stretch ship.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..agents.build_agent import BuildResult, bullet_problems, rewrite_bullet, run_build
from ..agents.llm import ModelLike
from ..agents.target_agent import build_rubric
from ..schemas import MasterProfile, StandoutRubric, TailoredResume, slugify
from ..storage import save_rubric
from .schemas import JobPosting


def job_dir(applications_dir: Path, job: JobPosting) -> Path:
    return applications_dir / f"{slugify(job.company_name, 4)}_{slugify(job.title, 6)}_{slugify(job.job_id, 1)[:10]}"


@dataclass
class TailorResult:
    out_dir: Path
    build: BuildResult
    stretch_toned: int
    stretch_dropped: int

    @property
    def resume_pdf(self) -> Path:
        return Path(self.build.fit.output.pdf)


@dataclass
class ReusedResume:
    """A lower-fit job reuses the best resume already tailored for its track: zero model calls."""

    out_dir: Path
    reused_from: Path
    stretch_toned: int = 0
    stretch_dropped: int = 0

    @property
    def resume_pdf(self) -> Path:
        return self.out_dir / "resume.pdf"


REUSE_FILES = ("resume.pdf", "resume.docx", "tailored.json", "interview_cheat_sheet.md")


def reuse_resume(base_dir: Path, job: JobPosting, applications_dir: Path) -> ReusedResume:
    import shutil

    out = job_dir(applications_dir, job)
    out.mkdir(parents=True, exist_ok=True)
    for name in REUSE_FILES:
        if (base_dir / name).exists():
            shutil.copy2(base_dir / name, out / name)
    (out / "job.json").write_text(job.model_dump_json(indent=1))
    (out / "reused_from.txt").write_text(str(base_dir) + "\n")
    return ReusedResume(out, base_dir)


def is_full_tailoring(build_dir: Path) -> bool:
    return (build_dir / "resume.pdf").exists() and not (build_dir / "reused_from.txt").exists()


def auto_defend(profile: MasterProfile, rubric: StandoutRubric, model: ModelLike, hype: int):
    """Unattended Defensibility Gate. Returns (review_fn, stats dict)."""
    stats = {"toned": 0, "dropped": 0}

    def review(resume: TailoredResume) -> TailoredResume:
        for sec in resume.experience + resume.projects:
            for b in list(sec.bullets):
                if not b.is_stretch:
                    continue
                try:
                    nb = rewrite_bullet(b, profile, rubric, model, hype - 1, "tone down: make every claim directly defensible",
                                        effort="low")
                except Exception:
                    nb = None
                if nb and not nb.is_stretch and not bullet_problems(nb.text):
                    sec.bullets[sec.bullets.index(b)] = nb
                    stats["toned"] += 1
                else:
                    sec.bullets.remove(b)
                    stats["dropped"] += 1
        resume.experience = [s for s in resume.experience if s.bullets]
        resume.projects = [s for s in resume.projects if s.bullets]
        return resume

    return review, stats


def tailor_for_job(
    profile: MasterProfile,
    job: JobPosting,
    model: ModelLike,
    applications_dir: Path,
    hype: int = 3,
    light_model: ModelLike | None = None,
) -> TailorResult:
    """Cost profile for bulk use: role analysis on the light model (low effort), the resume itself on the main
    model at medium effort with the Brag Bank cached, page-fit shortening on the light model."""
    out = job_dir(applications_dir, job)
    out.mkdir(parents=True, exist_ok=True)
    target = build_rubric(job.title, light_model or model, jd=job.description_text, company=job.company_name,
                          offline=True, effort="low")
    save_rubric(out / "rubric.yaml", target.rubric)
    (out / "job.json").write_text(job.model_dump_json(indent=1))
    review, stats = auto_defend(profile, target.rubric, model, hype)
    res = run_build(profile, target.rubric, model, out, hype=hype, target_pages=1, review=review,
                    effort="medium", light_model=light_model)
    return TailorResult(out, res, stats["toned"], stats["dropped"])
