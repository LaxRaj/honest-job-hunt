"""Find people to reach out to for each application, and draft notes the user sends themselves.

Contacts come only from public web-search results (titles like "Jane Doe - Recruiter - Acme | LinkedIn").
LinkedIn itself is never fetched or scraped. Email addresses are pattern GUESSES, always labelled unverified.
Nothing is ever sent automatically.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from pydantic import BaseModel, Field

from ..agents.llm import ModelLike, run_structured, job_tagged
from ..agents.target_agent import DdgsSearch, SearchAdapter, SearchHit
from ..prompts.jobs import candidate_digest
from ..prompts.outreach import OUTREACH_SYSTEM, build_outreach_prompt
from ..schemas import MasterProfile
from ..validator import scan_text_for_slop
from .store import JobRow, JobStore


class OutreachDraft(BaseModel):
    subject: str = Field(description="Under 60 characters")
    email_body: str = Field(description="60-120 words, first-person, signed with the candidate's name")
    linkedin_note: str = Field(description="Under 280 characters")


IGNORE_DOMAINS = {
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com", "recruitee.com", "breezy.hr",
    "linkedin.com", "twitter.com", "x.com", "facebook.com", "instagram.com", "youtube.com", "glassdoor.com", "indeed.com",
    "github.com", "medium.com", "wikipedia.org", "crunchbase.com", "google.com", "apple.com", "bit.ly", "eeoc.gov",
    "dol.gov", "e-verify.gov", "uscis.gov", "ycombinator.com", "notion.site", "notion.so", "docs.google.com",
}
KIND_WORDS = [
    ("recruiter", re.compile(r"recruit|talent|sourcer|people\s+partner|hr\b|human\s+resources", re.I)),
    ("founder", re.compile(r"founder|ceo\b|cto\b|chief", re.I)),
    ("hiring_manager", re.compile(r"manager|head\s+of|lead\b|director|vp\b|engineering", re.I)),
]
_TITLE_SPLIT = re.compile(r"\s+[-–—|]\s+")


@dataclass
class Contact:
    name: str
    title: str
    linkedin_url: str
    kind: str
    source: str


def parse_linkedin_hit(hit: SearchHit, company: str) -> Contact | None:
    """'Jane Doe - Technical Recruiter - Acme | LinkedIn' → Contact, only if the headline/snippet says they work at
    `company` (not merely that the company name appears somewhere, e.g. inside a person's name)."""
    if not re.search(r"linkedin\.com/in/[A-Za-z0-9_%-]+", hit.url):
        return None
    title = re.split(r"\s*\|\s*|\.\.\.|…", hit.title)[0].strip()  # result titles are sometimes merged
    parts = [p.strip() for p in _TITLE_SPLIT.split(title) if p.strip()]
    if len(parts) < 2:
        return None
    name, rest = parts[0], " - ".join(parts[1:])
    if not re.fullmatch(r"[A-Za-zÀ-ÿ'.\- ]{3,60}", name) or not 2 <= len(name.split()) <= 4:
        return None
    comp = re.sub(r"[^a-z0-9 ]", "", company.lower()).strip()
    if not comp or comp in name.lower():
        return None
    norm = lambda t: re.sub(r"[^a-z0-9@ ]", " ", t.lower())  # noqa: E731
    in_headline = re.search(rf"(^|\s|@){re.escape(comp)}(\s|$)", norm(rest))
    in_snippet = re.search(rf"(\bat|@|\bexperience:?)\s*{re.escape(comp)}\b", norm(hit.snippet[:300]))
    if not (in_headline or in_snippet):
        return None  # can't confirm they work there → skip rather than guess
    role = parts[1] if comp not in parts[1].lower() or len(parts) == 2 else parts[1]
    role = re.sub(rf"\s*(@|at)\s*{re.escape(company)}.*$", "", role, flags=re.I).strip() or role
    kind = next((k for k, rx in KIND_WORDS if rx.search(role)), "other")
    url = re.search(r"https?://[a-z]{0,3}\.?linkedin\.com/in/[A-Za-z0-9_%-]+", hit.url)
    return Contact(name=name, title=role[:120], linkedin_url=url.group(0) if url else hit.url, kind=kind, source="")


def contact_queries(company: str, track: str | None, small: bool) -> list[tuple[str, str]]:
    qs = [("recruiter", f'site:linkedin.com/in "{company}" (recruiter OR "talent acquisition" OR "technical recruiter")')]
    role = (track or "engineering").split()[0]
    qs.append(("hiring_manager", f'site:linkedin.com/in "{company}" ("{role}" manager OR lead OR head)'))
    if small:
        qs.append(("founder", f'site:linkedin.com/in "{company}" (founder OR CEO OR CTO)'))
    return qs


def domain_from_text(text: str) -> Optional[str]:
    hosts = re.findall(r"https?://(?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)", text.lower())
    roots = []
    for h in hosts:
        parts = h.split(".")
        root = ".".join(parts[-2:]) if len(parts[-1]) > 2 or len(parts) < 3 else ".".join(parts[-3:])
        if root not in IGNORE_DOMAINS and not any(root.endswith(d) for d in IGNORE_DOMAINS):
            roots.append(root)
    return Counter(roots).most_common(1)[0][0] if roots else None


def find_domain(job: JobRow, adapter: SearchAdapter | None) -> Optional[str]:
    d = domain_from_text(job.description)
    if d or adapter is None:
        return d
    try:
        hits = adapter.search(f"{job.company_name} official website", max_results=5)
    except Exception:
        return None
    return domain_from_text(" ".join(h.url for h in hits))


def email_guesses(name: str, domain: str | None) -> list[str]:
    if not domain:
        return []
    parts = [re.sub(r"[^a-z]", "", p.lower()) for p in name.split()]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return []
    first, last = parts[0], parts[-1]
    return [f"{first}@{domain}", f"{first}.{last}@{domain}", f"{first[0]}{last}@{domain}", f"{first}{last[0]}@{domain}"]


SEARCH_GAP_S = 2.0  # free search engines throttle bursts; space queries out


def polite_search(adapter: SearchAdapter, q: str, max_results: int = 10) -> list[SearchHit]:
    import time

    for attempt in range(2):
        time.sleep(SEARCH_GAP_S * (1 + 2 * attempt))
        try:
            return adapter.search(q, max_results=max_results)
        except Exception:
            continue
    return []


def find_contacts(job: JobRow, adapter: SearchAdapter, max_contacts: int = 3, small: bool = True) -> list[Contact]:
    found: dict[str, Contact] = {}
    for kind, q in contact_queries(job.company_name, job.track, small):
        hits = polite_search(adapter, q)
        cands = [c for c in (parse_linkedin_hit(h, job.company_name) for h in hits) if c and c.linkedin_url not in found]
        best = next((c for c in cands if c.kind == kind), None) or (cands[0] if cands else None)
        if best:  # one per query keeps a mix: recruiter + manager (+ founder)
            best.source = q
            if best.kind == "other":
                best.kind = kind
            found[best.linkedin_url] = best
        if len(found) >= max_contacts:
            break
    return list(found.values())[:max_contacts]


def _draft_problems(d: OutreachDraft) -> list[str]:
    probs = [f"banned phrasing: {', '.join(sorted(set(slop)))}" for slop in [scan_text_for_slop(f"{d.subject} {d.email_body} {d.linkedin_note}")] if slop]
    words = len(d.email_body.split())
    if words > 140:
        probs.append(f"email is {words} words (max 120)")
    if len(d.linkedin_note) > 300:
        probs.append(f"LinkedIn note is {len(d.linkedin_note)} chars (max 300)")
    if len(d.subject) > 80:
        probs.append("subject too long")
    if "!" in d.email_body:
        probs.append("no exclamation marks")
    return probs


@job_tagged("job")
def template_draft(profile: MasterProfile, job: JobRow, c: Contact) -> OutreachDraft:
    """ScaleDown-only mode: no writing model. A fixed template whose one specific line is copied verbatim from the
    Brag Bank entry that shares the most skills with this posting."""
    from .market import _ALIAS_GROUPS, _skill_rx

    jd = job.description or ""
    wanted = [k for k in _ALIAS_GROUPS if _skill_rx(k).search(jd)]

    def overlap(b) -> int:
        text = " ".join([b.title, b.organization, b.raw_dump, *b.technical_mechanisms, *b.metrics_and_proxies])
        return sum(1 for k in wanted if _skill_rx(k).search(text))

    best = max((b for b in profile.brags if b.entry_type in ("experience", "project")), key=overlap, default=None)
    fact = ""
    if best:
        line = (best.metrics_and_proxies or best.technical_mechanisms or [best.title])[0].strip().rstrip(".")
        fact = f"Most relevant: {best.title} at {best.organization}: {line}." if best.organization else f"Most relevant: {line}."
    first = (c.name or "").split()[0] if c.name and not c.name.startswith("(") else "there"
    me = profile.contact.name or ""
    applied = "I just applied for" if job.status == "submitted" else "I'm applying for"
    body = (f"Hi {first},\n\n{applied} the {job.title} role at {job.company_name}. {fact}\n\n"
            f"If you're open to it, I'd value 10 minutes to hear what the team needs most.\n\nThanks,\n{me}").replace("  ", " ")
    note = f"Hi {first}, {applied.lower()} the {job.title} role at {job.company_name}. {fact}"[:278]
    return OutreachDraft(subject=f"{job.title} application: {me}".strip()[:59], email_body=body, linkedin_note=note)


def draft_message(profile: MasterProfile, job: JobRow, c: Contact, model: ModelLike) -> OutreachDraft | None:
    if model is None:
        return template_draft(profile, job, c)
    prompt = build_outreach_prompt(
        candidate_digest(profile), c.name, c.title, c.kind, job.company_name, job.title, job.description,
        applied=job.status == "submitted", candidate_name=profile.contact.name,
    )
    for _ in range(2):
        d = run_structured(OutreachDraft, OUTREACH_SYSTEM, prompt, model, effort="low", cache=True)
        probs = _draft_problems(d)
        if not probs:
            return d
        prompt += f"\n\nYour last draft had problems: {'; '.join(probs)}. Rewrite it."
    return None


@dataclass
class OutreachReport:
    jobs: int = 0
    contacts: int = 0
    drafts: int = 0
    notes: list[str] = field(default_factory=list)


def run_outreach(
    store: JobStore,
    profile: MasterProfile,
    model: ModelLike,
    adapter: SearchAdapter | None = None,
    limit: int = 20,
    on_job: Callable[[str, int], None] | None = None,
    min_fit: int = 0,
) -> OutreachReport:
    adapter = adapter or DdgsSearch()
    rep = OutreachReport()
    for job in store.jobs_needing_outreach(limit, min_fit=min_fit):
        rep.jobs += 1
        company_jobs = sum(1 for r in store.companies() if (r["name"] or "").lower() == job.company_name.lower() and (r["job_count"] or 0) > 200)
        contacts = find_contacts(job, adapter, small=company_jobs == 0)
        domain = find_domain(job, adapter) if contacts else None
        for c in contacts:
            cid = store.add_contact(job.key, job.company_name, c.name, c.title, c.linkedin_url,
                                    email_guesses(c.name, domain), domain, c.kind, c.source)
            if not cid:
                continue
            rep.contacts += 1
            try:
                d = draft_message(profile, job, c, model)
            except Exception as e:
                rep.notes.append(f"{job.company_name}/{c.name}: draft failed: {e}")
                continue
            if d:
                store.save_draft(cid, d.subject.strip(), d.email_body.strip(), d.linkedin_note.strip())
                rep.drafts += 1
        if not contacts:  # remember we looked, so the job isn't searched again every run
            store.add_contact(job.key, job.company_name, "(no public contact found)", "", f"none:{job.key}", [], None, "none", "searched")
        if on_job:
            on_job(f"{job.company_name} — {job.title}", len(contacts))
    return rep


# ------------------------------------------------------------------ today's list + follow-ups

FOLLOW_UP_DAYS = 5
SEND_PER_DAY = 10


def follow_up_text(name: str, role: str, company: str) -> tuple[str, str]:
    """A short, plain nudge (no model call). Returns (subject, body)."""
    first = (name or "").split()[0] if name else "there"
    return (f"Re: {role[:60]} application",
            f"Hi {first},\n\nFollowing up on my note about the {role} role at {company}. I'm still very interested, and happy "
            f"to share more about my work or set up a quick call whenever suits you. If someone else owns this hire, a pointer "
            f"would help a lot.\n\nThanks again,")


def outreach_today(store: JobStore, now: datetime | None = None, limit: int = SEND_PER_DAY) -> dict[str, list[dict]]:
    """send: drafted messages worth sending today (applied jobs first, then best fit).
    follow: sent FOLLOW_UP_DAYS+ days ago, no reply, not yet followed up."""
    import json as _json
    from datetime import timedelta

    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=FOLLOW_UP_DAYS)).isoformat(timespec="seconds").replace("+00:00", "Z")
    fits = {r["key"]: r["fit_score"] or 0 for r in store.db.execute("SELECT key, fit_score FROM jobs")}
    send, follow = [], []
    for r in store.outreach_rows():
        d = dict(r)
        d["email_guesses"] = _json.loads(d.get("email_guesses") or "[]")
        d["fit"] = fits.get(d.get("job_key"), 0)
        if d["status"] == "drafted":
            send.append(d)
        elif d["status"] == "sent" and (d.get("sent_at") or d["updated_at"]) <= cutoff and not d.get("followed_up_at"):
            d["follow_subject"], d["follow_body"] = follow_up_text(d.get("name") or "", d.get("job_title") or "the", d.get("company_name") or "")
            follow.append(d)
    send.sort(key=lambda d: (d.get("job_status") != "submitted", -d["fit"], -d["id"]))
    return {"send": send[:limit], "follow": follow, "drafted_total": len(send)}
