"""Deterministic anti-slop, length, verb and provenance checks. No LLM calls here."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .schemas import MasterProfile, TailoredResume

BANNED_TERMS: tuple[str, ...] = (
    "spearheaded", "leveraged", "synergized", "cutting-edge", "passionate", "dynamic", "innovative",
    "results-driven", "utilizing", "utilized", "various", "helped with", "assisted with",
    "responsible for", "worked on", "delved", "tapestry", "robust", "seamless", "game-changing",
)

MIN_CHARS, MAX_CHARS = 65, 185
MAX_VERB_PER_ENTRY, MAX_VERB_GLOBAL = 1, 2


def _term_pattern(term: str) -> re.Pattern[str]:
    parts = [re.escape(p) for p in re.split(r"[\s\-]+", term)]
    return re.compile(r"(?<![A-Za-z])" + r"[\s\-]+".join(parts) + r"(?![A-Za-z])", re.I)


_BANNED_PATTERNS = [(t, _term_pattern(t)) for t in BANNED_TERMS]

# Weak / non-action openers that never pass, regardless of tense.
WEAK_OPENERS = {
    "helped", "assisted", "worked", "participated", "contributed", "handled", "tasked", "involved",
    "used", "utilized", "leveraged", "spearheaded", "did", "was", "were", "is", "am", "are", "been",
    "responsible", "duties", "various", "successfully", "effectively", "also", "the", "a", "an",
    "i", "my", "we", "our", "team", "member", "tried", "attempted", "learned", "exposed", "familiarized",
    "supported", "aided", "got", "gained", "help", "assist", "work", "participate", "use", "utilize",
}

# Strong action verbs (base form). Past/3rd-person forms are derived below.
STRONG_BASE = {
    "accelerate", "architect", "automate", "boost", "build", "capture", "change", "close", "coach", "consolidate",
    "convert", "create", "cut", "debug", "decrease", "deliver", "deploy", "design", "develop", "devise",
    "diagnose", "double", "drive", "eliminate", "enable", "engineer", "establish", "expand", "found",
    "gate", "generate", "grow", "halve", "harden", "hire", "implement", "improve", "increase", "instrument",
    "integrate", "introduce", "invent", "launch", "lead", "lift", "lower", "maintain", "manage", "mentor", "migrate",
    "model", "modernize", "negotiate", "onboard", "optimize", "orchestrate", "own", "partner", "pioneer", "pitch",
    "prototype", "publish", "raise", "rebuild", "recruit", "redesign", "reduce", "refactor", "replace",
    "rescue", "resolve", "restructure", "rewrite", "run", "save", "scale", "secure", "sell", "ship",
    "simplify", "slash", "solve", "speed", "stabilize", "standardize", "start", "streamline", "tighten",
    "train", "transform", "triple", "turn", "unblock", "unify", "win", "write", "analyze", "audit",
    "benchmark", "codify", "compress", "containerize", "cultivate", "define", "detect", "direct",
    "discover", "draft", "earn", "embed", "extend", "forecast", "formalize", "guide", "identify", "index",
    "map", "measure", "merge", "monitor", "parallelize", "patch", "plan", "prevent", "prioritize",
    "productionize", "profile", "recover", "release", "remove", "reorganize", "research", "restore",
    "revamp", "route", "shard", "shape", "spin", "sunset", "support", "test", "trace", "translate", "upgrade",
    "validate", "verify", "add", "attract", "author", "co-found", "cofound",
    "fix", "teach", "set", "take", "bring", "hold", "keep", "make", "beat", "overhaul", "oversee",
    "secure", "land", "debut", "operate", "process", "reconcile", "serve",
}

IRREGULAR_PAST = {
    "built": "build", "led": "lead", "cut": "cut", "ran": "run", "drove": "drive", "grew": "grow", "won": "win",
    "wrote": "write", "made": "make", "sold": "sell", "took": "take", "set": "set", "brought": "bring",
    "taught": "teach", "began": "begin", "found": "find", "held": "hold", "kept": "keep", "spun": "spin",
    "rebuilt": "rebuild", "rewrote": "rewrite", "oversaw": "oversee", "beat": "beat", "shrank": "shrink",
    "undertook": "undertake", "stood": "stand", "overtook": "overtake", "split": "split", "shut": "shut",
}


def _past_forms(base: str) -> set[str]:
    if base.endswith("e"):
        forms = {base + "d"}
    elif base.endswith("y") and len(base) > 2 and base[-2] not in "aeiou":
        forms = {base[:-1] + "ied"}
    else:
        forms = {base + "ed", base + base[-1] + "ed"}
    return forms


def _third_person(base: str) -> str:
    if base.endswith(("s", "sh", "ch", "x", "z")):
        return base + "es"
    if base.endswith("y") and base[-2] not in "aeiou":
        return base[:-1] + "ies"
    return base + "s"


STRONG_PAST = {f for b in STRONG_BASE for f in _past_forms(b)} | set(IRREGULAR_PAST)
STRONG_PRESENT = STRONG_BASE | {_third_person(b) for b in STRONG_BASE}


@dataclass(frozen=True)
class Issue:
    code: str  # banned_term | too_short | too_long | provenance | verb_repeat | weak_opening
    message: str
    location: str  # e.g. "experience[0].bullets[2]" or "summary"
    text: str = ""

    def __str__(self) -> str:
        return f"[{self.code}] {self.location}: {self.message}"


class ValidationFailed(RuntimeError):
    def __init__(self, issues: list[Issue], attempts: int):
        self.issues = issues
        self.attempts = attempts
        super().__init__(
            f"Resume failed validation after {attempts} attempt(s):\n" + "\n".join(f"  - {i}" for i in issues)
        )


# --------------------------------------------------------------------------- primitives


def find_banned_terms(text: str) -> list[str]:
    return [term for term, pat in _BANNED_PATTERNS if pat.search(text)]


def scan_text_for_slop(text: str) -> list[str]:
    """All banned-term occurrences in arbitrary text (for `audit`)."""
    hits: list[str] = []
    for term, pat in _BANNED_PATTERNS:
        hits.extend(term for _ in pat.finditer(text))
    return hits


def opening_word(text: str) -> str:
    m = re.match(r"\s*([A-Za-z][A-Za-z\-']*)", text)
    return m.group(1).lower() if m else ""


def is_strong_opening(text: str, current_role: bool = False) -> tuple[bool, str]:
    word = opening_word(text)
    if not word:
        return False, "does not start with a word"
    if word in WEAK_OPENERS:
        return False, f"weak/passive opener '{word}'"
    if word.endswith("ing"):
        return False, f"gerund opener '{word}' — use a past-tense action verb"
    if word in STRONG_PAST:
        return True, ""
    if current_role and word in STRONG_PRESENT:
        return True, ""
    if word.endswith("ed") and len(word) > 4:
        return True, ""  # regular past-tense verb not in the curated list
    tense = "past-tense (or present-tense for current roles)" if current_role else "past-tense"
    return False, f"'{word}' is not a strong {tense} action verb"


def verb_lemma(word: str) -> str:
    """Collapse tense variants so 'Built'/'Build'/'Builds' count as one verb."""
    w = word.lower()
    if w in IRREGULAR_PAST:
        return IRREGULAR_PAST[w]
    for b in STRONG_BASE:
        if w == b or w in _past_forms(b) or w == _third_person(b):
            return b
    return w


# --------------------------------------------------------------------------- resume-level validation


def validate_resume(resume: TailoredResume, profile: MasterProfile) -> list[Issue]:
    issues: list[Issue] = []
    known = profile.brag_ids
    global_verbs: Counter[str] = Counter()
    first_seen: dict[str, str] = {}

    if resume.summary:
        for term in find_banned_terms(resume.summary):
            issues.append(Issue("banned_term", f"banned term '{term}'", "summary", resume.summary))

    for kind, entries in (("experience", resume.experience), ("projects", resume.projects)):
        for si, sec in enumerate(entries):
            local_verbs: Counter[str] = Counter()
            for bi, b in enumerate(sec.bullets):
                loc = f"{kind}[{si}] {sec.organization} › bullet {bi + 1}"
                t = b.text.strip()
                for term in find_banned_terms(t):
                    issues.append(Issue("banned_term", f"banned term '{term}'", loc, t))
                if len(t) < MIN_CHARS:
                    issues.append(Issue("too_short", f"{len(t)} chars (min {MIN_CHARS})", loc, t))
                elif len(t) > MAX_CHARS:
                    issues.append(Issue("too_long", f"{len(t)} chars (max {MAX_CHARS})", loc, t))
                if b.source_brag_id not in known:
                    issues.append(Issue("provenance", f"source_brag_id '{b.source_brag_id}' is not in the profile", loc, t))
                elif sec.brag_id in known:
                    src_org = profile.brag(b.source_brag_id).organization
                    sec_org = profile.brag(sec.brag_id).organization
                    if src_org.strip().lower() != sec_org.strip().lower():
                        issues.append(Issue("provenance", f"fact from '{src_org}' placed under '{sec_org}'", loc, t))
                ok, why = is_strong_opening(t, current_role=sec.is_current)
                if not ok:
                    issues.append(Issue("weak_opening", why, loc, t))
                lemma = verb_lemma(opening_word(t))
                if lemma:
                    local_verbs[lemma] += 1
                    global_verbs[lemma] += 1
                    if local_verbs[lemma] > MAX_VERB_PER_ENTRY:
                        issues.append(Issue("verb_repeat", f"opening verb '{lemma}' repeated within this entry", loc, t))
                    elif global_verbs[lemma] > MAX_VERB_GLOBAL:
                        issues.append(Issue("verb_repeat",
                                            f"opening verb '{lemma}' used {global_verbs[lemma]}× across the resume "
                                            f"(max {MAX_VERB_GLOBAL}; first at {first_seen[lemma]})", loc, t))
                    first_seen.setdefault(lemma, loc)
    return issues


def format_issues_for_llm(issues: list[Issue]) -> str:
    lines = ["The previous draft FAILED these deterministic checks. Fix every one; keep everything else:"]
    for i in issues:
        lines.append(f"- {i.location}: [{i.code}] {i.message}" + (f' — "{i.text}"' if i.text else ""))
    return "\n".join(lines)
