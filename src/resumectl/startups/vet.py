"""The sanitation layer: the last gate between stored facts and an email. Every fact that goes into a draft is
re-checked here against its sources. Anything doubtful is either cleaned (a safer wording that is still true) or the
draft is held back with a reason. Nothing is ever filled in or guessed.

  identity   the website we found is the company in the funding news (ScaleDown classify: same / different company)
  stage      pre-seed / seed / Series A, or an amount in range; an SEC filer registered years ago isn't a seed startup
  country    US only (by default): non-US LinkedIn subdomains, foreign currency or wording ("mn", "crore", "CAD"),
             a non-US location, or ScaleDown's US judgement below 0.5
  contact    a known role (founder / CTO / eng lead / recruiter); a generic Form D title ("Executive Officer",
             "Director") is not enough; no other employer in the title
  funding    round and amount recomputed from every source headline (the most common reading wins); "led by X" only
             when a source says "led by" X
  building   must read as a sentence about the company; a bare fragment is rephrased ("works on ..."), not invented
  hiring     only an engineering role is named; sales / design / ops roles fall back to the general ask
  brag       your entry's own words, but only a well-formed line (a real sentence fragment, not "python")
  text       final pass over the email: no None / null / {placeholders}, no doubled words or spaces, company name
             without "Inc." / "LLC"
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Optional

from ..agents import scaledown as sd

ENG_ROLE = re.compile(r"\b(engineer|engineering|developer|technical staff|mts|swe|sre|ml|machine learning|ai|data scien|"
                      r"scientist|research|infrastructure|platform|backend|back-end|frontend|front-end|full[- ]?stack|"
                      r"devops|security|software|architect|cto|kernel|inference|llm)\b", re.I)
NOT_ENG_ROLE = re.compile(r"\b(sales|account|marketing|growth marketer|designer|recruit|clinical|coordinator|associate|"
                          r"business development|bdr|sdr|commercialization|operations|finance|legal|compliance|support|"
                          r"customer success|success manager|office|executive assistant|nurse|director of)\b", re.I)
GENERIC_TITLE = re.compile(r"^\s*(executive officer|director|promoter|officer|member|manager|executive officer,? director)"
                           r"(\s*[,/&]\s*(executive officer|director|promoter))*\s*$", re.I)
NON_US_LINKEDIN = re.compile(r"https?://(?!www\.|us\.)([a-z]{2})\.linkedin\.com", re.I)
FOREIGN_WORDING = re.compile(r"\$\s?\d[\d.,]*\s?mn\b|\bcrore\b|\blakh\b|₹|\brs\.?\s?\d|\bINR\b|€|£|\bCAD\b|C\$|\bAUD\b|A\$",
                             re.I)
CORP_SUFFIX = re.compile(r",?\s+(inc|inc\.|llc|l\.l\.c\.|corp|corp\.|corporation|ltd|ltd\.|co\.)$", re.I)
SEED_ERA_CIK = 1_900_000   # SEC CIKs are issued in order; below ~1.9M the company registered with the SEC before ~2022
SAME_CO = [
    {"name": "same", "rubric": "The website description is plausibly the same company the funding news is about: same "
                               "kind of product and market."},
    {"name": "different", "rubric": "The website describes a different business than the news: another industry or "
                                    "product, so this is a different company with a similar name."},
]


@dataclass
class Vetted:
    ok: bool
    reasons: list[str] = field(default_factory=list)     # why it was held back
    fixes: list[str] = field(default_factory=list)       # what was cleaned
    s: dict[str, Any] = field(default_factory=dict)      # the cleaned company record used for the email


def display_name(name: str) -> str:
    n = CORP_SUFFIX.sub("", name.strip())
    return n if n else name


FUNDING_WORDS = re.compile(r"\b(rais\w*|seed|pre-?seed|series\s+[a-h]|round|funding|funded|financing|backed|led by|form d)\b", re.I)


def _quotes(s: dict) -> list[str]:
    """Source lines that talk about the raise (news, X, Form D). Hiring posts are left out: their dollar amounts are
    salaries, not rounds."""
    return [x.get("quote") or "" for x in s.get("sources") or []
            if x.get("quote") and x.get("kind") in ("news", "x", "sec", "fundable") and FUNDING_WORDS.search(x["quote"])]


def recount_funding(s: dict) -> tuple[Optional[str], Optional[int]]:
    """Round and amount as the sources themselves say it: the most common reading across all headlines."""
    from .pipeline import ROUND_WORDS, parse_usd

    rounds, amounts = Counter(), Counter()
    for q in _quotes(s):
        for name, rx in ROUND_WORDS:
            if re.search(rx, q, re.I):
                rounds[name] += 1
                break
        a = parse_usd(q)
        if a:
            amounts[round(a, -4)] += 1     # $3.7M and $3.71M agree
    rnd = rounds.most_common(1)[0][0] if rounds else None
    amt = amounts.most_common(1)[0][0] if amounts else None
    return rnd, int(amt) if amt else None


def led_by_supported(s: dict, investor: str) -> bool:
    inv = re.escape(investor.lower())
    return any(re.search(rf"led by\s+(the\s+)?{inv}\b", q.lower()) for q in _quotes(s))


def sec_cik(s: dict) -> Optional[int]:
    for x in s.get("sources") or []:
        m = re.search(r"/edgar/data/(\d+)/", x.get("url") or "")
        if x.get("kind") == "sec" and m:
            return int(m.group(1))
    return None


def non_us_signals(s: dict, person: dict) -> list[str]:
    from .pipeline import NON_US, US

    out = []
    m = NON_US_LINKEDIN.search(person.get("linkedin_url") or "")
    if m:
        out.append(f"contact's LinkedIn is {m.group(1)}.linkedin.com")
    text = " ".join(_quotes(s))
    if FOREIGN_WORDING.search(text):
        out.append(f"non-US money wording in the news ({FOREIGN_WORDING.search(text).group(0).strip()})")
    loc = s.get("location") or ""
    if loc and NON_US.search(loc) and not US.search(loc):
        out.append(f"location {loc}")
    import json as _json

    try:
        us_p = _json.loads(s.get("fit_json") or "{}").get("us_p")
    except ValueError:
        us_p = None
    # ScaleDown's US judgement sits near 0.35 whenever the page doesn't say where the company is, so on its own it
    # only blocks when it is confident; otherwise it backs up a concrete signal.
    if us_p is not None and not (loc and US.search(loc)):
        if us_p < 0.15 or (out and us_p < 0.5):
            out.append(f"ScaleDown says probably not US-based (p={us_p:.2f})")
    return out


def same_company(s: dict) -> Optional[float]:
    """P(the website we found is the company in the news). None when there's nothing to compare."""
    news = [q for x in s.get("sources") or [] if x.get("kind") in ("news", "x") for q in [x.get("quote") or ""] if q]
    news = [q for q in news if FUNDING_WORDS.search(q)] or news
    if not news or not s.get("building"):
        return None
    text = f"Funding news: {' | '.join(news[:3])}\nWebsite {s.get('domain') or ''} says: {s['building']}"
    try:
        r = sd.classify(text, SAME_CO, purpose="startups: vet identity")
    except sd.ScaleDownError:
        return None
    return r.score("same")


def building_sentence(s: dict) -> Optional[str]:
    """The site summary as a sentence about the company, or None. Rephrases a fragment, never adds facts."""
    b = (s.get("building") or "").strip().rstrip(".")
    if not b:
        return None
    name = display_name(s["name"])
    first = b.split()[0].lower()
    if b.lower().startswith(name.lower()) or first in ("it", "they"):
        return b
    if b.lower().startswith("the company"):
        return name + b[len("the company"):]
    if re.match(r"^(builds?|makes?|develops?|offers?|provides?|helps?|is|creates?)\b", b, re.I):
        return f"{name} {b[0].lower()}{b[1:]}"
    if re.search(r"\b(builds?|makes?|develops?|offers?|provides?|helps?|creates?|is|are)\b", b, re.I):
        return None    # a sentence about something else ("Flip builds ..." under another name): leave it out
    return f"{name} works on {b[0].lower()}{b[1:]}"


def eng_role(roles: list[str]) -> Optional[str]:
    for r in roles or []:
        if ENG_ROLE.search(r) and not NOT_ENG_ROLE.search(r):
            return r
    return None


def brag_ok(line: Optional[str]) -> bool:
    """A Brag Bank line fit to quote: not a bare tool name, not a 'Label:' note, no first-person chatter."""
    if not line:
        return False
    body = line.strip()
    words = re.findall(r"[A-Za-z]+", body.split(";")[0])
    if len(words) < 5:
        return False
    if re.match(r"^\s*[A-Za-z /&-]{2,20}:\s", body):
        return False
    return not re.search(r"\b(I|I'm|my|whole)\b", body)


def vet(s: dict, person: dict, prefs) -> Vetted:
    """Check one company + contact before an email is written. Returns the cleaned record or the reasons to hold."""
    from .pipeline import works_elsewhere
    from .email import CONTACT_KINDS

    v = Vetted(ok=True, s=dict(s))
    c = v.s
    # identity
    p_same = same_company(s)
    if p_same is not None and p_same < 0.5:
        v.reasons.append(f"website {s.get('domain')} looks like a different company than the funding news (p_same={p_same:.2f})")
    # stage
    rnd, amt = recount_funding(s)
    if rnd and rnd != c.get("round"):
        v.fixes.append(f"round {c.get('round')} -> {rnd} (from the headlines)")
        c["round"] = rnd
    if amt and amt != c.get("amount_usd"):
        v.fixes.append(f"amount {c.get('amount_usd')} -> {amt} (from the headlines)")
        c["amount_usd"] = amt
    if c.get("round") == "series_b_plus":
        v.reasons.append("Series B or later, not an early-stage raise")
    cik = sec_cik(s)
    kinds = {x.get("kind") for x in s.get("sources") or []}
    if cik and cik < SEED_ERA_CIK and kinds <= {"sec"}:
        v.reasons.append(f"Form D filer registered with the SEC years ago (CIK {cik}): not a new seed-stage startup")
    if c.get("amount_usd") and prefs.max_amount_usd and c["amount_usd"] > prefs.max_amount_usd:
        v.reasons.append(f"raised ${c['amount_usd']:,}, above your max")
    # country
    if prefs.countries == ["US"]:
        sig = non_us_signals(s, person)
        if sig:
            v.reasons.append("probably not US-based: " + "; ".join(sig))
    # contact
    title = person.get("title") or ""
    if person.get("kind") not in CONTACT_KINDS:
        v.reasons.append(f"{person.get('name')}'s role at the company isn't known ({title or 'no title'})")
    elif GENERIC_TITLE.match(title) and "founder" not in title.lower():
        v.reasons.append(f"{person.get('name')} is listed only as '{title}': role unknown")
    if works_elsewhere(title, s["name"]):
        v.reasons.append(f"{person.get('name')}'s title names another employer ({title})")
    # funding wording
    inv = [i for i in c.get("investors") or [] if i and i != "Y Combinator"]
    if inv and not led_by_supported(s, inv[0]):
        c["investors"] = [i for i in c.get("investors") or [] if i == "Y Combinator"]
        v.fixes.append(f"dropped 'led by {inv[0]}' (no source says so)")
    # building line
    sent = building_sentence(c)
    orig = (c.get("building") or "").strip().rstrip(".") or None
    if sent != orig:
        v.fixes.append("rephrased the 'what they build' line" if sent else "dropped an unclear 'what they build' line")
    c["building"] = sent
    # hiring line
    role = eng_role(c.get("hiring_roles") or [])
    if (c.get("hiring_roles") or []) and role != (c.get("hiring_roles") or [None])[0]:
        v.fixes.append(f"hiring line uses {role!r}" if role else "dropped a non-engineering hiring line")
    c["hiring_roles"] = [role] if role else []
    c["name"] = display_name(c["name"])
    v.ok = not v.reasons
    return v


BAD_TEXT = [(re.compile(r"\b(None|null|undefined|nan)\b"), "a missing value"), (re.compile(r"[{}]"), "a placeholder"),
            (re.compile(r"\b(\w+) \1\b", re.I), "a doubled word"), (re.compile(r"[^\n] {2,}\S"), "a double space"),
            (re.compile(r"[.!?] +[a-z]"), "a sentence starting in lower case"), (re.compile(r"\s[,.]"), "a space before punctuation")]


def text_problems(body: str) -> list[str]:
    out = []
    for rx, what in BAD_TEXT:
        m = rx.search(body)
        if m:
            out.append(f"{what}: '{body[max(0, m.start() - 15):m.end() + 15].strip()}'")
    return out
