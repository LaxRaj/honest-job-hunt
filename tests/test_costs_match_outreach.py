"""Model tiers, the cost meter, the match meter and the outreach push."""

import json
from datetime import datetime, timedelta, timezone

from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from resumectl.agents import llm
from resumectl.jobs import costs
from resumectl.jobs.match import keyword_coverage
from resumectl.jobs.pipeline import writer_model_for
from resumectl.jobs.schemas import FitScore, JobPosting, Preferences
from resumectl.jobs.store import JobStore


def test_defaults_and_model_tiers():
    p = Preferences()
    assert p.hype == 4 and p.tailor_min_fit == 55 and p.premium_max_fit == 84 and p.outreach_min_fit == 0
    assert writer_model_for(70, 84, "main", "light") == "main"
    assert writer_model_for(84, 84, "main", "light") == "main"
    assert writer_model_for(90, 84, "main", "light") == "light"
    assert writer_model_for(90, None, "main", "light") == "main"


def test_usage_is_logged_with_job_and_priced(tmp_path):
    log = tmp_path / "usage.jsonl"
    llm.set_usage_log(log)

    def fn(messages, info):
        return ModelResponse(parts=[ToolCallPart(tool_name=info.output_tools[0].name, args={"score": 70})],
                             usage=RequestUsage(input_tokens=3000, output_tokens=200, cache_read_tokens=1000))

    try:
        with llm.usage_job("ashby:acme:1"):
            assert llm.run_structured(FitScore, "sys", "prompt", FunctionModel(fn, model_name="claude-haiku-5-5")).score == 70
    finally:
        llm.set_usage_log(None)
    e = json.loads(log.read_text().splitlines()[0])
    assert e["job"] == "ashby:acme:1" and e["purpose"] == "FitScore" and e["input"] == 3000 and e["cache_read"] == 1000
    # 2000 fresh + 1000 cached at 10% → 2100 × $0.10/M, plus 200 × $0.50/M
    assert abs(costs.cost_of(e) - (2100 * 0.10 + 200 * 0.50) / 1e6) < 1e-12


def test_cost_summary_per_application():
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entries = [
        {"ts": now, "model": "claude-sonnet-5-5", "purpose": "DraftResume", "job": "a", "input": 10_000, "output": 5_000},
        {"ts": now, "model": "claude-haiku-5-5", "purpose": "FitScore", "job": "b", "input": 2_000, "output": 200},
        {"ts": now, "model": "mystery", "purpose": "FitScore", "job": "c", "input": 1, "output": 1},
    ]
    s = costs.summarize(entries, applied_keys=["a"])
    resume = (10_000 * 2 + 5_000 * 10) / 1e6
    assert abs(s.per_job["a"] - resume) < 1e-9 and s.unpriced_calls == 1
    assert s.purposes["resume writing"] > s.purposes["fit scoring"]
    assert abs(s.own_per_application - resume) < 1e-9 and s.effective_per_application > s.own_per_application


def test_keyword_coverage_splits_yours_from_gaps(profile):
    jd = "We use Python, Docker, Kubernetes and React. Our go-to-market team rests on Fridays."
    resume = "Built a Python service with React front end."
    m = keyword_coverage(jd, resume, ["Python", "Docker", "Kubernetes", "React", "Go", "REST APIs"], profile)
    assert m["asked"] == 4 and set(m["covered"]) == {"Python", "React"}  # "go-to-market" / "rests" are not skills
    assert m["missing_but_yours"] == ["Docker"]        # in the sample profile's skills, just not on this resume
    assert m["missing_not_yours"] == ["Kubernetes"]    # a gap, never padded in
    assert m["pct"] == 50


def test_outreach_today_and_follow_ups(tmp_path):
    from resumectl.jobs.outreach import outreach_today

    with JobStore(tmp_path / "j.db") as st:
        jobs = [JobPosting(ats="ashby", company_token="c", company_name="Acme", job_id=str(i), title=f"Eng {i}",
                           url=f"https://x/{i}", apply_url=f"https://x/{i}") for i in range(3)]
        st.upsert_jobs(jobs)
        st.set_status(jobs[0].key, "submitted", fit_score=50)
        st.set_status(jobs[1].key, "tailored", fit_score=90)
        st.set_status(jobs[2].key, "submitted", fit_score=60)
        ids = []
        for i, j in enumerate(jobs):
            cid = st.add_contact(j.key, "Acme", f"Person {i}", "Recruiter", f"https://linkedin.com/in/p{i}", [], None, "recruiter", "q")
            st.save_draft(cid, "subj", "body", "note")
        by_name = {r["name"]: r["id"] for r in st.outreach_rows()}
        ids = [by_name[f"Person {i}"] for i in range(3)]
        st.set_outreach_status(ids[2], "sent")
        t = outreach_today(st)
        assert [o["name"] for o in t["send"]] == ["Person 0", "Person 1"]  # applied first, then by fit
        assert t["follow"] == []                                               # sent today: too early
        later = datetime.now(timezone.utc) + timedelta(days=6)
        t = outreach_today(st, now=later)
        assert [o["name"] for o in t["follow"]] == ["Person 2"] and "Following up" in t["follow"][0]["follow_body"]
        st.set_outreach_status(ids[2], "followed_up")
        assert outreach_today(st, now=later)["follow"] == []
