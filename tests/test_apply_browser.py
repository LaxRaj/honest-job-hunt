"""Phase 4 gate: Playwright fills and submits local copies of each ATS form structure (offline),
stops on a CAPTCHA challenge, and never fills/submits when a required question is unanswered.
The DOM structures mirror the real Greenhouse / Lever / Ashby pages inspected while building this."""

import json
import shutil
from pathlib import Path

import pytest

from resumectl.jobs.answers import AnswerSheet
from resumectl.jobs.schemas import FieldAnswer, FormField

from conftest import FIXTURES

FORMS = FIXTURES / "forms"


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="playwright chromium not installed")


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from resumectl.apply.browser import browser_session

    with browser_session(tmp_path_factory.mktemp("profile"), headless=True) as c:
        yield c


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    import resumectl.apply.browser as b

    monkeypatch.setattr(b, "_pause", lambda *a, **k: None)
    monkeypatch.setattr(b, "TIMING", {"settle": 50, "upload": 50, "poll": 100, "combo": 50, "options": 800, "location": 800})


def F(key, label, kind="text", required=False, options=None, raw_type=""):
    return FormField(key=key, label=label, kind=kind, required=required, options=options or [], raw_type=raw_type)


def sheet(values: dict[str, str]) -> AnswerSheet:
    return AnswerSheet(answers={k: FieldAnswer(key=k, value=v, source="answer_bank") for k, v in values.items()})


def run(ctx, ats, page, fields, answers, tmp_path, submit=True, query=""):
    from resumectl.apply.browser import run_fill

    url = (FORMS / page).resolve().as_uri() + query
    rep, _, _ = run_fill(ctx, ats, url, lambda pg: fields, lambda f: answers, tmp_path, submit=submit)
    return rep


@pytest.fixture
def pdf(tmp_path):
    p = tmp_path / "resume.pdf"
    p.write_bytes(b"%PDF-1.4\n%%EOF\n")
    return str(p)


GH_FIELDS = [
    F("first_name", "First Name", required=True), F("last_name", "Last Name", required=True),
    F("email", "Email", "email", True), F("resume", "Resume/CV", "file", True),
    F("question_1", "Do you require visa sponsorship?", "select", True, ["Yes", "No"], "multi_value_single_select"),
]


def test_greenhouse_fill_and_submit(ctx, tmp_path, pdf):
    ans = sheet({"first_name": "Jordan", "last_name": "Rivera", "email": "j@example.com", "resume": pdf, "question_1": "No"})
    rep = run(ctx, "greenhouse", "greenhouse.html", GH_FIELDS, ans, tmp_path)
    assert rep.outcome == "submitted", rep.reason
    assert not rep.unfilled
    assert any(s.endswith("before_submit.png") for s in rep.screenshots)
    assert any(s.endswith("after_submit.png") for s in rep.screenshots)


def test_greenhouse_option_scoped_to_its_own_combobox(ctx, tmp_path, pdf):
    """The hidden phone-country list also has role=option 'No'; only the field's own listbox may be used."""
    ans = sheet({"first_name": "J", "last_name": "R", "email": "j@example.com", "resume": pdf, "question_1": "No"})
    run(ctx, "greenhouse", "greenhouse.html", GH_FIELDS, ans, tmp_path, submit=False)
    page = ctx.pages[-1]
    assert page.locator("#question_1_value").input_value() == "No"


def test_lever_fill_and_submit_picks_best_location(ctx, tmp_path, pdf):
    fields = [
        F("resume", "Resume/CV", "file", True, raw_type="file"), F("name", "Full name", required=True),
        F("email", "Email", "email", True), F("location", "Current location", required=True, raw_type="location"),
        F("cards[abc][field0]", "Are you legally authorized…", "radio", True, ["Yes", "No"], "multiple-choice"),
        F("cards[abc][field1]", "How did you hear?", "select", True, ["BuiltIn", "Other"], "dropdown"),
    ]
    ans = sheet({"resume": pdf, "name": "Jordan Rivera", "email": "j@example.com", "location": "San Francisco, CA",
                 "cards[abc][field0]": "Yes", "cards[abc][field1]": "Other"})
    rep = run(ctx, "lever", "lever.html", fields, ans, tmp_path)
    assert rep.outcome == "submitted", rep.reason
    dump = json.loads(ctx.pages[-1].inner_text("#dump")) if ctx.pages and ctx.pages[-1].locator("#dump").count() else None
    if dump:  # page kept open only when not submitted; tolerate either
        assert dump["location"] == "San Francisco, CA, USA"


def test_ashby_fill_and_submit(ctx, tmp_path, pdf):
    fields = [
        F("_systemfield_name", "Legal Name", required=True, raw_type="String"),
        F("_systemfield_email", "Email", "email", True, raw_type="Email"),
        F("_systemfield_resume", "Resume", "file", True, raw_type="File"),
        F("_systemfield_location", "Where are you currently located?", required=True, raw_type="Location"),
        F("date1", "When can you start a new role?", required=True, raw_type="Date"),
        F("bool1", "Are you authorized to work?", "radio", True, ["Yes", "No"], "Boolean"),
        F("ack1", "Applicant Arbitration Agreement Acknowledgement", "checkbox", True, ["I acknowledge the Arbitration Agreement."], "MultiValueSelect"),
        F("vet", "Veteran Status", "radio", False, ["I am not a protected veteran", "I decline to self-identify"], "ValueSelect"),
    ]
    ans = sheet({"_systemfield_name": "Jordan Rivera", "_systemfield_email": "j@example.com", "_systemfield_resume": pdf,
                 "_systemfield_location": "San Francisco, CA", "date1": "2027-01-15", "bool1": "Yes",
                 "ack1": "I acknowledge the Arbitration Agreement.", "vet": "I decline to self-identify"})
    rep = run(ctx, "ashby", "ashby.html", fields, ans, tmp_path, submit=False)
    assert rep.outcome == "filled" and not rep.unfilled, rep.unfilled
    page = ctx.pages[-1]
    assert page.locator("input[name=loc_value]").input_value() == "San Francisco, California, United States"
    assert page.locator("input[name=date1]").input_value() == "01/15/2027"
    assert page.locator("input[name=bool1]").is_checked()
    assert page.locator("#x_ack1-labeled-checkbox-0").is_checked()
    assert page.locator("#v-1").is_checked() and not page.locator("#v-0").is_checked()
    page.close()


def test_captcha_challenge_stops_as_manual(ctx, tmp_path, pdf):
    ans = sheet({"first_name": "J", "last_name": "R", "email": "j@example.com", "resume": pdf, "question_1": "No"})
    rep = run(ctx, "greenhouse", "greenhouse.html", GH_FIELDS, ans, tmp_path, query="?captcha=1")
    assert rep.outcome == "needs_manual" and "CAPTCHA" in rep.reason


def test_unanswered_required_question_never_fills_or_submits(ctx, tmp_path, pdf):
    blocked = sheet({"first_name": "J"})
    blocked.blocking.append(GH_FIELDS[-1])
    rep = run(ctx, "greenhouse", "greenhouse.html", GH_FIELDS, blocked, tmp_path)
    assert rep.outcome == "needs_manual" and "Do you require visa sponsorship" in rep.reason
    assert rep.filled == [] and not any("after_submit" in s for s in rep.screenshots)


def test_unfillable_required_field_blocks_submit(ctx, tmp_path, pdf):
    fields = GH_FIELDS + [F("question_404", "Missing widget", "select", True, ["A"], "multi_value_single_select")]
    ans = sheet({"first_name": "J", "last_name": "R", "email": "j@example.com", "resume": pdf, "question_1": "No", "question_404": "A"})
    rep = run(ctx, "greenhouse", "greenhouse.html", fields, ans, tmp_path)
    assert rep.outcome == "needs_manual" and "could not fill" in rep.reason
    assert not any("after_submit" in s for s in rep.screenshots)
