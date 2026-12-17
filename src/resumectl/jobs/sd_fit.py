"""Fit score without Claude: ScaleDown reads the job and judges the match.

  1. requirements  the job's skills / years / degree (cached in job_requirements, else jobs/sd_requirements.py)
  2. pre-check     sponsorship / citizenship / clearance with a verified quote, seniority (jobs/sd_gate.py)
  3. judge         one Decisions `score` question (5 ordered levels) over a short candidate summary + the requirements
  4. score         18.2 + 11.5 x judge (0-4) -> 0-100, fit to Haiku's scores on 388 of your jobs
                   (scaledown-eval/calibrate_blend.py). Held-out 97 jobs: rank correlation 0.53 with Haiku, same side of
                   fit 40 on 70% (precision 0.76, recall 0.77). A literal-evidence formula did worse (0.39) and adding it
                   to the judge didn't help, so it only writes the reasons / risks.

"Proven" skills in the reasons use the market profile's literal-evidence rule: written in your Brag Bank, or not.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Optional

from ..schemas import MasterProfile
from .schemas import FitScore, JobRequirements

TECH_TITLE = re.compile(r"engineer|developer|software|data|scien|machine|\bml\b|\bai\b|analyst|research|founder|intern", re.I)
SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead|head|director|manager|architect|iii|iv)\b", re.I)
JUNIOR = re.compile(r"\b(intern|internship|new grad|graduate|entry|junior|jr\.?|associate|apprentice|i|1)\b\s*$|"
                    r"\b(intern|internship|new grad|entry[- ]level|junior|early career)\b", re.I)
DEGREE_RANK = {None: 0, "none": 0, "bachelor": 1, "master": 2, "phd": 3}

# fit by scaledown-eval/calibrate_fit.py (least squares on Haiku fit scores); see that script's output for the numbers
WEIGHTS = {"bias": 30.0, "must_cov": 38.0, "nice_cov": 6.0, "must_missing": -0.6, "years_gap": -5.5,
           "senior": -14.0, "junior": 9.0, "degree_above": -8.0, "no_skills": -10.0}


def _months(d: str) -> Optional[int]:
    m = re.match(r"(\d{4})(?:-(\d{1,2}))?", d or "")
    if not m:
        return None
    return int(m.group(1)) * 12 + (int(m.group(2) or 6) - 1)


def candidate_years(profile: MasterProfile, today: Optional[date] = None) -> float:
    """Years of relevant (technical) experience: union of dated experience entries with a technical title."""
    today = today or date.today()
    now = today.year * 12 + today.month - 1
    spans = []
    for b in profile.brags:
        if b.entry_type != "experience" or not TECH_TITLE.search(f"{b.title} {b.organization}"):
            continue
        s = _months(b.start_date or "")
        if s is None:
            continue
        e = now if (b.end_date or "").lower() in ("", "present", "current", "now") else (_months(b.end_date) or now)
        spans.append((s, max(s, e)))
    spans.sort()
    total, cur = 0, None
    for s, e in spans:
        if cur and s <= cur[1]:
            cur = (cur[0], max(cur[1], e))
        else:
            if cur:
                total += cur[1] - cur[0]
            cur = (s, e)
    if cur:
        total += cur[1] - cur[0]
    return round(total / 12, 2)


def candidate_summary(profile: MasterProfile, limit: int = 1500) -> str:
    """Short plain-text candidate description for ScaleDown's judge (state text, no JSON)."""
    yrs = candidate_years(profile)
    edu = "; ".join(f"{e.degree} {e.field_of_study or ''} ({e.end_date or ''})".strip() for e in profile.education[:2])
    roles = "; ".join(f"{b.title} at {b.organization}" for b in profile.brags if b.entry_type == "experience"
                      and TECH_TITLE.search(f"{b.title} {b.organization}"))[:400]
    skills = ", ".join(s for v in profile.skills_inventory.values() for s in v)[:600]
    return (f"About {yrs:g} years of technical experience. Education: {edu}. Roles: {roles}. Skills: {skills}.")[:limit]


def candidate_degree(profile: MasterProfile) -> int:
    best = 0
    for e in profile.education:
        d = (e.degree or "").lower()
        r = 3 if re.search(r"ph\.?d|doctor", d) else 2 if re.search(r"master|m\.s|msc|mba", d) else \
            1 if re.search(r"bachelor|b\.s|b\.a|bsc|\bbs\b|\bba\b", d) else 0
        best = max(best, r)
    return best


@dataclass
class Features:
    must_cov: float
    nice_cov: float
    must_missing: int
    years_gap: float
    senior: int
    junior: int
    degree_above: int
    no_skills: int
    proven: list[str]
    missing: list[str]

    def vector(self) -> dict[str, float]:
        return {"bias": 1.0, "must_cov": self.must_cov, "nice_cov": self.nice_cov, "must_missing": self.must_missing,
                "years_gap": self.years_gap, "senior": self.senior, "junior": self.junior,
                "degree_above": self.degree_above, "no_skills": self.no_skills}


def features(title: str, req: JobRequirements, corpus: dict[str, str], cand_years: float, cand_degree: int,
             seniority: Optional[str] = None) -> Features:
    from .market import canonical, evidence_for

    must = list(dict.fromkeys(canonical(s.name) for s in req.skills if s.must and canonical(s.name)))
    nice = list(dict.fromkeys(canonical(s.name) for s in req.skills if not s.must and canonical(s.name)))
    proven_must = [c for c in must if evidence_for(c, corpus)]
    proven_nice = [c for c in nice if evidence_for(c, corpus)]
    senior = int(bool(SENIOR.search(title)) or seniority in ("senior", "staff_plus", "manager"))
    junior = int(bool(JUNIOR.search(title)) or seniority in ("intern", "entry"))
    return Features(
        must_cov=len(proven_must) / len(must) if must else 0.0,
        nice_cov=len(proven_nice) / len(nice) if nice else 0.0,
        must_missing=len(must) - len(proven_must),
        years_gap=max(0.0, (req.min_years or 0) - cand_years),
        senior=senior, junior=0 if senior else junior,
        degree_above=int(DEGREE_RANK.get(req.degree, 0) > cand_degree),
        no_skills=int(not must and not nice),
        proven=proven_must + proven_nice, missing=[c for c in must if c not in proven_must],
    )


def score_from(f: Features, weights: dict[str, float] = WEIGHTS) -> int:
    v = f.vector()
    return int(max(0, min(100, round(sum(weights[k] * v[k] for k in weights)))))


JUDGE_LEVELS = [
    "Very unlikely: the role needs much more experience or different skills than the candidate has",
    "Unlikely: several important requirements are missing",
    "Possible: matches some core requirements, gaps elsewhere",
    "Likely: matches most core requirements at the right level",
    "Very likely: an excellent match for the role and level",
]
JUDGE_A, JUDGE_B = 18.19, 11.49   # scaledown-eval/metrics_fit_blend.json "judge_only"


def judge_state(candidate: str, title: str, company: str, req: JobRequirements) -> str:
    must = ", ".join(s.name for s in req.skills if s.must)[:700]
    nice = ", ".join(s.name for s in req.skills if not s.must)[:300]
    return (f"CANDIDATE: {candidate}\n\nJOB: {title} at {company}. Requires: {must}. Nice to have: {nice}. "
            f"Years required: {req.min_years or 'not stated'}. Degree: {req.degree or 'not stated'}.")


def judge(candidate: str, title: str, company: str, req: JobRequirements) -> float:
    """ScaleDown's expected level (0 = very unlikely ... 4 = very likely)."""
    from ..agents import scaledown as sd

    a = sd.decide(judge_state(candidate, title, company, req),
                  {"fit": {"type": "score", "criteria": JUDGE_LEVELS,
                           "instructions": "How likely is this candidate to get a first-round interview for this job?"}},
                  purpose="fit: judge")
    if "fit" not in a:
        raise sd.ScaleDownError("no fit answer")
    return float(a["fit"].get("score") or 0.0)


def fit_sd(profile: MasterProfile, title: str, req: JobRequirements, gate=None, corpus: Optional[dict] = None,
           company: str = "", candidate: Optional[str] = None) -> FitScore:
    """FitScore with plain reasons. A verified pre-check block makes it a dealbreaker (score 0)."""
    from .market import profile_corpus

    corpus = corpus if corpus is not None else profile_corpus(profile)
    f = features(title, req, corpus, candidate_years(profile), candidate_degree(profile),
                 getattr(gate, "seniority", None) if gate else None)
    level = judge(candidate or candidate_summary(profile), title, company, req)
    s = int(max(0, min(100, round(JUDGE_A + JUDGE_B * level))))
    reasons = []
    if f.proven:
        reasons.append(f"you've shown {len(f.proven)} of what they list: {', '.join(f.proven[:6])}")
    if f.junior:
        reasons.append("pitched at early-career candidates")
    risks = []
    if f.missing:
        risks.append(f"required, not in your Brag Bank: {', '.join(f.missing[:6])}")
    if f.years_gap:
        risks.append(f"asks for {req.min_years}+ years")
    if f.senior:
        risks.append("senior-level role")
    if f.degree_above:
        risks.append(f"asks for a {req.degree} degree")
    blocks, quotes = (list(gate.blocks), list(gate.quotes)) if gate and gate.skip_reason else ([], [])
    if blocks:
        s = 0
    reasons.append(f"ScaleDown: level {level:.1f} of 4")
    return FitScore(score=s, reasons=reasons[:4] or ["scored by ScaleDown from the posting's requirements"],
                    risks=risks[:4], dealbreakers=blocks, dealbreaker_quotes=quotes)


def requirements_for(row, cached: Optional[str]) -> tuple[JobRequirements, bool]:
    """(requirements, is_new). Cached extraction if present (from `market build` or an earlier score), else read it
    now with ScaleDown. Touches no database (runs on worker threads); the caller saves new ones."""
    from .sd_requirements import requirements_sd

    if cached:
        return JobRequirements.model_validate_json(cached), False
    return requirements_sd(row.title, row.company_name, row.description, workers=4), True
