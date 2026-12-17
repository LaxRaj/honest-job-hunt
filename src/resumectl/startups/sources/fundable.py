"""Fundable funding-round feed through Composio. PAID ($0.06 per returned row): only with startups.allow_paid."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Iterator

from . import RawItem

TYPES = {"pre_seed": {"type": "SEED", "pre": True}, "seed": {"type": "SEED"}, "series_a": {"type": "SERIES_A"}}


def fetch(days: int = 30, rounds: tuple[str, ...] = ("pre_seed", "seed", "series_a"), rows: int = 25) -> Iterator[RawItem]:
    from ...integrations import composio

    res = composio.execute("TRYFUNDABLE_SEARCH_DEALS", {
        "deal": {"date_start": (date.today() - timedelta(days=days)).isoformat(), "date_end": date.today().isoformat(),
                 "financing_types": [TYPES[r] for r in rounds if r in TYPES]},
        "sort_by": "most_recent_deal", "page_size": rows}, paid_units=rows)
    data = res.get("data") or {}
    for d in data.get("deals") or data.get("data") or data.get("results") or []:
        comp = d.get("company") or {}
        name = comp.get("name") or d.get("company_name")
        if not name:
            continue
        yield RawItem(source="fundable", item_id=str(d.get("id")), url=comp.get("website") or "", title=f"{name} raised",
                      text=str(d)[:3000], published_at=(d.get("announced_on") or d.get("date") or "")[:10],
                      structured={"name": name, "website": comp.get("website"), "round": (d.get("financing_type") or "").lower(),
                                  "amount_usd": d.get("size_usd") or d.get("money_raised")})
