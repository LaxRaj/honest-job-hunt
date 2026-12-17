"""Cheap deterministic filters first, then an LLM fit score for what survives.

Volume rules (the goal is interviews): unknowns never block. A job is dropped only for something its own
text states explicitly. Everything else is scored, and the score decides order and the min_fit cut.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Callable

from ..agents.llm import ModelLike, run_structured, job_tagged
from ..prompts.jobs import FIT_SYSTEM, build_fit_prompt
from ..schemas import MasterProfile
from .schemas import EARLY_CAREER_WORDS, FitScore, JobPosting, Preferences
from .store import JobStore

NO_SPONSOR_PATTERNS = [
    r"(unable|not able|cannot|can't|won't|will not|do not|don't|does not|are not able to)\s+(to\s+)?(provide\s+|offer\s+)?(visa\s+)?sponsor",
    r"no\s+(visa\s+)?sponsorship",
    r"sponsorship\s+(is\s+)?not\s+(available|provided|offered)",
    r"without\s+(the\s+need\s+for\s+)?(current\s+or\s+future\s+)?(visa\s+)?sponsorship",
    r"must\s+be\s+(a\s+)?(u\.?s\.?\s+)?citizen",
    r"(u\.?s\.?|united\s+states)\s+citizenship\s+(is\s+)?required",
    r"must\s+be\s+a\s+u\.?s\.?\s+person",
]
# Export-control text that still leaves a path for non-citizens (common in SpaceX/defense JDs): not a block.
EXPORT_EXCEPTION = re.compile(r"eligible\s+to\s+obtain\s+the\s+required\s+(authorizations?|licen[cs]es?)|export\s+(control\s+)?licen[cs]e\s+may\s+be", re.I)

DEFAULT_WORKERS = 8


def _parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def sponsorship_block(desc: str) -> str | None:
    """Explicit 'no sponsorship / citizens only' text. Unknown or silent = None (apply)."""
    low = desc.lower()
    for p in NO_SPONSOR_PATTERNS:
        m = re.search(p, low)
        if m:
            if EXPORT_EXCEPTION.search(desc):
                return None
            start = max(0, m.start() - 60)
            return desc[start:m.end() + 60].replace("\n", " ").strip()
    return None


def filter_reason(job: JobPosting, prefs: Preferences, now: datetime | None = None) -> str | None:
    """None = keep. Otherwise a short human reason for skipping."""
    track, why = prefs.match_track(job.title)
    if not track:
        return why
    company = job.company_name.lower()
    if any(c.lower() in (company, job.company_token.lower()) for c in prefs.exclude_companies):
        return "excluded company"

    loc = job.location.lower()
    loc_ok = any(l.lower() in loc for l in prefs.locations) if prefs.locations else True
    if prefs.remote_only:
        if not job.remote:
            return "not remote"
    elif not ((job.remote and prefs.remote_ok) or loc_ok):
        return f"location '{job.location}'"

    posted = _parse_date(job.posted_at)
    now = now or datetime.now(timezone.utc)
    if posted and now - posted > timedelta(days=prefs.max_age_days):
        return f"posted {(now - posted).days} days ago"

    desc = job.description_text.lower()
    kw = next((k for k in prefs.exclude_keywords if k.lower() in desc), None)
    if kw:
        return f"description mentions '{kw}'"
    if prefs.needs_sponsorship:
        block = sponsorship_block(job.description_text)
        if block:
            return f"states no sponsorship / citizenship required: “{block[:140]}”"
    return None


_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|to|–)?\s*(\d{1,2})?\s*\+?\s*years?", re.I)


def early_career_priority(job: JobPosting, now: datetime | None = None) -> int:
    """Free 0-100 'likely reachable for an early-career candidate' score. Used for ordering only."""
    title = job.title.lower()
    desc = job.description_text.lower()
    score = 40
    if any(w in title for w in EARLY_CAREER_WORDS) or re.search(r"\b(i|1)\b$", title.strip()):
        score += 35
    if re.search(r"\b(senior|sr\.?|lead|manager|ii|iii|iv)\b", title):
        score -= 25
    years = [int(a) for a, _ in _YEARS.findall(desc[:6000]) if a.isdigit() and int(a) <= 20]
    if years:
        need = min(years)
        score += 15 if need <= 1 else 5 if need <= 2 else -5 if need <= 3 else -20
    if any(w in desc for w in ("new grad", "recent graduate", "early career", "entry level", "entry-level")):
        score += 10
    posted = _parse_date(job.posted_at)
    if posted:
        age = ((now or datetime.now(timezone.utc)) - posted).days
        score += 10 if age <= 7 else 5 if age <= 21 else 0
    return max(0, min(100, score))


def prefs_note(prefs: Preferences) -> str:
    bits = []
    if prefs.needs_sponsorship:
        bits.append("needs visa sponsorship (only an explicit 'no sponsorship' statement in the JD is a dealbreaker)")
    if prefs.remote_only:
        bits.append("remote only")
    elif prefs.locations:
        bits.append(f"locations: {', '.join(prefs.locations)}" + (" or remote" if prefs.remote_ok else ""))
    return "; ".join(bits) or "none stated"


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def verified_dealbreakers(fit: FitScore, description: str) -> list[str]:
    """Keep a dealbreaker only if the model quoted JD text that really is in the JD.
    'The JD doesn't mention sponsorship' has no quote → it's a risk, not a block."""
    jd = _norm(description)
    good = []
    for i, d in enumerate(fit.dealbreakers):
        quote = fit.dealbreaker_quotes[i] if i < len(fit.dealbreaker_quotes) else ""
        q = _norm(quote)
        if len(q) >= 12 and q in jd:
            good.append(d)
    return good


@job_tagged("job")
def score_job(profile: MasterProfile, job: JobPosting, prefs: Preferences, model: ModelLike, track: str | None = None,
              hint: str = "") -> FitScore:
    note = prefs_note(prefs) + (f"; pre-check: {hint}" if hint else "")
    prompt = build_fit_prompt(profile, job.title, job.company_name, job.location, job.description_text, note, track)
    return run_structured(FitScore, FIT_SYSTEM, prompt, model, effort="low", cache=True)


def apply_filters(store: JobStore, prefs: Preferences) -> tuple[int, int]:
    """discovered → candidate | filtered_out, recording track and priority. Returns (kept, dropped)."""
    kept = dropped = 0
    for row in store.jobs("discovered", order="recent"):
        job = row.posting()
        reason = filter_reason(job, prefs)
        track, _ = prefs.match_track(job.title)
        if reason:
            store.set_status(row.key, "filtered_out", reason, track=track)
            dropped += 1
        else:
            store.set_status(row.key, "candidate", track=track, priority=early_career_priority(job))
            kept += 1
    return kept, dropped


def refilter(store: JobStore, prefs: Preferences, statuses: tuple[str, ...] = ("filtered_out", "candidate", "low_fit")) -> int:
    """Re-run the filters (e.g. after changing tracks/rules): those jobs go back to 'discovered'."""
    n = 0
    for row in store.jobs(list(statuses), order="recent"):
        store.set_status(row.key, "discovered", "re-filtering with new rules")
        n += 1
    return n


def score_candidates(
    store: JobStore,
    profile: MasterProfile,
    prefs: Preferences,
    model: ModelLike,
    limit: int | None = None,
    on_scored: Callable[[str, FitScore | None, str | None], None] | None = None,
    workers: int = DEFAULT_WORKERS,
    gate: bool = False,
    engine: str = "claude",
) -> tuple[int, int]:
    """candidate → scored (≥ min_fit, no verified dealbreaker) | low_fit. Most-reachable jobs first.
    LLM calls run in parallel; all DB writes happen on this thread. Errors leave the job a candidate."""
    good = low = 0
    if limit is not None and limit <= 0:
        return good, low
    rows = store.jobs("candidate", limit=limit, order="priority")
    if not rows:
        return good, low
    auth_error: Exception | None = None

    cache = store.requirements([r.key for r in rows]) if engine == "scaledown" else {}
    corpus = cand = None
    if engine == "scaledown":
        from .market import profile_corpus
        from .sd_fit import candidate_summary

        corpus, cand = profile_corpus(profile), candidate_summary(profile)

    @job_tagged("row")
    def work_sd(row):
        """ScaleDown only: pre-check, requirements (cached or read now), then ScaleDown's judge. No Claude."""
        from .sd_fit import fit_sd, requirements_for
        from .sd_gate import prescreen

        g = prescreen(row.posting(), prefs)
        if g.skip_reason:
            return None, g, None
        req, new = requirements_for(row, cache.get(row.key))
        fit = fit_sd(profile, row.title, req, g, corpus, company=row.company_name, candidate=cand)
        return fit, g, (req if new else None)

    @job_tagged("row")
    def work(row):
        """gate=True: ScaleDown pre-check first (sd_gate.py); a verified block skips Haiku. Gate errors -> Haiku as usual."""
        g = None
        if gate:
            from ..agents.scaledown import ScaleDownError
            from .sd_gate import prescreen

            try:
                g = prescreen(row.posting(), prefs)
            except ScaleDownError:
                g = None
            if g and g.skip_reason:
                return None, g
        return score_job(profile, row.posting(), prefs, model, row.track, hint=g.hint() if g else ""), g

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(work_sd if engine == "scaledown" else work, r): r for r in rows}
        for fut in as_completed(futures):
            row = futures[fut]
            try:
                res = fut.result()
                fit, g = res[0], res[1]
                if len(res) > 2 and res[2] is not None:
                    store.save_requirements(row.key, res[2].model_dump_json())
                if g is not None:
                    store.set_gate(row.key, g.to_json())
                if fit is None:   # verified dealbreaker from the ScaleDown pre-check: Haiku skipped
                    store.set_status(row.key, "low_fit", g.skip_reason, fit_score=0,
                                     fit_json=FitScore(score=0, dealbreakers=g.blocks, dealbreaker_quotes=g.quotes,
                                                       reasons=["pre-check (ScaleDown): " + g.skip_reason]).model_dump_json())
                    low += 1
                    if on_scored:
                        on_scored(row.key, None, "skipped: " + g.skip_reason)
                    continue
            except Exception as e:
                if on_scored:
                    on_scored(row.key, None, f"{type(e).__name__}: {e}")
                if "rejected (401)" in str(e):
                    auth_error = e
                    for f in futures:
                        f.cancel()
                continue
            blocks = verified_dealbreakers(fit, row.description)
            fit.dealbreakers = blocks
            fit.dealbreaker_quotes = fit.dealbreaker_quotes[: len(blocks)] if blocks else []
            status = "scored" if fit.score >= prefs.min_fit and not blocks else "low_fit"
            note = "; ".join(blocks) if blocks else ("; ".join(fit.risks[:2]) if fit.risks else None)
            store.set_status(row.key, status, note, fit_score=fit.score, fit_json=fit.model_dump_json())
            if status == "scored":
                good += 1
            else:
                low += 1
            if on_scored:
                on_scored(row.key, fit, None)
    if auth_error:
        raise auth_error
    return good, low


def rescore(store: JobStore, statuses: tuple[str, ...] = ("low_fit",)) -> int:
    """Send already-scored jobs back to 'candidate' so new scoring rules apply to them."""
    n = 0
    for row in store.jobs(list(statuses), order="recent"):
        store.set_status(row.key, "candidate", "re-scoring with new rules", priority=early_career_priority(row.posting()))
        n += 1
    return n
