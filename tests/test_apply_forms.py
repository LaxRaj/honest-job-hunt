"""Form-structure parsers against recorded real payloads (Greenhouse questions API, Ashby GraphQL, Lever template)."""

import json

import httpx

from resumectl.apply.forms import apply_url_for, fetch_form, parse_ashby_form, parse_greenhouse_form, parse_lever_form
from resumectl.jobs.schemas import JobPosting

from conftest import FIXTURES

ATS = FIXTURES / "ats"


def load(n):
    return json.loads((ATS / n).read_text())


def test_greenhouse_questions():
    fields = {f.key: f for f in parse_greenhouse_form(load("greenhouse_questions.json"))}
    assert fields["resume"].kind == "file" and fields["resume"].required
    assert fields["email"].kind == "email" and fields["phone"].kind == "tel"
    sel = [f for f in fields.values() if f.kind == "select" and f.options == ["Yes", "No"]]
    assert sel and all(f.raw_type == "multi_value_single_select" for f in sel)
    assert "gender" in fields and "Decline To Self Identify" in fields["gender"].options  # EEOC compliance block
    assert not any(f.key == "resume_text" for f in fields.values())


def test_ashby_form():
    fields = {f.key: f for f in parse_ashby_form(load("ashby_form.json"))}
    assert fields["_systemfield_resume"].kind == "file" and fields["_systemfield_location"].raw_type == "Location"
    booleans = [f for f in fields.values() if f.raw_type == "Boolean"]
    assert booleans and all(f.options == ["Yes", "No"] for f in booleans)
    assert any(f.raw_type == "ValueSelect" and "decline" in " ".join(f.options).lower() for f in fields.values())  # survey form


def test_lever_template():
    data = load("lever_form.json")
    fields = parse_lever_form(data["cards"], data["eeo"])
    keys = [f.key for f in fields]
    assert keys[:3] == ["resume", "name", "email"]
    radios = [f for f in fields if f.kind == "radio"]
    assert radios and all(f.key.startswith("cards[") and f.key.endswith("]") for f in radios)
    assert any(f.kind == "select" and len(f.options) > 50 for f in fields)  # university dropdown


def test_apply_urls():
    gh = JobPosting(ats="greenhouse", company_token="acme", company_name="A", job_id="1", title="t", url="https://acme.com/jobs?gh_jid=1", apply_url="https://acme.com/jobs?gh_jid=1")
    assert apply_url_for(gh) == "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1"
    lv = JobPosting(ats="lever", company_token="x", company_name="X", job_id="9", title="t", url="https://jobs.lever.co/x/9", apply_url="https://jobs.lever.co/x/9")
    assert apply_url_for(lv).endswith("/9/apply")


def test_fetch_form_greenhouse_via_http_mock():
    payload = load("greenhouse_questions.json")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    job = JobPosting(ats="greenhouse", company_token="anthropic", company_name="A", job_id="5", title="t", url="https://x", apply_url="https://x")
    assert len(fetch_form(job, client)) > 10
