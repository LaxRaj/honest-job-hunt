"""Deterministic offline stand-in for the LLM (`--dry-run`). Exercises the whole pipeline without an API key.

It never invents facts: every bullet is assembled from metrics/mechanisms already in the Brag Bank.
Output quality is intentionally plain — it exists to demo/verify the flow, not to write a great resume.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from ..validator import MAX_CHARS, MIN_CHARS, find_banned_terms

TECH_VOCAB = [
    "Python", "TypeScript", "JavaScript", "Go", "Rust", "Java", "SQL", "FastAPI", "Django", "Flask", "React",
    "Next.js", "Node.js", "Postgres", "PostgreSQL", "MySQL", "Redis", "Kafka", "Celery", "Docker", "Kubernetes",
    "AWS", "GCP", "Azure", "Terraform", "LLM", "RAG", "evals", "embeddings", "pgvector", "tool calling",
    "distributed systems", "fintech", "payments", "machine learning", "CI/CD", "GraphQL", "microservices",
]


def _prompt(messages: list[ModelMessage]) -> str:
    """Last user prompt, preceded by the request's instructions (some prompts keep cached context there)."""
    for m in reversed(messages):
        if isinstance(m, ModelRequest):
            for p in m.parts:
                if isinstance(p, UserPromptPart) and isinstance(p.content, str):
                    return f"{m.instructions}\n\n{p.content}" if m.instructions else p.content
    return ""


def _tag(prompt: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", prompt, re.S)
    return m.group(1) if m else ""


def _fit(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(",;—- ")
    return text


def _lc(s: str) -> str:
    return s[:1].lower() + s[1:] if s and not s[:2].isupper() else s


# --------------------------------------------------------------------------- per-schema responders


def _grill(prompt: str) -> dict[str, Any]:
    slot = (re.search(r"Target slot: (\w+)", prompt) or [None, None])[1]
    ans = re.search(r"User answered: (.*?)(?:\n\n|$)", prompt, re.S)
    update: dict[str, Any] = {}
    if ans:
        a = ans.group(1).strip()
        field = {"problem": "context_problem", "impact": "business_impact", "ownership": "ownership_level",
                 "metrics_or_proxy": "metrics_and_proxies", "mechanisms": "technical_mechanisms"}.get(slot or "")
        if field in ("metrics_and_proxies", "technical_mechanisms"):
            update[field] = [a]
        elif field:
            update[field] = a
    return {"update": update, "next_question": None, "target_slot": None}  # session falls back to slot questions


def _ingest(prompt: str) -> dict[str, Any]:
    doc = _tag(prompt, "document")
    first = next((ln.strip("# ").strip() for ln in doc.splitlines() if ln.strip()), "Imported")
    return {"brags": [{"id": "imported-notes", "entry_type": "other", "organization": "Imported (demo)",
                       "title": first[:60] or "Imported notes", "raw_dump": doc[:4000]}]}


def _rubric(prompt: str) -> dict[str, Any]:
    jd = _tag(prompt, "job_description")
    role = (re.search(r"Target role: (.*)", prompt) or [None, "the role"])[1]
    kws = [k for k in TECH_VOCAB if re.search(rf"(?<![\w]){re.escape(k)}(?![\w])", jd, re.I)] if jd else []
    return {
        "slug": "demo", "target_role": role,
        "top_problems_to_solve": [f"Ship {role} outcomes quickly with production reliability"],
        "top_5_percent_signals": ["Quantified outcomes tied to real users or revenue", "End-to-end ownership"],
        "must_have_keywords": kws or ["Python", "SQL"],
        "preferred_framing_angle": "Outcome + scale + ownership (demo rubric: run without --dry-run for a real one)",
        "weak_framing_red_flags": ["task lists without outcomes"],
    }


OUTCOME_VERBS = ["Delivered", "Achieved", "Reached", "Recorded", "Produced", "Secured", "Realized", "Posted"]
BUILD_VERBS = ["Built", "Engineered", "Designed", "Implemented", "Shipped", "Created", "Launched", "Automated"]


def _verb_phrase(mech: str) -> bool:
    w = mech.split(" ", 1)[0].lower()
    return w.endswith("ed") or w in {"built", "led", "cut", "ran", "wrote", "made", "rebuilt"}


def _compose(brag: dict[str, Any], used: set[str], global_counts: dict[str, int]) -> list[dict[str, Any]]:
    """Honest, plain bullets: each states facts of ONE brag without inventing cause→effect links."""
    org, own = brag["organization"], (brag.get("ownership_level") or "").strip()

    def verb(pool: list[str]) -> str | None:
        for v in pool:
            if v not in used and global_counts.get(v, 0) < 2:
                used.add(v)
                global_counts[v] = global_counts.get(v, 0) + 1
                return v
        return None

    raw: list[tuple[str, str, int]] = []  # (text, source_quote, priority)
    for i, m in enumerate((brag.get("metrics_and_proxies") or [])[:3]):
        v = verb(OUTCOME_VERBS)
        if v:
            tail = f" as {_lc(own)}" if own and i == 0 else f" at {org}"
            raw.append((f"{v} {_lc(m)}{tail}", m, 8 - i))
    for i, mech in enumerate((brag.get("technical_mechanisms") or [])[:2]):
        if _verb_phrase(mech):
            text = mech[0].upper() + mech[1:]
            global_counts[mech.split(" ", 1)[0].capitalize()] = global_counts.get(mech.split(" ", 1)[0].capitalize(), 0) + 1
        else:
            v = verb(BUILD_VERBS)
            if not v:
                continue
            text = f"{v} {_lc(mech)}"
        raw.append((f"{text} at {org}" if len(text) < MIN_CHARS - 4 else text, mech, 5 - i))

    bullets = []
    for text, quote, prio in raw:
        text = _fit(text)
        if len(text) < MIN_CHARS:
            text = _fit(f"{text} ({brag['title']}, {org})")
        if find_banned_terms(text) or len(text) < MIN_CHARS:
            continue
        bullets.append({"text": text, "source_brag_id": brag["id"], "source_quote": quote,
                        "priority_score": max(1, prio), "is_stretch": False,
                        "interview_defense": f"Source fact: {quote}. (demo mode — run without --dry-run for real defenses)"})
    return bullets


def _draft(prompt: str) -> dict[str, Any]:
    bank = json.loads(_tag(prompt, "brag_bank") or "{}")
    rubric = json.loads(_tag(prompt, "standout_rubric") or "{}")
    kw = [k.lower() for k in rubric.get("must_have_keywords", [])]
    sections: dict[tuple[str, str, str], dict[str, Any]] = {}
    global_counts: dict[str, int] = {}

    for brag in bank.get("brags", []):
        kind = "projects" if brag.get("entry_type") == "project" else "experience"
        key = (kind, brag["organization"], brag["title"])
        sec = sections.setdefault(key, {"brag_id": brag["id"], "organization": brag["organization"],
                                        "title": brag["title"], "bullets": [], "_used": set()})
        sec["bullets"].extend(_compose(brag, sec["_used"], global_counts))

    out: dict[str, list] = {"experience": [], "projects": []}
    for (kind, _o, _t), sec in sections.items():
        sec.pop("_used")
        sec["bullets"] = sorted(sec["bullets"], key=lambda b: -b["priority_score"])[:5]
        if sec["bullets"]:
            out[kind].append(sec)
    skills = [
        {"category": cat, "skills": sorted(items, key=lambda s: s.lower() not in kw)}
        for cat, items in bank.get("skills_inventory", {}).items() if items
    ]
    return {"summary": None, "skills": skills[:4], **out}


def _rewrite(prompt: str) -> dict[str, Any]:
    cur = (re.search(r"Current bullet: (.*)", prompt) or [None, ""])[1]
    return {"text": cur, "is_stretch": False, "interview_defense": "(demo mode: rewrite is a no-op)"}


def _shorten(prompt: str) -> dict[str, Any]:
    items = re.findall(r"^\d+\. (.*)$", prompt, re.M)
    out = []
    for t in items:
        s = re.sub(r" \([^)]*\)", "", t)
        s = re.sub(r"\b(the|a|an) ", "", s, count=2) if s == t else s
        out.append(s)
    return {"shortened": out}


def _fit_score(prompt: str) -> dict[str, Any]:
    """Deterministic: share of the candidate's skills that the job text mentions."""
    try:
        cand = json.loads(_tag(prompt, "candidate"))
    except ValueError:
        cand = {}
    job = _tag(prompt, "job").lower()
    skills = [s for v in (cand.get("skills") or {}).values() for s in v]
    hits = [s for s in skills if s.lower() in job]
    score = min(95, 35 + 12 * len(hits)) if skills else 50
    return {"score": score, "reasons": [f"job mentions {', '.join(hits[:4])}" if hits else "little skill overlap"], "dealbreakers": []}


def _answers(prompt: str) -> dict[str, Any]:
    """Offline: answer motivation questions from the narrative; everything else stays unanswerable."""
    try:
        fields = json.loads(_tag(prompt, "questions"))
        cand = json.loads(_tag(prompt, "profile"))
    except ValueError:
        return {"answers": []}
    company = (re.search(r"Company: (.*)", _tag(prompt, "job")) or [None, "your team"])[1]
    out = []
    for f in fields:
        label = f.get("label", "").lower()
        if f.get("kind") == "textarea" and any(w in label for w in ("why", "interest", "excite", "motivat")):
            narrative = cand.get("narrative") or "I build production software end to end"
            out.append({"key": f["key"], "value": f"{narrative.rstrip('.')}. The role at {company} matches that work closely.", "source": "generated"})
        else:
            out.append({"key": f["key"], "value": None, "source": "unanswerable"})
    return {"answers": out}


def _outreach(prompt: str) -> dict[str, Any]:
    """Offline: a plain, honest template filled from the prompt (no invented facts)."""
    rec = _tag(prompt, "recipient")
    first = ((re.search(r"Name: (\S+)", rec) or [None, "there"])[1])
    company = (re.search(r"Company: (.*)", rec) or [None, "your team"])[1].strip()
    role = (re.search(r"Role: (.*)", _tag(prompt, "job")) or [None, "the open role"])[1].strip()
    cand = re.search(r'<candidate name="([^"]+)">', prompt)
    me = cand.group(1) if cand else "Me"
    body = (f"Hi {first},\n\nI applied for the {role} role at {company}. My recent work is close to what the posting "
            f"describes, and I would value 15 minutes to hear what the team needs most right now. If someone else owns "
            f"this hire, a pointer to them would help a lot.\n\nThanks,\n{me}")
    return {"subject": f"{role[:40]} application", "email_body": body,
            "linkedin_note": f"Hi {first}, I applied for the {role[:60]} role at {company[:40]} and would value a short chat about the team."}


def _requirements(prompt: str) -> dict[str, Any]:
    """Offline: known skill names that literally occur in the job text."""
    from ..jobs.market import _ALIAS_GROUPS, _skill_rx

    job = _tag(prompt, "job") or prompt
    skills = [{"name": c, "must": True} for c in _ALIAS_GROUPS if len(c) > 2 and _skill_rx(c).search(job)]
    years = re.search(r"(\d{1,2})\+?\s*years", job)
    return {"skills": skills[:15], "min_years": int(years.group(1)) if years else None, "proof_signals": [], "responsibilities": []}


def _triage(prompt: str) -> dict[str, Any]:
    names = json.loads(_tag(prompt, "skills") or "[]")
    return {"items": [{"name": n, "status": "missing", "why": "offline demo"} for n in names]}


def _coverage(prompt: str) -> dict[str, Any]:
    """Offline: software-ish roles are covered by the bank; anything else is a gap worth asking about."""
    role = json.loads(_tag(prompt, "role") or "{}")
    bank = json.loads(_tag(prompt, "brag_bank") or "[]")
    techy = re.search(r"engineer|developer|software|data|ml|ai\b|product", (role.get("role") or "").lower())
    if techy:
        skills = json.loads(_tag(prompt, "skills_inventory") or "{}")
        return {"score": 85, "relevant_brag_ids": [b["id"] for b in bank], "relevant_skill_categories": list(skills),
                "missing": [], "opening_question": ""}
    kws = role.get("keywords") or ["hands-on work in this field"]
    return {"score": 25, "relevant_brag_ids": [], "missing": kws[:4],
            "opening_question": f"Have you done any work involving {kws[0]}? Paid, informal or volunteer all count."}


def _interview(prompt: str) -> dict[str, Any]:
    """Offline: two questions, then one entry built only from what the user typed."""
    said = re.findall(r"\[candidate message \d+\] (.*)", _tag(prompt, "conversation"))
    if len(said) < 2:
        return {"reply": "Where was that, roughly when, and what did a typical shift look like?", "entries": [], "done": False}
    facts = [s.strip()[:160] for s in said if len(s.strip()) > 3]
    return {"reply": "Thanks, that's enough to work with. Review the experience below, then build.",
            "entries": [{"entry_type": "experience", "organization": "Demo Venue", "title": "Helper", "facts": facts,
                         "metrics": [], "from_messages": list(range(1, len(said) + 1))}], "done": True}


def _extras(prompt: str) -> dict[str, Any]:
    """Offline: unused 'did' facts become bullets (only when there's room); role keywords become skill suggestions,
    backed when an entry's own words mention them."""
    room = int((re.search(r"<room_lines>(\d+)</room_lines>", prompt) or [0, "0"])[1])
    bank = json.loads(_tag(prompt, "brag_bank") or "[]")
    role = json.loads(_tag(prompt, "role") or "{}")
    used = _tag(prompt, "resume").lower()
    bullets = []
    for b in bank:
        for did in b.get("did") or []:
            if room < 2 or len(bullets) >= room // 2 or did.lower()[:40] in used:
                continue
            text = _fit(f"Handled {_lc(did)} at {b['organization']}")
            if len(text) < MIN_CHARS:
                text = _fit(f"Handled {_lc(did)} as {b['title']} at {b['organization']}, on every shift worked there")
            if MIN_CHARS <= len(text) <= MAX_CHARS and not find_banned_terms(text):
                bullets.append({"source_brag_id": b["id"], "text": text, "source_quote": did, "priority_score": 4})
    skills = []
    for kw in (role.get("keywords") or [])[:10]:
        ev = next(((b["id"], d) for b in bank for d in (b.get("did") or []) if kw.lower() in d.lower()), None)
        skills.append({"skill": kw, "category": "Role skills", "why": "named in the job posting",
                       "evidence_brag_id": ev[0] if ev else "", "evidence_quote": ev[1] if ev else ""})
    return {"bullets": bullets, "skills": skills}


def _edit(prompt: str) -> dict[str, Any]:
    """Offline: a few plain requests; anything else gets an explanation instead of a guess."""
    said = re.findall(r"^\[user\] (.*)$", _tag(prompt, "conversation"), re.M)
    msg = (said[-1] if said else "").strip()
    low = msg.lower()
    ops: list[dict[str, Any]] = []
    m = re.search(r"\b(airy|spacious|roomy|standard|compact|auto)\b.*\blayout|\blayout\b.*\b(airy|spacious|roomy|standard|compact|auto)\b", low)
    if m:
        ops.append({"op": "set_layout", "value": m.group(1) or m.group(2)})
    if re.search(r"\b(remove|drop|delete)\b.*\bsummary\b", low):
        ops.append({"op": "set_summary", "text": ""})
    m = re.search(r"\b(?:remove|drop)\s+(?:the\s+)?skill\s+(.+)$", msg, re.I)
    if m:
        ops += [{"op": "remove_skill", "skill": x.strip(" .")} for x in m.group(1).split(",") if x.strip(" .")]
    m = re.search(r"\badd\s+(?:the\s+)?skills?\s+(.+)$", msg, re.I)
    if m:
        ops += [{"op": "add_skill", "skill": x.strip(" ."), "category": "Skills"} for x in m.group(1).split(",") if x.strip(" .")]
    m = re.search(r"\bpages?\b.*\b([12])\b|\b([12])\s+pages?\b", low)
    if m and "page" in low and re.search(r"\b(make|set|use|fit)\b", low):
        ops.append({"op": "set_pages", "value": m.group(1) or m.group(2)})
    reply = ("Done." if ops else "The offline demo only understands: 'remove the summary', 'add skill X', "
             "'remove skill X', 'use a roomy layout', 'make it 2 pages'. Turn off dry run for anything else.")
    return {"reply": reply, "ops": ops}


RESPONDERS = {
    "JobRequirements": _requirements, "GapTriage": _triage,
    "MarketSynthesis": lambda *a, **k: {"proof_signals": [], "responsibilities": []},
    "ProjectPlan": lambda *a, **k: {"projects": []},
    "FitScore": _fit_score, "AnswerPlan": _answers, "OutreachDraft": _outreach, "FactMatchPlan": lambda *a, **k: {"matches": []},
    "GrillTurn": _grill, "CoverageCheck": _coverage, "InterviewTurn": _interview, "IngestResult": _ingest, "StandoutRubric": _rubric,
    "DraftResume": _draft, "RewriteResult": _rewrite, "ShortenResult": _shorten,
    "ResumeExtras": _extras, "EditPlan": _edit,
}


def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    tool = info.output_tools[0]
    kind = tool.parameters_json_schema.get("title", "")
    args = RESPONDERS[kind](_prompt(messages))
    return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args=args)])


def demo_model() -> FunctionModel:
    return FunctionModel(_respond, model_name="resumectl-demo")


# ------------------------------------------------------------------ ScaleDown (offline fake, same response shapes)

def demo_scaledown_transport(path: str, body: dict):
    """Deterministic stand-in for api.scaledown.ai: keyword rules, never the network."""
    import json as _json
    import re as _re

    def first_label(text: str, labels: list[dict]) -> tuple[str, dict]:
        low = text.lower()
        names = [l["name"] for l in labels]
        hits = [n for n in names if n.lower().replace("_", " ") in low]
        top = hits[0] if hits else names[-1]
        return top, {n: (0.9 if n == top else 0.1 / max(1, len(names) - 1)) for n in names}

    if path == "/classify":
        labels = body["labels"]
        if body.get("chunks"):
            res = []
            for c in body["chunks"]:
                top, sc = first_label(c["text"], labels)
                res.append({"id": c["id"], "top_label": top, "scores": sc})
            return 200, {"results": res, "input_tokens": 10 * len(body["chunks"])}
        top, sc = first_label(body["text"], labels)
        return 200, {"top_label": top, "scores": sc, "input_tokens": 20}
    if path == "/v1/scaledown":
        ans = {}
        for k, q in body["questions"].items():
            if q["type"] == "noul":
                ans[k] = {"type": "noul", "noul": 0.05}
            else:
                key = next(iter(q["criteria"]))
                ans[k] = {"type": "choice", "choice": key, "confidence": 0.9, "probabilities": {key: 0.9}}
        return 200, {"answers": ans, "usage": {"input_tokens": 30}}
    text = body["messages"][-1]["content"]
    if body.get("model", "").startswith("summarize"):
        return 200, {"choices": [{"message": {"content": _json.dumps({"summary": text[:200]})}}]}
    props = body["response_format"]["json_schema"]["schema"]["properties"]
    words = _re.findall(r"\b(Python|TypeScript|React|SQL|AWS|Docker|Kubernetes|Salesforce)\b", text)
    out = {k: (list(dict.fromkeys(words)) if v.get("type") == "array" else None) for k, v in props.items()}
    return 200, {"choices": [{"message": {"content": _json.dumps({"entities": [], "structured_result": out, "input_tokens": 50})}}]}
