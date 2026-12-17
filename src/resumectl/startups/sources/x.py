"""X (Twitter) funding announcements, without logging in to X:
- X's official MCP through Composio (when the user has connected it: `composio link x_mcp`)
- public search-engine results for x.com posts (free, no account)
Logged-in scraping / burner-account scrapers are deliberately not used (X terms, account bans)."""

from __future__ import annotations

import hashlib
from typing import Iterator

from . import RawItem

QUERIES = ['"raised our seed"', '"announcing our seed"', '"announcing our series a"', '"we raised" "seed round"',
           '"excited to announce" "pre-seed"']


def fetch(days: int = 14, max_results: int = 25) -> Iterator[RawItem]:
    from ...integrations import composio

    seen: set[str] = set()
    if composio.connected("x_mcp"):
        from datetime import datetime, timedelta, timezone

        start = (datetime.now(timezone.utc) - timedelta(days=min(days, 7))).strftime("%Y-%m-%dT%H:%M:%SZ")
        for q in QUERIES:
            try:
                res = composio.execute("X_MCP_SEARCH_POSTS_ALL", {"query": f"{q} -is:retweet lang:en", "max_results": max_results,
                                                                    "start_time": start, "post.fields": "created_at,author_id",
                                                                    "expansions": "author_id", "user.fields": "name,username,url,description"})
            except composio.ComposioError:
                break
            for p in (res.get("data") or {}).get("data", []) if isinstance(res.get("data"), dict) else []:
                if p.get("id") in seen:
                    continue
                seen.add(p["id"])
                yield RawItem(source="x", item_id=p["id"], url=p.get("url") or f"https://x.com/i/status/{p['id']}",
                              title=p.get("text", "")[:120], text=p.get("text", ""), published_at=(p.get("created_at") or "")[:10],
                              structured={"author_id": p.get("author_id")})
    from ...agents.target_agent import DdgsSearch
    from ...jobs.outreach import polite_search

    ddg = DdgsSearch()
    for q in QUERIES:
        for h in polite_search(ddg, f"site:x.com {q}", max_results=15):
            iid = hashlib.sha1(h.url.encode()).hexdigest()[:16]
            if iid in seen or "/status/" not in h.url:
                continue
            seen.add(iid)
            yield RawItem(source="x", item_id=iid, url=h.url, title=h.title[:160], text=f"{h.title}. {h.snippet}")
