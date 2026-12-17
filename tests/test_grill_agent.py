from pathlib import Path

import pytest

from llm_mocks import Scripted, sequence
from resumectl.agents.grill_agent import GrillSession, apply_update, new_entry_id
from resumectl.ingest import ingest_into
from resumectl.prompts.interrogator import FALLBACK_QUESTIONS, looks_vague, pick_target_slot
from resumectl.schemas import BragUpdate
from resumectl.storage import load_profile


class ScriptedUser:
    """Feeds answers; snapshots profile.yaml on disk at the moment each question is asked."""

    def __init__(self, path: Path, answers: list[str]):
        self.path, self.answers = path, list(answers)
        self.questions: list[str] = []
        self.disk_snapshots: list[str] = []

    def __call__(self, question: str) -> str:
        self.questions.append(question)
        self.disk_snapshots.append(self.path.read_text())
        return self.answers.pop(0)


def test_slot_priority_and_vagueness(profile):
    evalkit = profile.brag("evalkit-oss-2024")
    assert pick_target_slot(evalkit) == "impact"
    assert pick_target_slot(evalkit, skipped={"impact"}) == "problem"
    assert looks_vague("made it a lot faster")
    assert looks_vague("yes")
    assert not looks_vague("cut p99 from 1.9s to 420ms for 3.1M checkouts")


def test_vague_answer_triggers_targeted_followup_and_state_persists(workspace):
    profile = load_profile(workspace.profile_path)
    entry_id = "evalkit-oss-2024"  # missing: problem, impact

    def responder(prompt, info, n):
        if n == 0:
            return {"next_question": "What did evalkit change for the people using it?", "target_slot": "impact"}
        if n == 1:  # vague answer about impact -> stay on impact, suggest proxies
            assert "VAGUE" in prompt and "Target slot: impact" in prompt
            return {"answer_was_vague": True, "target_slot": "impact",
                    "next_question": "Roughly how many teams or CI pipelines run it — even a ballpark from GitHub dependents?"}
        if n == 2:
            assert "VAGUE" not in prompt
            return {"update": {"business_impact": "Used in CI by ~40 public repos (GitHub dependents), incl. 2 YC startups",
                               "defensibility_notes": ["Can show the GitHub dependents graph"]},
                    "target_slot": "problem",
                    "next_question": "Before evalkit, how were those teams checking LLM output quality?"}
        return {"update": {"context_problem": "Teams eyeballed LLM outputs in notebooks; regressions shipped unnoticed"},
                "done": True}

    llm = Scripted(responder)
    user = ScriptedUser(workspace.profile_path, [
        "people liked it a lot",
        "about 40 public repos depend on it per GitHub, 2 are YC startups",
        "they eyeballed outputs in notebooks and regressions shipped",
    ])
    res = GrillSession(profile, workspace.profile_path, entry_id, llm.model, ask=user).run()

    # one question at a time, vague answer -> proxy-seeking follow-up on the same slot
    assert len(user.questions) == 3
    assert "ballpark" in user.questions[1]
    assert all(q.count("?") == 1 for q in user.questions)
    assert "defensible proxies" in llm.instructions[0]

    # profile.yaml on disk was updated between turns (after the 2nd answer, before the 3rd question)
    assert "~40 public repos" not in user.disk_snapshots[1]
    assert "~40 public repos" in user.disk_snapshots[2]

    saved = load_profile(workspace.profile_path).brag(entry_id)
    assert all(saved.signal_completeness.values())
    assert saved.raw_dump == "side project, a small library for running llm evals in pytest\n" or saved.raw_dump.startswith("side project")
    assert res.exit_reason == "complete"
    assert set(res.unlocked) >= {"business_impact", "context_problem", "defensibility_notes"}


def test_done_exits_cleanly_and_saves(workspace):
    profile = load_profile(workspace.profile_path)
    llm = sequence({"next_question": "How many hours a week did reps spend before?", "target_slot": "metrics_or_proxy"})
    user = ScriptedUser(workspace.profile_path, ["/done"])
    res = GrillSession(profile, workspace.profile_path, "acme-support-copilot-2025", llm.model, ask=user).run()
    assert res.exit_reason == "done" and res.questions_asked == 1
    assert len(llm.prompts) == 1  # no LLM call after /done
    assert load_profile(workspace.profile_path).brag("acme-support-copilot-2025") is not None


def test_skip_moves_to_next_slot_and_cap_of_six(workspace):
    profile = load_profile(workspace.profile_path)
    entry = profile.brag("evalkit-oss-2024")
    entry.technical_mechanisms = []  # now missing: problem, mechanisms, impact

    seen_slots = []

    def responder(prompt, info, n):
        slot = prompt.split("Target slot: ")[1].split("\n")[0]
        seen_slots.append(slot)
        return {"answer_was_vague": True, "next_question": f"Q{n} about {slot}?"}  # never satisfied

    llm = Scripted(responder)
    user = ScriptedUser(workspace.profile_path, ["/skip"] + ["dunno, it was good"] * 10)
    res = GrillSession(profile, workspace.profile_path, "evalkit-oss-2024", llm.model, ask=user).run()
    assert seen_slots[0] == "impact" and seen_slots[1] == "problem"  # /skip moved off impact
    assert "impact" not in seen_slots[1:]
    assert res.questions_asked == 6 and res.exit_reason == "cap"


def test_fallback_question_when_model_returns_none(workspace):
    profile = load_profile(workspace.profile_path)
    llm = sequence({"next_question": None})
    user = ScriptedUser(workspace.profile_path, ["/done"])
    GrillSession(profile, workspace.profile_path, "evalkit-oss-2024", llm.model, ask=user).run()
    assert user.questions == [FALLBACK_QUESTIONS["impact"]]


def test_apply_update_never_touches_raw_dump(profile):
    e = profile.brag("ledgerlite-2023")
    raw = e.raw_dump
    changed = apply_update(e, BragUpdate(metrics_and_proxies=["auto-matched 92% of transactions", "3 days -> 2 hours close"]))
    assert changed == {"metrics_and_proxies": ["3 days -> 2 hours close"]}
    assert e.raw_dump == raw


def test_new_entry_id_unique():
    assert new_entry_id("Acme Inc.", "Data Platform Lead", "2023-04", set()) == "acme-inc-data-platform-2023"
    assert new_entry_id("Acme", "SWE", "2023", {"acme-swe-2023"}) == "acme-swe-2023-2"


def test_ingest_markdown_flags_incomplete(tmp_path, profile):
    md = tmp_path / "notes.md"
    md.write_text("# Jordan Rivera\nBuilt an internal Slack bot at Acme for deploy approvals. Team used it daily.\n")
    llm = sequence({
        "brags": [{"id": "Acme Slack Bot!!", "organization": "Acme Commerce", "title": "Software Engineer II",
                   "raw_dump": "Built an internal Slack bot at Acme for deploy approvals. Team used it daily.",
                   "technical_mechanisms": ["Slack bot"]}],
        "skills_inventory": {"Tools": ["Slack API"]},
    })
    with pytest.raises(Exception):  # invalid slug is rejected by the schema -> model retried; scripted model repeats
        ingest_into(profile, md, llm.model)

    llm = sequence({
        "brags": [{"id": "acme-slack-bot-2025", "organization": "Acme Commerce", "title": "Software Engineer II",
                   "raw_dump": "Built an internal Slack bot at Acme for deploy approvals. Team used it daily.",
                   "technical_mechanisms": ["Slack bot"]}],
    })
    merged, new_ids, _ = ingest_into(profile, md, llm.model)
    assert new_ids == ["acme-slack-bot-2025"]
    e = merged.brag("acme-slack-bot-2025")
    assert e.signal_completeness == {"problem": False, "mechanisms": True, "metrics_or_proxy": False,
                                     "impact": False, "ownership": False}
    assert len(merged.brags) == 5 and merged.contact.name == "Jordan Rivera"
    assert "<document>" in llm.prompts[0] and "deploy approvals" in llm.prompts[0]
