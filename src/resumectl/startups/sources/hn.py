"""Hacker News via the free Algolia API: 'Launch HN' posts (YC companies announcing) and 'Who is hiring' comments
that mention a seed / Series A raise."""

from __future__ import annotations

import re
import time
from typing import Iterator

from . import RawItem
from ._http import client, get, strip_html

API = "https://hn.algolia.com/api/v1"
FUNDED = re.compile(r"\b(seed|pre-seed|series a|raised|backed by|yc [wsfx]\d\d|\(yc [wsfx]\d\d\))", re.I)


def fetch(days: int = 60, hiring: bool = True) -> Iterator[RawItem]:
    since = int(time.time()) - days * 86400
    with client() as c:
        r = get(c, f"{API}/search_by_date", {"query": '"Launch HN"', "tags": "story",
                                             "numericFilters": f"created_at_i>{since}", "hitsPerPage": 200})
        for h in (r.json().get("hits", []) if r else []):
            title = h.get("title") or ""
            if not title.startswith("Launch HN"):
                continue
            body = strip_html(h.get("story_text") or "")
            yield RawItem(source="hn", item_id=h["objectID"], url=h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}",
                          title=title, text=f"{title}\n{body}"[:6000], published_at=(h.get("created_at") or "")[:10],
                          structured={"kind": "launch", "hn_url": f"https://news.ycombinator.com/item?id={h['objectID']}"})
        if not hiring:
            return
        r = get(c, f"{API}/search_by_date", {"query": '"Ask HN: Who is hiring"', "tags": "story,author_whoishiring", "hitsPerPage": 1})
        hits = r.json().get("hits", []) if r else []
        if not hits:
            return
        thread = hits[0]["objectID"]
        page = 0
        while page < 10:
            r = get(c, f"{API}/search", {"tags": f"comment,story_{thread}", "hitsPerPage": 200, "page": page})
            data = r.json() if r else {}
            for h in data.get("hits", []):
                text = strip_html(h.get("comment_text") or "")
                if not FUNDED.search(text) or h.get("parent_id") != int(thread):
                    continue
                first = text.split("\n")[0][:200]
                yield RawItem(source="hn", item_id=h["objectID"], url=f"https://news.ycombinator.com/item?id={h['objectID']}",
                              title=first, text=text[:5000], published_at=(h.get("created_at") or "")[:10],
                              structured={"kind": "hiring"})
            page += 1
            if page >= data.get("nbPages", 0):
                break
