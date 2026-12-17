"""`hunt`: discover → fetch → filter → score → (pre-check form → tailor → apply), with caps and pacing.

Ordering keeps cost down: free filters before LLM scoring, and for Greenhouse/Ashby the form is read and
answered *before* tailoring, so jobs that would block on an unanswered question never cost a resume build.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..agents.llm import ModelLike, job_tagged
from ..config import Settings
from ..schemas import MasterProfile
from .answers import AnswerSheet, answer_form, record_unanswered
from .schemas import AnswerBank, FormField, Preferences
from .store import JobRow, JobStore
from .tailor import tailor_for_job

RESUME_PLACEHOLDER = "__TAILORED_RESUME__"

Log = Callable[[str], None]


@dataclass
class HuntLimits:
    max_apply: int = 25
    submit: bool = True
    score_limit: Optional[int] = 2000
    pace: tuple[float, float] = (20.0, 60.0)
    headless: bool = False
    max_examined: Optional[int] = None  # jobs looked at per run (each form check costs an LLM call); default 4x max_apply

    @property
    def examine_cap(self) -> int:
        return self.max_examined if self.max_examined is not None else max(10, self.max_apply * 4)


@dataclass
class HuntReport:
    submitted: list[str] = field(default_factory=list)
    filled: list[str] = field(default_factory=list)
    manual: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def precheck(row: JobRow, profile: MasterProfile, bank: AnswerBank, model: ModelLike,
             match_cache: Path | None = None) -> tuple[list[FormField], AnswerSheet] | None:
    """Greenhouse/Ashby forms are public JSON: answer them before spending on a tailored resume."""
    from ..apply.forms import fetch_form

    if row.ats not in ("greenhouse", "ashby", "workable"):  # forms readable as JSON without a browser
        return None
    fields = fetch_form(row.posting())
    sheet = answer_form(fields, profile, bank, row.posting(), model, resume_pdf=Path(RESUME_PLACEHOLDER), match_cache=match_cache)
    return fields, sheet


def record_match(store: JobStore, key: str, build_dir: str, settings: Settings, profile: MasterProfile) -> None:
    """Keyword coverage of this job's resume (jobs/match.py). Free; never breaks a run."""
    from .match import compute_and_store

    try:
        compute_and_store(store, key, build_dir, settings.data_dir, profile)
    except Exception:
        pass


def writer_model_for(fit: int | None, premium_max_fit: int | None, model: ModelLike, light_model: ModelLike | None) -> ModelLike:
    """Main model for mid-fit jobs (where careful wording moves the needle most); light model above premium_max_fit."""
    if light_model is not None and premium_max_fit is not None and (fit or 0) > premium_max_fit:
        return light_model
    return model


@job_tagged("row")
def tailor_row(store: JobStore, row: JobRow, profile: MasterProfile, model: ModelLike, settings: Settings, hype: int, log: Log,
               light_model: ModelLike | None = None, premium_max_fit: int | None = None) -> JobRow | None:
    if model is None:  # ScaleDown-only mode: the track's base resume, no writing
        from .tailor import reuse_resume

        base = base_build_for(store, row.track, settings.builds_dir)
        if base is None:
            log(f"[yellow]ScaleDown-only mode: no base resume for '{row.track}' yet[/] (`resumectl market resume` builds one, with Claude)")
            return None
        r = reuse_resume(base, row.posting(), settings.applications_dir)
        store.set_status(row.key, "tailored", f"reused the {row.track or 'track'} resume (ScaleDown-only mode)", build_dir=str(r.out_dir))
        record_match(store, row.key, str(r.out_dir), settings, profile)
        return store.get(row.key)
    try:
        res = tailor_for_job(profile, row.posting(), writer_model_for(row.fit_score, premium_max_fit, model, light_model),
                             settings.applications_dir, hype=hype, light_model=light_model)
    except Exception as e:
        store.set_status(row.key, "failed", f"tailoring failed: {type(e).__name__}: {str(e)[:200]}")
        log(f"[red]✗ tailoring failed[/] {row.company_name} — {row.title}: {e}")
        return None
    note = f"toned {res.stretch_toned}, dropped {res.stretch_dropped} stretch bullet(s)" if (res.stretch_toned or res.stretch_dropped) else None
    store.set_status(row.key, "tailored", note, build_dir=str(res.out_dir))
    record_match(store, row.key, str(res.out_dir), settings, profile)
    if not res.build.audit.ok:
        log(f"[yellow]! ATS audit warnings for {row.company_name}[/]: {'; '.join(res.build.audit.errors)}")
    return store.get(row.key)


def caps_allow(store: JobStore, prefs: Preferences, row: JobRow) -> str | None:
    if store.submitted_today() >= prefs.daily_cap:
        return f"daily cap of {prefs.daily_cap} reached"
    if store.company_applications(row.company_name) >= prefs.max_per_company:
        return f"already applied to {prefs.max_per_company} role(s) at {row.company_name} in 30 days"
    return None


@dataclass
class Prepared:
    """Result of the per-job work that needs no browser: form pre-check + tailored resume."""

    kind: str  # ready | blocked | unsupported | tailor_failed
    pre: tuple[list[FormField], AnswerSheet] | None = None
    tailor: object | None = None  # TailorResult
    reason: str = ""


@job_tagged("row")
def prepare_job(row: JobRow, profile: MasterProfile, bank: AnswerBank, model: ModelLike, settings: Settings, hype: int,
                light_model: ModelLike | None = None, reuse_dir: Path | None = None, premium_max_fit: int | None = None) -> Prepared:
    """Runs on a worker thread while the browser fills the previous form. Touches no database."""
    from ..apply.runner import SUPPORTED_ATS
    from .tailor import reuse_resume

    if row.status == "tailored":
        return Prepared("ready")
    pre = None
    try:
        pre = precheck(row, profile, bank, (light_model or model) if model is not None else None,
                       match_cache=settings.data_dir / "question_matches.json")
    except Exception as e:  # form not readable up front (e.g. Lever): checked again in the browser
        pre = None
        _ = e
    if pre and not pre[1].can_submit:
        return Prepared("blocked", pre=pre, reason="unanswered required question(s): " + "; ".join(f.label[:80] for f in pre[1].blocking))
    if row.ats not in SUPPORTED_ATS:  # tailored later, when you open it in `apply manual`
        return Prepared("unsupported", reason=f"auto-apply not supported for {row.ats}; run `resumectl apply manual`")
    if reuse_dir is not None:
        return Prepared("ready", pre=pre, tailor=reuse_resume(reuse_dir, row.posting(), settings.applications_dir))
    if model is None:  # ScaleDown-only mode: no resume writing, and this track has no base resume yet
        return Prepared("unsupported", pre=pre, reason=f"ScaleDown-only mode: no base resume for the "
                        f"'{row.track or 'untracked'}' track yet (build one once: `resumectl market resume`, uses Claude)")
    try:
        res = tailor_for_job(profile, row.posting(), writer_model_for(row.fit_score, premium_max_fit, model, light_model),
                             settings.applications_dir, hype=hype, light_model=light_model)
    except Exception as e:
        return Prepared("tailor_failed", reason=f"tailoring failed: {type(e).__name__}: {str(e)[:200]}")
    return Prepared("ready", pre=pre, tailor=res)


def base_build_for(store: JobStore, track: str | None, builds_dir: Path | None = None) -> Path | None:
    """Resume to reuse for lower-fit jobs: the track's market base resume (`resumectl market resume`) if built,
    else the best full tailoring already made for this track."""
    from .market import market_build_dir
    from .tailor import is_full_tailoring

    if builds_dir and track:
        d = market_build_dir(builds_dir, track)
        if is_full_tailoring(d):
            return d

    rows = store.db.execute(
        "SELECT build_dir FROM jobs WHERE build_dir IS NOT NULL AND COALESCE(track,'') = COALESCE(?, '') "
        "ORDER BY COALESCE(fit_score, 0) DESC", (track,),
    ).fetchall()
    for r in rows:
        d = Path(r["build_dir"])
        if is_full_tailoring(d):
            return d
    return None


def apply_phase(
    store: JobStore,
    profile: MasterProfile,
    prefs: Preferences,
    bank: AnswerBank,
    model: ModelLike,
    settings: Settings,
    limits: HuntLimits,
    log: Log,
    statuses: tuple[str, ...] = ("tailored", "scored"),
    light_model: ModelLike | None = None,
) -> HuntReport:
    """Best fit (then most reachable) first. The next job is prepared in the background while the current form
    is filled, so the browser rarely waits on the LLM."""
    from concurrent.futures import ThreadPoolExecutor

    from ..apply.browser import browser_session
    from ..apply.runner import apply_to_job

    rep = HuntReport()
    queue = [r for s in statuses for r in store.jobs(s)]
    queue.sort(key=lambda r: (-(r.fit_score or 0), -(r.priority or 0)))
    if not queue:
        log("Nothing to apply to (no scored/tailored jobs).")
        return rep
    unanswered = settings.data_dir / "unanswered_questions.yaml"
    queue = queue[: limits.examine_cap]
    done = 0
    with ThreadPoolExecutor(max_workers=1) as prep_pool, browser_session(settings.browser_dir, headless=limits.headless) as ctx:
        futures = {}

        def schedule(i: int) -> None:
            if i < len(queue) and i not in futures:
                r = queue[i]
                reuse = None
                if r.status == "scored" and (model is None or (r.fit_score or 0) < prefs.tailor_min_fit):
                    # None → no base yet: this job's tailoring becomes it (or, ScaleDown-only: it goes to you)
                    reuse = base_build_for(store, r.track, settings.builds_dir)
                futures[i] = prep_pool.submit(prepare_job, r, profile, bank, model, settings, prefs.hype, light_model, reuse,
                                              prefs.premium_max_fit)

        schedule(0)
        for i, row in enumerate(queue):
            if done >= limits.max_apply:
                break
            if limits.submit:
                why = caps_allow(store, prefs, row)
                if why:
                    if "daily cap" in why:
                        log(f"[yellow]{why}; stopping.[/]")
                        break
                    rep.skipped.append((row.key, why))
                    store.set_status(row.key, "skipped", why)
                    schedule(i + 1)
                    continue
            label = f"{row.company_name} — {row.title} (fit {row.fit_score})"
            if row.status == "scored" and i in futures and not futures[i].done():
                log(f"Preparing {label}…")
            schedule(i)
            prep = futures[i].result()

            if prep.kind == "blocked":
                record_unanswered(unanswered, prep.pre[1].blocking, row.posting())
                store.set_status(row.key, "needs_manual", prep.reason)
                rep.manual.append((label, prep.reason))
                log(f"[yellow]→ manual[/] {label}: {prep.reason}")
                continue
            if prep.kind == "unsupported":
                store.set_status(row.key, "needs_manual", prep.reason)
                rep.manual.append((label, prep.reason))
                log(f"[yellow]→ manual[/] {label}: {prep.reason}")
                continue
            if prep.kind == "tailor_failed":
                store.set_status(row.key, "failed", prep.reason)
                rep.failed.append((label, prep.reason))
                log(f"[red]✗[/] {label}: {prep.reason}")
                continue
            if prep.tailor is not None:
                t = prep.tailor
                if getattr(t, "reused_from", None):
                    note = (f"reused the {row.track or 'track'} resume (ScaleDown-only mode)" if model is None
                            else f"reused the {row.track or 'track'} resume (fit below {prefs.tailor_min_fit})")
                else:
                    note = (f"toned {t.stretch_toned}, dropped {t.stretch_dropped} stretch bullet(s)"
                            if (t.stretch_toned or t.stretch_dropped) else None)
                store.set_status(row.key, "tailored", note, build_dir=str(t.out_dir))
                record_match(store, row.key, str(t.out_dir), settings, profile)
                row = store.get(row.key)
            schedule(i + 1)  # prepare the next job while this one goes through the browser (after recording this
            #                  build, so a lower-fit job right behind it can reuse it)

            res = apply_to_job(
                ctx, store, row, profile, bank, light_model if model is not None else None, unanswered, submit=limits.submit,
                presheet=_with_resume(prep.pre, Path(row.build_dir) / "resume.pdf") if prep.pre else None,
            )
            if res.outcome == "submitted":
                rep.submitted.append(label)
                done += 1
                log(f"[green]✓ submitted[/] {label}")
            elif res.outcome == "filled":
                rep.filled.append(label)
                done += 1
                log(f"[cyan]✓ filled (not submitted)[/] {label} → {res.out_dir}")
            elif res.outcome == "needs_manual":
                rep.manual.append((label, res.reason))
                log(f"[yellow]→ manual[/] {label}: {res.reason}")
            else:
                rep.failed.append((label, res.reason))
                log(f"[red]✗ failed[/] {label}: {res.reason}")
            if res.outcome == "submitted" and done < limits.max_apply:
                wait = random.uniform(*limits.pace)
                log(f"[dim]waiting {wait:.0f}s before the next application…[/]")
                time.sleep(wait)
        else:
            if len(queue) >= limits.examine_cap and done < limits.max_apply:
                log(f"[dim]looked at {len(queue)} jobs this run (cap {limits.examine_cap}); the rest stay queued. "
                    "`resumectl answers` unblocks the manual ones.[/]")
        for f in futures.values():
            f.cancel()
    return rep


def _with_resume(pre: tuple[list[FormField], AnswerSheet], pdf: Path) -> tuple[list[FormField], AnswerSheet]:
    fields, sheet = pre
    for a in sheet.answers.values():
        if a.value == RESUME_PLACEHOLDER:
            a.value = str(pdf)
    return fields, sheet
