"""New sources (Recruitee, Breezy, Workable forms), company probing, outreach and the dashboard API."""

import json
import threading
import urllib.request
from pathlib import Path

import httpx
import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from resumectl.agents.demo import demo_model
from resumectl.agents.target_agent import SearchHit
from resumectl.config import Settings
from resumectl.jobs import sources
from resumectl.jobs.discover import extract_token, probe_companies, slug_candidates
from resumectl.jobs.schemas import JobPosting
from resumectl.jobs.store import JobStore, now_iso

from conftest import FIXTURES

ATS = FIXTURES / "ats"


def load(n):
    return json.loads((ATS / n).read_text())


# ---------------------------------------------------------------- sources


def test_recruitee_and_breezy_parsers():
    r = sources.parse_recruitee("channable", load("recruitee.json"))
    assert r and all(j.url.startswith("https://") and len(j.description_text) > 200 for j in r)
    b = sources.parse_breezy("seasats", load("breezy.json"))
    assert b and b[0].apply_url.endswith("/apply") and "United States" in b[0].location
    assert len(sources.breezy_description((ATS / "breezy_posting.html").read_text())) > 500


def test_new_board_urls_extract():
    assert extract_token("https://seasats.breezy.hr/p/abc") == ("breezy", "seasats")
    assert extract_token("https://channable.recruitee.com/o/role") == ("recruitee", "channable")


def test_workable_form_parse_and_honesty_rules(profile):
    from resumectl.apply.forms import parse_workable_form
    from resumectl.jobs.answers import answer_form
    from resumectl.jobs.schemas import AnswerBank

    fields = parse_workable_form(load("workable_form.json"))
    keys = {f.key: f for f in fields}
    assert keys["resume"].kind == "file" and keys["CA_10627"].options[0] == "Available immediately"
    assert keys["gdpr"].kind == "checkbox" and keys["gdpr"].required
    job = JobPosting(ats="workable", company_token="huggingface", company_name="Hugging Face", job_id="X", title="MLE",
                     url="https://x", apply_url="https://x")
    sheet = answer_form(fields, profile, AnswerBank(accept_acknowledgements=True, authorized_to_work="Yes"), job, demo_model())
    blocked = {f.key for f in sheet.blocking}
    # bot-trap, "true and your own" certification and "write it yourself" are never auto-answered
    assert {"QA_11844074", "QA_11844075", "QA_11844076"} <= blocked
    assert sheet.answers["gdpr"].value == "I accept"


# ---------------------------------------------------------------- probing


def test_slug_candidates():
    assert slug_candidates("Circuit Hub, Inc.", "https://www.circuithub.com", "circuithub") == ["circuithub", "circuit-hub"]


def test_probe_finds_boards_and_remembers_misses(tmp_path):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if "job-board/acme" in str(req.url):
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with JobStore(tmp_path / "j.db") as st:
        rep = probe_companies(st, [{"name": "Acme"}, {"name": "Nope Co"}], client=client, workers=2)
        assert rep.found == [("ashby", "acme")]
        n = len(calls)
        probe_companies(st, [{"name": "Nope Co"}], client=client, workers=1)
        assert len(calls) == n  # misses are never probed twice


# ---------------------------------------------------------------- outreach


def _row(st, status="submitted"):
    job = JobPosting(ats="ashby", company_token="acme", company_name="Acme", job_id="1", title="AI Engineer",
                     url="https://jobs.ashbyhq.com/acme/1", apply_url="https://jobs.ashbyhq.com/acme/1/application",
                     description_text="Build agents. Learn more at https://www.acme.ai/about and https://acme.ai/careers.")
    st.upsert_jobs([job])
    st.set_status(job.key, status, applied_at=now_iso(), track="AI engineer")
    return st.get(job.key)


def test_parse_linkedin_hit_requires_real_affiliation():
    from resumectl.jobs.outreach import parse_linkedin_hit

    ok = parse_linkedin_hit(SearchHit("Jane Doe - Technical Recruiter - Acme | LinkedIn", "https://www.linkedin.com/in/janedoe", ""), "Acme")
    assert ok and ok.name == "Jane Doe" and ok.kind == "recruiter"
    merged = parse_linkedin_hit(SearchHit("Sam Lee - Co-Founder @ Acme | 500 ...Other Person - Growth", "https://linkedin.com/in/samlee", ""), "Acme")
    assert merged and merged.name == "Sam Lee" and merged.kind == "founder"
    # company name inside the person's name is not an affiliation
    assert parse_linkedin_hit(SearchHit("Acme Rao - Recruiter - Globex | LinkedIn", "https://linkedin.com/in/x", ""), "Acme") is None
    assert parse_linkedin_hit(SearchHit("Jane Doe - Recruiter - Globex", "https://linkedin.com/in/y", "Recruiting for Globex"), "Acme") is None
    assert parse_linkedin_hit(SearchHit("Jane Doe - Recruiter - Acme", "https://acme.com/team", ""), "Acme") is None  # not a profile


def test_domain_and_email_guesses():
    from resumectl.jobs.outreach import domain_from_text, email_guesses

    assert domain_from_text("Apply at https://boards.greenhouse.io/x and see https://www.acme.ai/about") == "acme.ai"
    assert email_guesses("Jane Q Doe", "acme.ai") == ["jane@acme.ai", "jane.doe@acme.ai", "jdoe@acme.ai", "janed@acme.ai"]
    assert email_guesses("Jane Doe", None) == []


class FakeSearch:
    def search(self, q, max_results=10):
        if "recruiter" in q:
            return [SearchHit("Jane Doe - Technical Recruiter - Acme | LinkedIn", "https://www.linkedin.com/in/janedoe", "")]
        if "founder" in q.lower():
            return [SearchHit("Sam Lee - Co-Founder & CEO - Acme | LinkedIn", "https://www.linkedin.com/in/samlee", "")]
        return []


def test_run_outreach_stores_contacts_and_clean_drafts(tmp_path, profile, monkeypatch):
    import resumectl.jobs.outreach as o

    monkeypatch.setattr(o, "SEARCH_GAP_S", 0)
    with JobStore(tmp_path / "j.db") as st:
        _row(st)
        rep = o.run_outreach(st, profile, demo_model(), adapter=FakeSearch(), limit=5)
        assert rep.contacts == 2 and rep.drafts == 2
        rows = st.outreach_rows()
        assert {r["name"] for r in rows} == {"Jane Doe", "Sam Lee"}
        for r in rows:
            assert r["status"] == "drafted" and "AI Engineer" in r["email_body"] and len(r["linkedin_note"]) <= 300
            assert json.loads(r["email_guesses"])[0].endswith("@acme.ai")
        assert o.run_outreach(st, profile, demo_model(), adapter=FakeSearch()).jobs == 0  # not searched twice


def test_sloppy_draft_is_rewritten_or_dropped(tmp_path, profile, monkeypatch):
    import resumectl.jobs.outreach as o

    monkeypatch.setattr(o, "SEARCH_GAP_S", 0)

    def fn(messages, info):
        tool = info.output_tools[0]
        return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args={
            "subject": "Hi", "email_body": "I am passionate and spearheaded synergy!", "linkedin_note": "x"})])

    with JobStore(tmp_path / "j.db") as st:
        _row(st)
        rep = o.run_outreach(st, profile, FunctionModel(fn), adapter=FakeSearch(), limit=5)
        assert rep.contacts == 2 and rep.drafts == 0  # never stores slop


# ---------------------------------------------------------------- dashboard


@pytest.fixture
def dash(tmp_path):
    from resumectl.dashboard.server import make_server

    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    build = settings.applications_dir / "acme_ai-engineer_1"
    (build / "apply").mkdir(parents=True)
    (build / "resume.pdf").write_bytes(b"%PDF-1.4")
    (build / "apply" / "after_submit.png").write_bytes(b"png")
    (tmp_path / "data" / "secret.txt").write_text("nope")
    with JobStore(settings.jobs_db) as st:
        _row(st, "submitted")
        st.set_status("ashby:acme:1", "submitted", build_dir=str(build), applied_at=now_iso())
        st.upsert_jobs([JobPosting(ats="ashby", company_token="beta", company_name="Beta", job_id="2", title="SDR",
                                   url="https://x/2", apply_url="https://x/2")])
        st.set_status("ashby:beta:2", "needs_manual", "unanswered required question(s): Why this team?; Do you use Notion daily?")
    srv = make_server(settings, 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", settings
    srv.shutdown()


def _get(url):
    with urllib.request.urlopen(url) as r:
        return r.status, r.read()


def test_dashboard_api(dash):
    base, settings = dash
    code, html = _get(base + "/")
    assert code == 200 and b"flight deck" in html
    s = json.loads(_get(base + "/api/summary")[1])
    assert s["counts"]["submitted"] == 1 and s["applied_companies"] == 1 and s["counts"]["needs_manual"] == 1
    assert {b["question"] for b in s["blockers"]} == {"Why this team?", "Do you use Notion daily?"}
    jobs = json.loads(_get(base + "/api/jobs?status=submitted")[1])
    assert jobs[0]["files"]["resume"].startswith("/files/") and "after" in jobs[0]["files"]
    assert _get(base + jobs[0]["files"]["resume"])[1] == b"%PDF-1.4"


def test_dashboard_blocks_traversal_and_cross_site_posts(dash):
    base, _ = dash
    for bad in ("/files/..%2F..%2Fdata%2Fsecret.txt", "/files/../data/secret.txt"):
        with pytest.raises(urllib.error.HTTPError) as e:
            _get(base + bad)
        assert e.value.code == 404
    req = urllib.request.Request(base + "/api/jobs/ashby%3Abeta%3A2/status", data=b'{"status":"skipped"}', method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403
    req.add_header("X-Resumectl", "1")
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read())["status"] == "skipped"


# ---------------------------------------------------------------- needs-you actions


def _post(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Resumectl": "1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def _seed_questions(settings):
    from resumectl.storage import dump_yaml

    (settings.data_dir / "unanswered_questions.yaml").write_text(dump_yaml({
        "why this team": {"label": "Why this team?", "options": [], "seen_at": ["Beta"]},
        "do you use notion daily": {"label": "Do you use Notion daily?", "options": ["Yes", "No"], "seen_at": ["Beta"]},
        "references": {"label": "Please upload a file containing 2-3 references", "options": [], "kind": "file", "seen_at": ["Gamma"]},
    }))


def test_answering_all_blockers_requeues_the_job(dash):
    from resumectl.jobs.schemas import AnswerBank
    from resumectl.storage import load_model_yaml

    base, settings = dash
    _seed_questions(settings)
    qs = {q["id"]: q for q in json.loads(_get(base + "/api/questions")[1])}
    assert qs["why this team"]["jobs"] == 1 and qs["do you use notion daily"]["options"] == ["Yes", "No"]
    assert qs["__references__"]["upload"] and qs["__references__"]["jobs"] == 0 and "references" not in qs

    with pytest.raises(urllib.error.HTTPError):  # match phrase must come from the question
        _post(base, "/api/questions/answer", {"id": "why this team", "answer": "x", "pattern": "something else entirely"})
    assert _post(base, "/api/questions/answer", {"id": "why this team", "answer": "Open to the posted range"})["requeued"] == 0
    assert _post(base, "/api/questions/answer", {"id": "do you use notion daily", "answer": "Yes"})["requeued"] == 1
    with JobStore(settings.jobs_db) as st:
        assert st.get("ashby:beta:2").status == "scored"
    bank = load_model_yaml(settings.answers_path, AnswerBank)
    assert {(f.question_pattern, f.answer) for f in bank.facts} == {("Why this team", "Open to the posted range"), ("Do you use Notion daily", "Yes")}
    assert set(q["id"] for q in json.loads(_get(base + "/api/questions")[1])) == {"__references__"}


def test_not_for_me_skips_blocked_jobs(dash):
    base, settings = dash
    _seed_questions(settings)
    assert _post(base, "/api/questions/skip", {"id": "do you use notion daily"}) == {"skipped": 1}
    with JobStore(settings.jobs_db) as st:
        assert st.get("ashby:beta:2").status == "skipped"


def test_open_prefilled_spawns_cli(dash, monkeypatch):
    from resumectl.dashboard import actions

    base, _ = dash
    calls = []
    monkeypatch.setattr(actions.subprocess, "Popen", lambda args, **kw: calls.append(args))
    assert _post(base, "/api/jobs/ashby%3Abeta%3A2/open", {}) == {"ok": True}
    assert calls and calls[0][-3:] == ["apply", "open", "ashby:beta:2"]
    with pytest.raises(urllib.error.HTTPError):
        _post(base, "/api/jobs/nope/open", {})


def test_references_upload_answers_upload_questions(dash, profile):
    from resumectl.jobs.answers import answer_form
    from resumectl.jobs.schemas import AnswerBank, FormField
    from resumectl.storage import load_model_yaml

    base, settings = dash
    _seed_questions(settings)
    with JobStore(settings.jobs_db) as st:
        st.set_status("ashby:beta:2", "needs_manual", "unanswered required question(s): Please upload a file containing 2-3 references")
    req = urllib.request.Request(base + "/api/files/references?name=refs.pdf", data=b"%PDF refs", method="POST",
                                 headers={"X-Resumectl": "1"})
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read()) == {"requeued": 1, "cleared": 1}
    bank = load_model_yaml(settings.answers_path, AnswerBank)
    assert Path(bank.references_file).read_bytes() == b"%PDF refs"
    bad = urllib.request.Request(base + "/api/files/references?name=x.exe", data=b"x", method="POST", headers={"X-Resumectl": "1"})
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(bad)
    job = JobPosting(ats="ashby", company_token="a", company_name="A", job_id="1", title="t", url="u", apply_url="u")
    f = FormField(key="refs", label="Please upload 2-3 professional references", kind="file", required=True)
    sheet = answer_form([f], profile, bank, job, None)
    assert sheet.can_submit and sheet.answers["refs"].value == bank.references_file
