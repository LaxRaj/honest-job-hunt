"""Things you can do from the dashboard's "Needs you" tab.

- Answer a blocking question once: it becomes a fact in data/answers.yaml (your words, never invented), and
  every manual-queue job whose blockers are now all answered goes back to the auto-apply queue.
- "Not for me": skip every job blocked by a question you don't want (e.g. 5 days on-site in a city you won't move to).
- Open a job's form pre-filled in a browser window, finish it yourself, then mark it applied.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..config import Settings
from ..jobs import topics
from ..jobs.answers import REFERENCES_Q, _norm, bank_answer, bank_contradictions, contradiction
from ..jobs.schemas import AnswerBank, AnswerFact, FormField
from ..jobs.store import JobStore
from ..storage import atomic_write_text, dump_yaml, load_model_yaml, load_yaml, save_model_yaml

# Questions that need a file or a recording: a text answer can't satisfy them.
UPLOAD_Q = re.compile(r"\bupload|attach|\bphoto\b|loom|video|portfolio file|transcript\b|references?\b.*\b(file|document)", re.I)
PATTERN_MAX = 80  # blocker labels are stored truncated to 80 chars in job reasons


def _pending_path(settings: Settings) -> Path:
    return settings.data_dir / "unanswered_questions.yaml"


def _load_pending(settings: Settings) -> dict[str, Any]:
    p = _pending_path(settings)
    return dict((load_yaml(p) if p.exists() else None) or {})


def _save_pending(settings: Settings, data: dict[str, Any]) -> None:
    atomic_write_text(_pending_path(settings), dump_yaml(data))


def _load_bank(settings: Settings) -> AnswerBank:
    p = settings.answers_path
    return load_model_yaml(p, AnswerBank) if p.exists() else AnswerBank()


def blocking_questions(reason: str | None) -> list[str]:
    if not reason or not reason.startswith("unanswered required question"):
        return []
    return [q.strip() for q in reason.split(":", 1)[1].split(";") if q.strip()]


def _same_question(blocker: str, label: str) -> bool:
    """A job reason holds the label cut to 80 chars, so compare on the shorter prefix."""
    b, l = _norm(blocker), _norm(label)
    n = min(len(b), len(l))
    return n > 0 and b[:n] == l[:n]


REFERENCES_ID = "__references__"


def _is_references_upload(label: str) -> bool:
    return bool(REFERENCES_Q.search(label) and UPLOAD_Q.search(label))


def default_pattern(label: str) -> str:
    return re.sub(r"[*:?]+\s*$", "", label.strip())[:PATTERN_MAX].strip()


def _profile(settings: Settings) -> Any:
    try:
        from ..storage import load_profile

        return load_profile(settings.require_profile())
    except Exception:
        return None


def _field(label: str, item: dict[str, Any] | None = None) -> FormField:
    item = item or {}
    opts = [("Yes" if o is True else "No" if o is False else str(o)) for o in (item.get("options") or [])]
    kind = item.get("kind") or ("radio" if opts else "text")
    if kind not in FormField.model_fields["kind"].annotation.__args__:
        kind = "text"
    if UPLOAD_Q.search(label) and kind == "text" and not opts:
        kind = "file"
    return FormField(key="q", label=label, options=opts, kind=kind)


def _covered(f: FormField, bank: AnswerBank, profile: Any = None, job: Any = None) -> bool:
    """Would the form filler now answer this question? (The same code path, so the dashboard and filler agree.)"""
    if f.kind == "file" or _is_references_upload(f.label):
        return bool(bank.references_file) and _is_references_upload(f.label)
    if bank_answer(f, bank, profile, job):
        return True
    q = _norm(f.label)  # a job reason holds the label cut to 80 chars, part-way through a saved phrase
    return len(q) >= PATTERN_MAX - 5 and any(_norm(x.question_pattern).startswith(q) for x in bank.facts if x.question_pattern)


def _group(label: str, item: dict[str, Any], bank: AnswerBank) -> tuple[str, Any]:
    """Which card a pending question belongs on: one per learnable topic whose rule you haven't set, else its own."""
    if _is_references_upload(label):
        return REFERENCES_ID, None
    if item.get("kind") == "file" or UPLOAD_Q.search(label):
        return "", None
    t = topics.topic_for(label)
    if t and not topics.rule_set(t, bank, label):
        if t.id == "language":
            lang = next((l for l in topics.LANGS if re.search(rf"\b{l}\b", label, re.I)), "other")
            return f"topic:language:{lang}", t
        return f"topic:{t.id}", t
    return "", None


def question_list(store: JobStore, settings: Settings) -> list[dict[str, Any]]:
    """Pending questions, most-blocking first. Questions of one learnable kind (on-site, address, English...) share
    one card that asks for the rule once."""
    pending = _load_pending(settings)
    bank = _load_bank(settings)
    blockers = [(r["key"], blocking_questions(r["reason"])) for r in store.db.execute(
        "SELECT key, reason FROM jobs WHERE status='needs_manual' AND closed=0")]
    out: list[dict[str, Any]] = []
    groups: dict[str, dict[str, Any]] = {}
    for key, item in pending.items():
        label = item.get("label") or key
        jobs = {k for k, qs in blockers if any(_same_question(q, label) for q in qs)}
        gid, t = _group(label, item, bank)
        if gid:
            g = groups.get(gid)
            if not g:
                g = groups[gid] = {
                    "id": gid, "topic": t.id if t else "references", "options": [], "upload": gid == REFERENCES_ID,
                    "label": t.title if t else "Upload a references document (2-3 professional or academic references)",
                    "form": topics.form_for(t, label) if t else [], "examples": [], "companies": [], "_jobs": set(), "pattern": "",
                }
            g["_jobs"] |= jobs
            if len(g["examples"]) < 4:
                g["examples"].append(label)
            g["companies"] += [c for c in item.get("seen_at", []) if c not in g["companies"]]
            continue
        f = _field(label, item)
        out.append({
            "id": key, "label": label, "options": f.options, "companies": item.get("seen_at", [])[:6],
            "jobs": len(jobs), "upload": f.kind == "file", "pattern": default_pattern(label),
        })
    for g in groups.values():
        g["jobs"] = len(g.pop("_jobs"))
        g["companies"] = g["companies"][:6]
        out.append(g)
    out.sort(key=lambda q: (-q["jobs"], "topic" not in q, q["upload"], q["label"].lower()))
    return out


def refresh_after_change(store: JobStore, settings: Settings, bank: AnswerBank) -> dict[str, int]:
    """After your answers change: re-queue manual-queue jobs whose blockers are all answered now, and drop the
    pending questions that no longer block anything."""
    pending = _load_pending(settings)
    profile = _profile(settings)
    requeued = 0
    seen: dict[str, list[bool]] = {}
    for row in store.jobs("needs_manual"):
        qs = blocking_questions(row.reason)
        if not qs:
            continue
        job = row.posting()
        ok_all = True
        for q in qs:
            key, item = next(((k, v) for k, v in pending.items() if _same_question(q, v.get("label") or k)), (None, None))
            ok = _covered(_field((item or {}).get("label") or q, item), bank, profile, job)
            ok_all &= ok
            if key:
                seen.setdefault(key, []).append(ok)
        if ok_all:
            store.set_status(row.key, "tailored" if row.build_dir else "scored", "re-queued after you answered in the dashboard")
            requeued += 1
    cleared = 0
    for key, item in list(pending.items()):
        label = item.get("label") or key
        if (key in seen and all(seen[key])) or (key not in seen and _covered(_field(label, item), bank, profile)):
            pending.pop(key)
            cleared += 1
    _save_pending(settings, pending)
    return {"requeued": requeued, "cleared": cleared}


def save_rule(store: JobStore, settings: Settings, values: dict[str, Any]) -> dict[str, int]:
    """A topic card: e.g. {onsite_ok: Yes, onsite_cities: 'anywhere in the US', onsite_max_days: 5}."""
    bank = _load_bank(settings)
    if not topics.apply_values(bank, values):
        raise ValueError("nothing to save")
    save_model_yaml(settings.answers_path, bank)
    return refresh_after_change(store, settings, bank)


def answer_question(store: JobStore, settings: Settings, qid: str, answer: str, pattern: str | None = None) -> dict[str, int]:
    """Save your answer (with the full question, so rewordings of it can reuse it), then refresh the queue."""
    answer = (answer or "").strip()
    if not answer:
        raise ValueError("empty answer")
    pending = _load_pending(settings)
    if qid not in pending:
        raise KeyError(qid)
    label = pending[qid].get("label") or qid
    pattern = (pattern or "").strip() or default_pattern(label)
    if _norm(pattern) not in _norm(label):
        raise ValueError("the match phrase must be words from the question itself")
    if len(_norm(pattern)) < 6 and _norm(pattern) != _norm(default_pattern(label)):
        raise ValueError("the match phrase is too short; it would answer unrelated questions")
    bank = _load_bank(settings)
    why = contradiction(answer, bank)
    if why:
        raise ValueError(f"not saved: {why}. Fix one of them first.")
    bank.facts = [f for f in bank.facts if _norm(f.question_pattern) != _norm(pattern)]
    bank.facts.append(AnswerFact(question_pattern=pattern, answer=answer, question=label))
    save_model_yaml(settings.answers_path, bank)
    pending.pop(qid, None)
    _save_pending(settings, pending)
    res = refresh_after_change(store, settings, bank)
    res["cleared"] += 1
    return res


def _labels_for(qid: str, pending: dict[str, Any], bank: AnswerBank) -> list[str]:
    if qid == REFERENCES_ID or qid.startswith("topic:"):
        return [k for k, v in pending.items() if _group(v.get("label") or k, v, bank)[0] == qid]
    return [qid] if qid in pending else []


def skip_question(store: JobStore, settings: Settings, qid: str) -> dict[str, int]:
    """'Not for me': skip every open job this question (or this whole group) blocks, and stop asking it."""
    pending = _load_pending(settings)
    keys = _labels_for(qid, pending, _load_bank(settings))
    if not keys:
        raise KeyError(qid)
    labels = [pending.pop(k).get("label") or k for k in keys]
    n = 0
    for row in store.jobs("needs_manual"):
        if any(_same_question(q, l) for q in blocking_questions(row.reason) for l in labels):
            store.set_status(row.key, "skipped", f"not for me: {labels[0][:80]}")
            n += 1
    _save_pending(settings, pending)
    return {"skipped": n}


def contradictions(settings: Settings) -> list[dict[str, str]]:
    return bank_contradictions(_load_bank(settings))


MAX_UPLOAD = 10 * 1024 * 1024
UPLOAD_TYPES = {".pdf", ".docx", ".doc", ".txt"}


def save_references(store: JobStore, settings: Settings, filename: str, data: bytes) -> dict[str, int]:
    """Your references document, uploaded once, fills every 'upload references' field from now on."""
    ext = Path(filename or "").suffix.lower()
    if ext not in UPLOAD_TYPES:
        raise ValueError(f"use one of {', '.join(sorted(UPLOAD_TYPES))}")
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("file is empty or over 10 MB")
    d = settings.data_dir / "files"
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob("references.*"):
        old.unlink()
    target = d / f"references{ext}"
    target.write_bytes(data)
    bank = _load_bank(settings)
    bank.references_file = str(target.resolve())
    save_model_yaml(settings.answers_path, bank)
    return refresh_after_change(store, settings, bank)


def open_prefilled(settings: Settings, key: str) -> None:
    """Start `resumectl apply open KEY` in the background: a browser window opens with the form pre-filled."""
    log = settings.data_dir / "open_prefilled.log"
    with open(log, "ab") as fh:
        subprocess.Popen(
            [sys.executable, "-c", "from resumectl.cli import app; app()", "apply", "open", key],
            cwd=str(settings.root), stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
