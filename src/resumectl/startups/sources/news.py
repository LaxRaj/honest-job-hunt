"""Funding news from free RSS feeds: Google News searches, TechCrunch Venture, Crunchbase News."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Iterator, Optional

from . import RawItem
from ._http import client, get, strip_html

GOOGLE_NEWS = "https://news.google.com/rss/search"
FEEDS = {"techcrunch": "https://techcrunch.com/category/venture/feed/", "crunchbase": "https://news.crunchbase.com/feed/"}
QUERIES = ['"raises" "seed round"', '"raises" "pre-seed"', '"series A" raises startup', '"seed funding" startup announces',
           '"emerges from stealth" funding', '"series A" AI startup', '"seed round" AI startup', '"seed round" developer tools']


def _date(s: Optional[str]) -> Optional[str]:
    try:
        return parsedate_to_datetime(s).astimezone(timezone.utc).date().isoformat() if s else None
    except (TypeError, ValueError):
        return None


def parse_rss(xml_text: str, source: str) -> list[RawItem]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or link or title).strip()
        desc = strip_html(it.findtext("description") or "")
        publisher = (it.findtext("source") or "").strip()
        if source == "gnews" and publisher and title.endswith(f" - {publisher}"):
            title = title[: -len(publisher) - 3]
        if desc.startswith(title[:40]):
            desc = desc[len(title):].strip(" -")
        iid = hashlib.sha1(guid.encode()).hexdigest()[:16]
        out.append(RawItem(source="news", item_id=iid, url=link, title=title, text=f"{title}. {desc}".strip(),
                           published_at=_date(it.findtext("pubDate")), structured={"feed": source, "publisher": publisher}))
    return out


def fetch(days: int = 30, queries: Optional[list[str]] = None, extra_terms: Optional[list[str]] = None) -> Iterator[RawItem]:
    """Every item from the last `days` days, deduplicated by title."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    seen: set[str] = set()
    qs = list(queries or QUERIES) + [f'"seed round" {t}' for t in (extra_terms or [])]
    with client() as c:
        batches = []
        for q in qs:
            r = get(c, GOOGLE_NEWS, {"q": f"{q} when:{min(days, 30)}d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
            if r:
                batches.append(parse_rss(r.text, "gnews"))
        for name, url in FEEDS.items():
            r = get(c, url)
            if r:
                batches.append(parse_rss(r.text, name))
    for items in batches:
        for it in items:
            key = it.title.lower()[:90]
            if key in seen or (it.published_at and it.published_at < cutoff):
                continue
            seen.add(key)
            yield it
