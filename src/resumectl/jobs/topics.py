"""Recurring application questions, learned once as rules and recognised in any wording.

"Are you comfortable working 5 days/week on-site in Manhattan?", "We are a fully in-office culture…", "Please
confirm you're able to come into our Palo Alto office two days a week" are all one topic (`onsite`). You set
the rule once (willing? which cities? how many days?) and every wording, as a radio, select, checkbox or text
box, is answered from it, with that question's own city and day count checked against your rule.

Every answer comes from your answers.yaml or profile. When your rule doesn't clearly settle a question (a city
you didn't list, more office days than you accept, a salary asked in another currency) the result is
`blocked`: the job goes to the manual queue rather than guessing, and nothing else may answer it either.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .schemas import AnswerBank, FieldAnswer, FormField, JobPosting


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*:?]+", " ", s or "")).strip().lower()


def _match_option(value: str, options: list[str]) -> Optional[str]:
    from .answers import match_option

    return match_option(value, options)


@dataclass
class Ctx:
    bank: AnswerBank
    profile: Any = None  # MasterProfile
    job: Optional[JobPosting] = None


@dataclass
class TopicResult:
    topic: Optional["Topic"] = None
    answer: Optional[FieldAnswer] = None
    blocked: bool = False  # your rule exists but doesn't cover this question → manual
    why: str = ""


BLOCK = "__blocked__"


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    detect: re.Pattern
    resolve: Callable[[FormField, Ctx], Optional[str]]  # value, None (no rule yet) or BLOCK
    attrs: tuple[str, ...] = ()
    exclude: Optional[re.Pattern] = None
    text_ok: bool = True  # may answer a free-text box

    def matches(self, label: str) -> bool:
        return bool(self.detect.search(label)) and not (self.exclude and self.exclude.search(label))


# ------------------------------------------------------------------ yes / no plumbing

YES_OPT = re.compile(
    r"^(yes|y|true|absolutely|sure|i\s+(am|can|do|will|have|live|would|understand|acknowledge|confirm|agree)\b(?!\s*(not|n't))|"
    r"i'?m\s+(able|willing|happy|comfortable|open|local|aware|based|fully))", re.I)
NO_OPT = re.compile(r"^(no|n|false|not\b|i\s+(can\s*not|cannot|can't|don't|do\s+not|am\s+not|won't|will\s+not|would\s+not)|i'?m\s+not)", re.I)
YN_SHAPE = re.compile(
    r"^\s*(are|am|do|does|did|will|would|have|has|had|can|could|is|was|were|please\s+confirm|confirm|i'?m|i\s+(am|understand|confirm|can|will))\b"
    r"|\b(are|can|will|would|do|is)\s+(you|this|that)\b[^.]*\?|^[^?]{0,120}\?\s*$", re.I)
WH_START = re.compile(r"^\s*(what|which|when|where|who|whom|why|how|in\s+what|in\s+which|please\s+(list|describe|provide|share|explain)|describe|tell)\b", re.I)


def _is_yes(v: Optional[str]) -> bool:
    return bool(v) and bool(YES_OPT.match(_norm(str(v))))


def _is_no(v: Optional[str]) -> bool:
    return bool(v) and bool(NO_OPT.match(_norm(str(v))))


def yesno_shaped(f: FormField) -> bool:
    if f.options:
        return any(YES_OPT.match(_norm(o)) or NO_OPT.match(_norm(o)) for o in f.options)
    first = re.split(r"(?<=[.?!])\s+", f.label.strip())
    if WH_START.search(f.label) or any(WH_START.search(x) for x in first if x.endswith("?")):
        return False
    return bool(YN_SHAPE.search(f.label))


def pick_yesno(f: FormField, yes: bool) -> Optional[str]:
    """The option (or text) meaning yes / no. None if the options don't make that unambiguous."""
    if not f.options:
        return ("Yes" if yes else "No") if yesno_shaped(f) else None
    rx = YES_OPT if yes else NO_OPT
    cands = [o for o in f.options if rx.match(_norm(o))]
    if len(cands) == 1:
        return cands[0]
    if f.kind == "checkbox" and len(f.options) == 1 and yes and not NO_OPT.match(_norm(f.options[0])):
        return f.options[0]  # a single "I'm aware this is on-site" tick box
    return _match_option("Yes" if yes else "No", f.options)


def _yn_topic(tid: str, title: str, detect: str, attr: str, exclude: str | None = None) -> Topic:
    def resolve(f: FormField, c: Ctx) -> Optional[str]:
        v = getattr(c.bank, attr)
        if not v:
            return None
        if not (_is_yes(v) or _is_no(v)):
            return v if not f.options else (_match_option(v, f.options) or BLOCK)
        return pick_yesno(f, _is_yes(v)) or BLOCK

    return Topic(tid, title, re.compile(detect, re.I), resolve, (attr,), re.compile(exclude, re.I) if exclude else None)


# ------------------------------------------------------------------ places

CITIES: dict[str, str] = {  # alias regex → canonical name
    r"san\s+francisco|\bsf\b": "san francisco", r"new\s+york|\bnyc\b|manhattan|brooklyn": "new york",
    r"boston": "boston", r"seattle": "seattle", r"austin": "austin", r"los\s+angeles|\bl\.?a\.?\b": "los angeles",
    r"chicago": "chicago", r"denver": "denver", r"washington,?\s+d\.?c|\bd\.?c\.?\b": "washington dc", r"miami": "miami",
    r"atlanta": "atlanta", r"san\s+diego": "san diego", r"palo\s+alto": "palo alto", r"san\s+jose": "san jose",
    r"mountain\s+view": "mountain view", r"menlo\s+park": "menlo park", r"redwood\s+city": "redwood city",
    r"sunnyvale": "sunnyvale", r"oakland": "oakland", r"berkeley": "berkeley", r"cupertino": "cupertino",
    r"santa\s+clara": "santa clara", r"san\s+mateo": "san mateo", r"costa\s+mesa": "costa mesa", r"irvine": "irvine",
    r"hawthorne": "hawthorne", r"el\s+segundo": "el segundo", r"santa\s+monica": "santa monica", r"toronto": "toronto",
    r"vancouver": "vancouver", r"montreal": "montreal", r"london": "london", r"dublin": "dublin", r"berlin": "berlin",
    r"paris": "paris", r"amsterdam": "amsterdam", r"bangalore|bengaluru": "bengaluru", r"singapore": "singapore",
    r"sydney": "sydney", r"tel\s+aviv": "tel aviv", r"salt\s+lake": "salt lake city", r"portland": "portland",
    r"philadelphia": "philadelphia", r"pittsburgh": "pittsburgh", r"raleigh": "raleigh", r"nashville": "nashville",
    r"dallas": "dallas", r"houston": "houston", r"phoenix": "phoenix", r"minneapolis": "minneapolis",
    r"jersey\s+city": "jersey city", r"hoboken": "hoboken", r"cambridge": "cambridge",
}
_CITY_RX = [(re.compile(rf"\b(?:{k})", re.I), v) for k, v in CITIES.items()]
REGIONS: dict[str, set[str]] = {
    "bay area": {"san francisco", "palo alto", "san jose", "mountain view", "menlo park", "redwood city", "sunnyvale",
                 "oakland", "berkeley", "cupertino", "santa clara", "san mateo"},
    "new york area": {"new york", "jersey city", "hoboken"},
    "los angeles area": {"los angeles", "hawthorne", "el segundo", "santa monica", "irvine", "costa mesa"},
    "boston area": {"boston", "cambridge"},
}
ANYWHERE = {"anywhere", "any", "any city", "all", "everywhere", "anywhere in the world"}
ANYWHERE_US = {"anywhere in the us", "anywhere in us", "anywhere in the usa", "anywhere in usa", "us", "usa", "u.s.", "united states",
               "anywhere in the united states", "any us city"}
NON_US = {"toronto", "vancouver", "montreal", "london", "dublin", "berlin", "paris", "amsterdam", "bengaluru", "singapore", "sydney", "tel aviv"}


def cities_in(text: str) -> set[str]:
    out = {name for rx, name in _CITY_RX if rx.search(text or "")}
    if re.search(r"bay\s+area", text or "", re.I):
        out.add("san francisco")
    return out


def _expand(names: set[str]) -> set[str]:
    out = set(names)
    for region in REGIONS.values():
        if names & region:
            out |= region
    return out


def _allowed_cities(bank: AnswerBank) -> Optional[set[str] | str]:
    """None = anywhere; "US" = any US city; else the set of cities you named (regions expanded)."""
    if any(_norm(c) in ANYWHERE for c in bank.onsite_cities):
        return None
    if any(_norm(c).replace(".", "") in {x.replace(".", "") for x in ANYWHERE_US} for c in bank.onsite_cities):
        return "US"
    named: set[str] = set()
    for c in bank.onsite_cities:
        named |= cities_in(c) | (REGIONS.get(_norm(c), set()))
    return _expand(named)


def _is_local(cities: set[str], bank: AnswerBank) -> bool:
    home = cities_in(bank.current_location or "")
    return bool(home) and bool(cities & _expand(home))


# ------------------------------------------------------------------ on-site / in-office

_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_DAYS = re.compile(r"\b(\d|one|two|three|four|five)(?:\s*[-–]\s*(\d|one|two|three|four|five))?\s*\+?\s*(?:x|times|days?)\b[^.?]{0,14}?\bweek", re.I)
_FULL = re.compile(r"100\s*%|fully\s+(in[- ]?office|in[- ]person|on-?site)|every\s*day|full[- ]time\s+(in[- ]office|on-?site|in[- ]person)|"
                   r"in[- ]office\s+(culture|company)|all\s+week", re.I)
_WEEKDAYS = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday)s?\b", re.I)
LOCAL_Q = re.compile(r"commut|live\s+locally|local\s+to|within\s+\w*\s*distance|"
                     r"\b(are\s+you|you\s+are|you're|you)\s+(currently\s+)?(based|live|living|located|reside|residing)\b", re.I)
UNUSUAL_HOURS = re.compile(r"\d\s*(am|pm)\b|working\s+hours|night|weekend|evening|shift", re.I)
REJECT_OPT = re.compile(r"can\s*not|cannot|can't|won't|will\s+not|\bnor\b|not\s+willing|unable|(don't|do\s+not)\s+plan|not\s+(plan|able)|^no\b", re.I)
_LOCAL_OPT = re.compile(r"\b(local|live\s+in|living\s+in|based\s+in|i\s+live|reside)\b", re.I)
_RELOC_OPT = re.compile(r"relocat|move\s+to", re.I)


def office_days(label: str) -> Optional[int]:
    m = _DAYS.search(label)
    if m:
        nums = [int(_NUM.get(x.lower(), x)) for x in m.groups() if x]
        return max(nums)
    if _FULL.search(label):
        return 5
    wd = {d.lower() for d in _WEEKDAYS.findall(label)}
    if wd and not re.search(r"wfh|from\s+home|remote", label, re.I):
        return len(wd)
    if re.search(r"hybrid", label, re.I):
        return 3
    return None


def _onsite(f: FormField, c: Ctx) -> Optional[str]:
    b = c.bank
    label = f.label
    qcities = cities_in(label) or cities_in(c.job.location if c.job else "")
    local_q = bool(LOCAL_Q.search(label)) or any(_LOCAL_OPT.search(o) for o in f.options)
    allowed = _allowed_cities(b)
    if allowed is None:
        city_ok = True
    elif allowed == "US":
        city_ok = bool(qcities - NON_US) if qcities else not re.search(r"canada|europe|\buk\b|india|france|germany|ireland|"
                                                                        r"quebec|ontario|emea|apac", label + " " + (c.job.location if c.job else ""), re.I)
    else:
        city_ok = bool(qcities & allowed)  # "our US office": can't check a city you didn't name
    if UNUSUAL_HOURS.search(label):
        return BLOCK  # "on-site, and working hours are 12pm-9pm PT": more than an office question

    if b.onsite_ok is None and not local_q:
        return None
    if b.onsite_ok is False:
        return pick_yesno(f, False) or BLOCK
    days = office_days(label)
    if b.onsite_max_days and (days or 5) > b.onsite_max_days:
        return BLOCK
    if not city_ok:
        return BLOCK
    local = _is_local(qcities, b) if qcities else False

    if local_q:  # "do you live within commutable distance / are you based in NYC?"
        if not qcities:
            return BLOCK
        if f.options:
            yes = [o for o in f.options if YES_OPT.match(_norm(o)) or _LOCAL_OPT.search(o) or _RELOC_OPT.search(o)]
            yes = [o for o in yes if not REJECT_OPT.search(_norm(o))]
            if local:
                pick = [o for o in yes if not _RELOC_OPT.search(o) and not re.search(r"\bnot\s+(local|based|living)", o, re.I)]
            elif _is_yes(b.willing_to_relocate):
                pick = [o for o in yes if _RELOC_OPT.search(o)]
            else:
                pick = []
            return pick[0] if len(pick) == 1 else BLOCK
        return pick_yesno(f, True) if local else BLOCK
    if b.onsite_ok is None:
        return None
    if f.options:
        yes = [o for o in f.options if YES_OPT.match(_norm(o)) and not NO_OPT.match(_norm(o))]
        if len(yes) > 1:  # "Yes, I'm local" vs "Yes, I'll relocate"
            want = [o for o in yes if (_RELOC_OPT.search(o) is None) == local] if qcities else []
            yes = want if len(want) == 1 else []
        if len(yes) == 1:
            if _LOCAL_OPT.search(yes[0]) and not _RELOC_OPT.search(yes[0]) and not local:
                return BLOCK
            return yes[0]
        return pick_yesno(f, True) or BLOCK
    return pick_yesno(f, True) or BLOCK


# ------------------------------------------------------------------ languages

def level_rank(text: Optional[str]) -> Optional[int]:
    t = _norm(text or "")
    if not t:
        return None
    ranks = []
    for rx, r in ((r"native|mother\s+tongue|bilingual|\bc2\b|jlpt\s*n1", 6), (r"\bc1\b|fluent|advanced|proficient|full\s+professional", 5),
                  (r"upper[- ]intermediate|\bb2\b|professional\s+working", 4), (r"\bb1\b|intermediate|conversational", 3),
                  (r"\ba2\b|elementary|basic|limited", 2), (r"\ba1\b|beginner", 1), (r"^none$|no\s+knowledge|^no$", 0)):
        if re.search(rx, t):
            ranks.append(r)
    return max(ranks) if ranks else None


LANGS = ("german", "french", "spanish", "japanese", "mandarin", "chinese", "cantonese", "korean", "portuguese", "italian",
         "dutch", "hindi", "arabic", "russian", "polish", "swedish", "hebrew", "turkish", "vietnamese", "english")
# "authenticity over polish", "Chinese wall": a language only counts next to a language word or as a whole answer option
_LANG_CTX = r"(language|speak|spoken|fluen|proficien|level|native|written|verbal|\bjlpt|\bcefr|skills?)"


def _lang_level(bank: AnswerBank, lang: str) -> Optional[int]:
    if lang == "english":
        return level_rank(bank.english_level)
    v = next((v for k, v in bank.languages.items() if k.strip().lower() == lang), None)
    return level_rank(v) if v is not None else None


def _languages_in(f: FormField) -> list[str]:
    text = f.label + " " + " ".join(f.options)
    return [l for l in LANGS if re.search(rf"\b{l}\b", text, re.I)]


def _language(f: FormField, c: Ctx) -> Optional[str]:
    langs = _languages_in(f)
    opt_langs = [o for o in f.options if _norm(o) in LANGS or _norm(o) == "both"]
    if f.options and len(opt_langs) == len(f.options):  # "Are you fluent in: French / English / Both"
        levels = {l: _lang_level(c.bank, l) for l in (_norm(o) for o in f.options if _norm(o) in LANGS)}
        if any(v is None for v in levels.values()):
            return None
        fluent = [l for l, v in levels.items() if v >= 5]
        if len(fluent) == len(levels) and any(_norm(o) == "both" for o in f.options):
            return next(o for o in f.options if _norm(o) == "both")
        return next((o for o in f.options if _norm(o) == fluent[0]), BLOCK) if len(fluent) == 1 else BLOCK
    langs = [l for l in langs if re.search(rf"\b{l}\b", f.label, re.I)]
    if len(langs) != 1:
        return None
    lang = langs[0]
    mine = _lang_level(c.bank, lang)
    if mine is None:
        return None
    opt_ranks = {o: level_rank(o) for o in f.options}
    if f.options and sum(r is not None for r in opt_ranks.values()) >= 2:
        ok = [(r, o) for o, r in opt_ranks.items() if r is not None and r <= mine]
        return max(ok, key=lambda x: x[0])[1] if ok else BLOCK
    if yesno_shaped(f):
        need = level_rank(f.label) or 5
        return pick_yesno(f, mine >= need) or BLOCK
    if f.options:
        return BLOCK
    return (c.bank.english_level if lang == "english" else next(v for k, v in c.bank.languages.items() if k.strip().lower() == lang))


# ------------------------------------------------------------------ numbers from your record

_FLOAT = re.compile(r"\d+(?:\.\d+)?")


def _gpa(f: FormField, c: Ctx) -> Optional[str]:
    v = c.bank.gpa or next((e.gpa for e in (getattr(c.profile, "education", None) or []) if e.gpa), None)
    if not v:
        return None
    m = _FLOAT.search(v)
    if not m:
        return None
    mine = float(m.group())
    if not f.options:
        return v
    best = None
    for o in f.options:
        n = _FLOAT.search(o)
        if n and float(n.group()) <= 5 and (best is None or abs(float(n.group()) - mine) < abs(best[0] - mine)):
            best = (float(n.group()), o)
    return best[1] if best and abs(best[0] - mine) <= 0.051 else BLOCK


def _score_topic(attr: str) -> Callable[[FormField, Ctx], Optional[str]]:
    def resolve(f: FormField, c: Ctx) -> Optional[str]:
        v = getattr(c.bank, attr)
        if not v:
            return None
        if not f.options:
            return v
        hit = _match_option(v, f.options)
        if hit:
            return hit
        m = _FLOAT.search(v)
        if m:
            same = [o for o in f.options if (n := _FLOAT.search(o)) and float(n.group()) == float(m.group())]
            if len(same) == 1:
                return same[0]
        return BLOCK

    return resolve


# ------------------------------------------------------------------ money

FOREIGN_PAY = re.compile(r"\b(crc|eur|euros?|gbp|inr|cad|aud|sgd|mxn|brl|chf|jpy|yen|pesos?|rupees?|colones)\b|[£€₹]|"
                         r"month|hourly|per\s+hour|\bote\b|on-?target", re.I)


def _compensation(f: FormField, c: Ctx) -> Optional[str]:
    v = c.bank.salary_expectation
    if (f.options and yesno_shaped(f)) or re.match(r"\s*(can|could|do|did|have|has|are|is|will|would|please\s+confirm)\b", f.label, re.I):
        # "Can you confirm you've reviewed the compensation band…?" is not a salary question
        return None
    if not v:
        return None
    if FOREIGN_PAY.search(f.label) and not FOREIGN_PAY.search(v):
        return BLOCK
    if f.options:
        return _match_option(v, f.options) or BLOCK
    return v


# ------------------------------------------------------------------ employment history

def _worked_here(f: FormField, c: Ctx) -> Optional[str]:
    if not c.bank.employers_complete or not c.job or c.profile is None:
        return None
    company = _norm(c.job.company_name)
    named = re.sub(r"[^a-z0-9 ]", "", company)
    for b in getattr(c.profile, "brags", []):
        org = re.sub(r"[^a-z0-9 ]", "", _norm(b.organization))
        if org and (org in named or named in org):
            return BLOCK  # you did work there: answer it yourself
    return pick_yesno(f, False) or BLOCK


def _value_topic(attr: str) -> Callable[[FormField, Ctx], Optional[str]]:
    def resolve(f: FormField, c: Ctx) -> Optional[str]:
        v = getattr(c.bank, attr)
        if not v:
            return None
        return (_match_option(v, f.options) or BLOCK) if f.options else v

    return resolve


# ------------------------------------------------------------------ the registry (first match wins)

_SCORE_EXCL = re.compile(r"rationale|evidence|explain|describe|share", re.I)

TOPICS: list[Topic] = [
    Topic("address", "Street address", re.compile(
        r"^\s*(your\s+)?(full\s+|home\s+|street\s+|mailing\s+|residential\s+|current\s+|permanent\s+)?address(\s+line\s*1)?\s*$|"
        r"^\s*what\s+is\s+your\s+(full\s+|home\s+|street\s+|mailing\s+|current\s+)?address", re.I),
        _value_topic("street_address"), ("street_address",), re.compile(r"e-?mail|\bip\b|web", re.I)),
    Topic("residence", "City and state you live in", re.compile(r"city\s*(and|,|/|&)\s*state|city.{0,40}(residence|reside|you\s+live)", re.I),
          _value_topic("current_location"), ("current_location",)),
    Topic("compensation", "Salary expectation", re.compile(
        r"compensation|salary|\bote\b|on-?target\s+earnings|pay\s+(expectation|range)|desired\s+pay", re.I),
        _compensation, ("salary_expectation",)),
    Topic("english", "English level", re.compile(r"\benglish\b", re.I), _language, ("english_level",)),
    Topic("language", "Other languages", re.compile(
        rf"(\b({'|'.join(l for l in LANGS if l != 'english')})\b.{{0,60}}{_LANG_CTX}|{_LANG_CTX}.{{0,60}}\b({'|'.join(l for l in LANGS if l != 'english')})\b)"
        r"|fluent\s+in\s*:?\s*$", re.I | re.S),
          _language, ("languages",)),
    Topic("gpa", "GPA", re.compile(r"\bgpa\b|grade\s+point", re.I), _gpa, ("gpa",), re.compile(r"high\s+school|rationale|evidence", re.I)),
    Topic("sat", "SAT score", re.compile(r"\bsat\b(\s+score)?", re.I), _score_topic("sat"), ("sat",), _SCORE_EXCL),
    Topic("act", "ACT score", re.compile(r"\bact\s+score|^\s*act\b", re.I), _score_topic("act"), ("act",), _SCORE_EXCL),
    Topic("gre", "GRE score", re.compile(r"\bgre\b", re.I), _score_topic("gre"), ("gre",), _SCORE_EXCL),
    Topic("worked_here", "Worked at this company before?", re.compile(
        r"(previously|ever|before|formerly)\b.{0,40}\b(worked|employed|contracted|consulted)|"
        r"(worked|employed|contracted|consulted)\b.{0,60}\b(previously|before|in\s+the\s+past)", re.I),
        _worked_here, ("employers_complete",), re.compile(r"appl(y|ied)|interview", re.I)),
    _yn_topic("referred", "Referred by an employee?", r"\breferr|\brecommended\s+by|someone\s+we\s+know", "referred",
              r"how\s+(did|you)|source|hear|referral\s+(bonus|program)"),
    _yn_topic("relatives", "Know anyone (family or friends) working at the company?",
              r"relative|related\s+to\s+(any|some)one|family\s+members?\s+(who\s+)?(work|employ)|friend\s+or\s+family|family\s+or\s+friend|know\s+anyone",
              "relatives_employed"),
    _yn_topic("non_compete", "Under a non-compete?", r"non-?compete|non-?solicit", "non_compete"),
    _yn_topic("felony", "Criminal convictions?", r"felony|convicted|criminal\s+(record|conviction|offen)", "felony"),
    _yn_topic("terminated", "Ever terminated / asked to resign?", r"terminated|asked\s+to\s+resign|dismissed\s+from|fired\s+from", "terminated"),
    _yn_topic("over_18", "At least 18?", r"(over|at\s+least)\s+(the\s+age\s+of\s+)?18|18\s+years\s+(of\s+age|old)|age\s+of\s+18|of\s+legal\s+age", "over_18"),
    _yn_topic("remote_productive", "Productive working from home?", r"productive.{0,40}(home|remote)|(home|remote).{0,40}productive|remote\s+work\s+company",
              "remote_productive", r"office|on-?site|in[- ]person"),
    Topic("onsite", "Working on-site / in the office", re.compile(
        r"on-?\s?site|in[- ]?office|in[- ]person|\boffice\b|hybrid|commut|\b(days?|x|times)\s*(a|per|/|each)\s*week|anchor\s+days|"
        r"work\s+from\s+(our|the)\b|live\s+locally|local\s+to|based\s+in\s+the\s+\w+[- ]area", re.I),
        _onsite, ("onsite_ok", "onsite_cities", "onsite_max_days"),
        re.compile(r"microsoft\s+office|office\s+(suite|365|hours)|home\s+office|interview|front\s+office|back\s+office|office\s+manager", re.I)),
    _yn_topic("full_time", "Available full-time?", r"full[- ]time", "full_time_ok", r"enroll|student|undergrad|graduat|intern|start|when"),
    _yn_topic("essential_functions", "Essential functions (with/without accommodation)?", r"essential\s+functions", "essential_functions"),
    _yn_topic("us_hours", "Work US business hours?",
              r"\b(us|u\.s\.|american|pst|est|cst|pacific|eastern|central)\b[^.?]{0,50}(time\s*zones?|hours)|overlap\w*\b[^.?]{0,50}(hours|time\s*zone)|business\s+hours",
              "us_hours_ok", r"\b(cet|ist|gmt|aest|europe\w*|asia\w*)\b"),
    _yn_topic("travel", "Occasional travel?", r"\btravel", "travel_ok", r"interview|\b([3-9]\d|100)\s*%"),
]
BY_ID = {t.id: t for t in TOPICS}


def topic_for(label: str) -> Optional[Topic]:
    return next((t for t in TOPICS if t.matches(label)), None)


def resolve(f: FormField, bank: AnswerBank, profile: Any = None, job: Optional[JobPosting] = None) -> TopicResult:
    return resolve_topic(topic_for(f.label), f, bank, profile, job)


def resolve_topic(t: Optional[Topic], f: FormField, bank: AnswerBank, profile: Any = None,
                  job: Optional[JobPosting] = None) -> TopicResult:
    """Answer `f` with topic `t`'s rule (t may come from the regexes or from ScaleDown's routing)."""
    if not t or f.kind == "file":
        return TopicResult()
    try:
        v = t.resolve(f, Ctx(bank, profile, job))
    except Exception:  # a malformed rule must never crash a form
        v = None
    if v == BLOCK:
        return TopicResult(t, blocked=True, why=f"your '{t.title}' rule doesn't cover this question")
    if not v:
        return TopicResult(t)
    if f.options and v not in f.options:
        fixed = _match_option(v, f.options)
        if not fixed:
            return TopicResult(t, blocked=True, why=f"'{v}' is not one of the options")
        v = fixed
    return TopicResult(t, FieldAnswer(key=f.key, value=v, source="answer_bank", note=f"rule: {t.id}"))


def rule_set(t: Topic, bank: AnswerBank, label: str = "") -> bool:
    """Has the user already given the rule this topic needs?"""
    if t.id == "onsite":
        return bank.onsite_ok is not None
    if t.id == "language":
        langs = [l for l in LANGS if l != "english" and re.search(rf"\b{l}\b", label, re.I)]
        return bool(langs) and all(_lang_level(bank, l) is not None for l in langs)
    if t.id == "gpa":
        return bool(bank.gpa)  # profile GPA also counts at fill time
    if t.id == "worked_here":
        return bank.employers_complete
    return any(getattr(bank, a) for a in t.attrs)


# ------------------------------------------------------------------ the forms the dashboard / CLI show per topic

LEVELS = ["Native", "C2", "C1", "B2", "B1", "A2", "A1", "None"]
YN = ["Yes", "No"]


def form_for(t: Topic, label: str = "") -> list[dict]:
    if t.id == "onsite":
        return [
            {"attr": "onsite_ok", "type": "choice", "label": "Willing to work on-site / hybrid at all?", "options": YN},
            {"attr": "onsite_cities", "type": "list",
             "label": "In which cities? Blank = anywhere in the US · 'anywhere' includes abroad · or e.g. 'Bay Area, New York'",
             "placeholder": "anywhere in the US"},
            {"attr": "onsite_max_days", "type": "choice", "label": "Most office days per week", "options": ["1", "2", "3", "4", "5"]},
        ]
    if t.id == "english":
        return [{"attr": "english_level", "type": "choice", "label": "Your English level", "options": LEVELS[:-1]}]
    if t.id == "language":
        langs = [l for l in LANGS if l != "english" and re.search(rf"\b{l}\b", label, re.I)] or ["german"]
        return [{"attr": f"languages.{l.title()}", "type": "choice", "label": f"Your {l.title()} level", "options": LEVELS} for l in langs]
    if t.id == "worked_here":
        return [{"attr": "employers_complete", "type": "choice", "label": "Does your profile list every company you've ever worked for?",
                 "options": YN}]
    if t.id in ("address", "residence", "compensation", "gpa", "sat", "act", "gre"):
        hints = {"address": "Street, city, state, ZIP", "residence": "San Francisco, CA", "compensation": "e.g. 150,000",
                 "gpa": "e.g. 3.4", "sat": "e.g. 1450, or 'Did not take'", "act": "e.g. 32, or 'Did not take'", "gre": "e.g. 325, or 'Did not take'"}
        return [{"attr": t.attrs[0], "type": "text", "label": t.title, "placeholder": hints[t.id]}]
    return [{"attr": t.attrs[0], "type": "choice", "label": t.title, "options": YN}]


def apply_values(bank: AnswerBank, values: dict[str, Any]) -> list[str]:
    """Write form values into the bank. Returns the attrs set. Raises ValueError on bad input."""
    allowed = {a for t in TOPICS for a in t.attrs} | {"languages"}
    changed = []
    for attr, raw in values.items():
        raw = raw.strip() if isinstance(raw, str) else raw
        if raw in (None, ""):
            continue
        if attr.startswith("languages."):
            lang = attr.split(".", 1)[1].strip().title()
            if not lang or level_rank(str(raw)) is None:
                raise ValueError(f"unknown level for {lang}: {raw}")
            bank.languages[lang] = str(raw)
        elif attr not in allowed:
            raise ValueError(f"not a rule field: {attr}")
        elif attr == "onsite_ok" or attr == "employers_complete":
            setattr(bank, attr, _is_yes(str(raw)) if isinstance(raw, str) else bool(raw))
        elif attr == "onsite_cities":
            items = raw if isinstance(raw, list) else str(raw).split(",")
            bank.onsite_cities = [x.strip() for x in items if x and x.strip()] or ["anywhere in the US"]
        elif attr == "onsite_max_days":
            n = int(raw)
            if not 1 <= n <= 5:
                raise ValueError("office days must be 1-5")
            bank.onsite_max_days = n
        elif attr == "english_level":
            if level_rank(str(raw)) is None:
                raise ValueError(f"unknown English level: {raw}")
            bank.english_level = str(raw)
        else:
            setattr(bank, attr, str(raw))
        changed.append(attr)
    if "onsite_ok" in changed and bank.onsite_ok and not bank.onsite_cities:
        bank.onsite_cities = ["anywhere in the US"]
    return changed
