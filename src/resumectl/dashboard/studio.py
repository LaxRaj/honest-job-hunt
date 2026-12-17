"""The dashboard's Build tab: one tailored resume for any job, built in the background, then edited in place.

Builds land in builds/studio/<name>/ (tailored.json, resume.pdf/.docx, rubric.yaml, cheat sheet, meta.json).
Unlike bulk tailoring there is no unattended Defensibility Gate: [STRETCH] bullets stay in, flagged, and you
tone them down or delete them. Bullet edits re-render with zero model calls; edits still pass the length and
banned-term checks, and keep the bullet's source fact (provenance never changes from the page).
"""

from __future__ import annotations

import json
import re
import threading
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import Settings

MODES = ("paste", "url", "scraped", "title")
MODEL_CHOICES = ("sonnet", "haiku")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,120}")
_LOC_RE = re.compile(r"^(experience|projects)\[(\d+)\].*› bullet (\d+)$")
MIN_BULLETS = 2
MAX_FILL_BULLETS = 6  # the page filler never takes a role past this
DEFAULT_COST = {"sonnet": 0.09, "haiku": 0.03}  # measured Sonnet tailoring ≈ $0.092; Haiku ≈ 1/3 the price
DIRECTIONS = {
    "tone_down": "tone down: make every claim directly defensible in an interview",
    "punchier": "make it punchier: lead with the outcome and the strongest real number, same facts",
}


@dataclass
class StudioJob:
    id: str
    params: dict[str, Any]
    status: str = "queued"  # queued | fetching | analyzing | checking | interview | writing | done | error
    log: list[str] = field(default_factory=list)
    dir: str | None = None
    error: str | None = None
    started: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    coverage: dict[str, Any] = field(default_factory=dict)  # score, missing, relevant brag ids
    chat: list[dict[str, str]] = field(default_factory=list)  # {"role": "assistant"|"user", "text"}
    entries: list[dict[str, Any]] = field(default_factory=list)  # experiences heard so far (not saved yet)
    interview_done: bool = False
    new_brags: list[str] = field(default_factory=list)
    ctx: dict[str, Any] = field(default_factory=dict, repr=False)  # rubric, models, job text between phases
    turn_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def say(self, msg: str) -> None:
        self.log.append(f"{datetime.now().strftime('%H:%M:%S')}  {msg}")

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "status": self.status, "log": self.log[-40:], "dir": self.dir, "error": self.error,
                "started": self.started, "coverage": {k: v for k, v in self.coverage.items() if k in ("score", "missing")},
                "chat": self.chat, "entries": self.entries, "interview_done": self.interview_done,
                "title": self.ctx.get("title"), "company": self.ctx.get("company")}


JOBS: dict[str, StudioJob] = {}
_RUN_LOCK = threading.Lock()  # one build at a time: no surprise parallel spend
_EDIT_LOCK = threading.Lock()


# --------------------------------------------------------------------------- paths & meta


def studio_root(settings: Settings) -> Path:
    return settings.builds_dir / "studio"


def build_path(settings: Settings, name: str) -> Path:
    """builds/studio/<name>, refusing anything that could step outside it."""
    if not _NAME_RE.fullmatch(name or "") or ".." in name:
        raise KeyError("no such build")
    root = studio_root(settings).resolve()
    p = (root / name).resolve()
    if p.parent != root or not (p / "tailored.json").exists():
        raise KeyError("no such build")
    return p


def _meta(d: Path) -> dict[str, Any]:
    try:
        return json.loads((d / "meta.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_meta(d: Path, meta: dict[str, Any]) -> None:
    from ..storage import atomic_write_text

    atomic_write_text(d / "meta.json", json.dumps(meta, indent=1, ensure_ascii=False))


def list_builds(settings: Settings) -> list[dict[str, Any]]:
    root = studio_root(settings)
    out = []
    if root.exists():
        for d in root.iterdir():
            if d.is_dir() and (d / "tailored.json").exists():
                m = _meta(d)
                out.append({"dir": d.name, "title": m.get("title", d.name), "company": m.get("company", ""),
                            "created": m.get("created", ""), "dry_run": m.get("dry_run", False), "model": m.get("model", "")})
    return sorted(out, key=lambda x: x["created"], reverse=True)


def defaults(settings: Settings) -> dict[str, Any]:
    from ..prompts.writer import HYPE_LEVEL_GUIDE
    from .server import _load_prefs

    try:
        hype = _load_prefs(settings).hype
    except Exception:
        hype = 4
    guide = {k: v.split(". ")[0].rstrip(".") + "." for k, v in HYPE_LEVEL_GUIDE.items()}
    # newest first, so a reloaded page picks up the latest open build or interview
    running = next((j.id for j in reversed(list(JOBS.values())) if j.status not in ("done", "error")), None)
    return {"hype": hype, "hype_guide": guide, "running": running, "has_profile": settings.profile_path.exists()}


def estimate(settings: Settings, choice: str) -> dict[str, Any]:
    """Typical cost of one studio build on this model: measured from past studio builds when there are any."""
    from ..jobs.costs import cost_of, load_usage

    choice = choice if choice in MODEL_CHOICES else "sonnet"
    per_job: dict[str, float] = {}
    for e in load_usage(settings.data_dir / "usage.jsonl"):
        job = str(e.get("job") or "")
        if job.startswith("studio:") and choice in str(e.get("model", "")):
            c = cost_of(e)
            if c is not None:
                per_job[job] = per_job.get(job, 0.0) + c
    if per_job:
        return {"usd": round(sum(per_job.values()) / len(per_job), 3), "basis": f"average of {len(per_job)} past build(s)"}
    return {"usd": DEFAULT_COST[choice], "basis": "typical"}


# --------------------------------------------------------------------------- models


def _models(settings: Settings, choice: str, dry_run: bool):
    """(main, light). Usage is logged for real calls; the dry-run model is free and offline."""
    from ..agents.llm import set_usage_log

    if dry_run:
        from ..agents.demo import demo_model

        set_usage_log(None)
        m = demo_model()
        return m, m
    from ..config import require_api_key, verify_api_key

    main = settings.model if choice == "sonnet" else settings.fit_model
    for name in (main, settings.light_model):
        require_api_key(name)
    verify_api_key(main)
    set_usage_log(settings.data_dir / "usage.jsonl")
    return main, settings.light_model


# --------------------------------------------------------------------------- start a build


def _clean_params(body: dict[str, Any]) -> dict[str, Any]:
    mode = body.get("mode")
    if mode not in MODES:
        raise ValueError("pick how you're giving the job: paste, url, scraped or title")
    p = {
        "mode": mode,
        "jd": str(body.get("jd") or "").strip(),
        "url": str(body.get("url") or "").strip(),
        "job_key": str(body.get("job_key") or "").strip(),
        "title": str(body.get("title") or "").strip()[:140],
        "company": str(body.get("company") or "").strip()[:100],
        "hype": max(1, min(5, int(body.get("hype") or 4))),
        "pages": 2 if int(body.get("pages") or 1) == 2 else 1,
        "model": body.get("model") if body.get("model") in MODEL_CHOICES else "sonnet",
        "dry_run": bool(body.get("dry_run")),
        "interview": bool(body.get("interview")),  # "Talk to me first": interview even when coverage is fine
    }
    if mode == "paste" and len(p["jd"]) < 200:
        raise ValueError("paste the full job description (at least a few paragraphs)")
    if mode == "url" and not p["url"]:
        raise ValueError("enter the job posting's link")
    if mode == "scraped" and not p["job_key"]:
        raise ValueError("pick one of your jobs")
    if mode == "title" and not p["title"]:
        raise ValueError("enter a job title")
    return p


def start_build(settings: Settings, body: dict[str, Any]) -> StudioJob:
    params = _clean_params(body)
    settings.require_profile()
    if not _RUN_LOCK.acquire(blocking=False):
        raise ValueError("a build is already running; wait for it to finish")
    job = StudioJob(uuid.uuid4().hex[:10], params)
    JOBS[job.id] = job
    t = threading.Thread(target=_run, args=(settings, job), daemon=True, name=f"studio-{job.id}")
    try:
        t.start()
    except Exception:
        _RUN_LOCK.release()
        raise
    return job


def _resolve_input(settings: Settings, job: StudioJob) -> tuple[str, str, str | None, str]:
    """(title, company, jd text or None, source url)."""
    p = job.params
    title, company = p["title"], p["company"]
    if p["mode"] == "paste":
        if not title:
            first = next((ln.strip() for ln in p["jd"].splitlines() if ln.strip()), "")
            if len(first) > 90:
                raise ValueError("add a job title (the description doesn't start with one)")
            title = first
        return title, company, p["jd"], ""
    if p["mode"] == "url":
        from ..jobs.fetch_url import fetch_job_url

        job.status = "fetching"
        job.say(f"fetching {p['url']}")
        f = fetch_job_url(p["url"])
        job.say(f"read {len(f.text):,} characters of description ({f.source})")
        return title or f.title or "the role", company or f.company, f.text, f.url
    if p["mode"] == "scraped":
        from ..jobs.store import JobStore

        with JobStore(settings.jobs_db) as st:
            row = st.get(p["job_key"])
        if not row:
            raise ValueError("that job is no longer in your database")
        if len(row.description or "") < 200:
            job.say("this job has no stored description; building from the title only")
        return title or row.title, company or row.company_name, row.description or None, row.url
    return title, company, None, ""


def _out_dir(settings: Settings, title: str, company: str) -> Path:
    from ..schemas import slugify

    stem = "_".join(x for x in (slugify(company, 4) if company else "", slugify(title, 6)) if x)
    d = studio_root(settings) / f"{stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    d.mkdir(parents=True, exist_ok=False)
    return d


def _run(settings: Settings, job: StudioJob) -> None:
    """Phase 1: read the job, analyze the role, check how well your Brag Bank covers it. Then either write
    straight away, or pause for the interview (the run lock is released while you talk)."""
    from ..agents.interview_agent import LOW_COVERAGE, assess_coverage
    from ..agents.llm import usage_job
    from ..agents.target_agent import build_rubric
    from ..storage import load_profile

    p = job.params
    try:
        with usage_job(f"studio:{job.id}"):
            title, company, jd, src = _resolve_input(settings, job)
            main, light = _models(settings, p["model"], p["dry_run"])
            profile = load_profile(settings.require_profile())

            job.status = "analyzing"
            job.say(f"analyzing the role: {title}{' at ' + company if company else ''}" + ("" if jd else " (title only)"))
            target = build_rubric(title, light, jd=jd, company=company or None, offline=True, effort="low")
            kws = target.rubric.must_have_keywords[:8]
            if kws:
                job.say("must-have keywords: " + ", ".join(kws))

            job.status = "checking"
            cov = assess_coverage(profile, target.rubric, light)
            job.coverage = {"score": cov.score, "missing": cov.missing, "relevant": cov.relevant_brag_ids,
                            "skills": cov.relevant_skill_categories}
            job.say(f"your Brag Bank covers this role {cov.score}/100 ({len(cov.relevant_brag_ids)} relevant entr"
                    f"{'y' if len(cov.relevant_brag_ids) == 1 else 'ies'})")
            job.ctx = {"title": title, "company": company, "jd": jd, "src": src, "rubric": target.rubric,
                       "main": main, "light": light}
            if p["interview"] or cov.score < LOW_COVERAGE:
                job.status = "interview"
                job.say("let's talk about experience that fits this role" if p["interview"]
                        else "not much of your profile fits this role yet, so let's talk first")
                first = cov.opening_question.strip() or (
                    f"Have you done any work involving {cov.missing[0]}? Paid, informal or volunteer all count."
                    if cov.missing else f"What experience do you have that's relevant to being a {title}?")
                job.chat.append({"role": "assistant", "text": first})
                return
        _write(settings, job)
    except Exception as e:
        _fail(job, e)
    finally:
        if _RUN_LOCK.locked():
            _RUN_LOCK.release()


def _fail(job: StudioJob, e: Exception) -> None:
    from ..validator import ValidationFailed

    if isinstance(e, ValidationFailed):
        job.error = "The writer couldn't produce a valid resume after 3 drafts: " + "; ".join(str(i) for i in e.issues[:4])
    else:
        job.error = f"{e}" if str(e) else type(e).__name__
        job.say(traceback.format_exc(limit=2).strip().splitlines()[-1])
    job.status = "error"
    job.say("failed: " + job.error)


def _write(settings: Settings, job: StudioJob) -> None:
    """Phase 2: write from ONLY the entries that fit this role (plus anything you just told the interviewer)."""
    from ..agents.build_agent import run_build
    from ..agents.llm import usage_job
    from ..storage import atomic_write_text, load_profile, save_rubric

    p, c = job.params, job.ctx
    with usage_job(f"studio:{job.id}"):
        profile = load_profile(settings.require_profile())
        relevant = set(job.coverage.get("relevant", [])) | set(job.new_brags)
        keep_skills = set(job.coverage.get("skills", []))
        used = profile.model_copy(update={
            "brags": [b for b in profile.brags if b.id in relevant],
            "skills_inventory": {k: v for k, v in profile.skills_inventory.items() if k in keep_skills},
        })
        if not used.brags:
            raise ValueError("Nothing in your Brag Bank fits this role yet. Tell the interviewer about relevant "
                             "experience (or build with 'Talk to me first').")
        dropped = len(profile.brags) - len(used.brags)
        out = _out_dir(settings, c["title"], c["company"])
        _save_meta(out, {"id": job.id, "title": c["title"], "company": c["company"], "url": c["src"], "mode": p["mode"],
                         "hype": p["hype"], "pages": p["pages"], "model": "demo" if p["dry_run"] else p["model"],
                         "dry_run": p["dry_run"], "created": datetime.now().isoformat(timespec="seconds"), "edits": 0,
                         "coverage": job.coverage.get("score"), "used_brags": sorted(relevant & profile.brag_ids),
                         "new_brags": job.new_brags, "interviewed": bool(job.chat)})
        if c["jd"]:
            atomic_write_text(out / "jd.txt", c["jd"])
        save_rubric(out / "rubric.yaml", c["rubric"])

        job.status = "writing"
        job.say(f"writing from {len(used.brags)} relevant entr{'y' if len(used.brags) == 1 else 'ies'}"
                + (f" (leaving out {dropped} that don't fit)" if dropped else "")
                + f", hype {p['hype']}, fitting to {p['pages']} page(s)")

        def on_attempt(n: int, issues: list) -> None:
            job.say(f"draft {n}: " + ("clean" if not issues else f"{len(issues)} issue(s) found, rewriting"))

        res = run_build(used, c["rubric"], c["main"], out, hype=p["hype"], target_pages=p["pages"], on_attempt=on_attempt,
                        light_model=c["light"])
        for a in getattr(res.fit, "actions", []) or []:
            job.say(f"page fit: {a}")
        job.status = "polishing"
        job.say("filling the page: looking for unused facts, role skills, and the best layout")
        _polish(settings, out, res.resume, c["rubric"], used, c["main"], p["pages"], job.say)
        stretch = sum(b.is_stretch for s in res.resume.experience + res.resume.projects for b in s.bullets)
        if stretch:
            job.say(f"{stretch} bullet(s) flagged as a stretch: review them before you send this")
        job.dir = out.name
        job.status = "done"
        job.say("done")


# --------------------------------------------------------------------------- the interview


def _interview_job(job_id: str) -> StudioJob:
    job = JOBS.get(job_id)
    if not job:
        raise KeyError("no such build")
    if job.status != "interview":
        raise ValueError("this build isn't waiting for an interview")
    return job


def interview_reply(settings: Settings, job_id: str, message: str) -> dict[str, Any]:
    """Your answer in, the next question (and the experiences heard so far) out."""
    from ..agents.interview_agent import entry_view, interview_turn
    from ..agents.llm import usage_job
    from ..storage import load_profile

    job = _interview_job(job_id)
    message = (message or "").strip()[:4000]
    if not message:
        raise ValueError("type an answer first")
    if not job.turn_lock.acquire(blocking=False):
        raise ValueError("still thinking about your last answer")
    try:
        job.chat.append({"role": "user", "text": message})
        _models(settings, job.params["model"], job.params["dry_run"])  # re-arm the usage log
        try:
            with usage_job(f"studio:{job.id}"):
                turn = interview_turn(load_profile(settings.require_profile()), job.ctx["rubric"],
                                      job.coverage.get("missing", []), job.chat, job.ctx["light"])
        except Exception:
            job.chat.pop()  # let them resend
            raise
        job.chat.append({"role": "assistant", "text": turn.reply.strip() or "Anything else relevant?"})
        job.entries = [entry_view(e, job.chat) for e in turn.entries]
        job.interview_done = turn.done
        return job.public()
    finally:
        job.turn_lock.release()


def continue_build(settings: Settings, job_id: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Save the experiences you confirmed to the Brag Bank (your words kept verbatim), then write the resume."""
    from ..agents.interview_agent import to_brag
    from ..storage import load_profile

    job = _interview_job(job_id)
    if not _RUN_LOCK.acquire(blocking=False):
        raise ValueError("another build is running; wait for it to finish")
    try:
        keep = [e for e in entries or [] if e.get("save", True)]
        if keep:
            profile = load_profile(settings.require_profile())
            brags = []
            for e in keep:
                b = to_brag(e, profile, job.chat)
                profile.brags.append(b)
                brags.append(b)
            _save_profile_backup(settings, profile)
            job.new_brags = [b.id for b in brags]
            job.say(f"added {len(brags)} experience(s) to your Brag Bank: " + ", ".join(f"{b.title} at {b.organization}"
                                                                                     for b in brags))
        job.status = "queued"
    except Exception:
        _RUN_LOCK.release()
        raise

    def go() -> None:
        try:
            _write(settings, job)
        except Exception as e:
            _fail(job, e)
        finally:
            _RUN_LOCK.release()

    threading.Thread(target=go, daemon=True, name=f"studio-{job.id}-write").start()
    return job.public()


# --------------------------------------------------------------------------- view & edit a build


def _load(settings: Settings, name: str):
    from ..storage import load_rubric, load_tailored

    d = build_path(settings, name)
    resume = load_tailored(d / "tailored.json")
    rubric = load_rubric(d / "rubric.yaml") if (d / "rubric.yaml").exists() else None
    return d, resume, rubric


def _profile(settings: Settings):
    from ..storage import load_profile

    return load_profile(settings.require_profile())


def load_build(settings: Settings, name: str, warning: str | None = None) -> dict[str, Any]:
    from ..render.layout import PRESET_LABELS
    from ..render.page_fit import ats_audit
    from ..validator import validate_resume
    from .server import file_links

    d, resume, rubric = _load(settings, name)
    meta = _meta(d)
    problems: dict[tuple[str, int, int], list[str]] = {}
    try:
        for i in validate_resume(resume, _profile(settings)):
            m = _LOC_RE.match(i.location)
            if m:
                problems.setdefault((m.group(1), int(m.group(2)), int(m.group(3)) - 1), []).append(i.message)
    except Exception:
        pass
    sections = []
    for kind in ("experience", "projects"):
        for si, sec in enumerate(getattr(resume, kind)):
            sections.append({
                "kind": kind, "index": si, "organization": sec.organization, "title": sec.title,
                "dates": " – ".join(x for x in (sec.start_date, sec.end_date) if x),
                "bullets": [{"path": f"{kind}.{si}.{bi}", "text": b.text, "is_stretch": b.is_stretch,
                             "stretch_reason": b.stretch_reason, "source_quote": b.source_quote,
                             "defense": b.interview_defense, "problems": problems.get((kind, si, bi), [])}
                            for bi, b in enumerate(sec.bullets)],
            })
    audit = None
    pdf = d / "resume.pdf"
    if pdf.exists():
        try:
            a = ats_audit(pdf, rubric, target_pages=meta.get("pages", 1), expected_name=resume.contact.name,
                          contact_markers=[m for m in (resume.contact.email, resume.contact.phone) if m])
            audit = {"pages": a.pages, "errors": a.errors, "warnings": a.warnings, "matched": a.keywords_matched,
                     "missing": a.keywords_missing, "coverage": a.coverage}
        except Exception as e:  # pragma: no cover
            audit = {"errors": [f"audit failed: {e}"]}
    return {
        "dir": d.name, "meta": meta, "files": file_links(settings, str(d)),
        "version": int(pdf.stat().st_mtime * 1000) if pdf.exists() else 0,
        "name": resume.contact.name, "summary": resume.summary,
        "skills": [{"name": s.category, "items": s.skills} for s in resume.skills] if resume.skills else [],
        "sections": sections, "audit": audit, "warning": warning,
        "layout": {"name": meta.get("layout", "standard"), "auto": meta.get("layout_auto", True),
                   "fill_pct": last_page_pct(meta["fill"]) if meta.get("fill") else None, "choices": PRESET_LABELS},
        "suggestions": [sg for sg in meta.get("skill_suggestions", []) if sg.get("status") == "suggested"],
        "chat": meta.get("edit_chat", []),
    }


def _locate(resume, path: str):
    m = re.fullmatch(r"(experience|projects)\.(\d+)\.(\d+)", path or "")
    if not m:
        raise ValueError("bad bullet path")
    entries = getattr(resume, m.group(1))
    si, bi = int(m.group(2)), int(m.group(3))
    if si >= len(entries) or bi >= len(entries[si].bullets):
        raise ValueError("that bullet no longer exists; reload the build")
    return entries[si], bi


def _save_profile_backup(settings: Settings, profile) -> None:
    """Save the Brag Bank, keeping a timestamped copy of the previous one next to it."""
    import shutil

    from ..storage import save_profile

    backup = settings.data_dir / f"profile.backup-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.yaml"
    shutil.copy2(settings.profile_path, backup)
    save_profile(settings.profile_path, profile)


def _remember(settings: Settings, new_skills: list[tuple[str, str]], new_facts: list[tuple[str, str]]) -> None:
    """Keep what you said in the chat: skills you have go to your skills inventory, new facts to the entry's own
    words (raw_dump, verbatim). Future builds can then use them."""
    if not new_skills and not new_facts:
        return
    from ..agents.editor_agent import norm

    profile = _profile(settings)
    for cat, skill in new_skills:
        have = profile.skills_inventory.setdefault(cat, [])
        if not any(norm(x) == norm(skill) for x in have):
            have.append(skill)
    for brag_id, words in new_facts:
        b = profile.brag(brag_id)
        if b is not None and words.strip() and words.strip() not in b.raw_dump:
            b.raw_dump = (b.raw_dump + "\n\n" + words.strip()).strip()
    _save_profile_backup(settings, profile)


def _layout_fit(resume, d: Path, meta: dict[str, Any]):
    from ..render.page_fit import auto_layout, render_with

    target = int(meta.get("pages", 1))
    if meta.get("layout_auto", True):
        return auto_layout(resume, d, target)
    return render_with(resume, d, meta.get("layout") or "standard")


def _save_render(settings: Settings, d: Path, resume, rubric, meta: dict[str, Any], fit) -> str | None:
    from ..cheat_sheet import write_cheat_sheet
    from ..storage import save_tailored

    save_tailored(d / "tailored.json", resume)
    try:
        write_cheat_sheet(resume, _profile(settings), rubric, d / "interview_cheat_sheet.md")
    except Exception:
        pass
    meta["layout"], meta["fill"] = fit.name, fit.fill
    _save_meta(d, meta)
    target = int(meta.get("pages", 1))
    if fit.output.pages > target:
        return (f"Now {fit.output.pages} pages (target {target}), even with the compact layout. "
                "Shorten or delete something to get back under." if meta.get("layout_auto", True) else
                f"Now {fit.output.pages} pages (target {target}). Try the auto layout, or shorten something.")
    return None


def _rerender(settings: Settings, d: Path, resume, rubric, meta: dict[str, Any] | None = None) -> str | None:
    """Save + re-render (zero model calls) in the build's layout: auto picks the roomiest one that fits the page
    target. Returns a warning when the page count overflows."""
    meta = meta if meta is not None else _meta(d)
    meta["edits"] = int(meta.get("edits", 0)) + 1
    meta["edited"] = datetime.now().isoformat(timespec="seconds")
    return _save_render(settings, d, resume, rubric, meta, _layout_fit(resume, d, meta))


def last_page_pct(fill: float) -> int:
    import math

    return round((fill - (math.ceil(fill) - 1)) * 100) if fill else 0


def _polish(settings: Settings, d: Path, resume, rubric, profile, model, target: int, say) -> None:
    """After writing: use leftover room for real facts the draft skipped, add role skills your entries show,
    list the ones employers want that only you can confirm, then pick the roomiest layout that fits."""
    from ..agents.editor_agent import add_skill, apply_ops, remove_skill, scout_extras
    from ..render.page_fit import auto_layout, render_with

    # fill from the entries already on the page: the writer left the others out on purpose (ask in the chat to add one)
    on_page = {e.brag_id for e in resume.sections()} | {b.source_brag_id for _, b in resume.all_bullets()}
    profile = profile.model_copy(update={"brags": [b for b in profile.brags if b.id in on_page]})
    std = render_with(resume, d, "standard")
    room = std.free_lines if std.output.pages <= target else 0
    room = room if room >= 4 else 0
    try:
        ops, sugg = scout_extras(resume, profile, rubric, room, model)
    except Exception as e:  # never lose a finished resume over the extras
        say(f"skipped the page filler: {e}")
        ops, sugg = [], []
    count = {}  # at most MAX_FILL_BULLETS per role: more reads as padding
    for e in resume.sections():
        for b in e.bullets:
            count[b.source_brag_id] = count.get(b.source_brag_id, 0) + 1
    keep = []
    for op in ops:
        if count.get(op.source_brag_id, 0) < MAX_FILL_BULLETS:
            count[op.source_brag_id] = count.get(op.source_brag_id, 0) + 1
            keep.append(op)
    added = apply_ops(resume, profile, keep, said=[])
    auto_skills = []
    for sg in sugg:
        if sg["status"] == "backed":
            add_skill(resume, sg["skill"], sg["category"])
            auto_skills.append(sg)
            sg["status"] = "added"
        else:
            sg["status"] = "suggested"
        sg["origin"] = "backed" if sg["status"] == "added" else "ask"
    fit = auto_layout(resume, d, target)
    while fit.output.pages > target and (added.added_bullets or auto_skills):
        if added.added_bullets:
            b = added.added_bullets.pop()
            for e in resume.sections():
                e.bullets = [x for x in e.bullets if x is not b]
        else:
            sg = auto_skills.pop()
            remove_skill(resume, sg["skill"])
            sg["status"] = "suggested"
        fit = auto_layout(resume, d, target)
    resume.experience = [e for e in resume.experience if e.bullets]
    resume.projects = [e for e in resume.projects if e.bullets]
    n_b, n_s = len(added.added_bullets), len(auto_skills)
    asks = sum(sg["status"] == "suggested" for sg in sugg)
    say(f"added {n_b} bullet(s) from facts the first draft skipped, {n_s} skill(s) your experience shows; "
        f"layout: {fit.name} ({last_page_pct(fit.fill)}% of the last page used)"
        + (f"; {asks} more skill(s) employers look for are waiting for you to confirm" if asks else ""))
    meta = _meta(d)
    gone = {x["skill"].lower() for x in meta.get("skill_suggestions", []) if x.get("status") == "dismissed"}
    meta["layout_auto"] = True
    meta["skill_suggestions"] = [sg for sg in sugg if sg["skill"].lower() not in gone] + \
        [x for x in meta.get("skill_suggestions", []) if x.get("status") == "dismissed"]
    _save_render(settings, d, resume, rubric, meta, fit)


def edit_bullet(settings: Settings, name: str, path: str, text: str) -> dict[str, Any]:
    from ..agents.build_agent import bullet_problems

    text = re.sub(r"\s+", " ", text or "").strip()
    probs = bullet_problems(text)
    if probs:
        raise ValueError("not saved: " + "; ".join(probs))
    with _EDIT_LOCK:
        d, resume, rubric = _load(settings, name)
        sec, bi = _locate(resume, path)
        b = sec.bullets[bi]
        if b.text == text:
            return load_build(settings, name)
        # provenance (source_brag_id / source_quote) is kept; the wording is now yours, so it's no longer a model stretch
        sec.bullets[bi] = b.model_copy(update={"text": text, "is_stretch": False, "stretch_reason": None})
        warning = _rerender(settings, d, resume, rubric)
    return load_build(settings, name, warning)


def delete_bullet(settings: Settings, name: str, path: str) -> dict[str, Any]:
    with _EDIT_LOCK:
        d, resume, rubric = _load(settings, name)
        sec, bi = _locate(resume, path)
        if len(sec.bullets) <= MIN_BULLETS:
            raise ValueError(f"each role keeps at least {MIN_BULLETS} bullets; edit or regenerate this one instead")
        del sec.bullets[bi]
        warning = _rerender(settings, d, resume, rubric)
    return load_build(settings, name, warning)


def regenerate_bullet(settings: Settings, name: str, path: str, direction: str, hype: int | None = None) -> dict[str, Any]:
    from ..agents.build_agent import rewrite_bullet
    from ..agents.llm import usage_job

    direction = (direction or "").strip()
    instr = DIRECTIONS.get(direction, direction)[:300]
    if not instr:
        raise ValueError("say how to change it")
    d, resume, rubric = _load(settings, name)
    if rubric is None:
        raise ValueError("this build has no rubric.yaml, so it can't be regenerated")
    meta = _meta(d)
    level = int(hype or meta.get("hype", 4))
    if direction == "tone_down":
        level = max(1, level - 1)
    sec, bi = _locate(resume, path)
    old = sec.bullets[bi]
    main, _light = _models(settings, meta.get("model", "sonnet") if meta.get("model") in MODEL_CHOICES else "sonnet",
                           bool(meta.get("dry_run")))
    with usage_job(f"studio:{meta.get('id', name)}"):
        new = rewrite_bullet(old, _profile(settings), rubric, main, level, instr, effort="low")
    with _EDIT_LOCK:
        d, resume, rubric = _load(settings, name)  # re-read: an edit may have landed meanwhile
        sec, bi = _locate(resume, path)
        if sec.bullets[bi].text != old.text:
            raise ValueError("that bullet changed while regenerating; try again")
        sec.bullets[bi] = new
        warning = _rerender(settings, d, resume, rubric)
    return load_build(settings, name, warning)


# --------------------------------------------------------------------------- ask for changes, layout, skills


def ask_edit(settings: Settings, name: str, message: str) -> dict[str, Any]:
    """'Make it shorter', 'drop the summary', 'add that I trained 3 new barbacks': the model proposes ops, the code
    checks every one against your facts (see editor_agent), and the PDF re-renders."""
    from ..agents.editor_agent import apply_ops, plan_edit
    from ..agents.llm import usage_job

    message = (message or "").strip()[:2000]
    if not message:
        raise ValueError("say what to change")
    d, resume, rubric = _load(settings, name)
    meta = _meta(d)
    hist = [*meta.get("edit_chat", []), {"role": "user", "text": message}]
    snapshot = (d / "tailored.json").read_text()
    main, _light = _models(settings, meta.get("model") if meta.get("model") in MODEL_CHOICES else "sonnet",
                           bool(meta.get("dry_run")))
    profile = _profile(settings)
    page = {"target_pages": meta.get("pages", 1), "layout": meta.get("layout", "standard"),
            "layout_auto": meta.get("layout_auto", True), "last_page_used_pct": last_page_pct(meta.get("fill") or 0)}
    with usage_job(f"studio:{meta.get('id', name)}"):
        plan = plan_edit(resume, profile, rubric, [{"role": m["role"], "text": m["text"]} for m in hist], page, main)
    with _EDIT_LOCK:
        if (d / "tailored.json").read_text() != snapshot:
            raise ValueError("the resume changed while I was working on that; ask again")
        meta = _meta(d)
        said = [m["text"] for m in hist if m["role"] == "user"]
        res = apply_ops(resume, profile, plan.ops, said)
        _remember(settings, res.new_skills, res.new_facts)
        if res.layout:
            meta["layout_auto"] = res.layout == "auto"
            if res.layout != "auto":
                meta["layout"] = res.layout
        if res.pages:
            meta["pages"] = res.pages
        reply = plan.reply.strip() or ("Done." if res.applied else "I didn't change anything.")
        hist.append({"role": "assistant", "text": reply, "applied": res.applied, "refused": res.refused})
        meta["edit_chat"] = hist[-40:]
        warning = None
        if res.changed:
            warning = _rerender(settings, d, resume, rubric, meta)
        else:
            _save_meta(d, meta)
    return load_build(settings, name, warning)


def set_layout(settings: Settings, name: str, layout: str) -> dict[str, Any]:
    from ..render.layout import PRESETS

    layout = (layout or "").strip().lower()
    if layout != "auto" and layout not in PRESETS:
        raise ValueError("pick a layout: auto, " + ", ".join(PRESETS))
    with _EDIT_LOCK:
        d, resume, rubric = _load(settings, name)
        meta = _meta(d)
        meta["layout_auto"] = layout == "auto"
        if layout != "auto":
            meta["layout"] = layout
        warning = _rerender(settings, d, resume, rubric, meta)
    return load_build(settings, name, warning)


def skill_action(settings: Settings, name: str, skill: str, action: str, category: str = "") -> dict[str, Any]:
    """add: put it on the resume. A skill you add yourself (or a suggestion you confirm) is something you're saying
    you have, so it is also saved to your skills inventory. remove: take it off this resume. dismiss: hide a
    suggestion."""
    from ..agents.editor_agent import add_skill, norm, remove_skill

    skill = re.sub(r"\s+", " ", skill or "").strip()[:60]
    if not skill:
        raise ValueError("which skill?")
    if action not in ("add", "remove", "dismiss"):
        raise ValueError("action must be add, remove or dismiss")
    with _EDIT_LOCK:
        d, resume, rubric = _load(settings, name)
        meta = _meta(d)
        sugg = meta.setdefault("skill_suggestions", [])
        sg = next((x for x in sugg if norm(x["skill"]) == norm(skill)), None)
        if action == "dismiss":
            if sg:
                sg["status"] = "dismissed"
            _save_meta(d, meta)
            return load_build(settings, name)
        if action == "remove":
            if not remove_skill(resume, skill):
                raise ValueError(f"'{skill}' isn't on the resume")
            if sg:
                sg["status"] = "suggested"
            return load_build(settings, name, _rerender(settings, d, resume, rubric, meta))
        if any(norm(x) == norm(skill) for c in resume.skills for x in c.skills):
            return load_build(settings, name)
        cat = (category or (sg or {}).get("category") or "").strip()[:40] or (
            resume.skills[0].category if resume.skills else "Skills")
        add_skill(resume, skill, cat)
        if not sg or sg.get("origin") != "backed":
            _remember(settings, [(cat, skill)], [])  # you said you have it: keep it for future builds
        if sg:
            sg["status"] = "added"
        warning = _rerender(settings, d, resume, rubric, meta)
    return load_build(settings, name, warning)


def refill(settings: Settings, name: str) -> dict[str, Any]:
    """Run the page filler + skill scout again (e.g. on a build made before it existed, or after deleting things)."""
    from ..agents.llm import usage_job

    d, resume, rubric = _load(settings, name)
    if rubric is None:
        raise ValueError("this build has no rubric.yaml, so there's nothing to match skills against")
    meta = _meta(d)
    main, _light = _models(settings, meta.get("model") if meta.get("model") in MODEL_CHOICES else "sonnet",
                           bool(meta.get("dry_run")))
    profile = _profile(settings)
    used = set(meta.get("used_brags") or []) | {e.brag_id for e in resume.sections() if e.brag_id}
    if used:
        profile = profile.model_copy(update={"brags": [b for b in profile.brags if b.id in used]})
    notes: list[str] = []
    with _EDIT_LOCK:
        snapshot = (d / "tailored.json").read_text()
        with usage_job(f"studio:{meta.get('id', name)}"):
            _polish(settings, d, resume, rubric, profile, main, int(meta.get("pages", 1)), notes.append)
        meta = _meta(d)
        meta["edits"] = int(meta.get("edits", 0)) + 1
        _save_meta(d, meta)
    changed = (d / "tailored.json").read_text() != snapshot
    return load_build(settings, name, None if changed else "Nothing new to add from your Brag Bank. Tell me more "
                                                          "in the chat (e.g. 'I also trained new staff') to fill it.")
