"""Stateful multi-turn interrogator. Persists profile.yaml atomically after EVERY answer."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..prompts.interrogator import (
    FALLBACK_QUESTIONS,
    INTERROGATOR_SYSTEM,
    build_turn_prompt,
    pick_target_slot,
)
from ..schemas import BragEntry, BragUpdate, GrillTurn, MasterProfile, slugify, unique_slug
from ..storage import save_profile
from .llm import ModelLike, run_structured

MAX_QUESTIONS = 6
DONE_COMMANDS = {"/done", "/quit", "/exit", "/q"}
SKIP_COMMANDS = {"/skip", "/s"}

AskFn = Callable[[str], str]
SayFn = Callable[[str], None]


@dataclass
class GrillResult:
    entry: BragEntry
    questions_asked: int
    unlocked: dict[str, list[str]] = field(default_factory=dict)  # field -> newly added facts
    exit_reason: str = ""  # "complete" | "done" | "cap" | "no_question"


def apply_update(entry: BragEntry, upd: BragUpdate) -> dict[str, list[str]]:
    """Fold a BragUpdate into the entry (raw_dump is never touched). Returns what changed."""
    changed: dict[str, list[str]] = {}
    for f in ("context_problem", "business_impact", "ownership_level"):
        new = getattr(upd, f)
        if new and new.strip() and new.strip() != getattr(entry, f).strip():
            setattr(entry, f, new.strip())
            changed[f] = [new.strip()]
    for f in ("technical_mechanisms", "metrics_and_proxies", "defensibility_notes"):
        cur = getattr(entry, f)
        added = [x.strip() for x in getattr(upd, f) if x.strip() and x.strip() not in cur]
        if added:
            setattr(entry, f, cur + added)
            changed[f] = added
    entry.refresh_completeness()
    return changed


class GrillSession:
    def __init__(
        self,
        profile: MasterProfile,
        profile_path: Path,
        entry_id: str,
        model: ModelLike,
        ask: AskFn,
        say: SayFn = lambda _m: None,
        max_questions: int = MAX_QUESTIONS,
    ):
        entry = profile.brag(entry_id)
        if entry is None:
            raise KeyError(f"No brag entry with id '{entry_id}'")
        self.profile, self.path, self.entry = profile, Path(profile_path), entry
        self.model, self.ask, self.say = model, ask, say
        self.max_questions = max_questions
        self.skipped: set[str] = set()

    def _turn(self, last_q: str | None, answer: str | None, asked: int) -> GrillTurn:
        slot = pick_target_slot(self.entry, self.skipped)
        prompt = build_turn_prompt(self.entry, slot, last_q, answer, self.max_questions - asked, self.skipped)
        turn = run_structured(GrillTurn, INTERROGATOR_SYSTEM, prompt, self.model)
        if turn.target_slot is None:
            turn.target_slot = slot  # type: ignore[assignment]
        return turn

    def _save(self) -> None:
        save_profile(self.path, self.profile)

    def run(self) -> GrillResult:
        res = GrillResult(entry=self.entry, questions_asked=0)
        if not self.entry.missing_slots:
            self.say("All 5 signal slots are already filled — I'll dig for sharper proof points.")
        turn = self._turn(None, None, 0)

        while True:
            if res.questions_asked >= self.max_questions:
                res.exit_reason = "cap"
                break
            slot = pick_target_slot(self.entry, self.skipped)
            question = (turn.next_question or "").strip()
            if turn.done and not slot:
                res.exit_reason = "complete"
                break
            if not question:
                if not slot:
                    res.exit_reason = "complete"
                    break
                question = FALLBACK_QUESTIONS[slot]

            res.questions_asked += 1
            answer = self.ask(question).strip()
            cmd = answer.lower()
            if cmd in DONE_COMMANDS:
                res.exit_reason = "done"
                break
            if cmd in SKIP_COMMANDS:
                asked_slot = turn.target_slot or slot
                if asked_slot:
                    self.skipped.add(asked_slot)
                if pick_target_slot(self.entry, self.skipped) is None:
                    res.exit_reason = "complete"
                    break
                turn = self._turn(None, None, res.questions_asked)
                continue
            if not answer:
                continue

            turn = self._turn(question, answer, res.questions_asked)
            for k, v in apply_update(self.entry, turn.update).items():
                res.unlocked.setdefault(k, []).extend(v)
            self._save()  # crash-safe after every answer
            if turn.answer_was_vague:
                self.say("Close — let's pin that down with something specific.")

        self.entry.refresh_completeness()
        self._save()
        return res


def new_entry_id(organization: str, title: str, start_date: str, existing: set[str]) -> str:
    year = re.search(r"\d{4}", start_date or "")
    base = slugify(f"{organization} {title}", max_words=4)
    if year:
        base = f"{base}-{year.group(0)}"
    return unique_slug(base, existing)
