"""Funded-startup pipeline. Every reading / sorting / scoring step is a narrow ScaleDown call; nothing is written by a
language model. Steps that fail fall back to local logic or skip the item, never to a guess.

find    sources -> ScaleDown triage (classify) -> round (classify, headline words win) -> facts (extract, 2 calls)
        -> local checks (amount in USD, window, country) -> dedupe -> startups table
enrich  website -> robots-checked pages -> line tags (classify chunks) -> tech / team / roles (extract) -> one-line
        "what they build" (summarize) -> hiring? US? track? fit (decide) -> people (Form D, site, article, public
        LinkedIn search, title kinds via classify) -> emails (site, pattern, guesses, MX check, Icypeas)
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Optional

from ..agents import scaledown as sd
from ..jobs.store import JobStore
from . import db
from .sources import RawItem

Log = Callable[[str], None]

# ------------------------------------------------------------------ triage + facts

KIND_LABELS = [
    {"name": "funding", "rubric": "Does this say a company raised money, such as a seed, pre-seed or Series A round?"},
    {"name": "launch", "rubric": "Does this announce a new startup or product launching?"},
    {"name": "hiring", "rubric": "Is this a startup describing the roles it is hiring for?"},
    {"name": "other", "rubric": "Is this about something else, such as a fund raising money, an acquisition, earnings or general news?"},
]
ISSUER_LABELS = [
    {"name": "tech_startup", "rubric": "Is this a young technology or science startup, such as software, AI, hardware, biotech or a health or fintech product?"},
    {"name": "vehicle", "rubric": "Is this an investment fund, holding company, real estate or property vehicle?"},
    {"name": "traditional", "rubric": "Is this a traditional business, such as mining, energy, a restaurant, retail store, bank or public company?"},
]
ROUND_LABELS = [
    {"name": "pre_seed", "rubric": "Is this a pre-seed round?"},
    {"name": "seed", "rubric": "Is this a seed round?"},
    {"name": "series_a", "rubric": "Is this a Series A round?"},
    {"name": "series_b_plus", "rubric": "Is this a Series B, C or later round, or a growth round?"},
    {"name": "undisclosed", "rubric": "Does it not say which round this is?"},
]
ROUND_WORDS = [("pre_seed", r"pre-?seed"), ("series_b_plus", r"series\s+[b-h]\b|growth round"), ("series_a", r"series\s+a\b"),
               ("seed", r"\bseed\b")]
SCALAR_FACTS = {
    "company": {"type": "string", "description": "Find the name of the company that raised money or launched"},
    "amount": {"type": "string", "description": "Find the amount of money raised, e.g. $4.5 million"},
    "location": {"type": "string", "description": "Find the city or country where the company is based"},
    "website": {"type": "string", "description": "Find the company's website address"},
}
LIST_FACTS = {
    "investors": {"type": "array", "items": {"type": "string"}, "description": "Find each investor or firm that invested"},
    "founders": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string", "description": "the person's full name"},
        "title": {"type": "string", "description": "their role, e.g. CEO, co-founder, CTO"}}},
        "description": "Find each founder or executive named, with their role"},
}
NON_US = re.compile(r"\b(uk|united kingdom|london|england|germany|berlin|france|paris|india|bangalore|bengaluru|mumbai|"
                    r"delhi|israel|tel aviv|singapore|australia|sydney|melbourne|canada|toronto|vancouver|brazil|nigeria|"
                    r"kenya|spain|madrid|netherlands|amsterdam|sweden|stockholm|japan|tokyo|china|korea|seoul|uae|dubai|"
                    r"indonesia|vietnam|mexico|egypt|ireland|dublin|switzerland|zurich|poland|italy|europe|african?|asia|"
                    r"australian|british|german|french|indian|israeli|canadian|european|swedish|dutch|japanese|chinese|"
                    r"korean|brazilian|nigerian|kenyan|spanish|italian|irish|swiss|polish|singaporean|emirati|egyptian|"
                    r"mexican|danish|finnish|norwegian|estonian|belgian|portuguese|austrian|turkish|saudi|pakistani|"
                    r"denmark|finland|norway|estonia|belgium|portugal|austria|turkey|pakistan|lithuania|latvia|czech)\b", re.I)
FOREIGN_MONEY = re.compile(r"€|£|₹|\b(eur|gbp|inr|cad|aud|sek|chf|crore|lakh|rs\.?)\b|\bcad \$", re.I)
EX_EMPLOYER = re.compile(r"\b(alum|alumni|alums|veteran|vets?|ex-|former|founders? of|backed)\b", re.I)
US = re.compile(r"\b(us|usa|u\.s\.|united states|new york|nyc|san francisco|sf|bay area|silicon valley|palo alto|los angeles|"
                r"seattle|austin|boston|chicago|denver|miami|atlanta|washington|california|texas|[A-Z][a-z]+, (CA|NY|TX|MA|WA))\b", re.I)


def parse_usd(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    t = text.replace(",", "")
    if re.search(r"€|£|\beur\b|gbp|inr|₹|\bcad\b|\baud\b|¥|\brs\.?\s|crore|lakh", t, re.I) and not re.search(r"(?<![A-Z])\$", t):
        return None
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)[\s-]*(billion|bn|b\b|million|mm|mn|m\b|thousand|k\b)?", t, re.I) or \
        re.search(r"(\d+(?:\.\d+)?)[\s-]*(billion|bn|million|mm|mn)\b", t, re.I)
    if not m:
        return None
    n = float(m.group(1))
    mult = {"b": 1e9, "bn": 1e9, "billion": 1e9, "m": 1e6, "mm": 1e6, "mn": 1e6, "million": 1e6, "k": 1e3, "thousand": 1e3}
    n *= mult.get((m.group(2) or "").lower(), 1)
    return int(n) if n >= 1000 else None


def round_of(text: str, cls: Optional[sd.ClassResult]) -> str:
    """Explicit words in the text win (they are the ground truth); ScaleDown decides when the text doesn't say."""
    for name, rx in ROUND_WORDS:
        if re.search(rx, text, re.I):
            return name
    if cls and cls.top and cls.score(cls.top) >= 0.6:
        return cls.top
    return "undisclosed"


def is_us(location: Optional[str], text: str = "") -> Optional[bool]:
    if FOREIGN_MONEY.search(text[:300]):
        return False   # an amount in euros / pounds / rupees: not a US raise
    s = f"{location or ''}"
    if US.search(s):
        return True
    if NON_US.search(s):
        return False
    if US.search(text[:400]) and not NON_US.search(text[:400]):
        return True
    if NON_US.search(text[:400]) and not US.search(text[:400]):
        return False
    return None


@dataclass
class FindReport:
    items: int = 0
    new_items: int = 0
    funding: int = 0
    kept: int = 0
    companies: int = 0
    dropped: dict[str, int] = field(default_factory=dict)

    def drop(self, why: str) -> None:
        self.dropped[why] = self.dropped.get(why, 0) + 1


def collect(prefs, sources: Iterable[str], log: Log) -> list[RawItem]:
    from .sources import hn, news, sec, x, yc

    items: list[RawItem] = []
    for s in sources:
        try:
            if s == "news":
                got = list(news.fetch(days=prefs.days, extra_terms=prefs.areas))
            elif s == "yc":
                got = list(yc.fetch(months=prefs.yc_months))
            elif s == "hn":
                got = list(hn.fetch(days=min(prefs.days, 60)))
            elif s == "sec":
                if not sec.contact():
                    log("SEC Form D skipped: set SEC_CONTACT_EMAIL in your shell profile (the SEC asks for a contact).")
                    continue
                got = list(sec.fetch(days=prefs.days, min_usd=prefs.min_amount_usd, max_usd=prefs.max_amount_usd))
            elif s == "x":
                got = list(x.fetch(days=min(prefs.days, 14)))
            elif s == "fundable":
                if not prefs.allow_paid:
                    log("Fundable skipped: it is paid ($0.06 per row); set startups.allow_paid: true to use it.")
                    continue
                from .sources import fundable

                got = list(fundable.fetch(days=prefs.days, rounds=tuple(prefs.rounds)))
            else:
                continue
        except Exception as e:  # one source failing never stops the others
            log(f"{s}: failed ({type(e).__name__}: {str(e)[:120]})")
            continue
        log(f"{s}: {len(got)} item(s)")
        items += got
    return items


def facts_from_text(it: RawItem) -> dict[str, Any]:
    """Two narrow extract calls (scalars; lists) over one item's text."""
    text = it.text[:6000]
    a = sd.extract(text, SCALAR_FACTS, purpose="startups: facts")
    b = sd.extract(text, LIST_FACTS, purpose="startups: people in news", retry_empty=1)
    first = lambda k: next((v for v in (a.get(k) or []) if isinstance(v, str) and v.strip()), None)
    founders = [f for f in (b.get("founders") or []) if isinstance(f, dict) and f.get("name")]
    return {"company": first("company"), "amount": first("amount"), "location": first("location"),
            "website": first("website"), "investors": [v for v in (b.get("investors") or []) if isinstance(v, str)][:8],
            "founders": founders[:6]}


def _company_from_headline(title: str) -> Optional[str]:
    m = re.match(r"^(?:AI[- ]?powered |Startup |Stealth )?([A-Z][\w.&'’-]*(?:\s+[A-Z][\w.&'’-]*){0,3})\s+(?i:raises|raised|secures|lands|closes|nabs|gets|announces|bags|snags)\b", title)
    if not m:
        return None
    name = m.group(1).strip()
    tail = re.split(r"\b(?:Startup|Start-Up|Company|Firm|Platform|Maker|Provider|Unicorn)\s+", name)
    return tail[-1].strip() if len(tail) > 1 and tail[-1].strip() else name


def find(store: JobStore, prefs, sources: Optional[list[str]] = None, log: Log = lambda m: None,
         max_items: int = 150) -> FindReport:
    """max_items: text items (news / HN / X) read per run; the rest stay unread for the next run."""
    rep = FindReport()
    items = collect(prefs, sources or prefs.sources, log)
    rep.items = len(items)
    by_src: dict[str, list[RawItem]] = {}
    for it in items:
        by_src.setdefault(it.source, []).append(it)
    fresh: list[RawItem] = []
    for src, its in by_src.items():
        done = db.seen(store, src, [i.item_id for i in its])
        fresh += [i for i in its if i.item_id not in done]
    rep.new_items = len(fresh)
    since = (date.today() - timedelta(days=prefs.days)).isoformat()
    dnc = {d.lower() for d in prefs.do_not_contact}

    def save(c: dict[str, Any], it: RawItem) -> None:
        name = (c.get("name") or "").strip()
        if not name or len(name) > 60 or name.lower() in dnc:
            rep.drop("no company name")
            return
        if c.get("round") not in (*prefs.rounds, "undisclosed", None):
            rep.drop(f"round {c.get('round')}")
            return
        amt = c.get("amount_usd")
        if amt and not (prefs.min_amount_usd <= amt <= prefs.max_amount_usd):
            rep.drop("amount out of range")
            return
        us = c.get("us")
        if prefs.countries == ["US"] and us is False:
            rep.drop("not US")
            return
        c["sources"] = [{"kind": it.source, "url": it.url, "quote": it.title[:200], "date": it.published_at}]
        c["country"] = "US" if us else c.get("country")
        sid = db.upsert(store, {k: v for k, v in c.items() if k not in ("us", "people")})
        for p in c.get("people") or []:
            db.add_person(store, sid, p["name"], p.get("title", ""), "other", source=it.source)
        rep.kept += 1

    # structured sources: facts are already known. Form D filings get one ScaleDown check: is this a tech startup?
    structured = [i for i in fresh if i.structured.get("name") or i.structured.get("form_d")]
    filings = [i for i in structured if "form_d" in i.structured]
    if filings:
        try:
            kinds = sd.classify_many([i.text[:1200] for i in filings], ISSUER_LABELS, purpose="startups: issuer")
            not_tech = {id(i) for i, k in zip(filings, kinds) if not (k.top == "tech_startup" and k.score("tech_startup") >= 0.5)}
        except sd.ScaleDownError:
            not_tech = set()
        for i in filings:
            if id(i) in not_tech:
                rep.drop("filing: not a tech startup")
        structured = [i for i in structured if id(i) not in not_tech]
    for it in structured:
        st = it.structured
        if "form_d" in st:
            f = st["form_d"]
            save({"name": f["name"], "round": "undisclosed", "amount_usd": f["amount_sold"], "announced_at": f["first_sale"] or it.published_at,
                  "location": f"{f['city']}, {f['state']}", "us": f["country"] == "US",
                  "people": [{"name": p["name"], "title": ", ".join(x for x in [p["title"], *p["roles"]] if x)} for p in f["people"]]}, it)
        else:
            save({"name": st["name"], "website": st.get("website"), "round": st.get("round") or "seed", "amount_usd": st.get("amount_usd"),
                  "announced_at": it.published_at, "investors": st.get("investors") or [], "location": st.get("location"),
                  "building": st.get("building"), "us": is_us(st.get("location"))}, it)

    # text sources: ScaleDown triage -> round -> facts
    texts = [i for i in fresh if not (i.structured.get("name") or i.structured.get("form_d"))]
    texts.sort(key=lambda i: i.published_at or "", reverse=True)
    per: dict[str, int] = {}
    chosen, later = [], set()
    srcs = {i.source for i in texts} or {"news"}
    cap = max(10, max_items // len(srcs))          # each source gets a fair share of this run
    for i in texts:
        if per.get(i.source, 0) < cap:
            per[i.source] = per.get(i.source, 0) + 1
            chosen.append(i)
        else:
            later.add((i.source, i.item_id))
    texts = chosen
    if texts:
        classify = sd.batch_classify if prefs.use_batches else sd.classify_many
        kinds = classify([i.text[:1500] for i in texts], KIND_LABELS, purpose="startups: triage")
        keep = []
        for it, k in zip(texts, kinds):
            kind = k.top if k.top and k.score(k.top) >= 0.5 else "other"
            if it.structured.get("kind") in ("launch", "hiring"):
                kind = it.structured["kind"]   # 'Launch HN' posts / 'Who is hiring' comments: the thread already says it
            if kind == "other":
                rep.drop("not a funding / launch / hiring item")
                continue
            if it.published_at and it.published_at < since:
                rep.drop("too old")
                continue
            keep.append((it, kind))
        rep.funding = sum(1 for _, k in keep if k == "funding")
        rounds = sd.classify_many([it.text[:800] for it, _ in keep], ROUND_LABELS, purpose="startups: round") if keep else []

        def one(pair):
            (it, kind), rc = pair
            try:
                f = facts_from_text(it)
            except sd.ScaleDownError:
                f = {}
            return it, kind, rc, f

        with ThreadPoolExecutor(max_workers=4) as pool:
            for it, kind, rc, f in pool.map(one, zip(keep, rounds)):
                name = _company_from_headline(it.title) or f.get("company")
                if name and re.search(rf"\b{re.escape(name)}\W+{EX_EMPLOYER.pattern[2:-2]}", it.title, re.I):
                    name = None   # "SpaceX alum raises ...": SpaceX is where the founder worked, not the company
                if it.source == "hn" and not name:
                    m = re.match(r"^(?:Launch HN:\s*)?([^|(–—-]{2,40})", it.title)
                    name = m.group(1).strip() if m else None
                rnd = round_of(it.text[:600], rc) if kind == "funding" else ("seed" if re.search(r"\(YC [WSFX]\d\d\)", it.title) else "undisclosed")
                save({"name": name, "website": f.get("website"), "round": rnd, "amount_usd": parse_usd(f.get("amount") or it.title),
                      "announced_at": it.published_at, "investors": f.get("investors") or [], "location": f.get("location"),
                      "us": is_us(f.get("location"), it.text), "people": f.get("founders") or []}, it)

    for src, its in by_src.items():
        db.mark_seen(store, src, [i.item_id for i in its if (i.source, i.item_id) not in later])
    rep.companies = len(db.listing(store))
    return rep


# ------------------------------------------------------------------ enrich

NOT_SITES = ("linkedin.com", "crunchbase.com", "x.com", "twitter.com", "techcrunch.com", "ycombinator.com", "news.ycombinator.com",
             "facebook.com", "instagram.com", "youtube.com", "medium.com", "github.com", "wikipedia.org", "bloomberg.com",
             "forbes.com", "businesswire.com", "prnewswire.com", "globenewswire.com", "pitchbook.com", "tracxn.com",
             "wellfound.com", "angel.co", "google.com", "reddit.com", "substack.com", "axios.com", "venturebeat.com",
             "finsmes.com", "eu-startups.com", "siliconangle.com", "geekwire.com", "law.com", "fortune.com", "reuters.com",
             "yahoo.com", "apple.com", "theinformation.com", "builtin.com", "glassdoor.com", "indeed.com", "zoominfo.com")
PAGES = ["", "about", "about-us", "company", "team", "careers", "jobs"]
LINE_TAGS = [
    {"name": "product", "rubric": "Does this line describe what the company's product does or who it is for?"},
    {"name": "customers", "rubric": "Does this line name customers, users, traction or results?"},
    {"name": "team", "rubric": "Does this line name a person on the team or describe the founders?"},
    {"name": "hiring", "rubric": "Does this line describe an open role or that the company is hiring?"},
    {"name": "tech", "rubric": "Does this line name technologies, tools or technical approaches the company uses?"},
    {"name": "other", "rubric": "Is this line navigation, legal text, a cookie notice or something else?"},
]
TITLE_KINDS = [
    {"name": "cto", "rubric": "Is this the chief technology officer or a technical co-founder?"},
    {"name": "founder", "rubric": "Is this a founder, co-founder or CEO?"},
    {"name": "eng_lead", "rubric": "Is this an engineering manager, head of engineering, VP of engineering or tech lead?"},
    {"name": "recruiter", "rubric": "Is this a recruiter, talent or people-operations role?"},
    {"name": "other", "rubric": "Is this some other role, such as an investor, sales, marketing or a board member?"},
]
TEAM = {"team": {"type": "array", "items": {"type": "object", "properties": {
    "name": {"type": "string", "description": "the person's full name"},
    "title": {"type": "string", "description": "their role at the company"}}},
    "description": "Find each person on the team with their role"}}
ROLES = {"roles": {"type": "array", "items": {"type": "string"}, "description": "Find each job title the company is hiring for"}}
EMAIL_RX = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
GENERIC_LOCAL = re.compile(r"^(info|hello|hi|contact|support|team|press|media|sales|careers|jobs|hr|privacy|legal|admin|"
                           r"security|help|founders|partners|investors|noreply|no-reply)$", re.I)
KIND_RANK = {"cto": 0, "eng_lead": 1, "founder": 2, "recruiter": 3, "other": 9}


ROLE_WORDS = set("""founder founders co cofounder ceo cto coo cpo cfo chief executive technology technical officer operating
product head vp vice president director engineer engineering engineers lead leader manager partner owner principal staff
senior sr software member team recruiter recruiting talent acquisition people of and the for at in research scientist
architect developer platform infrastructure ml ai data founding building""".split())
TRUSTED_SOURCES = ("yc", "sec", "news")
ELSEWHERE = [{"name": "works_here", "rubric": "The title says this person currently works at the named company, or names only "
                                              "a role (founder, CEO, CTO, engineer) with no other employer."},
             {"name": "elsewhere", "rubric": "The title names a different employer, or describes a customer, investor, "
                                             "advisor, testimonial, or someone outside the company."}]


def _words(t: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", t.lower())


def works_elsewhere(title: str, company: str) -> bool:
    """True when a title names an employer other than `company` ("CEO - Skyroot Aerospace" for SpaceRelays,
    "real estate agent, Coldwell Banker"). Role-only titles ("Founder/CTO") and titles naming the company are fine."""
    if not title.strip():
        return False
    comp = [w for w in _words(company) if w not in ("inc", "llc", "corp", "co", "the", "labs", "hq")]
    for seg in re.split(r"\s+(?:at|@)\s+|[,|·•–—;()]|\s-\s", title):
        ws = _words(seg)
        if not ws or all(w in ROLE_WORDS for w in ws):
            continue
        if comp and all(w in ws for w in comp):
            continue
        return True
    return False


def person_rank(p: dict) -> tuple[int, int]:
    """Trusted source first (YC page, SEC filing, news, company site), then role."""
    src = p.get("source") or ""
    trust = 0 if any(t in src for t in ("yc", "sec", "news", "site", "x")) else 1
    return trust, KIND_RANK.get(p.get("kind") or "other", 9)


def _host_ok(d: Optional[str]) -> bool:
    return bool(d) and not any(d == n or d.endswith("." + n) for n in NOT_SITES)


def find_website(name: str, search: Callable[[str], list]) -> Optional[str]:
    """First search result whose domain looks like the company (a name token in the domain)."""
    toks = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if len(t) > 2 and t not in ("inc", "labs", "the", "and")]
    for h in search(f'"{name}" startup official site') + search(f"{name} company"):
        d = db.domain_of(h.url)
        if _host_ok(d) and any(t in d.replace("-", "") for t in toks):
            return f"https://{d}"
    return None


def fetch_site(website: str, max_chars: int = 40000) -> dict[str, str]:
    """Pages allowed by robots.txt: {path: text}. LinkedIn / Indeed are never fetched."""
    import urllib.robotparser

    from .sources._http import UA, client, get, strip_html

    base = website.rstrip("/")
    if not base.startswith("http"):
        base = "https://" + base
    out: dict[str, str] = {}
    with client(UA, timeout=15) as c:
        rp = urllib.robotparser.RobotFileParser()
        r = get(c, base + "/robots.txt", attempts=1)
        rp.parse(r.text.splitlines() if r else [])
        total = 0
        for p in PAGES:
            url = f"{base}/{p}" if p else base
            if not rp.can_fetch(UA, url):
                continue
            r = get(c, url, attempts=1)
            if not r or "text/html" not in r.headers.get("content-type", ""):
                continue
            text = strip_html(r.text)
            if len(text) < 80 or any(text[:500] == t[:500] for t in out.values()):
                continue
            out[p or "home"] = text[:12000]
            total += len(out[p or "home"])
            if total > max_chars:
                break
    return out


def _lines(pages: dict[str, str], cap: int = 160) -> list[str]:
    seen, out = set(), []
    for page, text in pages.items():
        for l in text.splitlines():
            l = l.strip()
            if 20 <= len(l) <= 400 and l.lower() not in seen:
                seen.add(l.lower())
                out.append(l)
    return out[:cap]


def email_pattern(found: list[str], people: list[dict], domain: str) -> Optional[str]:
    """Infer first / first.last / flast / firstl from a real address on the site that matches a known person."""
    for addr in found:
        local, _, d = addr.lower().partition("@")
        if d != domain or GENERIC_LOCAL.match(local):
            continue
        for p in people:
            parts = re.findall(r"[a-z]+", p["name"].lower())
            if len(parts) < 2:
                continue
            f, l = parts[0], parts[-1]
            for pat, val in (("first.last", f"{f}.{l}"), ("first", f), ("flast", f"{f[0]}{l}"), ("firstl", f"{f}{l[0]}"),
                             ("firstlast", f"{f}{l}")):
                if local == val:
                    return pat
    return None


def apply_pattern(pat: str, name: str, domain: str) -> Optional[str]:
    parts = re.findall(r"[a-z]+", name.lower())
    if len(parts) < 2:
        return None
    f, l = parts[0], parts[-1]
    local = {"first.last": f"{f}.{l}", "first": f, "flast": f"{f[0]}{l}", "firstl": f"{f}{l[0]}", "firstlast": f"{f}{l}"}[pat]
    return f"{local}@{domain}"


def has_mx(domain: str) -> bool:
    try:
        import dns.resolver

        return bool(dns.resolver.resolve(domain, "MX", lifetime=5))
    except Exception:
        return False


@dataclass
class EnrichReport:
    companies: int = 0
    websites: int = 0
    people: int = 0
    emails: int = 0
    held: int = 0                # failed the sanitation layer (wrong company, not early-stage, not US)
    skipped: dict[str, int] = field(default_factory=dict)


def judge_company(s: dict, candidate: str, tracks: list[str]) -> dict[str, Any]:
    """One Decisions request: hiring engineers? US-based? which of your tracks? how strong a fit (0-4)?"""
    from ..jobs.sd_fit import JUDGE_LEVELS

    state = (f"CANDIDATE: {candidate}\n\nCOMPANY: {s['name']} ({s.get('round') or 'early stage'}, raised "
             f"{('$' + format(s['amount_usd'], ',')) if s.get('amount_usd') else 'an undisclosed amount'}). "
             f"Builds: {s.get('building') or 'unknown'}. Tech: {', '.join(s.get('tech') or [])[:300]}. "
             f"Hiring: {', '.join(s.get('hiring_roles') or [])[:300] or 'not listed'}. Location: {s.get('location') or 'unknown'}.")
    qs: dict[str, dict] = {
        "hiring_eng": {"type": "noul", "instructions": "Is this company likely hiring software or AI engineers?"},
        "us": {"type": "noul", "instructions": "Is this company based in the United States?"},
        "fit": {"type": "score", "criteria": JUDGE_LEVELS,
                "instructions": "How likely is this candidate to get a first conversation with this company about an engineering role?"},
    }
    if 2 <= len(tracks) <= 10:
        qs["track"] = {"type": "choice", "criteria": {t: f"The company would hire for a {t} role" for t in tracks}}
    a = sd.decide(state, qs, purpose="startups: judge")
    from ..jobs.sd_fit import JUDGE_A, JUDGE_B

    lvl = float((a.get("fit") or {}).get("score") or 0)
    return {"hiring_engineers": round(float((a.get("hiring_eng") or {}).get("noul") or 0), 3),
            "us_p": float((a.get("us") or {}).get("noul") or 0),
            "fit_score": int(max(0, min(100, round(JUDGE_A + JUDGE_B * lvl)))), "fit_level": round(lvl, 2),
            "track": (a.get("track") or {}).get("choice")}


def enrich_one(store: JobStore, s: dict, prefs, candidate: str, tracks: list[str], search: Callable[[str], list],
               log: Log = lambda m: None) -> dict[str, Any]:
    """All enrichment for one company. Returns a small summary for the report."""
    from ..jobs.outreach import email_guesses, parse_linkedin_hit
    from ..jobs.sd_requirements import TECH_SKILL

    out = {"website": False, "people": 0, "emails": 0, "held": False}
    website = s.get("website") or find_website(s["name"], search)
    domain = db.domain_of(website)
    upd: dict[str, Any] = {}
    if website and not s.get("website"):
        upd["website"] = website
        clash = store.db.execute("SELECT id FROM startups WHERE domain=? AND id!=?", (domain, s["id"])).fetchone()
        if not clash:
            upd["domain"] = domain
    lines: list[str] = []
    pages: dict[str, str] = {}
    if website:
        out["website"] = True
        try:
            pages = fetch_site(website)
        except Exception:
            pages = {}
        lines = _lines(pages)
    tags = sd.classify_many(lines, LINE_TAGS, purpose="startups: site lines") if lines else []
    grp: dict[str, list[str]] = {}
    for l, t in zip(lines, tags):
        if t.top and t.score(t.top) >= 0.45:
            grp.setdefault(t.top, []).append(l)
    product = "\n".join(grp.get("product", [])[:12])
    tech_txt = "\n".join(grp.get("tech", []) + grp.get("product", []))[:5000]
    calls = {}
    if tech_txt:
        calls["tech"] = lambda: sd.extract(tech_txt, {"technical skill": TECH_SKILL}, purpose="startups: tech", retry_empty=1)
    if grp.get("team"):
        calls["team"] = lambda: sd.extract("\n".join(grp["team"])[:5000], TEAM, purpose="startups: team", retry_empty=1)
    hiring_txt = "\n".join(grp.get("hiring", []))[:5000] or pages.get("careers", "")[:5000] or pages.get("jobs", "")[:5000]
    if hiring_txt:
        calls["roles"] = lambda: sd.extract(hiring_txt, ROLES, purpose="startups: roles", retry_empty=1)
    if product and not s.get("building"):
        calls["building"] = lambda: sd.summarize(product, "In one plain sentence under 20 words, say what this company builds "
                                                          "and for whom. Use only what the text says.", 80, purpose="startups: building")
    res: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {k: pool.submit(fn) for k, fn in calls.items()}
        for k, f in futs.items():
            try:
                res[k] = f.result()
            except sd.ScaleDownError:
                res[k] = None
    if res.get("tech"):
        upd["tech"] = list(dict.fromkeys(v for v in res["tech"].get("technical skill", []) if isinstance(v, str)))[:20]
    if res.get("roles"):
        upd["hiring_roles"] = list(dict.fromkeys(v for v in res["roles"].get("roles", []) if isinstance(v, str) and len(v) < 80))[:12]
    if res.get("building"):
        upd["building"] = res["building"].strip().split("\n")[0][:200]
    if upd:
        db.update(store, s["id"], **upd)
        s = db.get(store, s["id"])

    # sanitation layer, company half: same company as the news? early-stage? US? (rules + ScaleDown). A company that
    # fails is held here, before any contact or email lookup is spent on it.
    from .vet import vet_company

    vc = vet_company(s, prefs)
    if not vc.ok:
        db.update(store, s["id"], status="held", note="; ".join(vc.reasons)[:500],
                  fit_json=json.dumps({"vet": {k: v for k, v in vc.checks.items() if v is not None}}))
        log(f"held {s['name']}: {'; '.join(vc.reasons)[:160]}")
        out["held"] = True
        return out

    # people, most trustworthy first: YC page founders, Form D / article (already stored), the company's own site.
    # Public LinkedIn search results (never LinkedIn itself) only when none of those named anyone: common names
    # ("Operon") otherwise match people at other companies.
    for src in s.get("sources") or []:
        if src.get("kind") == "yc":
            from .sources.yc import founders

            for f in founders(src.get("url", "")):
                db.add_person(store, s["id"], f["name"], f["title"], "founder", f.get("linkedin_url"), f.get("x_url"), source="yc")
    for p in (res.get("team") or {}).get("team", []) if res.get("team") else []:
        if isinstance(p, dict) and p.get("name"):
            db.add_person(store, s["id"], p["name"], p.get("title") or "", source="site")
    trusted = db.people(store, s["id"])
    for q in () if trusted else (f'site:linkedin.com/in "{s["name"]}" (founder OR CEO OR CTO OR "co-founder")',
              f'site:linkedin.com/in "{s["name"]}" ("head of engineering" OR "engineering manager" OR "VP engineering")'):
        for h in search(q):
            c = parse_linkedin_hit(h, s["name"])
            if c:
                db.add_person(store, s["id"], c.name, c.title, linkedin_url=c.linkedin_url, source="linkedin-search")
    ppl = db.people(store, s["id"])
    if ppl:
        kinds = sd.classify_many([f"{p['title'] or 'unknown role'} at {s['name']}" for p in ppl], TITLE_KINDS, purpose="startups: titles")
        for p, k in zip(ppl, kinds):
            kind = k.top if k.top and k.score(k.top) >= 0.5 else "other"
            if not p["title"]:
                kind = "founder" if "sec" in (p["source"] or "") else "other"
            if "yc" in (p["source"] or "") and kind == "other":
                kind = "founder"   # YC lists founders only
            if works_elsewhere(p["title"] or "", s["name"]):
                kind = "elsewhere"
            db.set_person(store, p["id"], kind=kind)
        # people not named by a trusted source (YC page, Form D, the article): ScaleDown checks the title is really
        # about this company. Testimonials, advisors and same-name people at other companies are set aside.
        check = [p for p in db.people(store, s["id"]) if p["title"] and p["kind"] != "elsewhere"
                 and not any(t in (p["source"] or "") for t in TRUSTED_SOURCES)]
        if check:
            about = f" ({s.get('domain') or ''}{', which builds: ' + s['building'] if s.get('building') else ''})"
            verdicts = sd.classify_many([f"{p['name']}: {p['title']}. Company: {s['name']}{about}" for p in check],
                                        ELSEWHERE, purpose="startups: works here?")
            for p, v in zip(check, verdicts):
                if v.top == "elsewhere" and v.score("elsewhere") >= 0.6:
                    db.set_person(store, p["id"], kind="elsewhere")
        ppl = db.people(store, s["id"])
    out["people"] = len(ppl)

    # emails for the best people
    domain = s.get("domain") or domain
    if domain and ppl:
        site_emails = list(dict.fromkeys(e for t in pages.values() for e in EMAIL_RX.findall(t)))
        pat = email_pattern(site_emails, ppl, domain)
        mx = has_mx(domain)
        best = sorted([p for p in ppl if p["kind"] != "elsewhere"], key=person_rank)[: prefs.people_per_company]
        for p in best:
            ems: list[dict] = []
            for e in site_emails:
                local = e.split("@")[0].lower()
                if e.lower().endswith("@" + domain) and re.findall(r"[a-z]+", p["name"].lower())[0] in local:
                    ems.append({"address": e.lower(), "how": "found on site", "verified": None})
            if not ems:
                ems += find_email_icypeas(p["name"], domain, log)
            if pat and not ems:
                a = apply_pattern(pat, p["name"], domain)
                if a:
                    ems.append({"address": a, "how": f"company pattern ({pat})", "verified": None})
            if not ems and mx:
                ems += [{"address": a, "how": "guess", "verified": None} for a in email_guesses(p["name"], domain)[:2]]
            if ems:
                db.add_person(store, s["id"], p["name"], emails=ems)
                out["emails"] += 1

    j = {}
    try:
        j = judge_company(s, candidate, tracks)
    except sd.ScaleDownError:
        pass
    status = "enriched"
    note = None
    if j and prefs.countries == ["US"] and j["us_p"] < 0.2 and not s.get("country"):
        status, note = "skipped", "not US (ScaleDown)"
    db.update(store, s["id"], status=status, note=note, **{k: v for k, v in j.items() if k in ("hiring_engineers", "fit_score", "track")},
              fit_json=json.dumps({**j, "vet": {k: v for k, v in vc.checks.items() if v is not None}}))
    return out


def find_email_icypeas(name: str, domain: str, log: Log) -> list[dict]:
    """Icypeas email finder through Composio's instant account (free at the moment). The answer usually comes back
    inline; otherwise the search id is polled a few times."""
    import time as _t

    from ..integrations import composio

    if not composio.available():
        return []
    parts = name.split()

    def emails_of(d: dict) -> tuple[list[dict], Optional[str]]:
        res = d.get("result") or ((d.get("items") or [{}])[0] if d.get("items") else {})
        found = (res.get("results") or {}).get("emails") or []
        status = (d.get("item") or res or {}).get("status")
        return found, status

    try:
        r = composio.execute("ICYPEAS_FIND_SINGLE_EMAIL", {"firstname": parts[0], "lastname": parts[-1], "domainOrCompany": domain})
        data = r.get("data") or {}
        found, status = emails_of(data)
        iid = (data.get("item") or {}).get("_id")
        for _ in range(4):
            if found or not iid or status in ("NOT_FOUND", "DEBITED_NOT_FOUND", "BAD_INPUT"):
                break
            _t.sleep(4)
            found, status = emails_of(composio.execute("ICYPEAS_RETRIEVE_SEARCH_RESULTS", {"mode": "single", "id": iid}).get("data") or {})
        return [{"address": e["email"].lower(), "how": f"icypeas ({e.get('certainty', 'found')})",
                 "verified": e.get("certainty") in ("ultra_sure", "very_sure")} for e in found[:2] if e.get("email")]
    except composio.ComposioError as e:
        log(f"icypeas: {str(e)[:120]}")
    return []


def enrich(store: JobStore, prefs, profile, track_names: list[str], limit: int = 20, log: Log = lambda m: None,
           search=None) -> EnrichReport:
    from ..agents.target_agent import DdgsSearch
    from ..jobs.outreach import polite_search
    from ..jobs.sd_fit import candidate_summary

    ddg = DdgsSearch()
    search = search or (lambda q: polite_search(ddg, q, max_results=8))
    cand = candidate_summary(profile)
    rep = EnrichReport()
    for s in db.listing(store, ["new"], limit=limit):
        rep.companies += 1
        log(f"enriching {s['name']}…")
        try:
            r = enrich_one(store, s, prefs, cand, track_names, search, log)
        except Exception as e:  # one company failing never stops the run
            log(f"{s['name']}: {type(e).__name__}: {str(e)[:150]}")
            continue
        rep.websites += int(r["website"])
        rep.people += r["people"]
        rep.emails += r["emails"]
        rep.held += int(r["held"])
    return rep
