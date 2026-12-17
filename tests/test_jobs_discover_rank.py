"""Phase 2 gate: token extraction, discovery, board refresh, filters, LLM fit scoring (mocked)."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from resumectl.agents.target_agent import SearchHit
from resumectl.jobs.discover import discover_companies, discovery_queries, extract_token, fetch_all
from resumectl.jobs.rank import apply_filters, filter_reason, score_candidates
from resumectl.jobs.schemas import JobPosting, Preferences
from resumectl.jobs.store import JobStore

from conftest import FIXTURES


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://boards.greenhouse.io/anthropic/jobs/123", ("greenhouse", "anthropic")),
        ("https://job-boards.greenhouse.io/vercel/jobs/55?gh_jid=55", ("greenhouse", "vercel")),
        ("https://boards.greenhouse.io/embed/job_board?for=stripe&b=x", ("greenhouse", "stripe")),
        ("https://jobs.lever.co/palantir/6ed76ce8-4156", ("lever", "palantir")),
        ("https://jobs.eu.lever.co/mistral/abc", ("lever", "mistral")),
        ("https://jobs.ashbyhq.com/openai/8fb1615c/application", ("ashby", "openai")),
        ("https://apply.workable.com/huggingface/j/81B46579FE/", ("workable", "huggingface")),
        ("https://jobs.smartrecruiters.com/BoschGroup/744000165343269-x", ("smartrecruiters", "BoschGroup")),
        ("https://apply.workable.com/j/81B46579FE", None),  # shortlink has no company token
        ("https://www.linkedin.com/jobs/view/1", None),
    ],
)
def test_extract_token(url, expected):
    assert extract_token(url) == expected


def test_discovery_queries_cover_every_ats():
    from resumectl.jobs.discover import ATS_DOMAINS, DEEP_MODIFIERS

    qs = discovery_queries(["AI engineer"], remote=True)
    assert len(qs) == 2 * len(ATS_DOMAINS) and any("jobs.ashbyhq.com" in q and "remote" in q for q in qs)
    deep = discovery_queries(["AI engineer"], remote=True, deep=True)
    assert len(deep) == (2 + len(DEEP_MODIFIERS)) * len(ATS_DOMAINS) and any("new grad" in q for q in deep)


class FakeSearch:
    def __init__(self):
        self.calls = 0

    def search(self, query, max_results=5):
        self.calls += 1
        if self.calls == 2:
            raise RuntimeError("rate limited")
        return [
            SearchHit("a", "https://jobs.ashbyhq.com/acme-ai/123", ""),
            SearchHit("b", "https://boards.greenhouse.io/zeta/jobs/9", ""),
            SearchHit("c", "https://news.ycombinator.com/item?id=1", ""),
        ]


def test_discover_adds_new_companies_once_and_survives_search_errors(tmp_path):
    with JobStore(tmp_path / "jobs.db") as st:
        rep = discover_companies(st, ["AI engineer"], adapter=FakeSearch())
        assert set(rep.new_companies) == {("ashby", "acme-ai"), ("greenhouse", "zeta")}
        assert len(rep.errors) == 1 and rep.queries == 14
        rep2 = discover_companies(st, ["AI engineer"], adapter=FakeSearch())
        assert rep2.new_companies == []


def test_fetch_all_marks_dead_boards_and_upserts(tmp_path):
    ashby = json.loads((FIXTURES / "ats" / "ashby.json").read_text())

    def handler(req):
        if "job-board/acme-ai" in req.url.path:
            return httpx.Response(200, json=ashby)
        return httpx.Response(404)

    with JobStore(tmp_path / "jobs.db") as st:
        st.add_company("ashby", "acme-ai")
        st.add_company("greenhouse", "ghost")
        rep = fetch_all(st, client=httpx.Client(transport=httpx.MockTransport(handler)))
        assert rep.dead == 1 and rep.new_jobs == len(ashby["jobs"])
        assert [r["token"] for r in st.companies("dead")] == ["ghost"]
        assert [r["token"] for r in st.companies("active")] == ["acme-ai"]


def _posting(**kw):
    base = dict(
        ats="greenhouse", company_token="acme", company_name="Acme", job_id="1", title="AI Engineer",
        location="San Francisco, CA", remote=False, url="https://x", apply_url="https://x",
        description_text="Build LLM systems in Python.", posted_at=datetime.now(timezone.utc).isoformat(),
    )
    base.update(kw)
    return JobPosting(**base)


def test_filters():
    p = Preferences(title_include=["engineer"], locations=["San Francisco"], needs_sponsorship=True)
    assert filter_reason(_posting(), p) is None
    assert "title" in filter_reason(_posting(title="Account Executive"), p)
    assert "staff" in filter_reason(_posting(title="Staff AI Engineer"), p)
    assert "location" in filter_reason(_posting(location="London"), p)
    assert filter_reason(_posting(location="London", remote=True), p) is None  # remote_ok
    assert "remote" in filter_reason(_posting(), Preferences(remote_only=True))
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    assert "days ago" in filter_reason(_posting(posted_at=old), p)
    assert "sponsorship" in filter_reason(_posting(description_text="We are unable to sponsor visas."), p)
    assert "sponsorship" in filter_reason(
        _posting(description_text="Must be authorized to work without current or future visa sponsorship."), p
    )
    assert "clearance" in filter_reason(_posting(description_text="Active security clearance required."), p)
    # 'engineer' must be a word: 'Engineering Manager' is excluded by 'manager', 'Pioneer' never matches
    assert filter_reason(_posting(title="Pioneer Program Lead"), p) is not None


def _fit_model(by_title):
    """Mock fit model: by_title maps a job title → FitScore args. Thread-safe (scoring runs in parallel)."""

    def fn(messages, info):
        tool = info.output_tools[0]
        assert tool.parameters_json_schema["title"] == "FitScore"
        prompt = messages[-1].parts[-1].content
        title = next(t for t in by_title if f"Title: {t}\n" in prompt)
        return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args=by_title[title])])

    return FunctionModel(fn)


def test_filter_then_score_pipeline(tmp_path, profile):
    prefs = Preferences(title_include=["engineer"], locations=["San Francisco"], min_fit=40)
    jd = "Build LLM systems in Python. We are unable to sponsor visas for this role."
    with JobStore(tmp_path / "jobs.db") as st:
        st.upsert_jobs([
            _posting(job_id="1", title="AI Engineer"),
            _posting(job_id="2", title="ML Engineer"),
            _posting(job_id="3", title="Backend Engineer", description_text=jd),
            _posting(job_id="4", title="Recruiter"),
            _posting(job_id="5", title="Data Engineer"),
        ])
        assert apply_filters(st, prefs) == (4, 1)
        model = _fit_model({
            "AI Engineer": {"score": 90, "reasons": ["x"]},
            # unquoted 'dealbreaker' (e.g. "JD doesn't mention sponsorship") must NOT block
            "ML Engineer": {"score": 55, "dealbreakers": ["needs sponsorship; not mentioned"], "dealbreaker_quotes": [""]},
            # quoted and really in the JD → blocks
            "Backend Engineer": {"score": 70, "dealbreakers": ["no sponsorship"], "dealbreaker_quotes": ["We are unable to sponsor visas for this role."]},
            "Data Engineer": {"score": 30, "risks": ["3+ years required"]},
        })
        good, low = score_candidates(st, profile, prefs, model)
        assert (good, low) == (2, 2)
        scored = {r.title: r for r in st.jobs("scored")}
        assert set(scored) == {"AI Engineer", "ML Engineer"}
        lows = {r.title: r.reason for r in st.jobs("low_fit")}
        assert lows["Backend Engineer"] == "no sponsorship" and lows["Data Engineer"] == "3+ years required"


def test_tracks_accept_multiple_role_families():
    from resumectl.jobs.schemas import Track

    p = Preferences(tracks=[Track.from_name(n) for n in ("AI engineer", "Software engineer", "SDR", "Growth")])
    assert p.match_track("Sales Development Representative")[0] == "SDR"
    assert p.match_track("BDR, Mid-Market")[0] == "SDR"
    assert p.match_track("Growth Marketing Associate")[0] == "Growth"
    assert p.match_track("Founding AI Engineer")[0] == "AI engineer"
    assert p.match_track("Staff Software Engineer")[0] is None
    assert p.match_track("Senior Software Engineer")[0] == "Software engineer"  # senior is scored lower, not dropped
    assert p.match_track("Junior Backend Engineer")[0] == "Software engineer"
    assert p.match_track("Water/Wastewater Engineer")[0] is None  # no bare "engineer" catch-all
    assert p.match_track("Sr. GNC Engineer (Starship)")[0] is None
    assert p.match_track("Head of Growth")[0] is None
    assert set(p.search_queries) >= {"AI engineer", "SDR", "Growth"}


def test_legacy_preferences_migrate_to_tracks():
    p = Preferences.model_validate({
        "title_include": ["engineer", "developer"], "title_exclude": ["staff", "principal"],
        "search_queries": ["AI engineer", "Sales Development Representative", "Growth"],
    })
    names = [t.name for t in p.tracks]
    assert names == ["AI engineer", "Sales Development Representative", "Growth"]
    assert p.match_track("Sales Development Representative")[0] == "Sales Development Representative"
    assert p.match_track("Staff Engineer")[0] is None


def test_itar_text_with_authorization_path_is_not_a_block():
    from resumectl.jobs.rank import sponsorship_block

    spacex = ("ITAR REQUIREMENTS: To conform to U.S. Government export regulations, applicant must be a (i) U.S. citizen or "
              "national, (ii) U.S. lawful, permanent resident, (iii) refugee under 8 U.S.C. 1157, or (iv) asylee, or be "
              "eligible to obtain the required authorizations from the U.S. Department of State.")
    assert sponsorship_block(spacex) is None
    assert sponsorship_block("Candidates must be a U.S. citizen due to contract requirements.")
    assert sponsorship_block("Great team. Python.") is None  # silence = apply


def test_early_career_priority_orders_reachable_roles_first():
    from resumectl.jobs.rank import early_career_priority

    new_grad = _posting(title="Software Engineer, New Grad 2026", description_text="0-1 years of experience")
    senior = _posting(title="Senior Software Engineer", description_text="7+ years of experience")
    plain = _posting(title="Software Engineer", description_text="3+ years of experience")
    assert early_career_priority(new_grad) > early_career_priority(plain) > early_career_priority(senior)


def test_rescore_requeues_low_fit(tmp_path):
    from resumectl.jobs.rank import rescore

    with JobStore(tmp_path / "j.db") as st:
        st.upsert_jobs([_posting(job_id="1")])
        st.set_status("greenhouse:acme:1", "low_fit", fit_score=20)
        assert rescore(st) == 1 and st.jobs("candidate")


def test_technical_staff_is_not_excluded_by_staff():
    from resumectl.jobs.schemas import Preferences, Track

    p = Preferences(tracks=[Track(name="AI engineer", titles=["ai engineer", "technical staff"], exclude_titles=["staff", "principal"])])
    assert p.match_track("Member of Technical Staff, Post-Training")[0] == "AI engineer"
    assert p.match_track("Staff AI Engineer")[0] is None
    assert p.match_track("Staff Member of Technical Staff")[0] is None  # a real "staff" outside the phrase still counts
    assert p.match_track("Principal Member of Technical Staff")[0] is None
