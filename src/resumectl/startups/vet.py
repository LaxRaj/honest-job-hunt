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
    checks: dict[str, Any] = field(default_factory=dict) # ScaleDown judgements, for the dashboard and tuning


def display_name(name: str) -> str:
    n = CORP_SUFFIX.sub("", name.strip())
    return n if n else name


FUNDING_WORDS = re.compile(r"\b(rais\w*|seed|pre-?seed|series\s+[a-h]|round|funding|funded|financing|backed|led by|form d)\b", re.I)


NOT_CLOSED = re.compile(r"\b(webinar|crowdfund\w*|wefunder|republic\.com|startengine|reg(ulation)? cf|seeking|"
                        r"to raise|plans? to raise|raising|looking to raise|aims to raise|opens? (its )?round|invest(ment)? opportunity)\b", re.I)


def _segment(quote: str, name: str) -> str:
    """The part of a roundup headline about this company ("Akara Raises $5.5M | CareLumi Closes $2.5M Pre-Seed")."""
    parts = [p.strip() for p in re.split(r"\s[|•·;]\s|\s[-–—]\s(?=[A-Z][\w.]+ (?:raises|closes|secures|lands|nabs))", quote) if p.strip()]
    if len(parts) < 2:
        return quote
    key = display_name(name).lower()
    mine = [p for p in parts if key and key in p.lower()]
    return " ".join(mine) if mine else quote


def _quotes(s: dict) -> list[str]:
    """Source lines that talk about the raise (news, X, Form D), cut down to the part about this company. Hiring posts
    are left out: their dollar amounts are salaries, not rounds."""
    return [_segment(x.get("quote") or "", s.get("name") or "") for x in s.get("sources") or []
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


ROLE_LABELS = [
    {"name": "engineering", "rubric": "A software, AI/ML, data, infrastructure, research or other engineering / technical "
                                      "role that an engineer would apply for"},
    {"name": "other", "rubric": "A sales, marketing, design, operations, clinical, support, finance or business role"},
]
BUILD_LABELS = [
    {"name": "clear", "rubric": "Says concretely what product or service the company builds, and ideally for whom"},
    {"name": "vague", "rubric": "A slogan, a vague claim, a fragment, or not about the company's product"},
]


def eng_role(roles: list[str], use_sd: bool = False) -> Optional[str]:
    """The first engineering role. Local keywords first; with use_sd, ScaleDown (classify) must agree too."""
    cands = [r for r in roles or [] if ENG_ROLE.search(r) and not NOT_ENG_ROLE.search(r)]
    if not cands or not use_sd:
        return cands[0] if cands else None
    try:
        res = sd.classify_many(cands[:20], ROLE_LABELS, purpose="startups: vet roles")
    except sd.ScaleDownError:
        return cands[0]
    return next((r for r, c in zip(cands, res) if c.score("engineering") >= 0.6), None)


def building_clear(sentence: Optional[str]) -> Optional[float]:
    if not sentence:
        return None
    try:
        return sd.classify(sentence, BUILD_LABELS, purpose="startups: vet building").score("clear")
    except sd.ScaleDownError:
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


COUNTRY = {"us": "The text says or clearly implies the company is based in the United States",
           "outside": "The text says or clearly implies the company is based outside the United States",
           "unclear": "The text does not say where the company is based"}


def company_state(s: dict) -> str:
    heads = " | ".join(_quotes(s)[:4]) or " | ".join((x.get("quote") or "") for x in (s.get("sources") or [])[:3])
    amt = f"${s['amount_usd']:,}" if s.get("amount_usd") else "undisclosed"
    return (f"COMPANY: {display_name(s['name'])} ({s.get('domain') or 'no website'})\nSOURCES: {heads}\n"
            f"ROUND: {s.get('round') or 'unknown'}, amount {amt}; investors: {', '.join(s.get('investors') or []) or 'not named'}\n"
            f"LOCATION: {s.get('location') or 'not stated'}\nWEBSITE SAYS: {s.get('building') or 'nothing read'}\n"
            f"TECH: {', '.join((s.get('tech') or [])[:12]) or 'unknown'}")


def sd_company(s: dict) -> dict[str, Any]:
    """One ScaleDown Decisions request with three questions about the company. {} when ScaleDown is unavailable."""
    qs = {
        "early": {"type": "noul", "instructions": "Is this a young, early-stage startup (pre-seed, seed or Series A), "
                                                  "not an established, public or later-stage company?"},
        "own_raise": {"type": "noul", "instructions": "Do the sources say this company itself raised money or joined an "
                                                      "accelerator (not a fund, an acquisition, or another company's news)?"},
        "country": {"type": "choice", "criteria": COUNTRY},
        "closed": {"type": "noul", "instructions": "Do the sources say the company has already raised or closed this money "
                                                   "(not still raising it, crowdfunding, or inviting investors to a webinar)?"},
    }
    try:
        a = sd.decide(company_state(s), qs, purpose="startups: vet company")
    except sd.ScaleDownError:
        return {}
    return {"early": (a.get("early") or {}).get("noul"), "own_raise": (a.get("own_raise") or {}).get("noul"),
            "closed": (a.get("closed") or {}).get("noul"),
            "country": (a.get("country") or {}).get("choice"), "country_p": (a.get("country") or {}).get("confidence")}


def sd_person(s: dict, person: dict) -> Optional[float]:
    """P(this person currently works at the company in a founding / leadership / engineering role)."""
    state = (f"{company_state(s)}\nPERSON: {person.get('name')}, title: {person.get('title') or 'not given'}; "
             f"found via: {person.get('source') or 'unknown'}; LinkedIn: {person.get('linkedin_url') or 'none'}")
    try:
        a = sd.decide(state, {"works_here": {"type": "noul", "instructions":
                      "Is this person currently a founder, executive or engineering leader at this company (not an "
                      "investor, advisor, customer, or someone at a different company with a similar name)?"}},
                      purpose="startups: vet contact")
    except sd.ScaleDownError:
        return None
    return (a.get("works_here") or {}).get("noul")


CLAIMS = {"funding": re.compile(r"Congrats on|recently raised"), "product": re.compile(r"From what I read"),
          "roles": re.compile(r"hiring for")}


def sd_email(s: dict, body: str) -> dict[str, Optional[float]]:
    """Final read of the finished email against the facts, one question per kind of claim (sharper than one overall
    question), plus whether it reads like a careful person wrote it."""
    state = f"FACTS:\n{company_state(s)}\nHIRING: {', '.join(s.get('hiring_roles') or []) or 'not listed'}\n\nEMAIL:\n{body}"
    qs = {
        "funding": {"type": "noul", "instructions": "Do the FACTS support what the email says about the company's funding: "
                                                    "the amount, the round and any investor named?"},
        "product": {"type": "noul", "instructions": "Do the FACTS support what the email says the company builds?"},
        "roles": {"type": "noul", "instructions": "Do the FACTS list the role the email says the company is hiring for?"},
        "clean": {"type": "noul", "instructions": "Is the email clear, polite and free of grammar mistakes, broken "
                                                  "sentences or wrong names that a founder would notice?"},
    }
    qs = {k: q for k, q in qs.items() if k == "clean" or CLAIMS[k].search(body)}   # only claims the email makes
    try:
        a = sd.decide(state, qs, purpose="startups: vet email")
    except sd.ScaleDownError:
        return {}
    return {k: (a.get(k) or {}).get("noul") for k in qs}


# thresholds, calibrated on the 11 drafts of 2026-12-18 plus tampered copies (scaledown-eval/startups-report.md).
# ScaleDown judgements block only when clearly negative: they back the rules, not replace them.
EARLY_MIN, OWN_RAISE_MIN, COUNTRY_CONF, PERSON_MIN, CLEAN_MIN, BUILD_MIN = 0.2, 0.2, 0.6, 0.25, 0.33, 0.35
SUPPORTED_MIN = {"funding": 0.45, "product": 0.45, "roles": 0.45}
CLOSED_MIN = 0.2


def vet_company(s: dict, prefs, use_sd: bool = True) -> Vetted:
    """Company-level checks: run right after enrichment (so a bad company is held before contacts are looked up) and
    again before every draft."""
    v = Vetted(ok=True, s=dict(s))
    c = v.s
    p_same = same_company(s) if use_sd else None
    if p_same is not None and p_same < 0.5:
        v.reasons.append(f"website {s.get('domain')} looks like a different company than the funding news (p_same={p_same:.2f})")
    rnd, amt = recount_funding(s)
    if rnd and rnd != c.get("round"):
        v.fixes.append(f"round {c.get('round')} -> {rnd} (from the headlines)")
        c["round"] = rnd
    elif not rnd and _quotes(s) and c.get("round") not in (None, "undisclosed"):
        # an email names a round only when a headline about this company says it
        v.fixes.append(f"dropped the round '{c.get('round')}' (no headline about {display_name(s['name'])} states it)")
        c["round"] = "undisclosed"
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
    j = sd_company(c) if use_sd else {}
    v.checks.update({"p_same": p_same, **j})
    if j.get("early") is not None and j["early"] < EARLY_MIN:
        v.reasons.append(f"ScaleDown: not an early-stage startup (p={j['early']:.2f})")
    if j.get("own_raise") is not None and j["own_raise"] < OWN_RAISE_MIN and kinds & {"news", "x"}:
        v.reasons.append(f"ScaleDown: the news isn't about this company raising money (p={j['own_raise']:.2f})")
    if kinds & {"news", "x"}:
        open_raise = [q for q in _quotes(s) if NOT_CLOSED.search(q)]
        if open_raise:
            v.reasons.append(f"the raise may not be closed yet: '{open_raise[0][:90]}'")
        elif j.get("closed") is not None and j["closed"] < CLOSED_MIN:
            v.reasons.append(f"ScaleDown: the sources don't say the money was already raised (p={j['closed']:.2f})")
    if prefs.countries == ["US"]:
        sig = non_us_signals(s, {})
        if j.get("country") == "outside" and (j.get("country_p") or 0) >= COUNTRY_CONF:
            sig.append(f"ScaleDown reads it as based outside the US (p={j['country_p']:.2f})")
        if sig and not (j.get("country") == "us" and (j.get("country_p") or 0) >= 0.8 and not FOREIGN_WORDING.search(" ".join(_quotes(s)))):
            v.reasons.append("probably not US-based: " + "; ".join(sig))
    inv = [i for i in c.get("investors") or [] if i and i != "Y Combinator"]
    if inv and not led_by_supported(s, inv[0]):
        c["investors"] = [i for i in c.get("investors") or [] if i == "Y Combinator"]
        v.fixes.append(f"dropped 'led by {inv[0]}' (no source says so)")
    sent = building_sentence(c)
    if sent and use_sd:
        pc = building_clear(sent)
        v.checks["building_clear"] = pc
        if pc is not None and pc < BUILD_MIN:
            sent = None
    orig = (c.get("building") or "").strip().rstrip(".") or None
    if sent != orig:
        v.fixes.append("rephrased the 'what they build' line" if sent else "dropped an unclear 'what they build' line")
    c["building"] = sent
    role = eng_role(c.get("hiring_roles") or [], use_sd)
    if (c.get("hiring_roles") or []) and role != (c.get("hiring_roles") or [None])[0]:
        v.fixes.append(f"hiring line uses {role!r}" if role else "dropped a non-engineering hiring line")
    c["hiring_roles"] = [role] if role else []
    c["name"] = display_name(c["name"])
    v.ok = not v.reasons
    return v


def vet_contact(v: Vetted, person: dict, prefs, use_sd: bool = True) -> Vetted:
    """Contact checks on top of a company result: local rules, then ScaleDown for people no trusted source named."""
    from .email import CONTACT_KINDS
    from .pipeline import TRUSTED_SOURCES, works_elsewhere

    title = person.get("title") or ""
    if prefs.countries == ["US"]:
        m = NON_US_LINKEDIN.search(person.get("linkedin_url") or "")
        if m:
            v.reasons.append(f"probably not US-based: contact's LinkedIn is {m.group(1)}.linkedin.com")
    if person.get("kind") not in CONTACT_KINDS:
        v.reasons.append(f"{person.get('name')}'s role at the company isn't known ({title or 'no title'})")
    elif GENERIC_TITLE.match(title) and "founder" not in title.lower():
        v.reasons.append(f"{person.get('name')} is listed only as '{title}': role unknown")
    if works_elsewhere(title, v.s["name"]):
        v.reasons.append(f"{person.get('name')}'s title names another employer ({title})")
    trusted = any(t in (person.get("source") or "") for t in TRUSTED_SOURCES)
    if use_sd and not v.reasons and not trusted:
        pw = sd_person(v.s, person)
        v.checks["works_here"] = pw
        if pw is not None and pw < PERSON_MIN:
            v.reasons.append(f"ScaleDown: {person.get('name')} may not work at {v.s['name']} (p={pw:.2f})")
    v.ok = not v.reasons
    return v


def vet(s: dict, person: dict, prefs, use_sd: bool = True) -> Vetted:
    """Company + contact checks before an email is written. Returns the cleaned record or the reasons to hold."""
    return vet_contact(vet_company(s, prefs, use_sd), person, prefs, use_sd)


def vet_email(v: Vetted, body: str, use_sd: bool = True) -> list[str]:
    """Problems with the finished text: local checks, then ScaleDown reads it against the facts."""
    out = text_problems(body)
    if use_sd and not out:
        r = sd_email(v.s, body)
        v.checks.update({f"email_{k}": x for k, x in r.items()})
        for claim in ("funding", "product", "roles"):
            if r.get(claim) is not None and r[claim] < SUPPORTED_MIN[claim]:
                out.append(f"ScaleDown: what the email says about {claim} isn't supported by the sources (p={r[claim]:.2f})")
        if r.get("clean") is not None and r["clean"] < CLEAN_MIN:
            out.append(f"ScaleDown: the email doesn't read cleanly (p={r['clean']:.2f})")
    return out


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
