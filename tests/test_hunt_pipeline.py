"""Phase 5 gate: the apply phase end to end, offline: scored job → form pre-check → tailored resume →
fill + submit a local form → audit trail → status, plus caps and the blocked-question path."""

import json
from pathlib import Path

import pytest

from resumectl.agents.demo import demo_model
from resumectl.config import Settings
from resumectl.jobs.pipeline import HuntLimits, apply_phase
from resumectl.jobs.schemas import AnswerBank, FormField, JobPosting, Preferences
from resumectl.jobs.store import JobStore, now_iso

from conftest import FIXTURES, requires_typst
from test_apply_browser import _chromium_ok

pytestmark = [requires_typst, pytest.mark.skipif(not _chromium_ok(), reason="playwright chromium not installed")]

FORM = (FIXTURES / "forms" / "greenhouse.html").resolve().as_uri()
FIELDS = [
    FormField(key="first_name", label="First Name", required=True),
    FormField(key="last_name", label="Last Name", required=True),
    FormField(key="email", label="Email", kind="email", required=True),
    FormField(key="resume", label="Resume/CV", kind="file", required=True),
    FormField(key="question_1", label="Do you require visa sponsorship?", kind="select", required=True,
              options=["Yes", "No"], raw_type="multi_value_single_select"),
]


@pytest.fixture
def local_forms(monkeypatch):
    import resumectl.apply.browser as browser
    import resumectl.apply.forms as forms
    import resumectl.apply.runner as runner

    monkeypatch.setattr(runner, "apply_url_for", lambda job: FORM)
    monkeypatch.setattr(forms, "fetch_form", lambda job, client=None, page=None: [f.model_copy() for f in FIELDS])
    monkeypatch.setattr(runner, "fetch_form", lambda job, client=None, page=None: [f.model_copy() for f in FIELDS])
    monkeypatch.setattr(browser, "_pause", lambda *a, **k: None)
    monkeypatch.setattr(browser, "TIMING", {"settle": 50, "upload": 50, "poll": 100, "combo": 50, "options": 800, "location": 800})


def job(i, company="Acme AI", title="AI Engineer"):
    return JobPosting(ats="greenhouse", company_token="acme", company_name=company, job_id=str(i), title=title,
                      url=f"https://x/{i}", apply_url=f"https://x/{i}", description_text="Build LLM agents in Python.")


def seed(st, jobs, fit=80):
    st.upsert_jobs(jobs)
    for j in jobs:
        st.set_status(j.key, "scored", fit_score=fit)


def test_apply_phase_end_to_end(tmp_path, profile, local_forms):
    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    prefs = Preferences(max_per_company=1, daily_cap=10)
    bank = AnswerBank(needs_sponsorship="No")
    with JobStore(settings.jobs_db) as st:
        seed(st, [job(1), job(2, title="ML Engineer"), job(3, company="Beta", title="Backend Engineer")])
        log = []
        rep = apply_phase(st, profile, prefs, bank, demo_model(), settings,
                          HuntLimits(max_apply=5, submit=True, headless=True, pace=(0, 0)), log.append)

        assert len(rep.submitted) == 2, log  # one per company
        assert len(rep.skipped) == 1 and "already applied" in rep.skipped[0][1]
        submitted = st.jobs("submitted")
        assert {r.company_name for r in submitted} == {"Acme AI", "Beta"}
        for r in submitted:
            d = Path(r.build_dir)
            assert (d / "resume.pdf").exists() and (d / "tailored.json").exists()
            audit = json.loads((d / "apply" / "application.json").read_text())
            assert audit["outcome"] == "submitted"
            answers = {a["question"]: a["answer"] for a in audit["answers"]}
            assert answers["Do you require visa sponsorship?"] == "No"
            assert answers["Resume/CV"].endswith("resume.pdf")
            assert (d / "apply" / "after_submit.png").exists()
        assert st.submitted_today() == 2


def test_blocked_question_goes_manual_before_tailoring(tmp_path, profile, local_forms):
    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    with JobStore(settings.jobs_db) as st:
        seed(st, [job(7)])
        rep = apply_phase(st, profile, Preferences(), AnswerBank(), demo_model(), settings,  # sponsorship unknown
                          HuntLimits(max_apply=5, headless=True, pace=(0, 0)), lambda m: None)
        assert len(rep.manual) == 1 and not rep.submitted
        row = st.jobs("needs_manual")[0]
        assert "sponsorship" in row.reason and row.build_dir is None  # no resume build was spent
    unanswered = (settings.data_dir / "unanswered_questions.yaml").read_text()
    assert "sponsorship" in unanswered


def test_no_submit_leaves_job_ready(tmp_path, profile, local_forms):
    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    with JobStore(settings.jobs_db) as st:
        seed(st, [job(9)])
        rep = apply_phase(st, profile, Preferences(), AnswerBank(needs_sponsorship="No"), demo_model(), settings,
                          HuntLimits(max_apply=5, submit=False, headless=True, pace=(0, 0)), lambda m: None)
        assert len(rep.filled) == 1 and not rep.submitted
        row = st.jobs("tailored")[0]
        assert row.build_dir and "dry run" in (row.reason or "")
        assert st.submitted_today() == 0


def test_daily_cap_stops_run(tmp_path, profile, local_forms):
    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    with JobStore(settings.jobs_db) as st:
        seed(st, [job(1), job(2, company="Beta")])
        st.set_status(job(2, company="Beta").key, "submitted", applied_at=now_iso())
        rep = apply_phase(st, profile, Preferences(daily_cap=1), AnswerBank(needs_sponsorship="No"), demo_model(), settings,
                          HuntLimits(max_apply=5, headless=True, pace=(0, 0)), lambda m: None)
        assert not rep.submitted and st.jobs("scored")  # untouched, still queued for tomorrow


def test_score_limit_zero_scores_nothing(tmp_path, profile):
    from resumectl.jobs.rank import score_candidates

    with JobStore(tmp_path / "j.db") as st:
        st.upsert_jobs([job(1)])
        st.set_status(job(1).key, "candidate")
        assert score_candidates(st, profile, Preferences(), demo_model(), limit=0) == (0, 0)
        assert st.jobs("candidate")


def test_examine_cap_bounds_blocked_prechecks(tmp_path, profile, local_forms):
    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    with JobStore(settings.jobs_db) as st:
        seed(st, [job(i, company=f"Co{i}") for i in range(6)])
        rep = apply_phase(st, profile, Preferences(), AnswerBank(), demo_model(), settings,  # all block on sponsorship
                          HuntLimits(max_apply=1, max_examined=3, headless=True, pace=(0, 0)), lambda m: None)
        assert len(rep.manual) == 3 and len(st.jobs("scored")) == 3


def test_lower_fit_jobs_reuse_the_track_resume(tmp_path, profile, local_forms):
    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    with JobStore(settings.jobs_db) as st:
        st.upsert_jobs([job(1, company="Top Co"), job(2, company="Mid Co"), job(3, company="Other Co", title="Data Engineer")])
        st.set_status(job(1, company="Top Co").key, "scored", fit_score=85, track="AI engineer")
        st.set_status(job(2, company="Mid Co").key, "scored", fit_score=50, track="AI engineer")
        st.set_status(job(3, company="Other Co", title="Data Engineer").key, "scored", fit_score=45, track="Data")
        rep = apply_phase(st, profile, Preferences(tailor_min_fit=65), AnswerBank(needs_sponsorship="No"), demo_model(), settings,
                          HuntLimits(max_apply=5, headless=True, pace=(0, 0)), lambda m: None)
        assert len(rep.submitted) == 3
        rows = {r.company_name: r for r in st.jobs("submitted")}
        top, mid, other = (Path(rows[c].build_dir) for c in ("Top Co", "Mid Co", "Other Co"))
        assert not (top / "reused_from.txt").exists()
        assert (mid / "reused_from.txt").read_text().strip() == str(top)  # same track → reused, no model calls
        assert (mid / "resume.pdf").read_bytes() == (top / "resume.pdf").read_bytes()
        assert not (other / "reused_from.txt").exists()  # first job of its track becomes that track's base


def test_cost_settings_only_for_anthropic_models():
    from resumectl.agents.llm import model_settings

    assert model_settings("anthropic:claude-haiku-5-5", "low", True) == {"anthropic_effort": "low", "anthropic_cache_instructions": True}
    assert model_settings("openai:gpt-5", "low", True) == {}
    assert model_settings(demo_model(), "low", True) == {}


def test_outreach_respects_min_fit(tmp_path):
    with JobStore(tmp_path / "j.db") as st:
        seed(st, [job(1, company="A"), job(2, company="B")])
        st.set_status(job(1, company="A").key, "submitted", fit_score=80, applied_at=now_iso())
        st.set_status(job(2, company="B").key, "submitted", fit_score=45, applied_at=now_iso())
        assert [r.company_name for r in st.jobs_needing_outreach(10, min_fit=60)] == ["A"]
