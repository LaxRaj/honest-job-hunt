"""Map application-form questions to truthful answers.

Order: contact fields (from profile.contact) → your answer bank (pattern match) → LLM, which may only
use the bank/profile and must copy select options verbatim. Sensitive questions (work authorization,
sponsorship, salary, EEO, clearance, criminal history...) are NEVER answered from anything but your
answer bank. A required question nobody can answer truthfully blocks auto-submit for that job.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..agents.llm import ModelLike, run_structured
from ..prompts.jobs import ANSWER_SYSTEM, build_answer_prompt
from ..schemas import MasterProfile
from ..validator import scan_text_for_slop
from .schemas import AnswerBank, AnswerPlan, FieldAnswer, FormField, JobPosting

# label regex → AnswerBank attribute
BANK_PATTERNS: list[tuple[str, str]] = [
    (r"sponsor|visa\s+status|h-?1b", "needs_sponsorship"),
    (r"(legally\s+)?(authori[sz]ed|eligible|permitted|right)\s+to\s+work|work\s+authori[sz]ation", "authorized_to_work"),
    (r"relocat", "willing_to_relocate"),
    (r"start\s+date|earliest.*start|when\s+can\s+you\s+start|available\s+to\s+start", "earliest_start"),
    (r"salary|compensation\s+expect|expected\s+compensation|pay\s+expect|desired\s+pay", "salary_expectation"),
    (r"notice\s+period", "notice_period"),
    (r"how\s+did\s+you\s+(hear|find|learn)|how\s+you\s+(heard|found|learned)|where\s+did\s+you\s+(hear|find)|referral\s+source|^source$", "how_did_you_hear"),
    (r"pronoun", "pronouns"),
    (r"hispanic|latino", "hispanic_latino"),
    (r"\brace\b|ethnicit", "race_ethnicity"),
    (r"\bgender\b|\bsex\b", "gender"),
    (r"veteran", "veteran_status"),
    (r"disabilit", "disability_status"),
    (r"(current|your)\s+(location|city)|where\s+are\s+you\s+(currently\s+)?(located|based|living)|^location$|^city$", "current_location"),
]

# Never accept an LLM-sourced answer for these; only the answer bank may answer them.
SENSITIVE = re.compile(
    r"sponsor|visa|authori[sz]|eligib|citizen|clearance|salary|compensation|pay\b|criminal|convict|felony|background\s+check|"
    r"gender|\brace\b|ethnic|hispanic|latino|veteran|disab|pronoun|sexual|age\b|date\s+of\s+birth|\bssn\b|social\s+security|"
    r"relocat|start\s+date|notice|non-?compete|previously\s+(worked|employed|applied)|referr|relative|"
    r"office|on-?site|in-?person|commut|hybrid|days\s+(a|per)\s+week|travel|"
    r"acknowledg|certif|consent|agree|arbitration|policy|attest|i\s+confirm|i\s+have\s+read",
    re.I,
)
# Legal acknowledgements: only ticked when the user set accept_acknowledgements in answers.yaml.
ACK = re.compile(r"acknowledg|certif|consent|i\s+agree|agreement|arbitration|privacy|attest|i\s+confirm|i\s+have\s+read|terms", re.I)
# Questions about AI use in the application. Never auto-answered, and their presence disables generated text.
_AI_TERM = r"(\bAI\b|artificial\s+intelligence|chat\s*gpt|\bLLMs?\b|generative|language\s+models?)"
_AI_CTX = r"(polic|guideline|this\s+application|your\s+application|application\s+materials|assessment|submission|candidate('s)?\s+use|use\s+of)"
_AI_POLICY = re.compile(rf"{_AI_TERM}.{{0,120}}{_AI_CTX}|{_AI_CTX}.{{0,120}}{_AI_TERM}|^\s*ai\s+polic", re.I | re.S)
# Certifications that the application is your own work, and instruction-following traps aimed at bots.
_OWN_WORK = re.compile(
    r"true\s+and\s+(is\s+|are\s+)?(all\s+)?your\s+own\b|(is|are)\s+(all\s+)?your\s+own\b|in\s+your\s+own\s+words|written\s+(by\s+you|yourself)|"
    r"exact\s+(phrase|word|sentence)|start\s+your\s+(first\s+)?(written\s+)?(answer|response)|include\s+the\s+(word|phrase)|"
    r"(begin|end)\s+your\s+(answer|response)\s+with",
    re.I,
)
_ABOUT_THEIR_TOOLS = re.compile(r"notetak|note-tak|transcri|record(ing|ed)?\b|interview\s+intelligence", re.I)


class _AiPolicy:
    """Questions about the *candidate's* use of AI. 'We may use AI notetakers' is about the company's tools."""

    def search(self, text: str):
        if _OWN_WORK.search(text):  # "true and your own", bot-trap "start your answer with the exact phrase"
            return _OWN_WORK.search(text)
        return None if _ABOUT_THEIR_TOOLS.search(text) else _AI_POLICY.search(text)


AI_POLICY = _AiPolicy()
# Consent to recording / AI processing of you is a personal choice, not a legal formality: never auto-ticked.
# ...and statements only you can make: that you personally completed the form, or e-signatures.
NO_AUTO_CONSENT = re.compile(
    rf"{_AI_TERM}|record|transcri|biometric|marketing|newsletter|future\s+(roles|opportunities)|"
    r"personally\s+(completed|prepared|filled)|completed\s+this\s+application\s+(myself|personally)|e-?signature|sign(ed)?\s+below",
    re.I,
)
AFFIRMATIVE = re.compile(r"^(yes|i\s+(acknowledge|confirm|agree|consent|certify|accept|understand|have\s+read)|agree|accept)", re.I)

VOLUNTARY_ID = re.compile(r"transgender|sexual\s+orientation|lgbt|gender\s+identity|religio|marital|first[-\s]generation|neurodiver", re.I)

DECLINE_WORDS = ("decline", "don't wish", "do not wish", "prefer not", "not to answer", "not to disclose", "choose not")


@dataclass
class AnswerSheet:
    answers: dict[str, FieldAnswer] = field(default_factory=dict)
    blocking: list[FormField] = field(default_factory=list)  # required + unanswerable → needs_manual
    notes: list[str] = field(default_factory=list)

    @property
    def can_submit(self) -> bool:
        return not self.blocking

    def audit_rows(self, fields: list[FormField]) -> list[dict]:
        by_key = {f.key: f for f in fields}
        return [
            {"question": by_key[k].label if k in by_key else k, "answer": a.value, "source": a.source}
            for k, a in self.answers.items()
        ]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*:?]+", " ", s)).strip().lower()


def match_option(value: str, options: list[str]) -> Optional[str]:
    """Pick the option that means `value` (exact → yes/no → decline → prefix/contains). None if unsure."""
    if not options:
        return value
    v = _norm(value)
    norm = {o: _norm(o) for o in options}
    for o, n in norm.items():
        if n == v:
            return o
    if v in ("yes", "no"):
        cands = [o for o, n in norm.items() if re.match(rf"{v}\b", n)]
        return cands[0] if len(cands) == 1 else None
    if any(w in v for w in DECLINE_WORDS):
        cands = [o for o, n in norm.items() if any(w in n for w in DECLINE_WORDS)]
        return cands[0] if cands else None
    cands = [o for o, n in norm.items() if n.startswith(v) or v.startswith(n)]
    if len(cands) == 1:
        return cands[0]
    cands = [o for o, n in norm.items() if v in n]
    return cands[0] if len(cands) == 1 else None


def _split_name(name: str) -> tuple[str, str]:
    parts = name.split()
    return (parts[0], " ".join(parts[1:])) if len(parts) > 1 else (name, "")


def _link(profile: MasterProfile, *labels: str) -> Optional[str]:
    for k, v in (profile.contact.links or {}).items():
        if any(l in k.lower() or l in v.lower() for l in labels):
            return v
    return None


def contact_answer(f: FormField, profile: MasterProfile, resume_pdf: Path | None) -> Optional[FieldAnswer]:
    c = profile.contact
    lab = _norm(f.label) + " " + f.key.lower()
    first, last = _split_name(c.name)

    def ans(v: Optional[str], src: str = "contact") -> Optional[FieldAnswer]:
        return FieldAnswer(key=f.key, value=v, source=src) if v else None

    if f.kind == "file":
        if re.search(r"resume|cv\b|curriculum", lab):
            return ans(str(resume_pdf) if resume_pdf else None, "resume")
        return None  # cover letter / transcript uploads: not auto-filled
    if re.search(r"first\s*name|given\s*name|first_name|firstname", lab) and "preferred" not in lab:
        return ans(first)
    if re.search(r"last\s*name|family\s*name|surname|last_name|lastname", lab):
        return ans(last)
    if re.search(r"pronounc|phonetic", lab):
        return None
    if re.search(r"preferred\s*(first\s*)?name", lab):
        return ans(first)
    if re.fullmatch(r"(your\s+)?(full\s+|legal\s+)?name( \(.*\))?", lab) or re.search(r"\b(full|legal)\s+name\b", lab) \
            or f.key.lower() in ("name", "_systemfield_name"):
        return ans(c.name)
    if f.kind == "email" or re.search(r"e-?mail", lab):
        return ans(c.email)
    if f.kind == "tel" or re.search(r"phone|mobile", lab):
        return ans(c.phone)
    if "linkedin" in lab:
        return ans(_link(profile, "linkedin"))
    if "github" in lab:
        return ans(_link(profile, "github"))
    if re.search(r"portfolio|website|personal\s+site|other\s+website", lab):
        return ans(_link(profile, "portfolio", "website", "site", "github"))
    return None


def ack_answer(f: FormField, bank: AnswerBank) -> Optional[FieldAnswer]:
    if not bank.accept_acknowledgements:
        return None
    opts = f.options or ["Yes"]
    yes = [o for o in opts if AFFIRMATIVE.match(_norm(o))] or (opts if len(opts) == 1 else [])
    return FieldAnswer(key=f.key, value=yes[0], source="answer_bank", note="accept_acknowledgements") if yes else None


YES_NO_ATTRS = {"needs_sponsorship", "authorized_to_work", "willing_to_relocate"}
YES_NO_QUESTION = re.compile(r"^\s*(are|do|does|will|would|have|has|can|could|is|if)\b|willing|open\s+to|\brequire", re.I)


def _shape_ok(attr: str, f: FormField) -> bool:
    """A yes/no bank value may only answer a yes/no-shaped question (not 'What is the address... relocate')."""
    if attr not in YES_NO_ATTRS:
        return True
    return bool(f.options) or bool(YES_NO_QUESTION.search(_norm(f.label)))


def bank_answer(f: FormField, bank: AnswerBank, profile: MasterProfile | None = None, job: JobPosting | None = None) -> Optional[FieldAnswer]:
    from . import topics

    lab = _norm(f.label)
    if AI_POLICY.search(f.label) and not any(_norm(x.question_pattern) in lab for x in bank.facts if x.question_pattern):
        return None  # only an explicit fact you wrote can answer an AI-use question
    if ACK.search(f.label) and not AI_POLICY.search(f.label) and not NO_AUTO_CONSENT.search(f.label):
        hit = ack_answer(f, bank)
        if hit:
            return hit
    for fact in bank.facts:
        if _norm(fact.question_pattern) and _norm(fact.question_pattern) in lab:
            if contradiction(fact.answer, bank):
                continue  # never submit an answer that contradicts your own work-authorization answers
            v = match_option(fact.answer, f.options) if f.options else fact.answer
            if v:
                return FieldAnswer(key=f.key, value=v, source="answer_bank", note=f"fact: {fact.question_pattern}")
    if VOLUNTARY_ID.search(lab) and f.options:  # self-ID questions with no bank field: decline, never guess
        d = match_option("Decline to self-identify", f.options)
        if d:
            return FieldAnswer(key=f.key, value=d, source="answer_bank", note="voluntary self-ID: declined")
    if not NO_AUTO_CONSENT.search(f.label):
        tr = topics.resolve(f, bank, profile, job)  # learned rules: on-site, address, English, GPA, ...
        if tr.answer:
            return tr.answer
        if tr.blocked:
            return None
    for rx, attr in BANK_PATTERNS:
        if re.search(rx, lab):
            if not _shape_ok(attr, f):
                return None
            raw = getattr(bank, attr)
            if not raw:
                return None
            v = match_option(raw, f.options) if f.options else raw
            if v:
                return FieldAnswer(key=f.key, value=v, source="answer_bank", note=attr)
            return None  # bank has an answer but no option matches → let the LLM map it (bank-only)
    return None


def bank_values(bank: AnswerBank) -> list[str]:
    vals = [v for k, v in bank.model_dump(exclude={"facts"}).items() if isinstance(v, str) and v.strip()]
    return vals + [f.answer for f in bank.facts if f.answer.strip()]


def bank_attr_for(label: str) -> Optional[str]:
    lab = _norm(label)
    return next((attr for rx, attr in BANK_PATTERNS if re.search(rx, lab)), None)


def _traces_to_bank(value: str, bank: AnswerBank, label: str) -> bool:
    """The model claims an answer came from the bank: verify the bank value for THIS question means it."""
    v = _norm(value)
    attr = bank_attr_for(label)
    lab = _norm(label)
    facts = [f.answer for f in bank.facts if _norm(f.question_pattern) and _norm(f.question_pattern) in lab]
    # a sensitive question with no matching bank field or fact can't be traced → never auto-answered
    candidates = ([getattr(bank, attr)] if attr and getattr(bank, attr) else []) + facts
    from . import topics

    tr = topics.resolve(FormField(key="_", label=label), bank)
    if tr.answer and tr.answer.value:
        candidates.append(tr.answer.value)
    for bv in candidates:
        n = _norm(bv)
        if n == v or match_option(bv, [value]) == value or (len(n) > 3 and (n in v or v in n)):
            return True
    return False


def _valid_llm_answer(f: FormField, a: FieldAnswer, bank: AnswerBank, allow_generated: bool = True) -> tuple[bool, str]:
    if a.source == "unanswerable" or not a.value:
        return False, "model could not answer from your data"
    if AI_POLICY.search(f.label):
        return False, "question about AI use: answer it yourself (or add a fact to data/answers.yaml)"
    if a.source == "generated" and not allow_generated:
        return False, "this application has an AI-use policy: AI-written answers are not submitted"
    if f.options and a.value not in f.options:
        fixed = match_option(a.value, f.options)
        if not fixed:
            return False, f"'{a.value}' is not one of the options"
        a.value = fixed
    if SENSITIVE.search(f.label) and not (a.source == "answer_bank" and _traces_to_bank(a.value, bank, f.label)):
        return False, "sensitive question: add the answer to data/answers.yaml"
    if a.source == "generated":
        slop = scan_text_for_slop(a.value)
        if slop:
            return False, f"generated answer used banned phrasing: {', '.join(sorted(set(slop)))}"
        if len(a.value) > 1500:
            return False, "generated answer too long"
    return True, ""


REFERENCES_Q = re.compile(r"\breferences?\b", re.I)


def file_answer(f: FormField, bank: AnswerBank) -> Optional[FieldAnswer]:
    """Uploads you provided yourself (only a references document today)."""
    if bank.references_file and REFERENCES_Q.search(f.label) and Path(bank.references_file).is_file():
        return FieldAnswer(key=f.key, value=bank.references_file, source="answer_bank", note="your references file")
    return None


# ScaleDown steps for forms (set by the CLI from preferences when SCALEDOWN_API_KEY is present; None = off)
SD_STEPS: Any = None


def set_scaledown_steps(steps: Any) -> None:
    global SD_STEPS
    SD_STEPS = steps


def _sd_on(step: str) -> bool:
    from ..agents import scaledown as sd

    return bool(SD_STEPS is not None and getattr(SD_STEPS, step, False) and sd.available())


def _route_topics(pending: list[FormField], bank: AnswerBank, profile: MasterProfile, job: JobPosting, sheet: "AnswerSheet") -> None:
    """ScaleDown picks which of YOUR rules a question no regex recognised belongs to; the rule answers (or blocks)."""
    from ..agents.scaledown import ScaleDownError
    from . import sd_forms, topics

    for f in list(pending):
        if f.kind == "file" or NO_AUTO_CONSENT.search(f.label) or AI_POLICY.search(f.label) or ACK.search(f.label):
            continue
        try:
            tid = sd_forms.route_topic(f)
        except ScaleDownError:
            return
        t = topics.BY_ID.get(tid) if tid else None
        if not t:
            continue
        tr = topics.resolve_topic(t, f, bank, profile, job)
        if tr.answer and not contradiction(tr.answer.value or "", bank):
            tr.answer.note += " (matched by ScaleDown)"
            sheet.answers[f.key] = tr.answer
            pending.remove(f)
        elif tr.blocked:
            if f.required:
                sheet.blocking.append(f)
            sheet.notes.append(f"{f.label[:80]}: {tr.why} (matched by ScaleDown)")
            pending.remove(f)


def answer_form(
    fields: list[FormField],
    profile: MasterProfile,
    bank: AnswerBank,
    job: JobPosting,
    model: ModelLike | None,
    resume_pdf: Path | None = None,
    match_cache: Path | None = None,
) -> AnswerSheet:
    """`match_cache`: where reworded-question matches are remembered (data/question_matches.json)."""
    from . import topics

    sheet = AnswerSheet()
    pending: list[FormField] = []
    allow_generated = not any(AI_POLICY.search(f.label) for f in fields)
    if not allow_generated:
        sheet.notes.append("form mentions an AI-use policy: no AI-written free text will be submitted")
    for f in fields:
        a = contact_answer(f, profile, resume_pdf) or (file_answer(f, bank) if f.kind == "file" else bank_answer(f, bank, profile, job))
        if a:
            sheet.answers[f.key] = a
        elif f.kind == "file":
            if f.required:
                sheet.blocking.append(f)
        elif (tr := topics.resolve(f, bank, profile, job)).blocked and not NO_AUTO_CONSENT.search(f.label):
            if f.required:  # your rule exists but doesn't cover this one (other city, more office days, ...): yours to answer
                sheet.blocking.append(f)
            sheet.notes.append(f"{f.label[:80]}: {tr.why}")
        else:
            pending.append(f)

    if pending and (_sd_on("form_topics") or _sd_on("only")):
        _route_topics(pending, bank, profile, job, sheet)

    if pending and (model is not None or _sd_on("fact_match") or _sd_on("only")) and bank.facts:
        learned = match_learned(pending, bank, model, match_cache)
        for f in list(pending):
            if f.key in learned:
                sheet.answers[f.key] = learned[f.key]
                pending.remove(f)

    if pending and model is not None:
        qs = [f.model_dump(include={"key", "label", "kind", "required", "options"}) for f in pending]
        try:
            plan = run_structured(
                AnswerPlan,
                ANSWER_SYSTEM,
                build_answer_prompt(
                    json.dumps(qs, ensure_ascii=False),
                    bank.model_dump_json(exclude_none=True),
                    profile, job.title, job.company_name, job.description_text,
                ),
                model,
                effort="low",
                cache=True,
            )
            got = {a.key: a for a in plan.answers}
        except Exception as e:
            sheet.notes.append(f"answer model failed: {type(e).__name__}: {e}")
            got = {}
        for f in pending:
            a = got.get(f.key)
            ok, why = _valid_llm_answer(f, a, bank, allow_generated) if a else (False, "no answer returned")
            if ok:
                sheet.answers[f.key] = a
            else:
                if f.required:
                    sheet.blocking.append(f)
                sheet.notes.append(f"{f.label[:80]}: {why}")
    else:
        sheet.blocking.extend(f for f in pending if f.required)

    for f in fields:  # a required field answered with nothing still blocks
        if f.required and f.key in sheet.answers and not sheet.answers[f.key].value and f not in sheet.blocking:
            sheet.blocking.append(f)
    return sheet


# ------------------------------------------------------------------ reworded questions you already answered


def _facts_sig(bank: AnswerBank) -> str:
    import hashlib

    return hashlib.sha1("\n".join(f"{f.question_pattern}\t{f.answer}" for f in bank.facts).encode()).hexdigest()[:12]


def match_learned(pending: list[FormField], bank: AnswerBank, model: ModelLike, cache_path: Path | None) -> dict[str, FieldAnswer]:
    """A question you answered before, asked in other words, reuses your answer. One cheap model call per new
    wording (then remembered). Reused only when the model says it is the SAME question with no differing detail
    (city, company, number of days, amount, currency, language...), and the answer fits the options."""
    from ..prompts.jobs import FACT_MATCH_SYSTEM, build_fact_match_prompt
    from ..storage import atomic_write_text
    from .schemas import FactMatchPlan

    facts = [x for x in bank.facts if x.answer.strip() and not contradiction(x.answer, bank)]
    eligible = [f for f in pending if f.kind != "file" and not AI_POLICY.search(f.label) and not NO_AUTO_CONSENT.search(f.label)
                and not ACK.search(f.label)]
    if not facts or not eligible:
        return {}
    sig = _facts_sig(bank)
    try:
        cache = json.loads(cache_path.read_text()) if cache_path and cache_path.exists() else {}
    except (OSError, ValueError):
        cache = {}
    by_pattern = {x.question_pattern: x for x in facts}
    out: dict[str, FieldAnswer] = {}
    ask: list[FormField] = []
    for f in eligible:
        hit = cache.get(_norm(f.label)[:300])
        if hit is None or (hit.get("pattern") is None and hit.get("sig") != sig) or (hit.get("pattern") and hit["pattern"] not in by_pattern):
            ask.append(f)
        elif hit.get("pattern"):
            a = _learned_answer(f, by_pattern[hit["pattern"]])
            if a:
                out[f.key] = a
    if ask and (_sd_on("fact_match") or _sd_on("only")):
        from ..agents.scaledown import ScaleDownError
        from . import sd_forms

        questions = [x.question or x.question_pattern for x in facts]
        unsure: list[FormField] = []
        for f in ask:
            try:
                i, how = sd_forms.match_fact(f, questions)
            except ScaleDownError:
                unsure.append(f)
                continue
            if how == "unsure":
                unsure.append(f)
            elif i is not None:
                a = _learned_answer(f, facts[i])
                if a:
                    a.note += " (matched by ScaleDown)"
                    out[f.key] = a
                cache[_norm(f.label)[:300]] = {"pattern": facts[i].question_pattern}
            else:
                cache[_norm(f.label)[:300]] = {"pattern": None, "sig": sig}
        ask = unsure
        if cache_path:
            try:
                atomic_write_text(cache_path, json.dumps(cache, ensure_ascii=False, indent=0))
            except OSError:
                pass
    if ask and model is None:  # no Claude: unsure matches are not reused (they go to you)
        return out
    if ask:
        qs = [{"key": f.key, "question": f.label, "options": f.options} for f in ask]
        known = [{"id": i, "question": x.question or x.question_pattern} for i, x in enumerate(facts)]
        try:
            plan = run_structured(FactMatchPlan, FACT_MATCH_SYSTEM, build_fact_match_prompt(json.dumps(qs, ensure_ascii=False),
                                  json.dumps(known, ensure_ascii=False)), model, effort="low", cache=True)
        except Exception:
            return out
        got = {m.key: m for m in plan.matches}
        for f in ask:
            m = got.get(f.key)
            fact = facts[m.fact] if m and m.fact is not None and 0 <= m.fact < len(facts) else None
            if fact and m.same_question and not m.differing_details:
                a = _learned_answer(f, fact)
                if a:
                    out[f.key] = a
                cache[_norm(f.label)[:300]] = {"pattern": fact.question_pattern}
            else:
                cache[_norm(f.label)[:300]] = {"pattern": None, "sig": sig}
        if cache_path:
            try:
                atomic_write_text(cache_path, json.dumps(cache, ensure_ascii=False, indent=0))
            except OSError:
                pass
    return out


def _learned_answer(f: FormField, fact: Any) -> Optional[FieldAnswer]:
    v = match_option(fact.answer, f.options) if f.options else fact.answer
    return FieldAnswer(key=f.key, value=v, source="answer_bank", note=f"same question as: {fact.question_pattern[:60]}") if v else None


# ------------------------------------------------------------------ consistency with your own core answers

SPONSOR_FREE = re.compile(
    r"green\s*card|permanent\s+resident|lawfully\s+admitted\s+for\s+permanent|\bu\.?s\.?\s+citizen|citizen\s+of\s+the\s+united|"
    r"national\s+of\s+the\s+united\s+states|\bu\.?s\.?\s+person\b|refugee|asylee|"
    r"(do\s+not|don't|will\s+not|won't)\s+(now\s+or\s+in\s+the\s+future\s+)?(need|require)\s+(visa\s+)?sponsorship|no\s+sponsorship\s+(is\s+)?(needed|required)",
    re.I,
)


def contradiction(answer: str, bank: AnswerBank) -> Optional[str]:
    """Why `answer` can't be true given your core answers, or None."""
    from .topics import _is_yes

    if _is_yes(bank.needs_sponsorship) and SPONSOR_FREE.search(answer or ""):
        return ("it says you're a citizen / permanent resident / don't need sponsorship, but answers.yaml says you "
                "need visa sponsorship")
    return None


def bank_contradictions(bank: AnswerBank) -> list[dict[str, str]]:
    return [{"question": x.question or x.question_pattern, "answer": x.answer, "why": why}
            for x in bank.facts if (why := contradiction(x.answer, bank))]


def record_unanswered(path: Path, fields: list[FormField], job: JobPosting) -> None:
    """Append blocking questions to data/unanswered_questions.yaml so you can answer them once in answers.yaml."""
    from ..storage import atomic_write_text, dump_yaml, load_yaml

    data = (load_yaml(path) if path.exists() else None) or {}
    for f in fields:
        k = _norm(f.label)[:200]
        entry = data.get(k) or {"label": f.label, "options": f.options, "kind": f.kind, "seen_at": []}
        if job.company_name not in entry["seen_at"]:
            entry["seen_at"].append(job.company_name)
        data[k] = entry
    atomic_write_text(path, dump_yaml(dict(data)))
