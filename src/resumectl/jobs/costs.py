"""The cost meter: real token usage (data/usage.jsonl, written by agents/llm.py) turned into dollars."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from ..config import CACHE_READ_MULT, CACHE_WRITE_MULT, PRICES

PURPOSE_LABELS = {
    "FitScore": "fit scoring", "AnswerPlan": "form answers", "FactMatchPlan": "reworded questions", "StandoutRubric": "role analysis",
    "DraftResume": "resume writing", "RewriteResult": "bullet rewrites", "ShortenResult": "page fit", "OutreachDraft": "outreach drafts",
    "JobRequirements": "market: reading jobs", "MarketSynthesis": "market: themes", "GapTriage": "market: gaps",
    "ProjectPlan": "market: projects",
}


SD_STEPS = {"startups": "startups", "req": "market: reading jobs", "gate": "fit pre-check", "forms": "form questions", "market": "market: gaps",
            "ingest": "resume import"}


def _label(e: dict[str, Any]) -> str:
    p = e.get("purpose", "") or "other"
    if (e.get("model") or "").startswith("composio:"):
        return "Composio · " + e["model"].split(":", 1)[1].split("_")[0].lower()
    if (e.get("model") or "").startswith("scaledown"):
        return "ScaleDown · " + SD_STEPS.get(p.split(":")[0].strip(), p)
    return PURPOSE_LABELS.get(p, p)


def price_for(model: str) -> Optional[tuple[float, float]]:
    return next((p for k, p in PRICES.items() if k in (model or "")), None)


def cost_of(e: dict[str, Any]) -> Optional[float]:
    if e.get("usd") is not None:          # priced per call (paid Composio tools), not per token
        return float(e["usd"])
    p = price_for(e.get("model", ""))
    if not p:
        return None
    cr, cw = e.get("cache_read", 0), e.get("cache_write", 0)
    fresh = max(0, e.get("input", 0) - cr - cw)  # input tokens include the cached ones
    usd_in = (fresh + cr * CACHE_READ_MULT + cw * CACHE_WRITE_MULT) * p[0] / 1e6
    return usd_in + e.get("output", 0) * p[1] / 1e6


def load_usage(path: Path, since: Optional[datetime] = None) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if since and datetime.fromisoformat(e["ts"]) < since:
            continue
        out.append(e)
    return out


@dataclass
class CostSummary:
    days: dict[str, float] = field(default_factory=dict)              # day → USD
    purposes: dict[str, float] = field(default_factory=dict)          # label → USD
    by_model: dict[str, float] = field(default_factory=dict)
    total: float = 0.0
    unpriced_calls: int = 0
    calls: int = 0
    per_job: dict[str, float] = field(default_factory=dict)           # job key → USD of its own calls
    applications: int = 0
    effective_per_application: Optional[float] = None                 # all spend ÷ applications
    own_per_application: Optional[float] = None                       # avg of submitted jobs' own calls
    today: float = 0.0


def summarize(entries: list[dict[str, Any]], applied_keys: list[str], applications_today: int = 0) -> CostSummary:
    s = CostSummary()
    days: dict[str, float] = defaultdict(float)
    purposes: dict[str, float] = defaultdict(float)
    models: dict[str, float] = defaultdict(float)
    per_job: dict[str, float] = defaultdict(float)
    today = datetime.now(timezone.utc).date().isoformat()
    for e in entries:
        s.calls += 1
        c = cost_of(e)
        if c is None:
            s.unpriced_calls += 1
            continue
        s.total += c
        days[e["ts"][:10]] += c
        purposes[_label(e)] += c
        models[e.get("model", "?")] += c
        if e.get("job"):
            per_job[e["job"]] += c
        if e["ts"][:10] == today:
            s.today += c
    s.days, s.purposes, s.by_model, s.per_job = dict(sorted(days.items())), dict(purposes), dict(models), dict(per_job)
    s.applications = len(applied_keys)
    if applied_keys:
        s.effective_per_application = s.total / len(applied_keys)
        own = [per_job.get(k, 0.0) for k in applied_keys]
        s.own_per_application = sum(own) / len(own)
    return s


def summary_for(data_dir: Path, store: Any, days: int = 7) -> CostSummary:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    entries = load_usage(data_dir / "usage.jsonl", since)
    # only applications made while the meter was running, or "per application" would be diluted by older ones
    start = min((datetime.fromisoformat(e["ts"]) for e in entries), default=since)
    start = max(start, since).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    keys = [r["key"] for r in store.db.execute("SELECT key FROM jobs WHERE status='submitted' AND applied_at >= ?", (start,))]
    return summarize(entries, keys)
