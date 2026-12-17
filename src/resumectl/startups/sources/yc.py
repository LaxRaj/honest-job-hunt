"""Y Combinator companies (free yc-oss API): recent batches are seed-stage companies by definition (YC invests at
the start of the batch), and the list is already filtered to companies that are hiring."""

from __future__ import annotations

import re
from datetime import date
from typing import Iterator

from . import RawItem
from ._http import client, get

HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"
SEASON_MONTH = {"winter": 1, "spring": 4, "summer": 6, "fall": 9, "autumn": 9}


def batch_date(batch: str) -> str | None:
    m = re.match(r"(winter|spring|summer|fall|autumn)\s+(\d{4})", (batch or "").lower())
    return f"{m.group(2)}-{SEASON_MONTH[m.group(1)]:02d}-01" if m else None


def fetch(months: int = 18, regions: tuple[str, ...] = ("United States of America", "America / Canada", "Remote")) -> Iterator[RawItem]:
    today = date.today()
    cutoff = date(today.year - (months // 12) - (1 if today.month <= months % 12 else 0),
                  (today.month - months % 12 - 1) % 12 + 1, 1).isoformat()
    with client() as c:
        r = get(c, HIRING_URL)
    for x in (r.json() if r else []):
        d = batch_date(x.get("batch", ""))
        if not d or d < cutoff or x.get("status") != "Active":
            continue
        regs = str(x.get("regions") or "")
        if regions and not any(rg in regs for rg in regions):
            continue
        text = f"{x.get('name')}: {x.get('one_liner') or ''}. {x.get('long_description') or ''}"
        yield RawItem(source="yc", item_id=str(x.get("id") or x.get("slug")), url=x.get("url") or "", title=x.get("name") or "",
                      text=text[:4000], published_at=d,
                      structured={"name": x.get("name"), "website": x.get("website"), "round": "seed",
                                  "investors": ["Y Combinator"], "location": x.get("all_locations"),
                                  "team_size": x.get("team_size"), "batch": x.get("batch"), "yc_url": x.get("url"),
                                  "building": x.get("one_liner")})


def founders(yc_url: str) -> list[dict]:
    """Founders listed on the company's YC page (allowed by ycombinator.com/robots.txt): name, title, LinkedIn."""
    import html
    import json

    if not yc_url or "ycombinator.com/companies/" not in yc_url:
        return []
    with client() as c:
        r = get(c, yc_url, attempts=2)
    m = re.search(r'data-page="([^"]+)"', r.text) if r else None
    if not m:
        return []
    try:
        comp = json.loads(html.unescape(m.group(1))).get("props", {}).get("company", {}) or {}
    except ValueError:
        return []
    return [{"name": f.get("full_name"), "title": f.get("title") or "Founder", "linkedin_url": f.get("linkedin_url"),
             "x_url": f.get("twitter_url")} for f in comp.get("founders") or [] if f.get("full_name")]
