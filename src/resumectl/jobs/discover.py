"""Find companies (job boards) to pull jobs from, and refresh their postings.

Discovery is a web search for each ATS's hosted-board domain combined with your role keywords. The
board token in each result URL (e.g. jobs.ashbyhq.com/<token>/...) is a company. Every token found is
stored, so coverage grows on every run. Fetching a board that doesn't exist marks it dead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable

import httpx

from ..agents.target_agent import DdgsSearch, SearchAdapter
from .schemas import JobPosting
from .sources import SourceError, fetch_board, make_client
from .store import JobStore

ATS_DOMAINS: dict[str, list[str]] = {
    "greenhouse": ["boards.greenhouse.io", "job-boards.greenhouse.io"],
    "lever": ["jobs.lever.co"],
    "ashby": ["jobs.ashbyhq.com"],
    "workable": ["apply.workable.com"],
    "smartrecruiters": ["jobs.smartrecruiters.com"],
    "recruitee": ["recruitee.com"],
    "breezy": ["breezy.hr"],
}
# Extra phrasings per role for `--deep` discovery (more searches, more companies).
DEEP_MODIFIERS = ("new grad", "entry level", "early career", "founding", "junior", "2026")

_TOKEN_RE: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board\?for=([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)")),
    ("workable", re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)")),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)")),
    ("recruitee", re.compile(r"//([a-z0-9-]+)\.recruitee\.com")),
    ("breezy", re.compile(r"//([a-z0-9-]+)\.breezy\.hr")),
]
# path segments that are not company tokens
_RESERVED = {"embed", "j", "api", "v1", "jobs", "search", "apply", "oauth", "login", "privacy", "static", "assets", "en", "careers",
             "www", "app", "help", "support", "blog", "status"}


def extract_token(url: str) -> tuple[str, str] | None:
    for ats, rx in _TOKEN_RE:
        m = rx.search(url)
        if m:
            token = m.group(1).strip("/").rstrip(".")
            if token.lower() in _RESERVED or len(token) < 2:
                continue
            return ats, token
    return None


def discovery_queries(role_queries: Iterable[str], remote: bool = True, ats: Iterable[str] | None = None, deep: bool = False) -> list[str]:
    qs = []
    for role in role_queries:
        for name in ats or ATS_DOMAINS:
            domain = ATS_DOMAINS[name][0]
            qs.append(f'site:{domain} "{role}"')
            if remote:
                qs.append(f'site:{domain} "{role}" remote')
            if deep:
                qs.extend(f'site:{domain} "{role}" {m}' for m in DEEP_MODIFIERS)
    return list(dict.fromkeys(qs))


@dataclass
class DiscoverReport:
    queries: int = 0
    skipped_recent: int = 0
    urls_seen: int = 0
    new_companies: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def discover_companies(
    store: JobStore,
    role_queries: Iterable[str],
    adapter: SearchAdapter | None = None,
    max_results: int = 20,
    remote: bool = True,
    on_query: Callable[[str, int], None] | None = None,
    deep: bool = False,
) -> DiscoverReport:
    adapter = adapter or DdgsSearch()
    rep = DiscoverReport()
    all_q = discovery_queries(role_queries, remote=remote, deep=deep)
    recent = store.recent_searches(days=7)
    todo = [q for q in all_q if q not in recent]
    rep.skipped_recent = len(all_q) - len(todo)
    for i, q in enumerate(todo, 1):
        rep.queries += 1
        try:
            hits = adapter.search(q, max_results=max_results)
        except Exception as e:  # rate limit / network: keep going with what we have
            rep.errors.append(f"{q}: {type(e).__name__}: {e}")
            continue
        found = 0
        for h in hits:
            rep.urls_seen += 1
            tok = extract_token(h.url)
            if tok and store.add_company(*tok, via=f"search: {q}"):
                rep.new_companies.append(tok)
                found += 1
        store.log_search(q)
        if on_query:
            try:
                on_query(f"[{i}/{len(todo)}] {q}", found)
            except TypeError:
                on_query(q, found)
    return rep


@dataclass
class FetchReport:
    boards: int = 0
    skipped_fresh: int = 0
    dead: int = 0
    new_jobs: int = 0
    duplicates: int = 0
    closed: int = 0
    errors: list[str] = field(default_factory=list)


def fetch_all(
    store: JobStore,
    client: httpx.Client | None = None,
    want_description: Callable[[JobPosting], bool] | None = None,
    on_board: Callable[[str, str, int | None], None] | None = None,
    companies: list[tuple[str, str]] | None = None,
    workers: int = 16,
    fresh_hours: float | None = None,
) -> FetchReport:
    """Pull active boards into the store, `workers` at a time (HTTP on threads, DB writes on this thread).
    fresh_hours: skip boards fetched more recently than this. Boards that 404 are marked dead."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from datetime import datetime, timedelta, timezone

    rep = FetchReport()
    own = client is None
    client = client or make_client()
    if companies is not None:
        targets = companies
    else:
        cutoff = None
        if fresh_hours:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=fresh_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        targets = [(r["ats"], r["token"]) for r in store.companies("active")
                   if not cutoff or not r["last_fetched"] or r["last_fetched"] < cutoff]
        rep.skipped_fresh = len(store.companies("active")) - len(targets)

    def one(ats: str, token: str):
        try:
            return ats, token, fetch_board(ats, token, client, want_description=want_description), None
        except SourceError as e:
            return ats, token, None, str(e)

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for fut in as_completed([pool.submit(one, a, t) for a, t in targets]):
                ats, token, jobs, err = fut.result()
                rep.boards += 1
                if err:
                    rep.errors.append(err)
                    if on_board:
                        on_board(ats, token, None)
                    continue
                if jobs is None:
                    store.mark_company(ats, token, status="dead", job_count=0)
                    rep.dead += 1
                    if on_board:
                        on_board(ats, token, None)
                    continue
                name = jobs[0].company_name if jobs else None
                store.mark_company(ats, token, name=name, job_count=len(jobs))
                up = store.upsert_jobs(jobs)
                rep.new_jobs += up.new
                rep.duplicates += up.duplicates
                rep.closed += store.mark_closed_missing(ats, token, {j.key for j in jobs})
                if on_board:
                    on_board(ats, token, len(jobs))
    finally:
        if own:
            client.close()
    return rep


# --------------------------------------------------------------------------- probing company names → boards

PROBE_ATS = ("ashby", "greenhouse", "lever", "workable")  # most startups use one of these, in roughly this order
YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"


def slug_candidates(name: str, website: str | None = None, slug: str | None = None) -> list[str]:
    """Likely board tokens for a company: its slug, name variants and website root."""
    out: list[str] = []
    if slug:
        out.append(slug.lower())
    base = re.sub(r"\(.*?\)", "", name).strip().lower().rstrip(". ")
    base = re.sub(r"[,.]?\s+(inc|llc|ltd|corp|co|labs?|ai|hq)$", "", base)
    words = re.findall(r"[a-z0-9]+", base)
    if words:
        out += ["".join(words), "-".join(words)]
    if website:
        host = re.sub(r"^https?://(www\.)?", "", website.lower()).split("/")[0]
        root = host.split(".")[0] if host else ""
        if root:
            out.append(root)
    return [c for c in dict.fromkeys(out) if 2 <= len(c) <= 60]


@dataclass
class ProbeReport:
    companies: int = 0
    probed: int = 0
    found: list[tuple[str, str]] = field(default_factory=list)
    skipped_known: int = 0


def probe_companies(
    store: JobStore,
    companies: list[dict],
    client: httpx.Client | None = None,
    workers: int = 8,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> ProbeReport:
    """For each {"name", "website"?, "slug"?}: try board tokens on the public ATS APIs until one answers.
    Every miss is remembered in the store so a slug is never probed twice."""
    from concurrent.futures import ThreadPoolExecutor

    from .sources import BOARD_URLS

    rep = ProbeReport(companies=len(companies))
    own = client is None
    client = client or make_client()
    tried = store.probed_set()
    lock = __import__("threading").Lock()

    def probe_one(c: dict) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        misses: list[tuple[str, str]] = []
        for tok in slug_candidates(c.get("name", ""), c.get("website"), c.get("slug")):
            for ats in PROBE_ATS:
                if (ats, tok) in tried or store_has(ats, tok):
                    continue
                try:
                    r = client.get(BOARD_URLS[ats].format(t=tok))
                except httpx.HTTPError:
                    continue
                if r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        data = None
                    if data and not (isinstance(data, dict) and data.get("ok") is False):
                        return [(ats, tok)], misses
                misses.append((ats, tok))
        return [], misses

    known = {(r["ats"], r["token"].lower()) for r in store.companies("active")} | {(r["ats"], r["token"].lower()) for r in store.companies("dead")}

    def store_has(ats: str, tok: str) -> bool:
        return (ats, tok.lower()) in known

    try:
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for found, misses in pool.map(probe_one, companies):
                done += 1
                with lock:
                    rep.probed += len(misses) + len(found)
                    store.record_probes(misses)
                    for ats, tok in found:
                        if store.add_company(ats, tok, via="probe"):
                            rep.found.append((ats, tok))
                if on_progress:
                    on_progress(done, len(companies), len(rep.found))
    finally:
        if own:
            client.close()
    return rep


def yc_companies(client: httpx.Client | None = None, regions: Iterable[str] | None = None) -> list[dict]:
    """YC companies currently marked as hiring (public open dataset yc-oss.github.io)."""
    from .sources import _get_json

    own = client is None
    client = client or make_client()
    try:
        data = _get_json(client, YC_HIRING_URL) or []
    finally:
        if own:
            client.close()
    want = [r.lower() for r in regions or []]
    out = []
    for c in data:
        if c.get("status") not in (None, "Active"):
            continue
        if want and not any(w in " ".join(c.get("regions") or []).lower() for w in want):
            continue
        out.append({"name": c.get("name", ""), "website": c.get("website"), "slug": c.get("slug")})
    return out
