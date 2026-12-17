"""Public job-board APIs (no auth, no scraping of HTML pages).

Each ATS has a pure `parse_<ats>(token, payload)` (unit-tested against recorded JSON) and a shared
`fetch_board(ats, token)` that does the HTTP. LinkedIn/Indeed are deliberately not supported: their
terms forbid scraping and they block it.
"""

from __future__ import annotations

import html
import re
import time
from html.parser import HTMLParser
from typing import Any, Callable

import httpx

from .schemas import ATS_NAMES, JobPosting

USER_AGENT = "resumectl/0.1 (personal job search; +https://github.com/LaxRaj/honest-job-hunt)"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)

BOARD_URLS: dict[str, str] = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{t}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{t}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{t}?includeCompensation=true",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{t}?details=true",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{t}/postings?limit=100",
    "recruitee": "https://{t}.recruitee.com/api/offers/",
    "breezy": "https://{t}.breezy.hr/json",
}
SR_POSTING_URL = "https://api.smartrecruiters.com/v1/companies/{t}/postings/{id}"


class SourceError(RuntimeError):
    pass


# --------------------------------------------------------------------------- html → text


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "tr", "ul", "ol", "section"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    if "&lt;" in raw:  # Greenhouse double-escapes its HTML
        raw = html.unescape(raw)
    p = _TextExtractor()
    p.feed(raw)
    text = html.unescape("".join(p.parts)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def _is_remote(*vals: Any) -> bool:
    return any(isinstance(v, str) and "remote" in v.lower() for v in vals)


def _ms_to_iso(ms: Any) -> str | None:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ms) / 1000))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- parsers


def parse_greenhouse(token: str, payload: dict) -> list[JobPosting]:
    out = []
    for j in payload.get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        meta_vals = [m.get("value") for m in j.get("metadata") or [] if isinstance(m.get("value"), str)]
        out.append(
            JobPosting(
                ats="greenhouse",
                company_token=token,
                company_name=j.get("company_name") or token,
                job_id=str(j["id"]),
                title=j.get("title", "").strip(),
                location=loc,
                remote=_is_remote(loc, *meta_vals),
                url=j.get("absolute_url", ""),
                apply_url=j.get("absolute_url", ""),
                description_text=html_to_text(j.get("content")),
                posted_at=j.get("first_published") or j.get("updated_at"),
                departments=[d.get("name", "") for d in j.get("departments") or []],
            )
        )
    return out


def parse_lever(token: str, payload: list) -> list[JobPosting]:
    out = []
    for j in payload if isinstance(payload, list) else []:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        lists = "\n".join(f"{x.get('text', '')}\n{html_to_text(x.get('content'))}" for x in j.get("lists") or [])
        desc = "\n\n".join(
            s for s in (j.get("descriptionPlain") or html_to_text(j.get("description")), lists, j.get("additionalPlain")) if s
        )
        sal = j.get("salaryRange") or {}
        salary = (
            f"{sal.get('currency', '')} {sal.get('min', '')}–{sal.get('max', '')} {sal.get('interval', '')}".strip()
            if sal.get("min")
            else None
        )
        out.append(
            JobPosting(
                ats="lever",
                company_token=token,
                company_name=token.replace("-", " ").title(),
                job_id=j["id"],
                title=(j.get("text") or "").strip(),
                location=loc or "",
                remote=_is_remote(loc, j.get("workplaceType"), cats.get("commitment")),
                url=j.get("hostedUrl", ""),
                apply_url=j.get("applyUrl") or j.get("hostedUrl", ""),
                description_text=desc,
                posted_at=_ms_to_iso(j.get("createdAt")),
                salary=salary,
                departments=[x for x in (cats.get("team"), cats.get("department")) if x],
            )
        )
    return out


def parse_ashby(token: str, payload: dict) -> list[JobPosting]:
    out = []
    for j in payload.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        comp = (j.get("compensation") or {}).get("compensationTierSummary") if j.get("shouldDisplayCompensationOnJobPostings") else None
        out.append(
            JobPosting(
                ats="ashby",
                company_token=token,
                company_name=token.replace("-", " ").title(),
                job_id=j["id"],
                title=(j.get("title") or "").strip(),
                location="; ".join(x for x in locs if x),
                # isRemote is true even for hybrid roles; workplaceType is authoritative when present
                remote=(j["workplaceType"] == "Remote") if j.get("workplaceType") else bool(j.get("isRemote")) or _is_remote(*locs),
                url=j.get("jobUrl", ""),
                apply_url=j.get("applyUrl") or j.get("jobUrl", ""),
                description_text=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
                posted_at=j.get("publishedAt"),
                salary=comp,
                departments=[x for x in (j.get("department"), j.get("team")) if x],
            )
        )
    return out


def parse_workable(token: str, payload: dict) -> list[JobPosting]:
    out = []
    name = payload.get("name") or token
    for j in payload.get("jobs", []):
        loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
        out.append(
            JobPosting(
                ats="workable",
                company_token=token,
                company_name=name,
                job_id=j.get("shortcode") or j.get("code") or j["url"],
                title=(j.get("title") or "").strip(),
                location=loc,
                remote=bool(j.get("telecommuting")) or _is_remote(loc, j.get("title")),
                url=j.get("url") or j.get("shortlink", ""),
                apply_url=j.get("application_url") or j.get("url", ""),
                description_text=html_to_text(j.get("description")),
                posted_at=j.get("published_on") or j.get("created_at"),
                departments=[j["department"]] if j.get("department") else [],
            )
        )
    return out


def sr_description(posting: dict) -> str:
    sections = (posting.get("jobAd") or {}).get("sections") or {}
    parts = []
    for key in ("jobDescription", "qualifications", "additionalInformation"):
        s = sections.get(key) or {}
        if s.get("text"):
            parts.append(f"{s.get('title', '')}\n{html_to_text(s['text'])}".strip())
    return "\n\n".join(parts)


def parse_smartrecruiters(token: str, payload: dict) -> list[JobPosting]:
    """List endpoint has no description; `fetch_board` fills it from the per-posting endpoint."""
    out = []
    for j in payload.get("content", []):
        loc = j.get("location") or {}
        loc_s = ", ".join(x for x in (loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()) if x)
        company = (j.get("company") or {}).get("name") or token
        jid = str(j["id"])
        url = f"https://jobs.smartrecruiters.com/{token}/{jid}"
        out.append(
            JobPosting(
                ats="smartrecruiters",
                company_token=token,
                company_name=company,
                job_id=jid,
                title=(j.get("name") or "").strip(),
                location=loc_s,
                remote=bool(loc.get("remote")) or _is_remote(loc_s),
                url=url,
                apply_url=url,
                posted_at=j.get("releasedDate"),
                departments=[d for d in [(j.get("department") or {}).get("label")] if d],
            )
        )
    return out


def parse_recruitee(token: str, payload: dict) -> list[JobPosting]:
    out = []
    for j in payload.get("offers", []):
        if j.get("status") not in (None, "published"):
            continue
        desc = "\n\n".join(html_to_text(j.get(k)) for k in ("description", "requirements") if j.get(k))
        sal = j.get("salary") or {}
        salary = f"{sal.get('currency', '')} {sal.get('min', '')}–{sal.get('max', '')} / {sal.get('period', '')}".strip() if sal.get("min") else None
        url = j.get("careers_url") or f"https://{token}.recruitee.com/o/{j.get('slug')}"
        out.append(JobPosting(
            ats="recruitee", company_token=token, company_name=j.get("company_name") or token,
            job_id=str(j["id"]), title=(j.get("title") or "").strip(), location=j.get("location") or "",
            remote=bool(j.get("remote")), url=url, apply_url=j.get("careers_apply_url") or url,
            description_text=desc, posted_at=(j.get("published_at") or "").replace(" UTC", "Z").replace(" ", "T") or None,
            salary=salary, departments=[j["department"]] if j.get("department") else [],
        ))
    return out


def parse_breezy(token: str, payload: list) -> list[JobPosting]:
    """Listing has no description; `fetch_board` fills it from the posting page for jobs that pass filters."""
    out = []
    for j in payload if isinstance(payload, list) else []:
        loc = j.get("location") or {}
        parts = [loc.get("city"), (loc.get("state") or {}).get("name") if isinstance(loc.get("state"), dict) else loc.get("state"),
                 (loc.get("country") or {}).get("name") if isinstance(loc.get("country"), dict) else loc.get("country")]
        loc_s = ", ".join(p for p in parts if p)
        company = (j.get("company") or {}).get("name") or token
        out.append(JobPosting(
            ats="breezy", company_token=token, company_name=company, job_id=str(j.get("id") or j.get("friendly_id")),
            title=(j.get("name") or "").strip(), location=loc_s, remote=bool(loc.get("is_remote")) or _is_remote(loc_s, j.get("name")),
            url=j.get("url", ""), apply_url=(j.get("url", "").rstrip("/") + "/apply") if j.get("url") else "",
            posted_at=j.get("published_date"), salary=j.get("salary") or None,
            departments=[j["department"]] if j.get("department") else [],
        ))
    return out


def breezy_description(page_html: str) -> str:
    m = re.search(r'<div class="description"[^>]*>(.*?)</div>\s*(?:<div class="apply|<div class="footer|</section)', page_html, re.S)
    if not m:
        m = re.search(r'<div class="description"[^>]*>(.*)', page_html, re.S)
    return html_to_text(m.group(1))[:20000] if m else ""


PARSERS: dict[str, Callable[[str, Any], list[JobPosting]]] = {
    "recruitee": parse_recruitee,
    "breezy": parse_breezy,
    "greenhouse": parse_greenhouse,
    "lever": parse_lever,
    "ashby": parse_ashby,
    "workable": parse_workable,
    "smartrecruiters": parse_smartrecruiters,
}


# --------------------------------------------------------------------------- HTTP


def make_client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, follow_redirects=True)


def _get_json(client: httpx.Client, url: str, attempts: int = 3) -> Any | None:
    """JSON body, None for 404 / 'not found' boards. Retries 429/5xx with backoff."""
    for i in range(attempts):
        try:
            r = client.get(url)
        except httpx.HTTPError as e:
            if i == attempts - 1:
                raise SourceError(f"{url}: {e}") from e
            time.sleep(1.5 * (i + 1))
            continue
        if r.status_code == 404:
            return None
        if r.status_code in (429, 500, 502, 503, 504) and i < attempts - 1:
            time.sleep(2.0 * (i + 1))
            continue
        if r.status_code >= 400:
            raise SourceError(f"{url}: HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError as e:
            raise SourceError(f"{url}: not JSON") from e
        if isinstance(data, dict) and data.get("ok") is False:  # Lever's {"ok": false, "error": "Document not found"}
            return None
        return data
    return None


def fetch_board(ats: str, token: str, client: httpx.Client | None = None, want_description: Callable[[JobPosting], bool] | None = None) -> list[JobPosting] | None:
    """All open jobs on one company's board, or None if the board doesn't exist.

    `want_description` limits SmartRecruiters' per-posting detail calls to jobs that pass the cheap filters.
    """
    if ats not in ATS_NAMES:
        raise SourceError(f"unknown ATS '{ats}'")
    own = client is None
    client = client or make_client()
    try:
        data = _get_json(client, BOARD_URLS[ats].format(t=token))
        if data is None:
            return None
        jobs = PARSERS[ats](token, data)
        if ats == "smartrecruiters":
            for j in jobs:
                if want_description and not want_description(j):
                    continue
                detail = _get_json(client, SR_POSTING_URL.format(t=token, id=j.job_id))
                if detail:
                    j.description_text = sr_description(detail)
                    j.apply_url = detail.get("applyUrl") or j.apply_url
                    j.url = detail.get("postingUrl") or j.url
        if ats == "breezy":
            for j in jobs:
                if want_description and not want_description(j):
                    continue
                try:
                    r = client.get(j.url, headers={"Accept": "text/html"})
                    if r.status_code == 200:
                        j.description_text = breezy_description(r.text)
                except httpx.HTTPError:
                    pass
        return jobs
    finally:
        if own:
            client.close()
