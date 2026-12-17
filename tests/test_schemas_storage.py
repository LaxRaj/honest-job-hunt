import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from resumectl import storage
from resumectl.schemas import BragEntry, BulletDraft, ContactInfo, MasterProfile, TailoredResume


def test_profile_fixture_loads_and_completeness(profile):
    assert profile.contact.name == "Jordan Rivera"
    assert len(profile.brags) == 4
    checkout = profile.brag("acme-checkout-2025")
    assert all(checkout.signal_completeness.values())
    evalkit = profile.brag("evalkit-oss-2024")
    assert evalkit.missing_slots == ["problem", "impact"]


def test_profile_yaml_round_trip(tmp_path: Path, profile):
    p = tmp_path / "data" / "profile.yaml"
    storage.save_profile(p, profile)
    again = storage.load_profile(p)
    assert again == profile
    # raw_dump with newlines preserved verbatim, written as a readable block scalar
    assert again.brag("acme-checkout-2025").raw_dump == profile.brag("acme-checkout-2025").raw_dump
    assert "raw_dump: |" in p.read_text()
    # second save is byte-stable (git-friendly)
    first = p.read_text()
    storage.save_profile(p, again)
    assert p.read_text() == first


def test_rubric_and_tailored_round_trip(tmp_path: Path, rubric, tailored):
    rp = tmp_path / "r.yaml"
    storage.save_rubric(rp, rubric)
    assert storage.load_rubric(rp) == rubric
    tp = tmp_path / "t.json"
    storage.save_tailored(tp, tailored)
    assert storage.load_tailored(tp) == tailored
    assert len(tailored.all_bullets()) == 8


def test_atomic_write_survives_crash_mid_write(tmp_path: Path, profile, monkeypatch):
    p = tmp_path / "profile.yaml"
    storage.save_profile(p, profile)
    before = p.read_text()

    def boom(*_a, **_k):
        raise KeyboardInterrupt  # simulates Ctrl+C right before the atomic swap

    monkeypatch.setattr(os, "replace", boom)
    profile.career_narrative = "CHANGED"
    with pytest.raises(KeyboardInterrupt):
        storage.save_profile(p, profile)
    monkeypatch.undo()

    assert p.read_text() == before  # original untouched
    assert [f.name for f in tmp_path.iterdir()] == ["profile.yaml"]  # temp file cleaned up


def test_schema_guards():
    with pytest.raises(ValidationError):
        BragEntry(id="Bad Id!", organization="x", title="y")
    with pytest.raises(ValidationError):
        BulletDraft(text="x", source_brag_id="a", source_quote="q", priority_score=11)
    with pytest.raises(ValidationError):
        TailoredResume(target_slug="s", hype_level=6, contact=ContactInfo(name="n"))


def test_merge_profile_never_clobbers(profile):
    incoming = MasterProfile(
        contact=ContactInfo(name="Someone Else", email="other@example.com", links={"site": "https://x.dev"}),
        skills_inventory={"Languages": ["python", "Rust"]},
        brags=[
            BragEntry(id="acme-checkout-2025", organization="Acme", title="SWE",
                      context_problem="DIFFERENT", metrics_and_proxies=["new metric"]),
            BragEntry(id="new-thing-2026", organization="New Co", title="Eng", raw_dump="did stuff"),
        ],
    )
    merged, new_ids = storage.merge_profile(profile, incoming)
    assert new_ids == ["new-thing-2026"]
    assert merged.contact.name == "Jordan Rivera"
    assert merged.contact.email == "jordan.rivera@example.com"
    assert merged.contact.links["site"] == "https://x.dev"
    assert merged.skills_inventory["Languages"].count("Python") == 1 and "Rust" in merged.skills_inventory["Languages"]
    co = merged.brag("acme-checkout-2025")
    assert co.context_problem.startswith("Checkout API")
    assert "new metric" in co.metrics_and_proxies
    assert merged.brag("new-thing-2026").missing_slots == ["problem", "mechanisms", "metrics_or_proxy", "impact", "ownership"]


def test_yaml_special_characters_survive(tmp_path, profile):
    b = profile.brag("ledgerlite-2023")
    assert b.ownership_level == "engineer #3; owned the reconciliation product"
    b.context_problem = "Rates: 50% ~ #2: {x}, [y] & *z* -> 'quoted' \"double\" : colon"
    b.metrics_and_proxies.append("- leading dash, @at, !bang, `tick`")
    p = tmp_path / "p.yaml"
    storage.save_profile(p, profile)
    again = storage.load_profile(p)
    assert again.brag("ledgerlite-2023") == b
