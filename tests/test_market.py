"""Market profile: extract → aggregate → gaps (honest) → unlocks → base resume / dashboard."""

import json
import threading
import urllib.request

from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from resumectl.jobs import market
from resumectl.jobs.schemas import JobPosting, JobRequirements, MarketProfile, SignalCluster, SkillReq, SkillStat
from resumectl.jobs.store import JobStore

TRACK = "AI engineer"


def seed(st, n=10):
    jobs = []
    for i in range(n):
        desc = (f"Role {i}. You will build LLM agents. Requirements: Python, {'k8s' if i % 2 else 'Kubernetes'}"
                f"{', Rust' if i < 3 else ''}. Nice to have: Terraform. " + "We ship fast. " * 30)
        jobs.append(JobPosting(ats="ashby", company_token=f"c{i}", company_name=f"Co{i}", job_id=str(i), title=f"AI Engineer {i}",
                               url=f"https://x/{i}", apply_url=f"https://x/{i}", description_text=desc))
    st.upsert_jobs(jobs)
    for j in jobs:
        st.set_status(j.key, "candidate", track=TRACK, priority=50)
    return st.track_sample(TRACK, None)


def extractor(calls):
    """Reads the skills straight out of the seeded text (k8s on odd jobs, Kubernetes on even ones)."""
    def fn(messages, info):
        text = messages[-1].parts[-1].content
        calls.append(1)
        skills = [SkillReq(name="Python"), SkillReq(name="k8s" if "k8s" in text else "Kubernetes"), SkillReq(name="Terraform", must=False)]
        if "Rust" in text:
            skills.append(SkillReq(name="Rust"))
        req = JobRequirements(skills=skills, min_years=1, proof_signals=["shipped LLM agents to production"], responsibilities=["build agents"])
        return ModelResponse(parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=req.model_dump())])
    return FunctionModel(fn)


def test_extract_is_cached_and_aggregate_merges_aliases(tmp_path):
    calls = []
    with JobStore(tmp_path / "j.db") as st:
        rows = seed(st)
        rep = market.extract_requirements(st, rows, extractor(calls), workers=3)
        assert rep.extracted == 10 and len(calls) == 10
        rep = market.extract_requirements(st, rows, extractor(calls))
        assert rep.cached == 10 and len(calls) == 10  # never paid twice
        agg = market.aggregate(rows, market.load_reqs(st, rows))
    assert agg.n == 10
    assert agg.skills["Kubernetes"] == 10 and agg.must["Kubernetes"] == 10  # k8s + Kubernetes are one skill
    assert agg.skills["Terraform"] == 10 and agg.must["Terraform"] == 0
    assert agg.skills["Rust"] == 3
    assert agg.years == {"0-1": 10}


def test_canonical_names():
    assert market.canonical("K8s") == "Kubernetes"
    assert market.canonical("experience with Golang") == "Go"
    assert market.canonical("Large Language Models") == "LLMs"
    assert market.canonical("cold calling skills") == "Cold calling"


def triage_model(status_by_name):
    def fn(messages, info):
        name = info.output_tools[0].name
        text = messages[-1].parts[-1].content
        if "<skills>" in text:
            names = json.loads(text.split("<skills>")[1].split("</skills>")[0])
            args = {"items": [{"name": n, "status": status_by_name.get(n, "missing"), "why": "stub"} for n in names]}
        elif "<gaps>" in text:
            args = {"projects": [{"gap": "Rust", "project": "Port the evalkit scorer to Rust", "builds_on": "evalkit", "hours": 20,
                                  "resume_line_once_done": "Rewrote the evalkit scorer in Rust", "why_it_convinces": "shows systems work"}]}
        else:
            args = {"proof_signals": [{"text": "Shipped LLM agents to production", "members": [0]}],
                    "responsibilities": [{"text": "Build agents", "members": [0]}]}
        return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
    return FunctionModel(fn)


def test_analyze_evidence_is_literal_and_gaps_ranked(tmp_path, profile):
    with JobStore(tmp_path / "j.db") as st:
        rows = seed(st)
        market.extract_requirements(st, rows, extractor([]))
        reqs = market.load_reqs(st, rows)
    mp = market.analyze(profile, TRACK, rows, reqs, triage_model({"Kubernetes": "ask"}))
    by = {s.name: s for s in mp.skills}
    assert by["Python"].status == "evidenced" and "skills" in by["Python"].evidence
    assert by["Terraform"].status == "evidenced"  # literally in the profile's skills
    assert by["Kubernetes"].status == "ask"        # the model may only say ask/missing
    assert by["Rust"].status == "missing"
    # Kubernetes is a must-have everywhere and the only gap in 7 jobs (+ Rust in 3 → still ≤1 other) → unlocks 10
    assert by["Kubernetes"].jobs_unlocked == 10 and by["Rust"].jobs_unlocked == 3
    assert mp.near_full_matches == 7
    assert mp.proof_signals[0].share == 1.0 and mp.projects[0].gap == "Rust"


def test_declined_skills_are_not_asked_again(tmp_path, profile):
    with JobStore(tmp_path / "j.db") as st:
        rows = seed(st)
        market.extract_requirements(st, rows, extractor([]))
        reqs = market.load_reqs(st, rows)
    mp = market.analyze(profile, TRACK, rows, reqs, triage_model({"Kubernetes": "ask"}), declined={"kubernetes"})
    assert {s.name: s for s in mp.skills}["Kubernetes"].status == "missing"
    market.add_declined(tmp_path, "Kubernetes")
    assert market.load_declined(tmp_path) == {"kubernetes"}


def test_ask_answers_go_in_verbatim(profile):
    mp = MarketProfile(track=TRACK, jobs_analyzed=1, generated_at="now",
                       skills=[SkillStat(name="Kubernetes", share=0.5, status="ask"), SkillStat(name="Python", share=0.9, status="evidenced")])
    assert market.ask_items([mp], set(), profile) == [("Kubernetes", [TRACK])]
    e = market.record_used(profile, "acme-checkout-2025", "Kubernetes", "Deployed the checkout service on EKS with Helm.")
    assert e.technical_mechanisms[-1] == "Kubernetes: Deployed the checkout service on EKS with Helm."
    assert market.ask_items([mp], set(), profile) == []  # now literally evidenced
    new = market.record_new_project(profile, "Homelab", "Rust", "Wrote a CLI log parser.")
    assert new.entry_type == "project" and profile.brag(new.id) is new


def test_rubric_only_uses_evidenced_skills():
    mp = MarketProfile(track=TRACK, jobs_analyzed=5, generated_at="now",
                       skills=[SkillStat(name="Python", share=0.9, status="evidenced"), SkillStat(name="Rust", share=0.5, status="missing"),
                               SkillStat(name="Kubernetes", share=0.5, status="ask")],
                       proof_signals=[SignalCluster(text="Shipped agents", share=0.6)])
    r = market.rubric_from_market(mp)
    assert r.must_have_keywords == ["Python"] and r.top_5_percent_signals == ["Shipped agents"]


def test_base_build_prefers_market_resume(tmp_path):
    from resumectl.jobs.pipeline import base_build_for

    d = market.market_build_dir(tmp_path, TRACK)
    d.mkdir(parents=True)
    (d / "resume.pdf").write_bytes(b"%PDF")
    with JobStore(tmp_path / "j.db") as st:
        assert base_build_for(st, TRACK, tmp_path) == d
        assert base_build_for(st, "SDR", tmp_path) is None


def test_market_api(tmp_path):
    from resumectl.config import Settings
    from resumectl.dashboard.server import make_server

    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    market.save_market(settings.data_dir, MarketProfile(track=TRACK, jobs_analyzed=3, generated_at="now",
                                                        skills=[SkillStat(name="Python", share=1.0, status="evidenced")]))
    srv = make_server(settings, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        lst = json.loads(urllib.request.urlopen(base + "/api/market").read())
        assert lst[0]["track"] == TRACK and lst[0]["slug"] == market.track_slug(TRACK)
        one = json.loads(urllib.request.urlopen(base + f"/api/market/{lst[0]['slug']}").read())
        assert one["skills"][0]["name"] == "Python"
    finally:
        srv.shutdown()
