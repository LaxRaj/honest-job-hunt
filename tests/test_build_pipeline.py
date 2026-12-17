import json
import re

import pytest
from docx import Document
from rich.console import Console

from conftest import FIXTURES, requires_typst
from llm_mocks import Scripted
from resumectl.agents.build_agent import generate_resume, make_shortener, pretty_date, rewrite_bullet, run_build
from resumectl.agents.target_agent import SearchHit, build_rubric
from resumectl.cheat_sheet import render_cheat_sheet
from resumectl.render.page_fit import extract_text
from resumectl.review_ui import review_resume
from resumectl.storage import load_tailored
from resumectl.validator import ValidationFailed

SLOP = "Spearheaded a robust checkout overhaul that cut p99 latency from 1.9s to 420ms across 3.1M checkouts/month"

FILLER_VERBS = ["Audited", "Benchmarked", "Profiled", "Instrumented", "Documented", "Standardized",
                "Hardened", "Codified", "Triaged", "Mentored", "Reviewed", "Automated"]


def fixture_draft() -> dict:
    """The fixture tailored.json reshaped as the writer's DraftResume output, with a hallucinated title."""
    d = json.loads((FIXTURES / "sample_tailored.json").read_text())
    draft = {k: d[k] for k in ("summary", "skills", "experience", "projects")}
    draft["experience"][0]["title"] = "Chief Technology Officer"  # model tries to inflate the title
    draft["experience"][0]["organization"] = "Acme Global"
    draft["skills"][0]["skills"].append("Kubernetes")  # never mentioned in the profile
    return draft


def slop_draft() -> dict:
    d = fixture_draft()
    d["experience"][0]["bullets"][1]["text"] = SLOP
    return d


def bloated_draft() -> dict:
    d = fixture_draft()
    for sec, brag in ((0, "acme-checkout-2025"), (1, "ledgerlite-2023")):
        for i, verb in enumerate(FILLER_VERBS):
            d["experience"][sec]["bullets"].append({
                "text": f"{verb} payment retry paths and bank-feed workers with the on-call rotation (weekly cadence, two owners) to catch idempotency regressions before every release",
                "source_brag_id": brag, "source_quote": "on-call / bank-feed workers",
                "priority_score": 1 + i % 3, "is_stretch": False, "interview_defense": "Describe the rotation."})
    return d


def shorten_response(prompt: str) -> dict:
    items = re.findall(r"^\d+\. (.*)$", prompt, re.M)
    return {"shortened": [re.sub(r" \([^)]*\)", "", t) for t in items]}


class WriterLLM(Scripted):
    """Dispatches on the requested output schema; DraftResume responses come from a queue."""

    def __init__(self, drafts):
        self.drafts = list(drafts)
        self.calls: dict[str, int] = {}

        def responder(prompt, info, n):
            kind = info.output_tools[0].parameters_json_schema.get("title")
            self.calls[kind] = self.calls.get(kind, 0) + 1
            if kind == "DraftResume":
                return self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0]
            if kind == "ShortenResult":
                return shorten_response(prompt)
            if kind == "RewriteResult":
                return {"text": "Cut checkout p99 latency 78% (1.9s to 420ms) for 3.1M monthly checkouts via async fan-out and a covering index",
                        "is_stretch": True, "stretch_reason": "78% derived from 1.9s -> 420ms",
                        "interview_defense": "Show the before/after traces."}
            raise AssertionError(f"unexpected schema {kind}")

        super().__init__(responder)


# --------------------------------------------------------------------------- (a) slop triggers retry


def test_slop_triggers_retry_then_passes(profile, rubric):
    llm = WriterLLM([slop_draft(), fixture_draft()])
    attempts = []
    res = generate_resume(profile, rubric, llm.model, hype=4, on_attempt=lambda n, issues: attempts.append([i.code for i in issues]))
    assert res.attempts == 2
    assert "banned_term" in attempts[0] and attempts[1] == []
    # the retry prompt carried the exact validator feedback
    assert "FAILED" in llm.prompts[1] and "spearheaded" in llm.prompts[1] and "<previous_draft>" in llm.prompts[1]
    assert "HYPE LEVEL 4/5" in llm.prompts[0] and "AGGRESSIVE" in llm.prompts[0]
    # deterministic grounding: hallucinated title/org and ungrounded skill are overwritten / dropped
    acme = res.resume.experience[0]
    assert (acme.title, acme.organization, acme.start_date) == ("Software Engineer II", "Acme Commerce", "Feb 2024")
    assert "Kubernetes" not in [s for c in res.resume.skills for s in c.skills]
    assert res.resume.contact.email == profile.contact.email
    edu = res.resume.education[0]
    assert (edu.institution, edu.degree, edu.start_date, edu.end_date) == ("University of California, Davis", "B.S.", "Sep 2018", "Jun 2022")


def test_three_failures_surface_exact_errors(profile, rubric):
    llm = WriterLLM([slop_draft()])
    with pytest.raises(ValidationFailed) as exc:
        generate_resume(profile, rubric, llm.model)
    assert exc.value.attempts == 3 and llm.calls["DraftResume"] == 3
    assert "spearheaded" in str(exc.value) and "robust" in str(exc.value)


def test_hallucinated_source_id_is_rejected(profile, rubric):
    d = fixture_draft()
    d["projects"][0]["bullets"][0]["source_brag_id"] = "google-search-2024"
    with pytest.raises(ValidationFailed, match="provenance"):
        generate_resume(profile, rubric, WriterLLM([d]).model)


# --------------------------------------------------------------------------- (b)+(c) full pipeline


@requires_typst
def test_overflow_compresses_to_one_page_and_artifacts_consistent(tmp_path, profile, rubric):
    llm = WriterLLM([bloated_draft()])
    res = run_build(profile, rubric, llm.model, tmp_path / "out", hype=4, target_pages=1)

    # (b) page 2 overflow triggered compression until 1 page
    assert res.fit.iterations >= 2 and res.fit.final_pages == 1, res.fit.actions
    assert llm.calls["ShortenResult"] == 1
    assert "shortened" in res.fit.actions[0] and any("dropped" in a for a in res.fit.actions)
    assert res.audit.ok, res.audit.errors
    assert res.docx_issues == []

    # (c) all artifacts exist and agree with each other
    out = res.out_dir
    for name in ("tailored.json", "resume.docx", "resume.pdf", "interview_cheat_sheet.md"):
        assert (out / name).exists(), name
    saved = load_tailored(out / "tailored.json")
    assert saved == res.resume
    bullets = [b.text for _, b in saved.all_bullets()]
    docx_paras = {p.text for p in Document(str(out / "resume.docx")).paragraphs}
    pdf_text = re.sub(r"\s+", " ", extract_text(out / "resume.pdf"))
    cheat = (out / "interview_cheat_sheet.md").read_text()
    for t in bullets:
        assert t in docx_paras and t in pdf_text and t in cheat
    assert not any("(weekly cadence)" in t for t in bullets) or len(bullets) < 20
    assert "[STRETCH]" in cheat and "95% derived" in cheat
    assert all(len(s.bullets) >= 2 for s in saved.sections())


@requires_typst
def test_validation_failure_writes_nothing(tmp_path, profile, rubric):
    with pytest.raises(ValidationFailed):
        run_build(profile, rubric, WriterLLM([slop_draft()]).model, tmp_path / "out")
    assert not (tmp_path / "out").exists()


# --------------------------------------------------------------------------- shortener / rewrite / review


def test_shortener_rejects_unsafe_output(profile, rubric, tailored):
    bullets = [b for _, b in tailored.all_bullets()][:2]
    bad = Scripted(lambda p, i, n: {"shortened": ["Leveraged stuff", "Cut p99"]})
    assert make_shortener(bad.model)(bullets) == [b.text for b in bullets]  # slop / too short -> unchanged


def test_rewrite_preserves_provenance(profile, rubric, tailored):
    b = tailored.experience[0].bullets[1]
    nb = rewrite_bullet(b, profile, rubric, WriterLLM([fixture_draft()]).model, hype=5, direction="hype harder")
    assert nb.source_brag_id == b.source_brag_id and nb.is_stretch and nb.text.startswith("Cut checkout p99 latency 78%")


def test_review_gate_stretch_first_and_actions(tailored):
    seen, script = [], iter(["h", "a", "d", "e", "a", "q"])
    rewritten = []

    def rewrite(b, hype, direction):
        rewritten.append((hype, direction))
        return b.model_copy(update={"text": b.text + " (v2)", "is_stretch": True})

    def choose(_):
        return next(script)

    console = Console(record=True, width=120)
    tailored.experience[0].bullets[0].is_stretch = False
    resume, stats = review_resume(
        tailored, rewrite, check=lambda t: [], review_all=True, choose=choose,
        edit=lambda t: "Built a RAG support copilot as sole architect, saving ~16 hrs/wk for a 12-rep pilot team",
        console=console)
    out = console.export_text()
    # stretch bullet (Eliminated 95%...) reviewed first, then 'h' -> hype 5
    assert out.index("Eliminated 95%") < out.index("Built a RAG")
    assert "[STRETCH]" in out and "Defense:" in out and "RAW FACT" in out
    assert rewritten == [(5, "hype harder")]
    assert stats.rewritten == 1 and stats.dropped == 1 and stats.edited == 1 and stats.auto_approved > 0
    assert len(resume.all_bullets()) == 7


def test_cheat_sheet_lists_every_bullet(tailored, profile, rubric):
    md = render_cheat_sheet(tailored, profile, rubric)
    for _, b in tailored.all_bullets():
        assert b.text in md and b.source_quote in md
    assert md.count("[STRETCH]") >= 2  # header + 1 stretch bullet
    assert "Can whiteboard the idempotency key scheme" in md


def test_pretty_date():
    assert pretty_date("2024-02") == "Feb 2024" and pretty_date("present") == "Present" and pretty_date("2022") == "2022"


# --------------------------------------------------------------------------- target agent


def _rubric_llm():
    return Scripted(lambda p, i, n: {
        "slug": "junk", "target_role": "junk", "top_problems_to_solve": ["Ship LLM workflows"],
        "top_5_percent_signals": ["Shipped LLM to paying users with evals"],
        "must_have_keywords": ["Python", "FastAPI", "Postgres", "Python", " RAG "],
        "preferred_framing_angle": "0-to-1 velocity", "weak_framing_red_flags": ["worked on"]})


def test_target_offline_skips_search(fixtures_dir):
    class Boom:
        def search(self, *a, **k):
            raise AssertionError("must not search offline")

    llm = _rubric_llm()
    jd = (fixtures_dir / "sample_jd.txt").read_text()
    res = build_rubric("Founding Engineer", llm.model, jd=jd, company="Series A AI startup", offline=True, adapter=Boom())
    r = res.rubric
    assert r.slug == "founding-engineer-series-a-ai-startup" and r.target_role == "Founding Engineer"
    assert r.raw_jd == jd and r.must_have_keywords == ["Python", "FastAPI", "Postgres", "RAG"]
    assert "offline" in res.notes[0]
    assert "No web research available" in llm.prompts[0] and "<job_description>" in llm.prompts[0]


def test_target_online_uses_search_and_degrades_on_failure():
    class Flaky:
        def __init__(self):
            self.n = 0

        def search(self, q, max_results=5):
            self.n += 1
            if self.n == 2:
                raise TimeoutError("rate limited")
            return [SearchHit("Hiring founding engineers", "https://example.com", f"evals and RAG matter ({q})")]

    llm = _rubric_llm()
    ad = Flaky()
    res = build_rubric("Founding Engineer", llm.model, adapter=ad)
    assert ad.n == 3 and len(res.hits) == 2
    assert any("search failed" in n for n in res.notes)
    assert "<web_research>" in llm.prompts[0] and "evals and RAG matter" in llm.prompts[0]
