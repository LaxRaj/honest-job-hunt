"""Phase 3 gate: truthful form answers (bank-only for sensitive questions), blocking → needs_manual,
slop-checked free text, and one validated resume folder per job."""

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from resumectl.agents.demo import demo_model
from resumectl.jobs.answers import answer_form, match_option, record_unanswered
from resumectl.jobs.schemas import AnswerBank, AnswerFact, FormField, JobPosting
from resumectl.jobs.tailor import tailor_for_job
from resumectl.storage import load_yaml

from conftest import requires_typst

JOB = JobPosting(
    ats="greenhouse", company_token="acme", company_name="Acme AI", job_id="42", title="AI Engineer",
    url="https://x", apply_url="https://x", description_text="We build LLM agents in Python and Postgres.",
)

YES_NO = ["Yes", "No"]


def F(key, label, kind="text", required=False, options=None):
    return FormField(key=key, label=label, kind=kind, required=required, options=options or [])


def answer_model(answers):
    """Mock LLM returning `answers` (list of dicts) for the AnswerPlan schema."""

    def fn(messages, info):
        tool = info.output_tools[0]
        assert tool.parameters_json_schema["title"] == "AnswerPlan"
        return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args={"answers": answers})])

    return FunctionModel(fn)


def test_match_option():
    assert match_option("Yes", ["Yes, I am authorized", "No"]) == "Yes, I am authorized"
    assert match_option("No", ["Yes", "No, I will require sponsorship"]) == "No, I will require sponsorship"
    assert match_option("Decline to self-identify", ["Male", "Female", "I don't wish to answer"]) == "I don't wish to answer"
    assert match_option("maybe", YES_NO) is None


def test_contact_and_bank_answers_without_llm(profile, tmp_path):
    pdf = tmp_path / "resume.pdf"
    fields = [
        F("first_name", "First Name", required=True),
        F("last_name", "Last Name", required=True),
        F("email", "Email", kind="email", required=True),
        F("resume", "Resume/CV", kind="file", required=True),
        F("q1", "Are you legally authorized to work in the United States?", "select", True, YES_NO),
        F("q2", "Will you now or in the future require visa sponsorship?", "select", True, YES_NO),
        F("gender", "Gender", "select", False, ["Male", "Female", "Decline To Self Identify"]),
        F("q3", "What is your notice period?", required=False),
    ]
    bank = AnswerBank(authorized_to_work="Yes", needs_sponsorship="No", notice_period="Two weeks")
    sheet = answer_form(fields, profile, bank, JOB, model=None, resume_pdf=pdf)
    a = {k: v.value for k, v in sheet.answers.items()}
    first, *rest = profile.contact.name.split()
    assert a["first_name"] == first and a["last_name"] == " ".join(rest)
    assert a["email"] == profile.contact.email and a["resume"] == str(pdf)
    assert (a["q1"], a["q2"], a["q3"]) == ("Yes", "No", "Two weeks")
    assert a["gender"] == "Decline To Self Identify"
    assert sheet.can_submit


def test_missing_sensitive_answer_blocks_even_if_llm_guesses(profile):
    fields = [F("q2", "Will you now or in the future require sponsorship?", "select", True, YES_NO)]
    bank = AnswerBank(willing_to_relocate="No")  # sponsorship unknown; another 'No' exists in the bank
    guess = answer_model([{"key": "q2", "value": "No", "source": "answer_bank"}])
    sheet = answer_form(fields, profile, bank, JOB, model=guess)
    assert not sheet.can_submit and sheet.blocking[0].key == "q2"
    assert any("answers.yaml" in n for n in sheet.notes)


def test_llm_answers_validated(profile):
    fields = [
        F("why", "Why do you want to work at Acme AI?", "textarea", True),
        F("yoe", "How many years of Python experience do you have?", "select", True, ["0-1", "2-4", "5+"]),
        F("clear", "Do you hold an active security clearance?", "select", True, YES_NO),
        F("fav", "Favorite color?", required=False),
    ]
    model = answer_model([
        {"key": "why", "value": "I spearheaded robust synergy.", "source": "generated"},  # slop → rejected
        {"key": "yoe", "value": "2 to 4 years", "source": "profile"},  # not an option verbatim, unmappable
        {"key": "clear", "value": "No", "source": "profile"},  # sensitive, not from bank → rejected
        {"key": "fav", "value": None, "source": "unanswerable"},
    ])
    sheet = answer_form(fields, profile, AnswerBank(), JOB, model=model)
    assert {f.key for f in sheet.blocking} == {"why", "yoe", "clear"}
    assert "fav" not in sheet.answers  # optional + unknown → left blank, not blocking

    ok = answer_model([
        {"key": "why", "value": "I build LLM agents in Python, which is the core of this role.", "source": "generated"},
        {"key": "yoe", "value": "2-4", "source": "profile"},
        {"key": "clear", "value": "No", "source": "answer_bank"},
        {"key": "fav", "value": None, "source": "unanswerable"},
    ])
    bank = AnswerBank(facts=[AnswerFact(question_pattern="security clearance", answer="No")])
    sheet = answer_form(fields, profile, bank, JOB, model=ok)
    assert sheet.can_submit, sheet.notes
    assert sheet.answers["clear"].value == "No" and sheet.answers["yoe"].value == "2-4"


def test_required_non_resume_upload_blocks(profile):
    sheet = answer_form([F("cl", "Cover Letter", "file", True)], profile, AnswerBank(), JOB, model=None)
    assert not sheet.can_submit


def test_record_unanswered_dedupes(tmp_path):
    path = tmp_path / "unanswered.yaml"
    f = F("q", "Do you have a driver's license?", "select", True, YES_NO)
    record_unanswered(path, [f], JOB)
    record_unanswered(path, [f], JOB.model_copy(update={"company_name": "Beta"}))
    data = load_yaml(path)
    assert len(data) == 1 and list(data.values())[0]["seen_at"] == ["Acme AI", "Beta"]


@requires_typst
def test_tailor_for_job_writes_one_validated_folder(profile, tmp_path):
    res = tailor_for_job(profile, JOB, demo_model(), tmp_path / "applications", hype=3)
    for name in ("resume.pdf", "resume.docx", "tailored.json", "rubric.yaml", "job.json", "interview_cheat_sheet.md"):
        assert (res.out_dir / name).exists(), name
    assert res.resume_pdf.exists()
    assert not any(b.is_stretch for _, b in res.build.resume.all_bullets())
    assert res.out_dir.name.startswith("acme-ai_ai-engineer_42")


# ---- regressions found while filling real Greenhouse / Lever / Ashby forms (no-submit runs)


def test_acknowledgements_need_explicit_opt_in(profile):
    f = F("ack", "Agreement to Arbitrate", "select", True, ["I understand and agree to the terms of the Agreement to Arbitrate set forth above."])
    assert not answer_form([f], profile, AnswerBank(), JOB, model=None).can_submit
    sheet = answer_form([f], profile, AnswerBank(accept_acknowledgements=True), JOB, model=None)
    assert sheet.can_submit and sheet.answers["ack"].value.startswith("I understand and agree")


def test_ai_policy_question_never_auto_answered_and_disables_generated_text(profile):
    fields = [
        F("pol", "AI Policy for Application", "select", True, YES_NO),
        F("why", "Why Acme AI?", "textarea", True),
    ]
    model = answer_model([
        {"key": "pol", "value": "Yes", "source": "answer_bank"},
        {"key": "why", "value": "I build LLM agents in Python, which is the core of this role.", "source": "generated"},
    ])
    sheet = answer_form(fields, profile, AnswerBank(accept_acknowledgements=True), JOB, model=model)
    assert {f.key for f in sheet.blocking} == {"pol", "why"}
    # the user's own written answers are fine
    bank = AnswerBank(facts=[AnswerFact(question_pattern="AI Policy", answer="Yes"), AnswerFact(question_pattern="Why Acme", answer="Because.")])
    assert answer_form(fields, profile, bank, JOB, model=None).can_submit


def test_ai_notetaker_consent_is_not_a_policy_and_not_auto_consented(profile):
    label = ("As part of our interview process, we may use AI notetakers to transcribe conversations. Please see our "
             "candidate privacy policy. Your decision will not impact your candidacy.")
    fields = [F("note", label, "radio", True, ["Yes, I consent", "No, I do not consent"]), F("why", "Why us?", "textarea", True)]
    model = answer_model([{"key": "note", "value": None, "source": "unanswerable"},
                          {"key": "why", "value": "I build LLM agents in Python, which is the core of this role.", "source": "generated"}])
    sheet = answer_form(fields, profile, AnswerBank(accept_acknowledgements=True), JOB, model=model)
    assert [f.key for f in sheet.blocking] == ["note"]  # consent stays your call
    assert sheet.answers["why"].source == "generated"  # generated text still allowed


def test_yes_no_bank_values_only_answer_yes_no_questions(profile):
    f = F("addr", 'What is the address from which you plan on working? If you would need to relocate, please type "relocating".')
    sheet = answer_form([f], profile, AnswerBank(willing_to_relocate="Yes"), JOB, model=None)
    assert "addr" not in sheet.answers


def test_name_fields(profile):
    fields = [F("p", "Name Pronunciation | How do you pronounce your name?"), F("n", "Full name", required=True),
              F("c", "Company name")]
    sheet = answer_form(fields, profile, AnswerBank(), JOB, model=None)
    assert sheet.answers["n"].value == profile.contact.name and "p" not in sheet.answers and "c" not in sheet.answers


def test_location_and_source_patterns(profile):
    fields = [F("loc", "Where are you currently located?", required=True),
              F("src", "Please tell us how you heard about this opportunity.", "select", True, ["BuiltIn", "Company website"])]
    bank = AnswerBank(current_location="San Francisco, CA", how_did_you_hear="Company website")
    sheet = answer_form(fields, profile, bank, JOB, model=None)
    assert sheet.answers["loc"].value == "San Francisco, CA" and sheet.answers["src"].value == "Company website"


def test_voluntary_self_id_defaults_to_decline(profile):
    f = F("t", "Would you describe yourself as transgender?", "select", True, ["Yes", "No", "I prefer not to answer"])
    sheet = answer_form([f], profile, AnswerBank(), JOB, model=None)
    assert sheet.answers["t"].value == "I prefer not to answer"
    no_decline = F("o", "What is your sexual orientation?", "select", True, ["Heterosexual", "Gay"])
    assert not answer_form([no_decline], profile, AnswerBank(), JOB, model=None).can_submit  # never guessed


def test_personal_completion_certification_needs_your_own_answer(profile):
    label = ("I hereby certify that the answers given by me are true and correct. I further certify that I, the undersigned "
             "applicant, have personally completed this application.")
    f = F("cert", label, "checkbox", True, ["I confirm I have read the above."])
    assert not answer_form([f], profile, AnswerBank(accept_acknowledgements=True), JOB, model=None).can_submit
    mine = AnswerBank(facts=[AnswerFact(question_pattern="personally completed this application", answer="I confirm I have read the above.")])
    assert answer_form([f], profile, mine, JOB, model=None).can_submit
