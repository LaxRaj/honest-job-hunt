"""Turn one job-posting URL into JD text, for the dashboard's Build tab.

Order: a known ATS board API (exact, structured) → schema.org JobPosting JSON-LD (most career sites embed it)
→ the page's visible text. A thin result is an error, never a resume built on a login wall or a JS shell.
LinkedIn / Indeed are refused outright (we don't scrape them); paste the text instead.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from .discover import extract_token
from .sources import SourceError, USER_AGENT, fetch_board, html_to_text

MIN_CHARS = 300
REFUSED_HOSTS = ("linkedin.com", "indeed.com")


class FetchError(RuntimeError):
    pass


@dataclass
class FetchedJob:
    title: str
    company: str
    text: str
    url: str
    source: str  # "ats" | "json-ld" | "page"


def _client() -> httpx.Client:
    return httpx.Client(timeout=20, follow_redirects=True,
                        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/json"})


def _host_refused(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in REFUSED_HOSTS)


# --------------------------------------------------------------------------- 1. known ATS


def _from_ats(url: str, client: httpx.Client) -> FetchedJob | None:
    hit = extract_token(url)
    if not hit:
        return None
    ats, token = hit
    try:
        jobs = fetch_board(ats, token, client=client, want_description=lambda j: j.job_id in url)
    except SourceError:
        return None
    norm = url.split("?")[0].rstrip("/")
    for j in jobs or []:
        if j.job_id and (j.job_id in url or norm in (j.url.split("?")[0].rstrip("/"), j.apply_url.split("?")[0].rstrip("/"))):
            if len(j.description_text) >= MIN_CHARS:
                return FetchedJob(j.title, j.company_name, j.description_text, url, "ats")
    return None


# --------------------------------------------------------------------------- 2. JSON-LD


_LD_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)


def _walk(node: Any):
    if isinstance(node, list):
        for x in node:
            yield from _walk(x)
    elif isinstance(node, dict):
        yield node
        for k in ("@graph", "mainEntity", "itemListElement"):
            if k in node:
                yield from _walk(node[k])


def _is_posting(d: dict) -> bool:
    t = d.get("@type")
    return t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t)


def parse_json_ld(page: str) -> tuple[str, str, str] | None:
    """(title, company, text) from the first schema.org JobPosting on the page."""
    for block in _LD_RE.findall(page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for d in _walk(data):
            if not _is_posting(d):
                continue
            org = d.get("hiringOrganization")
            company = org.get("name", "") if isinstance(org, dict) else (org if isinstance(org, str) else "")
            text = html_to_text(d.get("description") or "")
            if text:
                return str(d.get("title") or "").strip(), str(company).strip(), text
    return None


# --------------------------------------------------------------------------- 3. visible page text


class _Visible(HTMLParser):
    """Visible text only: drops script/style/nav/footer/header/noscript/svg/template subtrees."""

    SKIP = {"script", "style", "noscript", "svg", "template", "nav", "footer", "header", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.depth = 0
        self.keep: list[str] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.depth += 1
        elif not self.depth:
            self.keep.append(self.get_starttag_text() or "")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if not self.depth and tag not in self.SKIP:
            self.keep.append(self.get_starttag_text() or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP:
            self.depth = max(0, self.depth - 1)
        elif not self.depth:
            self.keep.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if not self.depth:
            self.keep.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self.depth:
            self.keep.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self.depth:
            self.keep.append(f"&#{name};")


def visible_text(page: str) -> tuple[str, str]:
    """(page title, visible text)."""
    p = _Visible()
    p.feed(page)
    return re.sub(r"\s+", " ", p.title).strip(), html_to_text("".join(p.keep))


# --------------------------------------------------------------------------- entry point


def fetch_job_url(url: str, client: httpx.Client | None = None) -> FetchedJob:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise FetchError("That doesn't look like a link (it should start with http:// or https://).")
    if _host_refused(url):
        raise FetchError("LinkedIn and Indeed pages aren't fetched. Open the posting, copy the description, and use Paste JD.")
    own = client is None
    client = client or _client()
    try:
        hit = _from_ats(url, client)
        if hit:
            return hit
        try:
            r = client.get(url)
        except httpx.HTTPError as e:
            raise FetchError(f"Couldn't load the page ({e}). Paste the description instead.") from e
        if r.status_code >= 400:
            raise FetchError(f"The page answered HTTP {r.status_code}. Paste the description instead.")
        page = r.text
        ld = parse_json_ld(page)
        if ld and len(ld[2]) >= MIN_CHARS:
            return FetchedJob(ld[0], ld[1], ld[2], url, "json-ld")
        title, text = visible_text(page)
        if len(text) < MIN_CHARS:
            raise FetchError("The page had almost no readable text (it may need a login or JavaScript). "
                             "Paste the description instead.")
        return FetchedJob(title, "", text, url, "page")
    finally:
        if own:
            client.close()
