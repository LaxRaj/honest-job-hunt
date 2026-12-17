import pytest

from resumectl.schemas import BulletDraft, TailoredSectionEntry
from resumectl.validator import (
    BANNED_TERMS,
    find_banned_terms,
    format_issues_for_llm,
    is_strong_opening,
    scan_text_for_slop,
    validate_resume,
)

GOOD = "Cut checkout p99 latency from 1.9s to 420ms across 3.1M checkouts/month with parallel fan-out"


def _codes(issues):
    return sorted({i.code for i in issues})


def _with_bullets(tailored, *texts, brag="acme-checkout-2025", end="Present"):
    tailored.experience = [TailoredSectionEntry(
        organization="Acme Commerce", title="SWE", start_date="2024", end_date=end,
        bullets=[BulletDraft(text=t, source_brag_id=brag, source_quote="q") for t in texts])]
    tailored.projects = []
    tailored.summary = None
    return tailored


def test_fixture_resume_is_clean(tailored, profile):
    assert validate_resume(tailored, profile) == []


@pytest.mark.parametrize("term", BANNED_TERMS)
def test_every_banned_term_is_caught_case_insensitively(term):
    text = f"Built a checkout path that was {term.upper()} for 3.1M monthly orders across the platform"
    assert term in find_banned_terms(text)


def test_banned_term_word_boundaries():
    assert find_banned_terms("Built dynamically-typed adapters") == []  # 'dynamic' only as a whole word
    assert find_banned_terms("A cutting edge system") == ["cutting-edge"]  # space variant
    assert scan_text_for_slop("Leveraged X. leveraged Y.") == ["leveraged", "leveraged"]


def test_slop_in_bullet_fails(tailored, profile):
    r = _with_bullets(tailored, "Spearheaded a robust migration of the checkout service to async Python and Redis queues")
    issues = validate_resume(r, profile)
    assert "banned_term" in _codes(issues)
    assert {"spearheaded", "robust"} <= {i.message.split("'")[1] for i in issues if i.code == "banned_term"}


def test_length_bounds(tailored, profile):
    r = _with_bullets(tailored, "Built a cache layer", "Built " + "x" * 190)
    assert _codes(validate_resume(r, profile)) >= ["too_long", "too_short"]


def test_provenance(tailored, profile):
    r = _with_bullets(tailored, GOOD, brag="made-up-company-2030")
    issues = validate_resume(r, profile)
    assert [i.code for i in issues] == ["provenance"]


def test_verb_repetition_within_entry_and_global(tailored, profile):
    r = _with_bullets(tailored, GOOD, GOOD.replace("Cut", "Cuts"))  # tense variant still counts
    assert "verb_repeat" in _codes(validate_resume(r, profile))

    # once per entry is fine; 3x across the resume is not
    r = _with_bullets(tailored, GOOD)
    for org in ("B Corp", "C Corp"):
        r.experience.append(TailoredSectionEntry(organization=org, title="SWE", end_date="2023",
                                                 bullets=[BulletDraft(text=GOOD, source_brag_id="ledgerlite-2023", source_quote="q")]))
    issues = [i for i in validate_resume(r, profile) if i.code == "verb_repeat"]
    assert len(issues) == 1 and "C Corp" in issues[0].location


@pytest.mark.parametrize("text,current,ok", [
    ("Built a RAG copilot", False, True),
    ("Reduced p99 by 70%", False, True),
    ("Rebuilt the pipeline", False, True),
    ("Build the eval harness", True, True),       # present tense OK for current role
    ("Build the eval harness", False, False),      # ...but not for a past role
    ("Leads 3 engineers", True, True),
    ("Responsible for the API", False, False),
    ("Helped the team ship", False, False),
    ("Working on payments", True, False),         # gerund
    ("The checkout service was rebuilt", False, False),
    ("I built things", False, False),
])
def test_strong_opening(text, current, ok):
    assert is_strong_opening(text, current_role=current)[0] is ok


def test_weak_opening_reported(tailored, profile):
    r = _with_bullets(tailored, "Participated in the migration of checkout to asyncio, cutting p99 latency to 420ms", end="2023")
    assert _codes(validate_resume(r, profile)) == ["weak_opening"]


def test_summary_slop_and_feedback_format(tailored, profile):
    tailored.summary = "Passionate engineer"
    issues = validate_resume(tailored, profile)
    assert [i.location for i in issues] == ["summary"]
    msg = format_issues_for_llm(issues)
    assert "FAILED" in msg and "passionate" in msg
