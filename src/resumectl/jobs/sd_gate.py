"""Fit pre-check with ScaleDown: cheap narrow decisions before Haiku scores a job.

  1. decide   one request, five questions (billed as five classify calls):
              no-sponsorship? citizens / permanent residents only? clearance required? seniority? work mode?
  2. extract  for each yes (p >= YES): pull the sentence that says it, as a span copied from the posting
  3. local    the same quote rule as Haiku's dealbreakers (rank.verified_dealbreakers): a block counts only when
              its quote is really in the JD

A verified block that conflicts with the candidate (needs sponsorship) skips Haiku: the job goes to low_fit with the
quote. Everything else is scored by Haiku as before, with the gate's answers passed along as hints.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

from ..agents import scaledown as sd
from .rank import _norm
from .schemas import JobPosting, Preferences

YES = 0.8          # a sentence-level check must be this sure
LOOK = 0.3         # a whole-posting score this high is worth looking for the sentence

QUESTIONS = {
    "no_sponsorship": {"type": "noul", "instructions": "Does the posting say the company will not or cannot sponsor work visas?"},
    "citizens_only": {"type": "noul", "instructions": "Does the posting say only US citizens or permanent residents (green card holders) can be hired?"},
    "clearance": {"type": "noul", "instructions": "Does the posting require an active security clearance or the ability to obtain one?"},
    "seniority": {"type": "choice", "criteria": {
        "intern": "An internship or co-op", "entry": "Entry level or new graduate, 0-2 years of experience",
        "mid": "Mid level, about 2-5 years of experience", "senior": "Senior, about 5-8 years of experience",
        "staff_plus": "Staff, principal or lead engineer, 8+ years", "manager": "A people manager or director role"}},
    "work_mode": {"type": "choice", "criteria": {
        "remote": "Fully remote", "hybrid": "Some days in an office each week", "onsite": "In the office every day"}},
}

EVIDENCE = {
    "no_sponsorship": "Find the sentence saying the company will not or cannot sponsor visas",
    "citizens_only": "Find the sentence saying only US citizens or permanent residents can be hired",
    "clearance": "Find the sentence requiring a security clearance",
}
SENTENCE_LABELS = [
    {"name": "citizens_only", "rubric": "Does this sentence limit hiring to US citizens, nationals, permanent residents, refugees or asylees?"},
    {"name": "no_sponsorship", "rubric": "Does this sentence say the company will not sponsor or support visas, that people who need sponsorship cannot apply, or that candidates must be able to work without sponsorship?"},
    {"name": "clearance", "rubric": "Does this sentence require a security clearance?"},
    {"name": "other", "rubric": "Does this sentence say something else, such as equal opportunity, general work authorization, or that the company does sponsor visas?"},
]
LABELS = {"no_sponsorship": "states it will not sponsor visas", "citizens_only": "US citizens / permanent residents only",
          "clearance": "requires a security clearance"}


@dataclass
class Gate:
    probs: dict[str, float] = field(default_factory=dict)
    seniority: Optional[str] = None
    work_mode: Optional[str] = None
    blocks: list[str] = field(default_factory=list)       # verified, with a quote found in the JD
    quotes: list[str] = field(default_factory=list)
    skip_reason: Optional[str] = None                     # set => Haiku is skipped

    def hint(self) -> str:
        bits = []
        if self.seniority:
            bits.append(f"seniority looks {self.seniority}")
        if self.work_mode:
            bits.append(f"work mode looks {self.work_mode}")
        bits += [f"{LABELS[k]} (p={p:.2f}, no quote found: treat as a risk, not a block)"
                 for k, p in self.probs.items() if p >= YES and LABELS[k] not in self.blocks]  # noqa: E501
        return "; ".join(bits)

    def to_json(self) -> str:
        return json.dumps(asdict(self))


AUTH_WORDS = re.compile(r"citizen|sponsor|visa|h-?1b|opt\b|clearance|itar|export (control|regulation)|u\.?s\.? person|"
                        r"green card|permanent resident|authori[sz]ed to work|work authori[sz]ation|right to work|"
                        r"residen(cy|t status)|asylee|refugee|security", re.I)


def candidate_sentences(jd: str, limit: int = 12) -> list[str]:
    """Sentences / bullet lines that talk about work authorization at all (the only places a block can be)."""
    import re as _re

    out: list[str] = []
    for line in jd.splitlines():
        for s in _re.split(r"(?<=[a-z0-9)][.!?])\s+(?=[A-Z(])", line.strip()):
            s = s.strip(" -•*\t")
            if 15 <= len(s) <= 600 and AUTH_WORDS.search(s) and s not in out:
                out.append(s)
    return out[:limit]


def _quote_ok(quote: str, description: str) -> bool:
    q = _norm(quote)
    return len(q) >= 12 and q in _norm(description)


def prescreen(job: JobPosting, prefs: Preferences) -> Gate:
    jd = (job.description_text or "")[:9000]
    if not jd.strip():
        return Gate()
    ans = sd.decide(f"Title: {job.title}\nLocation: {job.location}\n\n{jd}", QUESTIONS, purpose="gate: decisions")
    g = Gate()
    for k in ("no_sponsorship", "citizens_only", "clearance"):
        g.probs[k] = float((ans.get(k) or {}).get("noul") or 0.0)
    for k in ("seniority", "work_mode"):
        a = ans.get(k) or {}
        if (a.get("confidence") or 0) >= 0.6:
            setattr(g, k, a.get("choice"))
    # candidate sentences are picked locally (cheap, never empty); ScaleDown judges each one with a narrow classify.
    # (2026-12-16: extract-based evidence missed most ITAR / citizenship lines because of hollow empty responses.)
    sents = candidate_sentences(jd)
    if sents:
        for q, r in zip(sents, sd.classify_many(sents, SENTENCE_LABELS, purpose="gate: sentence check")):
            if r.top in LABELS and r.score(r.top) >= YES and LABELS[r.top] not in g.blocks:
                g.blocks.append(LABELS[r.top])
                g.quotes.append(q)
    if prefs.needs_sponsorship and g.blocks:
        g.skip_reason = f"{g.blocks[0]}: “{g.quotes[0][:160]}”"
    return g
