"""JobRequirements from ScaleDown SLMs: one narrow call per question instead of one big prompt.

  1. local     split the JD into lines, carry section headings down ("Nice to have" -> the bullets under it),
               drop EEO / benefits / privacy boilerplate
  2. classify  every line (chunks of <=50): requirement / preferred / responsibility / about_company / other
  3. extract   technical skills from must-lines (requirements + responsibilities), then from preferred lines
  4. extract   business skills from the same two groups (separate call: one granularity per call)
  5. extract   years of experience (requirement lines) -> smallest integer
  6. decide    degree (only when the requirement lines mention a degree at all; else null, no call)
  7. classify  domains, multi-label over the about-company lines, fixed vocabulary
  8. classify  requirement lines: "asks for something the candidate has DONE" -> proof signals
  9. summarize proof-signal lines and responsibility lines into <=5 short phrases each

Every skill is a span copied from the posting, so it is verbatim evidence. Output is the same JobRequirements model
the Claude path returns, so aggregation, the market base resume and the match meter don't change.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional

from ..agents import scaledown as sd
from .schemas import JobRequirements, SkillReq

# ------------------------------------------------------------------ 1. local pre-processing

BOILERPLATE = re.compile(
    r"equal (employment )?opportunit|eeo\b|without regard to|race, colou?r|sexual orientation|veteran status|"
    r"reasonable accommodation|privacy (policy|notice)|e-verify|pay transparency|background check|"
    r"recruitment agenc|unsolicited resume|by applying|applicant privacy|benefits include|we offer|"
    r"401\(?k\)?|health(, dental| insurance)|paid time off|\bpto\b|parental leave|salary range|base salary|"
    r"compensation range|the (estimated|expected) (base )?pay", re.I)
NICE_HEAD = re.compile(r"nice|bonus|preferred|plus|ideally|extra credit|stand out|desired|good to have", re.I)
MUST_HEAD = re.compile(r"require|qualif|must|you have|you bring|who you are|what you.?ll need|looking for|skills|experience|about you", re.I)
RESP_HEAD = re.compile(r"responsib|you.?ll do|what you.?ll|the role|your impact|day to day|in this role|you will", re.I)
DEGREE_RX = re.compile(r"\b(degree|bachelor|master|ph\.?\s?d|doctorate|b\.?s\.?|m\.?s\.?|bsc|msc|undergraduate|graduate)\b", re.I)


@dataclass
class Line:
    text: str
    heading: str = ""


HEAD_WORDS = re.compile(
    r"responsib|requirement|qualif|about|preferred|nice|bonus|benefit|perks|you.?ll|you are|you have|who you|what you|"
    r"why |the role|role|experience|skills|overview|mission|team|company|culture|compensation|pay|location|"
    r"plus|ideal|must|need|looking for|day to day|impact|offer|apply|process|bring", re.I)


HEAD_ONLY = re.compile(r"^(key |main |your |the |what |who |about |our )?(responsibilities|requirements|qualifications|"
                       r"minimum qualifications|preferred qualifications|nice to have|bonus|benefits|perks|about (us|the role|you)|"
                       r"the role|role|overview|what you.?ll do|who you are|what we offer)\b", re.I)


def _is_heading(s: str) -> bool:
    """Section titles: 'Key Responsibilities', 'Nice to have:', 'What you'll bring'. Not short content bullets."""
    w = s.split()
    if not w or len(s) > 70 or re.search(r"[.;,]$", s):
        return False
    if s.endswith(":") and len(w) <= 8:
        return True
    return len(w) <= 5 and bool(HEAD_WORDS.search(s)) and not re.search(r"\d|/|\(", s)


def split_lines(description: str) -> list[Line]:
    raw = [re.sub(r"^\s*([-*•·●▪◦–]|\d+[.)])\s*", "", l).strip() for l in (description or "").splitlines()]
    raw = [l for l in raw if l and l not in "-*•"]
    out: list[Line] = []
    heading = ""
    for i, l in enumerate(raw):
        nxt = raw[i + 1] if i + 1 < len(raw) else ""
        if _is_heading(l) and nxt:
            if not l.endswith(":") and len(l) >= 12 and not BOILERPLATE.search(l) and not HEAD_ONLY.match(l):
                out.append(Line(l, heading))  # could be content ("Experience with Kubernetes"): keep it as a line too
            heading = l.rstrip(":")
            continue
        parts = re.split(r"(?<=[a-z0-9)][.!?])\s+(?=[A-Z])", l) if len(l) > 260 else [l]
        for p in parts:
            p = p.strip()
            if len(p) >= 12 and not BOILERPLATE.search(p):
                out.append(Line(p[:600], heading))
    return out


# ------------------------------------------------------------------ prompts (rubrics / descriptions)

LINE_LABELS = [
    {"name": "requirement", "rubric": "Does this line state a skill, experience, degree or qualification the candidate must have?"},
    {"name": "preferred", "rubric": "Does this line state a skill or experience that is preferred, a bonus, a plus or nice to have?"},
    {"name": "responsibility", "rubric": "Does this line describe work the new hire will do in the role?"},
    {"name": "about_company", "rubric": "Does this line describe the company, its product, customers, mission or industry?"},
    {"name": "other", "rubric": "Is this line about benefits, pay, location, schedule, the hiring process or legal text?"},
]

TECH_SKILL = {"type": "array", "items": {"type": "string"},
              "description": "Find each programming language, framework, library, database, cloud platform, tool or technical "
                             "method named, e.g. Python, React, PostgreSQL, AWS, Kubernetes, CI/CD, RAG, LLM evaluation"}
BIZ_SKILL = {"type": "array", "items": {"type": "string"},
             "description": "Find each sales, marketing, customer or business skill, channel or tool named, e.g. cold calling, "
                            "outbound prospecting, Salesforce, HubSpot, paid ads, SEO, content marketing, account management"}
YEARS = {"type": "string", "description": "Find the number of years of experience required, e.g. '5+ years'"}

DEGREE_CRITERIA = {
    "no_degree_needed": "The text says no degree is required, or that equivalent experience replaces a degree",
    "bachelor": "The text requires a bachelor's degree (BS, BA, BSc, undergraduate degree)",
    "master": "The text requires a master's degree (MS, MSc, MBA)",
    "phd": "The text requires a PhD or doctorate",
    "not_required": "A degree is mentioned only as preferred, or not as a requirement at all",
}
DEGREE_MAP = {"no_degree_needed": "none", "bachelor": "bachelor", "master": "master", "phd": "phd", "not_required": None}

DOMAINS = [
    ("fintech", "Does the company work in finance, payments, banking, insurance or accounting?"),
    ("healthcare", "Does the company work in healthcare, medicine, biotech or health insurance?"),
    ("developer tools", "Does the company build tools or infrastructure for software developers?"),
    ("AI infrastructure", "Does the company build AI models, AI platforms or infrastructure for machine learning?"),
    ("enterprise SaaS", "Does the company sell business software to other companies?"),
    ("security", "Does the company work in cybersecurity, identity or fraud prevention?"),
    ("data and analytics", "Does the company build data platforms, databases or analytics products?"),
    ("e-commerce", "Does the company work in online retail, marketplaces or shopping?"),
    ("marketing and sales tech", "Does the company build marketing, advertising or sales software?"),
    ("education", "Does the company work in education or learning?"),
    ("logistics", "Does the company work in logistics, supply chain, transportation or delivery?"),
    ("consumer apps", "Does the company build apps used directly by consumers?"),
    ("robotics and hardware", "Does the company build robots, devices, chips or physical hardware?"),
    ("government and defense", "Does the company serve government, public sector or defense?"),
    ("legal", "Does the company work in legal services or legal technology?"),
    ("HR and recruiting", "Does the company work in hiring, recruiting, HR or workforce management?"),
]
DOMAIN_LABELS = [{"name": n, "rubric": r} for n, r in DOMAINS]

PROOF_LABELS = [
    {"name": "done_before", "rubric": "Does this line ask for something the candidate has already done or achieved, such as shipped, built, led, owned or launched something?"},
    {"name": "skill_or_trait", "rubric": "Does this line ask for a skill, a tool, years of experience, a degree or a personal trait?"},
]

PHRASES = ("Rewrite as at most 5 short phrases, one per line, each under 12 words, using only what the text says. "
           "No numbering, no extra commentary.")

# ------------------------------------------------------------------ merge helpers

_JUNK = re.compile(r"^(experience|skills?|tools?|technologies|systems?|frameworks?|platforms?|data|software|code|"
                   r"engineering|ai|the|and|or|etc\.?|communication|collaboration|email|e-mail|customers?|coaching|"
                   r"leadership|teamwork|problem[- ]solving|ownership|architecture|cloud|api|backend|frontend|integrations?|"
                   r"software engineering|sales|marketing|operations|support|documentation|writing|research|analysis|"
                   r"strategy|design|development|testing|security|infrastructure|product|startups?)$", re.I)


def clean_skill(s: str) -> Optional[str]:
    s = re.sub(r"\s+", " ", (s or "").strip(" ,;:()[]-–•*\"'")).rstrip(".")
    if not s or len(s) > 48 or len(s.split()) > 5 or _JUNK.match(s):
        return None
    return s


def first_years(texts: list[str]) -> Optional[int]:
    """The first number of years stated ('6+ years, with 3+ at senior level' -> 6)."""
    for t in texts:
        m = re.search(r"\b(\d{1,2})\s*\+?\s*(?:-\s*\d+\s*)?(?:years?|yrs?)\b", t or "", re.I) or \
            re.fullmatch(r"\s*(\d{1,2})\s*\+?\s*", t or "")
        if m and 0 < int(m.group(1)) < 30:
            return int(m.group(1))
    return None


def min_years(texts: list[str]) -> Optional[int]:
    ys = [int(x) for t in texts for x in re.findall(r"\b(\d{1,2})\s*\+?\s*(?:-\s*\d+\s*)?(?:years?|yrs?)\b", t or "", re.I)]
    ys += [int(x) for t in texts for x in re.findall(r"^\s*(\d{1,2})\s*\+?\s*$", t or "")]
    ys = [y for y in ys if 0 < y < 30]
    return min(ys) if ys else None


def phrases(summary: str, limit: int = 5) -> list[str]:
    out = []
    for l in re.split(r"\n|(?<=\.)\s+(?=[A-Z])", summary or ""):
        l = re.sub(r"^\s*([-*•·]|\d+[.)])\s*", "", l).strip().rstrip(".")
        if 3 <= len(l) <= 120 and l not in out:
            out.append(l)
    return out[:limit]


def _skills(res: dict, key: str) -> list[str]:
    out = []
    for v in res.get(key) or []:
        c = clean_skill(v if isinstance(v, str) else str(v))
        if c and c.lower() not in {x.lower() for x in out}:
            out.append(c)
    return out


# ------------------------------------------------------------------ the pipeline


def requirements_sd(title: str, company: str, description: str, workers: int = 6) -> JobRequirements:
    lines = split_lines(description)
    if not lines:
        raise sd.ScaleDownError("no usable lines in the description")

    def hint(l: Line) -> str:
        return f"[{l.heading}] {l.text}" if l.heading else l.text

    tags = sd.classify_many([hint(l) for l in lines], LINE_LABELS, purpose="req: tag lines")
    groups: dict[str, list[Line]] = {lab["name"]: [] for lab in LINE_LABELS}
    for l, t in zip(lines, tags):
        lab = t.top or "other"
        # a heading is stronger evidence than the line alone: bullets under "Nice to have" are preferred
        if lab in ("requirement", "preferred") and l.heading:
            if NICE_HEAD.search(l.heading):
                lab = "preferred"
            elif MUST_HEAD.search(l.heading) and lab == "preferred" and t.score("preferred") < 0.7:
                lab = "requirement"
        groups.setdefault(lab, []).append(l)

    req = [l.text for l in groups["requirement"]]
    pref = [l.text for l in groups["preferred"]]
    resp = [l.text for l in groups["responsibility"]]
    about = [f"{title} at {company}"] + [l.text for l in groups["about_company"]][:12]
    must_text = "\n".join(req + resp)
    nice_text = "\n".join(pref)

    jobs = {
        "tech_must": lambda: sd.extract(must_text, {"technical skill": TECH_SKILL}, purpose="req: tech skills (must)"),
        "tech_nice": lambda: sd.extract(nice_text, {"technical skill": TECH_SKILL}, purpose="req: tech skills (nice)"),
        "biz_must": lambda: sd.extract(must_text, {"business skill": BIZ_SKILL}, purpose="req: business skills (must)"),
        "biz_nice": lambda: sd.extract(nice_text, {"business skill": BIZ_SKILL}, purpose="req: business skills (nice)"),
        "years": lambda: sd.extract("\n".join(req), {"years of experience": YEARS}, purpose="req: years"),
        "domains": lambda: sd.classify("\n".join(about), DOMAIN_LABELS, multi_label=True, purpose="req: domains"),
        "proof": lambda: sd.classify_many(req, PROOF_LABELS, purpose="req: proof lines") if req else [],
        "resp": lambda: sd.summarize("\n".join(resp[:15]), PHRASES, 200, purpose="req: responsibilities") if resp else "",
    }
    if DEGREE_RX.search("\n".join(req)):
        jobs["degree"] = lambda: sd.decide("\n".join(req), {"degree": {"type": "choice", "criteria": DEGREE_CRITERIA}},
                                           purpose="req: degree")
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {k: pool.submit(fn) for k, fn in jobs.items() if not (k.endswith("_nice") and not nice_text) and not (k.endswith("_must") and not must_text)}
        r = {k: f.result() for k, f in futs.items()}

    proof_lines = [t for t, c in zip(req, r.get("proof") or []) if c.top == "done_before" and c.score("done_before") >= 0.6]
    signals = phrases(sd.summarize("\n".join(proof_lines[:12]), PHRASES, 200, purpose="req: proof signals")) if proof_lines else []

    must = _skills(r.get("tech_must", {}), "technical skill") + _skills(r.get("biz_must", {}), "business skill")
    nice = _skills(r.get("tech_nice", {}), "technical skill") + _skills(r.get("biz_nice", {}), "business skill")
    if not must and len(must_text) > 300:
        # the must-have calls came back empty even after retries on a real requirements section (seen when the
        # service returns hollow 200s): recording "no required skills" would be wrong, so Claude reads this one
        raise sd.ScaleDownError("must-have skill calls empty")
    if not must and not nice and len(description or "") > 800:
        # every skill call came back empty even after retries: don't record "no skills", let Claude read this one
        raise sd.ScaleDownError("no skills found")

    skills: list[SkillReq] = []
    seen: set[str] = set()
    for name, is_must in [(s, True) for s in must] + [(s, False) for s in nice]:
        if name.lower() not in seen:
            seen.add(name.lower())
            skills.append(SkillReq(name=name, must=is_must))

    years_vals = [v for v in (r.get("years") or {}).get("years of experience", []) if isinstance(v, str)]
    req_text = "\n".join(req)
    years_vals.sort(key=lambda v: req_text.find(v) if v in req_text else 10 ** 6)   # earliest stated first
    deg = None
    if "degree" in r:
        ans = (r["degree"].get("degree") or {})
        if (ans.get("confidence") or 0) >= 0.5:
            deg = DEGREE_MAP.get(ans.get("choice"))
    dom = r.get("domains")
    domains = [n for n, sc in sorted((dom.scores if dom else {}).items(), key=lambda x: -x[1]) if sc >= 0.5][:3]

    return JobRequirements(
        skills=skills, domains=domains, min_years=first_years(years_vals) or min_years(req), degree=deg,
        proof_signals=signals, responsibilities=phrases(r.get("resp") or ""),
    )
