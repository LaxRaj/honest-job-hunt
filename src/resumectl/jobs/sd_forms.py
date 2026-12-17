"""Form questions with ScaleDown: it only chooses WHICH of your own rules / answers applies, never the answer.

  route_topic   two classify calls (personal/legal topics, work-logistics topics; <=20 labels each incl. "none")
                for a question no regex rule recognised. Accepted at >= ACCEPT; the answer then comes from the
                existing topics.resolve_topic() with every BLOCK rule (city, office days, currency...).
  match_fact    a question you answered before, asked in other words: local pre-filter to <=19 of your learned
                questions, one classify call ("same question as ...?" per candidate + "different"), then a
                deterministic detail diff (cities, numbers, currencies, languages, company names). Any differing
                detail -> no answer (your queue). Unsure scores -> None, and the caller asks Haiku instead.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from ..agents import scaledown as sd
from .schemas import FormField

ACCEPT = 0.85
CONFIRM = 0.9
# never let a routed rule answer these: they look like rule questions but ask about experience / the process
NOT_A_RULE = re.compile(r"\binterview|experience|have you (ever )?(built|used|worked with|helped|led|managed|shipped|implemented)|"
                        r"\bfixed[- ]term|residency program|contract (role|position)|internship", re.I)
UNSURE = 0.4

PERSONAL = {
    "address": "Does this question ask for the candidate's street or mailing address?",
    "residence": "Does this question ask which city and state the candidate lives in?",
    "compensation": "Does this question ask for the candidate's expected salary or pay?",
    "english": "Does this question ask how well the candidate speaks or writes English?",
    "language": "Does this question ask which other languages the candidate speaks, or how well?",
    "gpa": "Does this question ask for the candidate's GPA or grade point average?",
    "sat": "Does this question ask for the candidate's SAT score?",
    "act": "Does this question ask for the candidate's ACT score?",
    "gre": "Does this question ask for the candidate's GRE score?",
    "worked_here": "Does this question ask whether the candidate has worked for this company before?",
    "referred": "Does this question ask whether a current employee referred the candidate?",
    "relatives": "Does this question ask whether the candidate has family or friends working at the company?",
    "non_compete": "Does this question ask whether the candidate is bound by a non-compete or non-solicit agreement?",
    "felony": "Does this question ask whether the candidate has a criminal conviction?",
    "terminated": "Does this question ask whether the candidate was ever fired or asked to resign?",
    "over_18": "Does this question ask whether the candidate is at least 18 years old?",
}
WORK = {
    "remote_productive": "Does this question ask whether the candidate is productive working from home?",
    "onsite": "Does this question ask whether the candidate can work in the office or on site, or commute there?",
    "full_time": "Does this question ask whether the candidate can work full time?",
    "essential_functions": "Does this question ask whether the candidate can perform the essential functions of the job?",
    "us_hours": "Does this question ask whether the candidate can work during US business hours or time zones?",
    "travel": "Does this question ask whether the candidate is willing to travel for work?",
}
NONE = {"name": "none", "rubric": "Is this question about something else entirely?"}


def _labels(group: dict[str, str]) -> list[dict[str, str]]:
    return [{"name": k, "rubric": v} for k, v in group.items()] + [NONE]


def _question_text(f: FormField) -> str:
    opts = f" Options: {', '.join(f.options[:8])}" if f.options else ""
    return f"{f.label}{opts}"


def route_topic(f: FormField) -> Optional[str]:
    """Topic id when ScaleDown is sure; None otherwise (the question goes on as before)."""
    from concurrent.futures import ThreadPoolExecutor

    text = _question_text(f)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda g: sd.classify(text, _labels(g), purpose="forms: topic"), (PERSONAL, WORK))
    best = max((a, b), key=lambda r: r.score(r.top) if r.top != "none" else -1)
    if best.top == "none" or best.score(best.top) < ACCEPT:
        return None
    other = b if best is a else a
    if other.top != "none" and other.score(other.top) >= ACCEPT:
        return None  # both groups are sure of different topics: ambiguous, leave it
    from .topics import BY_ID

    t = BY_ID.get(best.top)
    if not t or (t.exclude and t.exclude.search(f.label)) or NOT_A_RULE.search(f.label):
        return None  # the rule's own "never applies when" filter wins over the model
    # second, narrow check: one yes/no question about exactly this rule
    rubric = (PERSONAL | WORK)[best.top]
    ans = sd.decide(text, {"same": {"type": "noul", "instructions": rubric}}, purpose="forms: topic confirm")
    if float((ans.get("same") or {}).get("noul") or 0.0) < CONFIRM:
        return None
    return best.top


# ------------------------------------------------------------------ reworded questions

_STOP = set("a an the of to in for on at is are you your do does did have has be with and or this that what which how "
            "would will can please our we any it if as by from".split())


def _toks(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if w not in _STOP and len(w) > 2}


def candidates(label: str, questions: list[str], k: int = 19) -> list[int]:
    t = _toks(label)
    scored = sorted(((len(t & _toks(q)) / (len(t | _toks(q)) or 1), i) for i, q in enumerate(questions)), reverse=True)
    return [i for s, i in scored[:k] if s > 0]


CURRENCY = re.compile(r"\$|usd|eur|€|£|gbp|inr|₹|cad|aud|chf|yen|¥", re.I)


def details(text: str) -> dict[str, Any]:
    """Details that change the meaning of an otherwise identical question."""
    from .topics import LANGS, cities_in, office_days

    low = (text or "").lower()
    return {
        "cities": cities_in(text),
        "days": office_days(text),
        "numbers": set(re.findall(r"\d+(?:\.\d+)?", low)),
        "currency": {c.lower() for c in CURRENCY.findall(low)},
        "languages": {l for l in LANGS if re.search(rf"\b{l}\b", low)},
        "names": set(re.findall(r"\b[A-Z][a-zA-Z]+(?:\s[A-Z][a-zA-Z]+)*\b", text or "")[1:]),  # proper nouns after the first word
    }


def differing(a: str, b: str) -> list[str]:
    da, db = details(a), details(b)
    return [k for k in da if da[k] != db[k] and (da[k] or db[k])]


def match_fact(f: FormField, questions: list[str]) -> tuple[Optional[int], str]:
    """(index of the same question, "sure") | (None, "different") | (None, "unsure": ask Haiku)."""
    idx = candidates(f.label, questions)
    if not idx:
        return None, "different"
    labels = [{"name": f"q{i}", "rubric": f"Does this question ask exactly the same thing as: \"{questions[i][:300]}\"?"} for i in idx]
    labels.append({"name": "different", "rubric": "Does this question ask something none of the others ask?"})
    r = sd.classify(_question_text(f), labels, purpose="forms: reworded match")
    if r.top == "different":
        return (None, "different") if r.score("different") >= ACCEPT else (None, "unsure")
    p = r.score(r.top)
    if p < ACCEPT:
        return None, ("unsure" if p >= UNSURE else "different")
    i = int(r.top[1:])
    if differing(f.label, questions[i]):
        return None, "different"   # same question about another city / amount / language: yours to answer
    return i, "sure"
