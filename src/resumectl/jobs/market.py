"""Reverse-engineer the market: what the ideal candidate for a role track looks like, and how to get there honestly.

1. extract   one cheap model call per job description → JobRequirements, stored in the DB (never paid twice)
2. aggregate skills by share of jobs (must vs nice), years, degree, domains; recurring proof signals clustered
3. gaps      each top skill is `evidenced` only if it literally appears in your profile (decided in code, never by
             a model); otherwise a model triages it as `ask` (plausible: we'll ask you) or `missing`
4. unlocks   per gap: jobs where it's a must-have and at most one other must-have is unevidenced
5. projects  for the top missing gaps: a small project that would make the gap truthfully claimable *once done*

Nothing here writes to your Brag Bank except `record_used` / `record_new_project`, with your own words.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..agents.llm import ModelLike, run_structured
from ..prompts.jobs import candidate_digest
from ..prompts.market import (
    EXTRACT_SYSTEM, PROJECT_SYSTEM, SYNTH_SYSTEM, TRIAGE_SYSTEM,
    build_extract_prompt, build_project_prompt, build_synth_prompt, build_triage_prompt,
)
from ..schemas import BragEntry, MasterProfile, StandoutRubric, slugify
from .schemas import (
    GapTriage, JobRequirements, MarketProfile, MarketSynthesis, ProjectIdea, ProjectPlan, SignalCluster, SkillStat,
)
from .store import JobRow, JobStore

DEFAULT_WORKERS = 8
TOP_SKILLS = 40          # skills shown / analysed per track
COMMON_FOR_UNLOCK = 60   # long-tail skills are noise when counting "near-full" matches
TRIAGE_MAX = 30
SPOKEN_LANGUAGES = {"english", "french", "german", "spanish", "japanese", "mandarin", "chinese", "cantonese", "korean", "portuguese",
                    "italian", "dutch", "hindi", "arabic", "russian", "polish", "swedish", "hebrew", "turkish", "vietnamese"}
PROJECTS_MAX = 6

# ------------------------------------------------------------------ skill names

_ALIAS_GROUPS: dict[str, list[str]] = {
    "Python": ["python", "python3"], "JavaScript": ["javascript", "js", "es6"], "TypeScript": ["typescript", "ts"],
    "React": ["react", "react.js", "reactjs"], "Node.js": ["node.js", "nodejs", "node"], "Next.js": ["next.js", "nextjs"],
    "Go": ["go", "golang"], "Rust": ["rust"], "Java": ["java"], "C++": ["c++", "cpp"], "C#": ["c#", "csharp"],
    "SQL": ["sql"], "PostgreSQL": ["postgresql", "postgres", "psql"], "MySQL": ["mysql"], "MongoDB": ["mongodb", "mongo"],
    "Redis": ["redis"], "AWS": ["aws", "amazon web services"], "Google Cloud": ["gcp", "google cloud", "google cloud platform"],
    "Azure": ["azure", "microsoft azure"], "Kubernetes": ["kubernetes", "k8s"], "Docker": ["docker", "containers", "containerization"],
    "Terraform": ["terraform"], "LLMs": ["llms", "llm", "large language models", "large language model"],
    "Machine learning": ["machine learning", "ml"], "Deep learning": ["deep learning"], "PyTorch": ["pytorch"],
    "TensorFlow": ["tensorflow"], "NLP": ["nlp", "natural language processing"],
    "RAG": ["rag", "retrieval augmented generation", "retrieval-augmented generation"], "LangChain": ["langchain"],
    "Prompt engineering": ["prompt engineering", "prompting"], "AI agents": ["ai agents", "agents", "agentic systems", "llm agents"],
    "LLM evaluation": ["llm evaluation", "evals", "llm evals", "model evaluation"], "FastAPI": ["fastapi"], "Django": ["django"],
    "Flask": ["flask"], "GraphQL": ["graphql"], "REST APIs": ["rest apis", "rest api", "restful", "restful apis", "apis", "api design"],
    "CI/CD": ["ci/cd", "cicd", "continuous integration"], "Git": ["git", "github"], "Linux": ["linux"],
    "Salesforce": ["salesforce", "sfdc"], "HubSpot": ["hubspot"], "CRM": ["crm", "crm software"],
    "Outbound prospecting": ["outbound prospecting", "prospecting", "outbound", "cold outreach", "outbound sales"],
    "Cold calling": ["cold calling", "cold-calling", "cold calls"], "Cold email": ["cold email", "cold emailing", "email outreach"],
    "Excel": ["excel", "microsoft excel", "spreadsheets"], "SEO": ["seo"], "Google Analytics": ["google analytics", "ga4"],
    "A/B testing": ["a/b testing", "ab testing", "experimentation"], "Data analysis": ["data analysis", "analytics"],
    "Tableau": ["tableau"], "Looker": ["looker"], "dbt": ["dbt"], "Spark": ["spark", "apache spark"], "Kafka": ["kafka", "apache kafka"],
    "Snowflake": ["snowflake"], "Airflow": ["airflow", "apache airflow"], "Figma": ["figma"],
}
ALIASES: dict[str, str] = {a: canon for canon, alist in _ALIAS_GROUPS.items() for a in alist + [canon.lower()]}


def canonical(name: str) -> str:
    n = re.sub(r"\s+", " ", (name or "").strip().lower())
    n = re.sub(r"^(experience\s+(with|in)\s+|knowledge\s+of\s+|proficiency\s+(with|in)\s+)", "", n)
    n = re.sub(r"\s+(experience|skills?|knowledge|proficiency|programming|language)$", "", n).strip(" .,;:-")
    if n in ALIASES:
        return ALIASES[n]
    return n[:1].upper() + n[1:] if n else n


def _variants(canon: str) -> list[str]:
    return sorted({a for a, c in ALIASES.items() if c == canon} | {canon.lower()}, key=len, reverse=True)


def _skill_rx(canon: str) -> re.Pattern:
    if canon == "Go":  # "go-to-market", "we go fast": only the capitalised language name, or golang
        return re.compile(r"(?<![A-Za-z0-9])Go(?![A-Za-z0-9+#-])|(?i:\bgolang\b)")
    alts = "|".join(re.escape(v) for v in _variants(canon) if len(v) >= 2 or v in ("go", "r"))
    if not alts:  # one-letter names ("C"): an empty pattern would match every text
        return re.compile(r"(?!x)x")
    return re.compile(rf"(?<![a-z0-9+#.]){alts}(?![a-z0-9+#])", re.I)


# ------------------------------------------------------------------ 1. extract

@dataclass
class ExtractReport:
    extracted: int = 0
    cached: int = 0
    failed: list[str] = field(default_factory=list)
    scaledown: int = 0          # read by the ScaleDown pipeline
    fallback: int = 0           # ScaleDown failed for that job -> Claude read it


def extract_requirements(
    store: JobStore, rows: list[JobRow], model: ModelLike, workers: int = DEFAULT_WORKERS,
    on_done: Callable[[int, int], None] | None = None, engine: str = "claude",
) -> ExtractReport:
    """Model calls in parallel; DB writes on this thread. Jobs already extracted are skipped.
    engine="scaledown": the multi-call SLM pipeline (jobs/sd_requirements.py), Claude only when it fails for a job."""
    rep = ExtractReport()
    have = store.requirements([r.key for r in rows])
    todo = [r for r in rows if r.key not in have]
    rep.cached = len(rows) - len(todo)
    if not todo:
        return rep

    def one(r: JobRow) -> tuple[JobRequirements, str]:
        from ..agents.llm import usage_job

        with usage_job(r.key):
            if engine == "scaledown":
                from ..agents.scaledown import ScaleDownError
                from .sd_requirements import requirements_sd

                try:
                    return requirements_sd(r.title, r.company_name, r.description, workers=4), "scaledown"
                except ScaleDownError:
                    if model is None:   # ScaleDown-only: this job just isn't read (never a guessed answer)
                        raise
            req = run_structured(JobRequirements, EXTRACT_SYSTEM, build_extract_prompt(r.title, r.company_name, r.description),
                                 model, effort="low", cache=True)
            return req, ("fallback" if engine == "scaledown" else "claude")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(one, r): r for r in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            r = futures[fut]
            try:
                req, how = fut.result()
                store.save_requirements(r.key, req.model_dump_json())
                rep.extracted += 1
                if how == "scaledown":
                    rep.scaledown += 1
                elif how == "fallback":
                    rep.fallback += 1
            except Exception as e:
                rep.failed.append(f"{r.company_name} — {r.title}: {type(e).__name__}: {str(e)[:120]}")
                if "rejected (401)" in str(e):
                    for f in futures:
                        f.cancel()
                    raise
            if on_done:
                on_done(i, len(todo))
    return rep


def estimate_cost(rows: list[JobRow], store: JobStore, model_name: str) -> tuple[int, float]:
    """(jobs still to extract, rough USD)."""
    have = store.requirements([r.key for r in rows])
    todo = [r for r in rows if r.key not in have]
    tokens_in = sum(min(len(r.description), 7000) // 4 + 450 for r in todo)
    tokens_out = 320 * len(todo)
    rate = (0.10, 0.50) if "haiku" in model_name else (2.0, 10.0)
    return len(todo), tokens_in / 1e6 * rate[0] + tokens_out / 1e6 * rate[1]


# ------------------------------------------------------------------ 2-4. aggregate + gaps

def _years_bucket(y: Optional[int]) -> str:
    if y is None:
        return "not stated"
    return "0-1" if y <= 1 else "2-3" if y <= 3 else "4-5" if y <= 5 else "6+"


def profile_corpus(profile: MasterProfile) -> dict[str, str]:
    """Where a skill can be literally evidenced: each brag entry, plus skills/narrative/education."""
    out = {b.id: " ".join([b.title, b.organization, b.raw_dump, b.context_problem, b.business_impact,
                           *b.technical_mechanisms, *b.metrics_and_proxies]) for b in profile.brags}
    out["skills"] = " ".join(f"{k}: {', '.join(v)}" for k, v in profile.skills_inventory.items())
    out["narrative"] = profile.career_narrative or ""
    out["education"] = " ".join(f"{e.degree} {e.field_of_study or ''} {' '.join(e.details)}" for e in profile.education)
    return out


def evidence_for(canon: str, corpus: dict[str, str]) -> list[str]:
    rx = _skill_rx(canon)
    return [k for k, text in corpus.items() if rx.search(text or "")]


@dataclass
class _Agg:
    n: int
    skills: Counter
    must: Counter
    display: dict[str, Counter]
    job_must: dict[str, set[str]]
    years: Counter
    degree: Counter
    domains: Counter
    signals: dict[str, set[str]]
    resp: dict[str, set[str]]


def aggregate(rows: list[JobRow], reqs: dict[str, JobRequirements]) -> _Agg:
    skills, must, years, degree, domains = Counter(), Counter(), Counter(), Counter(), Counter()
    display: dict[str, Counter] = defaultdict(Counter)
    job_must: dict[str, set[str]] = {}
    signals: dict[str, set[str]] = defaultdict(set)
    resp: dict[str, set[str]] = defaultdict(set)
    n = 0
    for r in rows:
        req = reqs.get(r.key)
        if not req:
            continue
        n += 1
        seen, seen_must = set(), set()
        for s in req.skills:
            c = canonical(s.name)
            if not c or c.lower() in SPOKEN_LANGUAGES:
                continue  # spoken languages are answer rules (jobs/topics.py), not skills to build
            display[c][s.name.strip()] += 1
            seen.add(c)
            if s.must:
                seen_must.add(c)
        skills.update(seen)
        must.update(seen_must)
        job_must[r.key] = seen_must
        years[_years_bucket(req.min_years)] += 1
        degree[req.degree or "not stated"] += 1
        domains.update({d.strip().lower() for d in req.domains if d.strip()})
        for p in req.proof_signals:
            signals[re.sub(r"\s+", " ", p.strip().lower())].add(r.key)
        for p in req.responsibilities:
            resp[re.sub(r"\s+", " ", p.strip().lower())].add(r.key)
    return _Agg(n, skills, must, display, job_must, years, degree, domains, signals, resp)


def _name(c: str, agg: _Agg) -> str:
    if c in _ALIAS_GROUPS:
        return c
    return agg.display[c].most_common(1)[0][0] if agg.display.get(c) else c


def _cluster(items: dict[str, set[str]], clusters: list[Any], ids: list[str], n: int) -> list[SignalCluster]:
    out = []
    for cl in clusters:
        keys: set[str] = set()
        for i in cl.members:
            if 0 <= i < len(ids):
                keys |= items[ids[i]]
        if keys and cl.text.strip():
            out.append(SignalCluster(text=cl.text.strip(), share=round(len(keys) / n, 3)))
    return sorted(out, key=lambda c: -c.share)


def _top_items(items: dict[str, set[str]], k: int) -> tuple[list[str], str]:
    ids = sorted(items, key=lambda t: -len(items[t]))[:k]
    return ids, json.dumps([{"id": i, "text": t, "count": len(items[t])} for i, t in enumerate(ids)], ensure_ascii=False)


def jobs_unlocked(job_must: dict[str, set[str]], evidenced: set[str], common: set[str], skill: str) -> int:
    n = 0
    for m in job_must.values():
        m = m & common
        if skill in m and len(m - evidenced - {skill}) <= 1:
            n += 1
    return n


ASK_AT = 0.4

_STOPW = set("a an the of to in for on at and or with by from as is are be your you our we that this it its into "
             "across using use used strong experience ability".split())


def _toks(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]+", t.lower()) if w not in _STOPW and len(w) > 2}


def themes_sd(items: dict[str, set[str]], n: int, k: int, top: int = 150) -> list[SignalCluster]:
    """ScaleDown-only themes: local greedy grouping by shared words (most frequent phrases first), then one
    summarize call per group for a plain one-sentence name. Shares come from the jobs behind each group."""
    from ..agents import scaledown as sd

    ids = sorted(items, key=lambda t: -len(items[t]))[:top]
    groups: list[list[str]] = []
    for t in ids:
        tt = _toks(t)
        best = max(groups, key=lambda g: len(tt & _toks(" ".join(g))) / (len(tt | _toks(g[0])) or 1), default=None)
        if best is not None and len(tt & _toks(best[0])) / (len(tt | _toks(best[0])) or 1) >= 0.25:
            best.append(t)
        else:
            groups.append([t])
    groups.sort(key=lambda g: -len(set().union(*(items[t] for t in g))))
    out = []
    for g in groups[:k]:
        jobs = set().union(*(items[t] for t in g))
        text = g[0]
        if len(g) > 1:
            try:
                text = sd.summarize("\n".join(g[:12]), "Name the common theme of these phrases in one plain sentence "
                                    "under 15 words. Use only what the phrases say.", 60, purpose="market: theme") or g[0]
            except sd.ScaleDownError:
                text = g[0]
        out.append(SignalCluster(text=text.strip().split("\n")[0][:160], share=round(len(jobs) / max(n, 1), 3)))
    return out


def project_templates(track: str, gaps: list[SkillStat]) -> list[ProjectIdea]:
    """ScaleDown-only project ideas: a plain template per gap (no writing model, so no invented specifics)."""
    return [ProjectIdea(
        gap=g.name, hours=20,
        project=f"Build one small, working project that uses {g.name} end to end, and publish the code with a short write-up.",
        builds_on="pick the existing project closest to it and extend that",
        resume_line_once_done=f"Built and shipped <what it does> using {g.name} (write it once it is real)",
        why_it_convinces=f"{g.name} is required in {round(g.must_share * 100)}% of {track} jobs; closing it unlocks "
                         f"{g.jobs_unlocked} more near-full matches.") for g in gaps]


def triage_sd(digest: str, names: list[str]) -> dict[str, tuple[str, str]]:
    """ScaleDown gap triage: one yes/no question per skill against your profile, 10 per Decisions request.
    Returns {name: (status, why)}. It can only say ask / missing; 'evidenced' stays a literal Brag Bank match."""
    from concurrent.futures import ThreadPoolExecutor

    from ..agents import scaledown as sd

    def batch(part: list[str]) -> dict[str, float]:
        qs = {f"s{i}": {"type": "noul", "instructions": f"Judging by the work, tools and projects described, has this person "
                                                         f"plausibly used {n}, even though it is not named?"} for i, n in enumerate(part)}
        ans = sd.decide(digest[:12000], qs, purpose="market: gap triage")
        return {n: float((ans.get(f"s{i}") or {}).get("noul") or 0.0) for i, n in enumerate(part)}

    parts = [names[i:i + 10] for i in range(0, len(names), 10)]
    out: dict[str, tuple[str, str]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for probs in pool.map(batch, parts):
            for n, p in probs.items():
                out[n] = ("ask", f"looks plausible from your background ({p:.0%})") if p >= ASK_AT else \
                         ("missing", f"no sign of it in your background ({p:.0%})")
    return out


def analyze(
    profile: MasterProfile, track: str, rows: list[JobRow], reqs: dict[str, JobRequirements],
    model: ModelLike | None, light_model: ModelLike | None = None, declined: set[str] | None = None,
    log: Callable[[str], None] = lambda _m: None, triage_engine: str = "claude",
) -> MarketProfile:
    """Everything after extraction. Model steps (clustering, triage, projects) degrade gracefully if they fail."""
    declined = {d.lower() for d in (declined or set())}
    agg = aggregate(rows, reqs)
    n = max(agg.n, 1)
    mp = MarketProfile(track=track, jobs_analyzed=agg.n, generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       years=dict(agg.years), degree=dict(agg.degree),
                       domains=[SignalCluster(text=d, share=round(c / n, 3)) for d, c in agg.domains.most_common(8)])
    corpus = profile_corpus(profile)
    top = [c for c, _ in agg.skills.most_common(TOP_SKILLS)]
    common = {c for c, _ in agg.skills.most_common(COMMON_FOR_UNLOCK)}
    stats: dict[str, SkillStat] = {}
    for c in top:
        ev = evidence_for(c, corpus)
        stats[c] = SkillStat(name=_name(c, agg), share=round(agg.skills[c] / n, 3), must_share=round(agg.must[c] / n, 3),
                             status="evidenced" if ev else "missing", evidence=", ".join(ev[:4]))
    digest = candidate_digest(profile)

    # triage what isn't literally there: plausible (ask) vs missing. A model can never mark something evidenced.
    unresolved = [c for c in top if stats[c].status != "evidenced" and c.lower() not in declined][:TRIAGE_MAX]
    for c in top:
        if c.lower() in declined:
            stats[c].why = "you said you haven't used it"
    done_sd = False
    if unresolved and (triage_engine == "scaledown" or not (light_model or model)):
        from ..agents.scaledown import ScaleDownError

        try:
            res = triage_sd(digest, [stats[c].name for c in unresolved])
            for c in unresolved:
                if stats[c].name in res:
                    stats[c].status, stats[c].why = res[stats[c].name]
            done_sd = True
        except ScaleDownError as e:
            log(f"ScaleDown gap triage failed ({e}); using Claude")
    if unresolved and not done_sd and (light_model or model):
        try:
            tri = run_structured(GapTriage, TRIAGE_SYSTEM, build_triage_prompt(
                track, digest, json.dumps([stats[c].name for c in unresolved])), light_model or model, effort="low")
            by_name = {i.name.strip().lower(): i for i in tri.items}
            for c in unresolved:
                hit = by_name.get(stats[c].name.lower()) or by_name.get(c.lower())
                if hit:
                    stats[c].status, stats[c].why = hit.status, hit.why
        except Exception as e:
            log(f"gap triage skipped: {type(e).__name__}: {e}")

    evidenced = {c for c, s in stats.items() if s.status == "evidenced"}
    for c, s in stats.items():
        if s.status != "evidenced":
            s.jobs_unlocked = jobs_unlocked(agg.job_must, evidenced, common, c)
    mp.near_full_matches = sum(1 for m in agg.job_must.values() if len((m & common) - evidenced) <= 1)
    mp.skills = sorted(stats.values(), key=lambda s: -s.share)

    if model and agg.n:
        try:
            sig_ids, sig_json = _top_items(agg.signals, 250)
            resp_ids, resp_json = _top_items(agg.resp, 150)
            syn = run_structured(MarketSynthesis, SYNTH_SYSTEM, build_synth_prompt(track, sig_json, resp_json), model, effort="low")
            mp.proof_signals = _cluster(agg.signals, syn.proof_signals, sig_ids, n)[:10]
            mp.responsibilities = _cluster(agg.resp, syn.responsibilities, resp_ids, n)[:8]
        except Exception as e:
            log(f"clustering skipped: {type(e).__name__}: {e}")
            mp.proof_signals = [SignalCluster(text=t, share=round(len(agg.signals[t]) / n, 3)) for t in _top_items(agg.signals, 8)[0]]
    elif agg.n:  # ScaleDown-only mode
        mp.proof_signals = themes_sd(agg.signals, n, 10)
        mp.responsibilities = themes_sd(agg.resp, n, 8)

    gaps = sorted((s for s in mp.skills if s.status == "missing" and s.name.lower() not in declined),
                  key=lambda s: (-s.jobs_unlocked, -s.must_share))[:PROJECTS_MAX]
    if model and gaps:
        try:
            plan = run_structured(ProjectPlan, PROJECT_SYSTEM, build_project_prompt(
                track, digest, json.dumps([{"gap": g.name, "required_in": f"{round(g.must_share * 100)}% of jobs",
                                            "jobs_unlocked": g.jobs_unlocked} for g in gaps]),
                "; ".join(s.text for s in mp.proof_signals[:5])), model)
            mp.projects = plan.projects[:PROJECTS_MAX]
        except Exception as e:
            log(f"project ideas skipped: {type(e).__name__}: {e}")
    elif gaps:  # ScaleDown-only mode
        mp.projects = project_templates(track, gaps)
    return mp


def load_reqs(store: JobStore, rows: list[JobRow]) -> dict[str, JobRequirements]:
    out = {}
    for k, raw in store.requirements([r.key for r in rows]).items():
        try:
            out[k] = JobRequirements.model_validate_json(raw)
        except ValueError:
            continue
    return out


# ------------------------------------------------------------------ files

def market_dir(data_dir: Path) -> Path:
    return data_dir / "market"


def track_slug(track: str) -> str:
    return slugify(track, 6) or "track"


def save_market(data_dir: Path, mp: MarketProfile) -> Path:
    from ..storage import save_model_yaml

    p = market_dir(data_dir) / f"{track_slug(mp.track)}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    save_model_yaml(p, mp)
    return p


def load_market(data_dir: Path, track_or_slug: str) -> Optional[MarketProfile]:
    from ..storage import load_model_yaml

    for name in (track_or_slug, track_slug(track_or_slug)):
        p = market_dir(data_dir) / f"{name}.yaml"
        if p.exists():
            return load_model_yaml(p, MarketProfile)
    return None


def all_markets(data_dir: Path) -> list[MarketProfile]:
    from ..storage import load_model_yaml

    d = market_dir(data_dir)
    return [load_model_yaml(p, MarketProfile) for p in sorted(d.glob("*.yaml")) if p.name != "declined.yaml"] if d.exists() else []


def load_declined(data_dir: Path) -> set[str]:
    from ..storage import load_yaml

    p = market_dir(data_dir) / "declined.yaml"
    return {str(x).lower() for x in ((load_yaml(p) if p.exists() else None) or [])}


def add_declined(data_dir: Path, skill: str) -> None:
    from ..storage import atomic_write_text, dump_yaml

    d = sorted(load_declined(data_dir) | {skill.lower()})
    p = market_dir(data_dir) / "declined.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, dump_yaml(d))


def write_report(data_dir: Path, markets: list[MarketProfile]) -> Path:
    lines = ["# What the market asks for, and where you stand", ""]
    for mp in markets:
        lines += [f"## {mp.track}  ({mp.jobs_analyzed} jobs analysed)", "",
                  f"Near-full matches today (at most one common must-have not evidenced in your profile): **{mp.near_full_matches}**", "",
                  "| skill | in jobs | required in | you |", "|---|---|---|---|"]
        for s in mp.skills[:20]:
            you = {"evidenced": f"✓ ({s.evidence})", "ask": "? we'll ask you", "missing": f"✗ unlocks {s.jobs_unlocked}"}[s.status]
            lines.append(f"| {s.name} | {s.share:.0%} | {s.must_share:.0%} | {you} |")
        if mp.proof_signals:
            lines += ["", "**What strong candidates show:**"] + [f"- {c.text} ({c.share:.0%})" for c in mp.proof_signals[:8]]
        if mp.projects:
            lines += ["", "**Close the biggest gaps:**"]
            for p in mp.projects:
                lines += [f"- **{p.gap}**: {p.project} (~{p.hours}h, builds on {p.builds_on or 'new work'}). "
                          f"Once done: “{p.resume_line_once_done}”. {p.why_it_convinces}"]
        lines.append("")
    p = market_dir(data_dir) / "report.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines))
    return p


# ------------------------------------------------------------------ "ask" answers → Brag Bank (your words, verbatim)

def ask_items(markets: list[MarketProfile], declined: set[str], profile: MasterProfile) -> list[tuple[str, list[str]]]:
    """(skill, tracks) for every 'ask' item not yet answered, most-demanded first."""
    corpus = profile_corpus(profile)
    seen: dict[str, tuple[float, list[str]]] = {}
    for mp in markets:
        for s in mp.skills:
            if s.status == "ask" and s.name.lower() not in declined and not evidence_for(canonical(s.name), corpus):
                share, tracks = seen.get(s.name, (0.0, []))
                seen[s.name] = (max(share, s.share), tracks + [mp.track])
    return [(k, v[1]) for k, v in sorted(seen.items(), key=lambda kv: -kv[1][0])]


def record_used(profile: MasterProfile, entry_id: str, skill: str, text: str) -> BragEntry:
    entry = profile.brag(entry_id)
    if entry is None:
        raise KeyError(entry_id)
    line = f"{skill}: {text.strip()}"
    entry.raw_dump = (entry.raw_dump + "\n" if entry.raw_dump else "") + line
    entry.technical_mechanisms.append(line)
    entry.refresh_completeness()
    return entry


def record_new_project(profile: MasterProfile, name: str, skill: str, text: str) -> BragEntry:
    from ..agents.grill_agent import new_entry_id

    line = f"{skill}: {text.strip()}"
    entry = BragEntry(id=new_entry_id(name, "project", "", profile.brag_ids), entry_type="project", organization=name.strip(),
                      title="Personal project", raw_dump=line, technical_mechanisms=[line])
    entry.refresh_completeness()
    profile.brags.append(entry)
    return entry


# ------------------------------------------------------------------ base resume per track

def rubric_from_market(mp: MarketProfile) -> StandoutRubric:
    """Only skills you have evidence for become keywords: the writer must never be pushed toward claims you can't back."""
    return StandoutRubric(
        slug=f"market-{track_slug(mp.track)}",
        target_role=mp.track,
        company_or_tier="the market (many companies)",
        top_problems_to_solve=[c.text for c in mp.responsibilities[:5]],
        top_5_percent_signals=[c.text for c in mp.proof_signals[:6]],
        must_have_keywords=[s.name for s in mp.skills if s.status == "evidenced"][:15],
        preferred_framing_angle=f"A {mp.track} who has already done what these employers ask for most",
    )


def market_build_dir(builds_dir: Path, track: str) -> Path:
    return builds_dir / "market" / track_slug(track)


def build_market_resume(profile: MasterProfile, mp: MarketProfile, model: ModelLike, builds_dir: Path, hype: int = 3,
                        light_model: ModelLike | None = None) -> Path:
    from ..agents.build_agent import run_build
    from ..storage import save_rubric
    from .tailor import auto_defend

    out = market_build_dir(builds_dir, mp.track)
    out.mkdir(parents=True, exist_ok=True)
    rubric = rubric_from_market(mp)
    save_rubric(out / "rubric.yaml", rubric)
    review, _ = auto_defend(profile, rubric, model, hype)
    res = run_build(profile, rubric, model, out, hype=hype, target_pages=1, review=review, effort="medium", light_model=light_model)
    return Path(res.fit.output.pdf)
