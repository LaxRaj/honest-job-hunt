"""ScaleDown steps, all offline: a fake transport stands in for api.scaledown.ai."""

import json

import pytest

from resumectl.agents import scaledown as sd
from resumectl.jobs.schemas import AnswerBank, FormField, JobPosting, Preferences


class Fake:
    """Records requests; `route(path, body)` returns (status, data)."""

    def __init__(self, route):
        self.route, self.calls = route, []

    def __call__(self, path, body):
        self.calls.append((path, body))
        return self.route(path, body)


@pytest.fixture
def fake():
    holder = {}

    def install(route):
        f = Fake(route)
        sd.set_transport(f)
        holder["f"] = f
        return f

    yield install
    sd.set_transport(None)


def chat(content: dict):
    return 200, {"choices": [{"message": {"content": json.dumps(content)}}], "input_tokens": 100}


def test_request_shapes_and_parsing(fake):
    def route(path, body):
        if path == "/classify":
            if "chunks" in body:
                return 200, {"results": [{"id": c["id"], "top_label": "a", "scores": {"a": 0.9, "b": 0.1}} for c in body["chunks"]]}
            return 200, {"top_label": "b", "scores": {"a": 0.2, "b": 0.8}}
        return chat({"entities": [{"type": "x", "text": "Go"}], "structured_result": {"skills": ["Python", "SQL"]}})

    f = fake(route)
    labels = [{"name": "a", "rubric": "A?"}, {"name": "b", "rubric": "B?"}]
    assert sd.classify("t", labels).top == "b"
    res = sd.classify_many([f"t{i}" for i in range(120)], labels)
    assert len(res) == 120 and all(r.top == "a" for r in res)
    chunk_calls = [b for p, b in f.calls if p == "/classify" and "chunks" in b]
    assert [len(b["chunks"]) for b in chunk_calls] == [50, 50, 20]            # <=50 per request
    assert all(b["reasoning"] is False for p, b in f.calls if p == "/classify")  # never pay for unused reasoning
    out = sd.extract("some text " * 20, {"skills": {"type": "array", "items": {"type": "string"}}})
    assert out == {"x": ["Go"], "skills": ["Python", "SQL"]}
    body = f.calls[-1][1]
    assert body["model"] == "extract-1" and body["response_format"]["type"] == "json_schema"


def test_retries_transient_errors_then_raises(fake, monkeypatch):
    monkeypatch.setattr(sd.time, "sleep", lambda s: None)
    seq = iter([(503, "busy"), (200, {"top_label": "a", "scores": {"a": 1.0}})])
    fake(lambda p, b: next(seq))
    assert sd.classify("t", [{"name": "a", "rubric": "A?"}]).top == "a"
    fake(lambda p, b: (422, {"detail": "bad"}))
    with pytest.raises(sd.ScaleDownError):
        sd.classify("t", [{"name": "a", "rubric": "A?"}])
    with pytest.raises(sd.ScaleDownError):
        sd.classify("t", [{"name": str(i), "rubric": "?"} for i in range(21)])  # >20 labels refused locally


def test_empty_extract_is_retried(fake):
    answers = iter([{"structured_result": {"s": []}}, {"structured_result": {"s": []}}, {"structured_result": {"s": ["Rust"]}}])
    f = fake(lambda p, b: chat(next(answers)))
    assert sd.extract("x" * 200, {"s": {"type": "array"}})["s"] == ["Rust"]
    assert len(f.calls) == 3


JD = """Acme builds payment software for hospitals.

Responsibilities
Build backend services in Python and SQL
Own our AWS deployment

Requirements
3+ years of experience with Python
Bachelor's degree in Computer Science
Shipped a production service used by customers

Nice to have
Experience with Kubernetes

We are an equal opportunity employer and do not discriminate on the basis of race."""


def test_requirements_pipeline_merges_narrow_calls(fake):
    from resumectl.jobs.sd_requirements import requirements_sd, split_lines

    lines = split_lines(JD)
    assert not any("equal opportunity" in l.text for l in lines)                    # boilerplate dropped locally
    assert next(l for l in lines if "Kubernetes" in l.text).heading == "Nice to have"

    def route(path, body):
        if path == "/classify" and "chunks" in body:
            if body["labels"][0]["name"] == "done_before":
                return 200, {"results": [{"id": c["id"], "top_label": "done_before" if "Shipped" in c["text"] else "skill_or_trait",
                                          "scores": {"done_before": 0.9 if "Shipped" in c["text"] else 0.1}} for c in body["chunks"]]}
            def tag(t):
                return ("preferred" if "Kubernetes" in t else "requirement" if "years" in t or "degree" in t or "Shipped" in t
                        else "responsibility" if "Build" in t or "Own" in t else "about_company")
            return 200, {"results": [{"id": c["id"], "top_label": tag(c["text"]), "scores": {tag(c["text"]): 0.9}} for c in body["chunks"]]}
        if path == "/classify":
            return 200, {"top_label": "fintech", "scores": {"fintech": 0.8, "healthcare": 0.7, "legal": 0.1}}
        if path == "/v1/scaledown":
            return 200, {"answers": {"degree": {"type": "choice", "choice": "bachelor", "confidence": 0.9}}}
        if body["model"].startswith("summarize"):
            return chat({"summary": "Build backend services\nOwn AWS deployment"})
        prop = next(iter(body["response_format"]["json_schema"]["schema"]["properties"]))
        text = body["messages"][-1]["content"]
        if prop == "technical skill":
            return chat({"structured_result": {prop: [w for w in ("Python", "SQL", "AWS", "Kubernetes") if w in text]}})
        if prop == "years of experience":
            return chat({"entities": [{"type": prop, "text": "3+ years"}], "structured_result": None})
        return chat({"structured_result": {prop: []}})

    fake(route)
    r = requirements_sd("Backend Engineer", "Acme", JD, workers=2)
    must = {s.name for s in r.skills if s.must}
    nice = {s.name for s in r.skills if not s.must}
    assert must == {"Python", "SQL", "AWS"} and nice == {"Kubernetes"}
    assert r.min_years == 3 and r.degree == "bachelor"
    assert r.domains == ["fintech", "healthcare"]
    assert r.responsibilities == ["Build backend services", "Own AWS deployment"]
    assert r.proof_signals  # from the "Shipped ..." line


def test_requirements_pipeline_all_empty_falls_back(fake):
    from resumectl.jobs.sd_requirements import requirements_sd

    def route(path, body):
        if path == "/classify" and "chunks" in body:
            return 200, {"results": [{"id": c["id"], "top_label": "requirement", "scores": {"requirement": 0.9}} for c in body["chunks"]]}
        if path == "/classify":
            return 200, {"top_label": "legal", "scores": {"legal": 0.1}}
        if path == "/v1/scaledown":
            return 200, {"answers": {}}
        if body["model"].startswith("summarize"):
            return chat({"summary": ""})
        prop = next(iter(body["response_format"]["json_schema"]["schema"]["properties"]))
        return chat({"structured_result": {prop: []}})

    fake(route)
    with pytest.raises(sd.ScaleDownError):
        requirements_sd("Engineer", "Acme", JD * 4, workers=2)   # never records "no skills" for a real posting


def _job(desc):
    return JobPosting(ats="ashby", company_token="a", company_name="Acme", job_id="1", title="Engineer",
                      url="https://x", apply_url="https://x", description_text=desc)


def test_gate_blocks_only_with_a_real_quote(fake):
    from resumectl.jobs.sd_gate import prescreen

    desc = "Great role. We are unable to sponsor visas for this position. Python required."

    def route(quote, sentence_p=0.95):
        def r(path, body):
            if path == "/classify":
                top = "no_sponsorship" if sentence_p >= 0.8 else "other"
                return 200, {"results": [{"id": c["id"], "top_label": top if "sponsor" in c["text"] else "other",
                                          "scores": {top: max(sentence_p, 1 - sentence_p), "other": 0.9}} for c in body["chunks"]]}
            if path == "/v1/scaledown":
                return 200, {"answers": {"no_sponsorship": {"noul": 0.95}, "citizens_only": {"noul": 0.1},
                                         "clearance": {"noul": 0.02}, "seniority": {"choice": "mid", "confidence": 0.8},
                                         "work_mode": {"choice": "remote", "confidence": 0.5}}}
            return chat({"entities": [{"type": "no_sponsorship", "text": quote}], "structured_result": None})
        return r

    prefs = Preferences(needs_sponsorship=True)
    fake(route("We are unable to sponsor visas for this position."))
    g = prescreen(_job(desc), prefs)
    assert g.skip_reason and "unable to sponsor" in g.quotes[0] and g.seniority == "mid" and g.work_mode is None

    fake(route("x", sentence_p=0.3))                                # the posting scores high but no sentence says it
    g = prescreen(_job(desc), prefs)
    assert not g.skip_reason and not g.blocks and "no quote found" in g.hint()

    fake(route("We are unable to sponsor visas for this position."))
    assert not prescreen(_job(desc), Preferences(needs_sponsorship=False)).skip_reason   # doesn't apply to you

    fake(route("We are unable to sponsor visas for this position.", sentence_p=0.3))    # the sentence check says no
    assert not prescreen(_job(desc), prefs).skip_reason


def test_score_candidates_skips_haiku_on_verified_gate(fake, tmp_path, profile):
    from pydantic_ai.models.test import TestModel

    from resumectl.jobs.rank import score_candidates
    from resumectl.jobs.store import JobStore

    def route(path, body):
        if path == "/classify":
            return 200, {"results": [{"id": c["id"], "top_label": "no_sponsorship", "scores": {"no_sponsorship": 0.97}}
                                     for c in body["chunks"]]}
        if path == "/v1/scaledown":
            return 200, {"answers": {"no_sponsorship": {"noul": 0.97}}}
        return chat({"entities": [{"type": "no_sponsorship", "text": "We cannot sponsor work visas now or in the future."}]})

    fake(route)
    with JobStore(tmp_path / "j.db") as st:
        j = _job("Backend role. We cannot sponsor work visas now or in the future. Python.")
        st.upsert_jobs([j])
        st.set_status(j.key, "candidate")
        good, low = score_candidates(st, profile, Preferences(needs_sponsorship=True), TestModel(), gate=True)
        row = st.get(j.key)
    assert (good, low) == (0, 1) and row.status == "low_fit" and "cannot sponsor" in (row.reason or "")


def test_form_topic_routing_answers_only_from_your_rule(fake):
    from resumectl.jobs import answers, sd_forms

    bank = AnswerBank(over_18="Yes", needs_sponsorship="Yes")

    def route(path, body):
        if path == "/v1/scaledown":
            return 200, {"answers": {"same": {"noul": 0.95}}}
        names = [l["name"] for l in body["labels"]]
        if "over_18" in names:
            return 200, {"top_label": "over_18", "scores": {"over_18": 0.93}}
        return 200, {"top_label": "none", "scores": {"none": 0.9}}

    fake(route)
    f = FormField(key="q1", label="Can you confirm you're an adult by law?", kind="radio", required=True, options=["Yes", "No"])
    assert sd_forms.route_topic(f) == "over_18"
    sheet = answers.AnswerSheet()
    pending = [f]
    answers.set_scaledown_steps(Preferences().scaledown.model_copy(update={"form_topics": True}))
    try:
        answers._route_topics(pending, bank, None, _job("x"), sheet)
    finally:
        answers.set_scaledown_steps(None)
    assert sheet.answers["q1"].value == "Yes" and "ScaleDown" in sheet.answers["q1"].note and not pending

    fake(lambda p, b: (200, {"top_label": "over_18", "scores": {"over_18": 0.6}}))   # not sure enough: untouched
    assert sd_forms.route_topic(f) is None

    def unconfirmed(path, body):
        if path == "/v1/scaledown":
            return 200, {"answers": {"same": {"noul": 0.5}}}      # the narrow confirm call disagrees
        return route(path, body)
    fake(unconfirmed)
    assert sd_forms.route_topic(f) is None
    fake(route)
    exp = FormField(key="q2", label="Have you helped customers implement a SaaS platform?", kind="radio", options=["Yes", "No"])
    assert sd_forms.route_topic(exp) is None                      # an experience question never goes to a rule


def test_fact_match_requires_same_details(fake):
    from resumectl.jobs import sd_forms

    known = ["Are you willing to work from our New York office 3 days a week?", "What is your favorite color?"]
    fake(lambda p, b: (200, {"top_label": "q0", "scores": {"q0": 0.95}}))
    same = FormField(key="a", label="Can you be in our New York office three days a week?", kind="text")
    other = FormField(key="b", label="Are you willing to work from our Boston office 3 days a week?", kind="text")
    assert sd_forms.match_fact(other, known) == (None, "different")   # another city: never reuse the answer
    fake(lambda p, b: (200, {"top_label": "q0", "scores": {"q0": 0.6}}))
    assert sd_forms.match_fact(same, known) == (None, "unsure")       # Haiku decides those
    assert sd_forms.differing("work from our New York office 3 days", "work from our New York office 3 days") == []


def test_gap_triage_sd_only_ask_or_missing(fake):
    from resumectl.jobs.market import triage_sd

    def route(path, body):
        return 200, {"answers": {k: {"noul": 0.8 if i % 2 == 0 else 0.2} for i, k in enumerate(body["questions"])}}

    f = fake(route)
    out = triage_sd("Built RAG pipelines in Python", [f"skill{i}" for i in range(13)])
    assert len(f.calls) == 2                                    # 10 questions per Decisions request
    assert out["skill0"][0] == "ask" and out["skill1"][0] == "missing"
    assert {s for s, _ in out.values()} <= {"ask", "missing"}   # never "evidenced"


def test_ingest_refine_keeps_only_verbatim_values(fake):
    from resumectl.ingest import refine_with_scaledown
    from resumectl.schemas import ContactInfo, IngestResult

    text = "Jane Doe\njane@x.dev | Austin, TX\nUniversity of Texas — BS Computer Science, 2023"

    def route(path, body):
        props = body["response_format"]["json_schema"]["schema"]["properties"]
        if "education" in props:
            return chat({"structured_result": {"education": [{"institution": "University of Texas", "degree": "BS",
                                                                "field_of_study": "Computer Science", "end_date": "2023",
                                                                "gpa": "4.0"}]}})
        return chat({"entities": [{"type": "email", "text": "jane@x.dev"}, {"type": "phone", "text": "555-0100"}]})

    fake(route)
    r = refine_with_scaledown(IngestResult(contact=ContactInfo(name="Jane Doe", phone="+1 512 555 0199")), text)
    assert r.contact.email == "jane@x.dev"
    assert r.contact.phone == "+1 512 555 0199"     # "555-0100" isn't in the document: Claude's value stays
    ed = r.education[0]
    assert ed.institution == "University of Texas" and ed.end_date == "2023" and ed.gpa is None   # invented GPA dropped


def test_scaledown_usage_is_metered(fake, tmp_path):
    from resumectl.agents import llm
    from resumectl.jobs import costs

    log = tmp_path / "usage.jsonl"
    llm.set_usage_log(log)
    try:
        fake(lambda p, b: (200, {"top_label": "a", "scores": {"a": 1.0}, "input_tokens": 1000}))
        with llm.usage_job("job-1"):
            sd.classify("t", [{"name": "a", "rubric": "A?"}], purpose="forms: topic")
    finally:
        llm.set_usage_log(None)
    e = json.loads(log.read_text().splitlines()[0])
    assert e["model"] == "scaledown:classify" and e["job"] == "job-1" and e["input"] == 1000
    assert abs(costs.cost_of(e) - 1000 * 0.05 / 1e6) < 1e-12


# ------------------------------------------------------------------ ScaleDown-only mode (no Claude at all)

def _sd_only_route(level=3.0, block=False):
    def route(path, body):
        if path == "/v1/scaledown":
            qs = body["questions"]
            if "fit" in qs:
                return 200, {"answers": {"fit": {"type": "score", "score": level}}}
            return 200, {"answers": {"no_sponsorship": {"noul": 0.9 if block else 0.05}, "citizens_only": {"noul": 0.02},
                                     "clearance": {"noul": 0.01}, "seniority": {"choice": "entry", "confidence": 0.9}}}
        if path == "/classify" and "chunks" in body:
            return 200, {"results": [{"id": c["id"], "top_label": "no_sponsorship" if block else "other",
                                      "scores": {"no_sponsorship": 0.95 if block else 0.0, "other": 0.9}} for c in body["chunks"]]}
        raise AssertionError(f"unexpected call {path}")
    return route


def test_fit_sd_maps_judge_to_score_and_blocks(fake, profile):
    from resumectl.jobs.schemas import JobRequirements, SkillReq
    from resumectl.jobs.sd_fit import JUDGE_A, JUDGE_B, fit_sd
    from resumectl.jobs.sd_gate import Gate

    fake(_sd_only_route(level=2.0))
    req = JobRequirements(skills=[SkillReq(name="Python", must=True), SkillReq(name="Haskell", must=True)], min_years=5)
    f = fit_sd(profile, "Software Engineer", req, company="Acme")
    assert f.score == round(JUDGE_A + JUDGE_B * 2.0)
    assert any("Haskell" in r for r in f.risks) and any("5+ years" in r for r in f.risks)
    g = Gate(blocks=["states it will not sponsor visas"], quotes=["We cannot sponsor visas."], skip_reason="x")
    assert fit_sd(profile, "Software Engineer", req, g, company="Acme").score == 0


def test_score_candidates_scaledown_only_never_calls_claude(fake, tmp_path, profile):
    from resumectl.jobs.rank import score_candidates
    from resumectl.jobs.schemas import JobRequirements, SkillReq
    from resumectl.jobs.store import JobStore

    fake(_sd_only_route(level=3.0))
    with JobStore(tmp_path / "j.db") as st:
        j = _job("Backend role using Python. " * 20)
        st.upsert_jobs([j]); st.set_status(j.key, "candidate")
        st.save_requirements(j.key, JobRequirements(skills=[SkillReq(name="Python", must=True)]).model_dump_json())
        good, low = score_candidates(st, profile, Preferences(needs_sponsorship=True, min_fit=40), None, engine="scaledown")
        row = st.get(j.key)
    assert (good, low) == (1, 0) and row.status == "scored" and row.fit_score >= 40   # model=None: no Claude anywhere


def test_prepare_job_without_claude_needs_a_base_resume(tmp_path, profile, monkeypatch):
    from resumectl.jobs import pipeline
    from resumectl.jobs.schemas import AnswerBank
    from resumectl.jobs.store import JobStore

    monkeypatch.setattr(pipeline, "precheck", lambda *a, **k: None)
    with JobStore(tmp_path / "j.db") as st:
        j = JobPosting(ats="greenhouse", company_token="a", company_name="Acme", job_id="1", title="Engineer",
                       url="https://x", apply_url="https://x", description_text="x")
        st.upsert_jobs([j]); st.set_status(j.key, "scored", fit_score=70, track="AI engineer")
        row = st.get(j.key)

        class S:
            data_dir = tmp_path
            applications_dir = tmp_path / "apps"

        p = pipeline.prepare_job(row, profile, AnswerBank(), None, S(), 4)
    assert p.kind == "unsupported" and "base resume" in p.reason    # never writes a resume without Claude


def test_outreach_template_copies_a_real_fact(profile):
    from resumectl.jobs.outreach import Contact, draft_message
    from resumectl.jobs.store import JobRow

    job = JobRow(key="k", ats="ashby", company_token="a", company_name="Acme", job_id="1", title="AI Engineer", url="u",
                 apply_url="u", location="", remote=False, description="We use Python and React.",
                 posted_at=None, salary=None, status="submitted", reason=None, fit_score=60, fit_json=None,
                 build_dir=None, applied_at=None, first_seen="now")
    c = Contact(name="Sam Lee", title="Recruiter", linkedin_url="https://linkedin.com/in/x", kind="recruiter", source="q")
    d = draft_message(profile, job, c, None)
    assert d.email_body.startswith("Hi Sam,") and "I just applied for the AI Engineer role at Acme" in d.email_body
    facts = [x for b in profile.brags for x in (b.metrics_and_proxies + b.technical_mechanisms)]
    assert any(f.rstrip(".") in d.email_body for f in facts)          # the specific line is verbatim from the Brag Bank
    assert len(d.linkedin_note) < 280 and len(d.subject) < 60


def test_market_themes_and_projects_without_claude(fake):
    from resumectl.jobs.market import project_templates, themes_sd
    from resumectl.jobs.schemas import SkillStat

    fake(lambda p, b: chat({"summary": "Shipped LLM features to production users"}))
    items = {"shipped LLM features to production": {"a", "b"}, "shipped LLM products to production users": {"c"},
             "owned a data pipeline": {"d"}}
    t = themes_sd(items, 4, 5)
    assert t[0].text == "Shipped LLM features to production users" and t[0].share == 0.75
    assert any(x.text == "owned a data pipeline" for x in t)        # a single phrase keeps its own words, no call
    p = project_templates("AI engineer", [SkillStat(name="Kubernetes", share=0.5, must_share=0.3, jobs_unlocked=4)])
    assert "Kubernetes" in p[0].project and "30%" in p[0].why_it_convinces and "<what it does>" in p[0].resume_line_once_done
