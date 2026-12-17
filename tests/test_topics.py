"""Learned answer rules: one rule per kind of question, recognised in any wording (labels are real ones)."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from resumectl.jobs import topics
from resumectl.jobs.answers import answer_form, bank_contradictions, contradiction
from resumectl.jobs.schemas import AnswerBank, AnswerFact, FormField, JobPosting

YN = ["Yes", "No"]


def F(label, options=None, kind=None, key="q"):
    return FormField(key=key, label=label, options=options or [], kind=kind or ("radio" if options else "text"), required=True)


def job(location="San Francisco, CA", company="Acme"):
    return JobPosting(ats="ashby", company_token="acme", company_name=company, job_id="1", title="Engineer",
                      url="https://x", apply_url="https://x", location=location)


def ans(f, bank, j=None, profile=None):
    r = topics.resolve(f, bank, profile, j or job())
    return "BLOCK" if r.blocked else (r.answer.value if r.answer else None)


ANYWHERE = AnswerBank(onsite_ok=True, onsite_cities=["anywhere"], onsite_max_days=5, current_location="San Francisco, CA",
                      willing_to_relocate="Yes")
SF_ONLY = AnswerBank(onsite_ok=True, onsite_cities=["San Francisco"], onsite_max_days=5, current_location="San Francisco, CA",
                     willing_to_relocate="No")

ONSITE_YES = [
    ("Are you comfortable working 5 days/week on-site in Manhattan, NYC?", []),
    ("Are you excited to work in-office five days a week?", YN),
    ("We are a fully in-office culture (5 days a week) and recognize this workplace environment isn't for everyone. "
     "Would you be open to being in office every day?", YN),
    ("Unless marked remote, this role is on-site in Palo Alto (4+ days/week). Are you able to meet this requirement?", YN),
    ("I’m aware that this is a 100% on-site role and I’m fully comfortable with that.", YN),
    ("Please confirm you're able to come into our Palo Alto office two days a week. (No exceptions at this time)", []),
    ("Are you comfortable coming into the office 4 days per week? Wednesdays are WFH and our offices are located in NYC", []),
    ("Rokt is a hybrid company. If this role is the right fit, would you commit to coming into the office 4x/week?", YN),
    ("Excited to work in-person?", []),
    ("Are you able to work onsite in Boston?", YN),
]


@pytest.mark.parametrize("label,options", ONSITE_YES)
def test_onsite_wordings_answer_yes_under_anywhere_rule(label, options):
    assert ans(F(label, options), ANYWHERE) == "Yes"


def test_onsite_city_and_days_are_checked_against_the_rule():
    assert ans(F("Are you able to work onsite in New York City?", YN), SF_ONLY) == "BLOCK"
    assert ans(F("Are you open to being onsite 5 days/week in San Francisco, CA?", YN), SF_ONLY) == "Yes"
    three = AnswerBank(onsite_ok=True, onsite_cities=["anywhere"], onsite_max_days=3)
    assert ans(F("Are you excited to work in-office five days a week?", YN), three) == "BLOCK"
    assert ans(F("Are you happy to work from our office at least 3 days a week?", YN), three) == "Yes"
    # no city in the question: the job's own location is used
    assert ans(F("Are you happy to work from our office at least 3 days a week?", YN), SF_ONLY, job("New York, NY")) == "BLOCK"
    no = AnswerBank(onsite_ok=False)
    assert ans(F("Are you able to work onsite in Boston?", YN), no) == "No"


def test_onsite_us_only_rule_blocks_foreign_offices():
    us = AnswerBank(onsite_ok=True, onsite_cities=["anywhere in the US"], onsite_max_days=5)
    assert ans(F("This role is on-site in Paris 5 days a week. Can you work on-site in Paris?", YN), us) == "BLOCK"
    assert ans(F("Are you able to work onsite in Boston?", YN), us) == "Yes"


def test_local_and_relocation_options():
    opts = ["Yes, I live locally", "Yes, but I will need to relocate", "No. I do not live locally nor do I plan to relocate"]
    assert ans(F("Are you able to come in to the San Francisco office, at least, on a hybrid basis?", opts), ANYWHERE) == opts[0]
    nyc = ["I am local to NYC area and can come in to the office 3 times per week", "I am not local to NYC but I will relocate to NYC for this role",
           "I can not come into the office 3 times per week, or can't relocate for this role"]
    assert ans(F("This role is  3 days a week in our NYC office.", nyc, "checkbox"), ANYWHERE) == nyc[1]
    stay = AnswerBank(onsite_ok=True, onsite_cities=["anywhere"], current_location="San Francisco, CA", willing_to_relocate="No")
    assert ans(F("This role is  3 days a week in our NYC office.", nyc, "checkbox"), stay) == "BLOCK"
    # "are you located in TX": you're not, so it's yours to answer
    assert ans(F("Are you located in TX, and can work on-site 3x a week in our office on South Congress?", YN), ANYWHERE,
               job("Austin, TX")) == "BLOCK"
    # in-office plus unusual hours is more than an office question
    assert ans(F("This role will be based in our San Francisco office and will support our APAC region. Working hours are "
                 "12pm to 9pm PT. Are you comfortable with this?", YN), ANYWHERE) == "BLOCK"


def test_address_and_residence():
    b = AnswerBank(street_address="1 Main St, San Francisco, CA 94105", current_location="San Francisco, CA")
    assert ans(F("Address"), b) == "1 Main St, San Francisco, CA 94105"
    assert topics.topic_for("Email address") is None
    assert ans(F("Please provide the city and state of your current permanent residence."), b) == "San Francisco, CA"


def test_english_levels():
    b = AnswerBank(english_level="Native")
    assert ans(F("Please advice your level in English language", ["Basic", "Intermediate", "Advanced"]), b) == "Advanced"
    assert ans(F("What is your current English proficiency level?", ["B2", "C1", "C2"]), b) == "C2"
    assert ans(F("Is your English level at B2 (CEFR) or above?", YN), b) == "Yes"
    assert ans(F("What is your level of English?"), b) == "Native"
    assert ans(F("Is your English level at B2 (CEFR) or above?", YN), AnswerBank(english_level="B1")) == "No"


def test_other_languages_and_false_friends():
    b = AnswerBank(english_level="Native", languages={"German": "None"})
    assert ans(F("Are you able to communicate fluently in the German language?", YN), b) == "No"
    assert ans(F("Are you fluent in:", ["French", "English", "Both"]), AnswerBank(english_level="C1", languages={"French": "A2"})) == "English"
    assert topics.topic_for("What’s a habit you have that your friends would make fun of? We value authenticity over polish") is None
    assert topics.topic_for("Preferred Pronouns") is None  # not "referred"


def test_gpa_and_scores(profile):
    b = AnswerBank(gpa="2.67")
    assert ans(F("What was your overall college GPA?"), b) == "2.67"
    assert ans(F("GPA (Undergraduate)", ["2.8 out of 4.0", "2.7 out of 4.0", "2.6 out of 4.0"]), b) == "2.7 out of 4.0"
    assert ans(F("GPA (Undergraduate)", ["4.0 out of 4.0", "3.9 out of 4.0"]), b) == "BLOCK"
    assert ans(F("SAT Score", ["Did not take/Do not recall", "1600 out of 1600"]), AnswerBank()) is None  # never assumed
    assert ans(F("SAT Score", ["Did not take/Do not recall", "1450 out of 1600"]), AnswerBank(sat="1450")) == "1450 out of 1600"


def test_compensation_currency_and_period_go_manual():
    b = AnswerBank(salary_expectation="180,000")
    assert ans(F("Desired Total Compensation?"), b) == "180,000"
    assert ans(F("What are you targeting in monthly compensation?"), b) == "BLOCK"
    assert ans(F("What are your annual On-Target Earnings (OTE) expectations? Please provide them in CRC."), b) == "BLOCK"
    assert ans(F("Can you confirm you've reviewed the compensation band and are comfortable proceeding?"), b) is None


def test_yes_no_rules_and_worked_here(profile):
    b = AnswerBank(referred="No", relatives_employed="No", over_18="Yes", essential_functions="Yes", employers_complete=True)
    assert ans(F("Were you referred by an employee or someone we know? If so, who?"), b) == "No"
    assert ans(F("Are you at least 18 years old?", YN), b) == "Yes"
    assert ans(F("Can you perform all of the essential functions of this role with or without reasonable accommodation?", YN), b) == "Yes"
    assert ans(F("Have you previously worked at or consulted for GitLab?", YN), b, job(company="GitLab"), profile) == "No"
    worked = profile.brags[0].organization
    assert ans(F(f"Have you previously worked at {worked}?", YN), b, job(company=worked), profile) == "BLOCK"
    assert topics.topic_for("Have you previously applied to TFD or interviewed with the company?") is None
    assert ans(F("If we offer you a full-time, permanent role at the end of the Residency, when could you start?"),
               AnswerBank(full_time_ok="Yes")) is None


def test_answer_form_uses_rules_and_blocked_rules_stay_manual(profile):
    bank = AnswerBank(onsite_ok=True, onsite_cities=["San Francisco"], onsite_max_days=5, current_location="San Francisco, CA",
                      street_address="1 Main St")
    fields = [F("Address", key="a"), F("Are you able to work onsite in New York City?", YN, key="b")]
    sheet = answer_form(fields, profile, bank, job("New York, NY"), None)
    assert sheet.answers["a"].value == "1 Main St"
    assert [f.key for f in sheet.blocking] == ["b"]


# ------------------------------------------------------------------ reworded questions


def _matcher(matches):
    def fn(messages, info):
        tool = info.output_tools[0]
        return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args={"matches": matches})])
    return FunctionModel(fn)


def test_reworded_question_reuses_answer_only_when_identical(profile, tmp_path):
    bank = AnswerBank(facts=[AnswerFact(question_pattern="What percentage of time do you enjoy coding", answer="About 70%",
                                        question="What percentage of time do you generally enjoy spending coding?")])
    f = F("Roughly how much of your week would you like to spend writing code?", key="c")
    cache = tmp_path / "m.json"
    same = _matcher([{"key": "c", "fact": 0, "same_question": True, "differing_details": []}])
    sheet = answer_form([f], profile, bank, job(), same, match_cache=cache)
    assert sheet.answers["c"].value == "About 70%" and sheet.answers["c"].source == "answer_bank"
    # remembered: no second model call for the same wording
    sheet = answer_form([f], profile, bank, job(), _matcher([]), match_cache=cache)
    assert sheet.answers["c"].value == "About 70%"

    differs = _matcher([{"key": "c", "fact": 0, "same_question": True, "differing_details": ["hours vs percentage"]}])
    sheet = answer_form([F("Roughly how many hours a week do you code?", key="c")], profile, bank, job(), differs,
                        match_cache=tmp_path / "m2.json")
    assert "c" not in sheet.answers or sheet.answers["c"].note.startswith("same question") is False


# ------------------------------------------------------------------ consistency


def test_contradicting_answers_are_refused_and_never_submitted(profile):
    bank = AnswerBank(needs_sponsorship="Yes", facts=[AnswerFact(
        question_pattern="The person hired for this role will have access to information and items control",
        answer='A person lawfully admitted for permanent residence of the United States (i.e. "Green Card" holder)')])
    assert contradiction(bank.facts[0].answer, bank)
    assert len(bank_contradictions(bank)) == 1
    f = F("The person hired for this role will have access to information and items controlled by export laws. Which applies?",
          ['A person lawfully admitted for permanent residence of the United States (i.e. "Green Card" holder)', "None of the above"])
    sheet = answer_form([f], profile, bank, job(), None)
    assert "q" not in sheet.answers and sheet.blocking


# ------------------------------------------------------------------ dashboard rule cards


def test_rule_card_groups_wordings_and_requeues(tmp_path):
    import threading
    import urllib.request

    from resumectl.config import Settings
    from resumectl.dashboard.server import make_server
    from resumectl.jobs.store import JobStore
    from resumectl.storage import dump_yaml

    settings = Settings(root=tmp_path)
    settings.ensure_workspace()
    labels = ["Are you excited to work in-office five days a week?", "Are you able to work onsite in Boston?"]
    (settings.data_dir / "unanswered_questions.yaml").write_text(dump_yaml(
        {l.lower(): {"label": l, "options": YN, "kind": "radio", "seen_at": ["Acme"]} for l in labels}))
    with JobStore(settings.jobs_db) as st:
        for i, l in enumerate(labels):
            j = JobPosting(ats="ashby", company_token="acme", company_name="Acme", job_id=str(i), title=f"Eng {i}",
                           url=f"https://x/{i}", apply_url=f"https://x/{i}", location="Boston, MA")
            st.upsert_jobs([j])
            st.set_status(j.key, "needs_manual", f"unanswered required question(s): {l}")
    srv = make_server(settings, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        qs = json.loads(urllib.request.urlopen(base + "/api/questions").read())
        assert len(qs) == 1 and qs[0]["id"] == "topic:onsite" and qs[0]["jobs"] == 2 and len(qs[0]["examples"]) == 2
        req = urllib.request.Request(base + "/api/rules", method="POST", headers={"X-Resumectl": "1"},
                                     data=json.dumps({"values": {"onsite_ok": "Yes", "onsite_cities": "anywhere in the US",
                                                                 "onsite_max_days": "5"}}).encode())
        assert json.loads(urllib.request.urlopen(req).read()) == {"requeued": 2, "cleared": 2}
        assert json.loads(urllib.request.urlopen(base + "/api/questions").read()) == []
    finally:
        srv.shutdown()
