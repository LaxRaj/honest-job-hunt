import re

import pymupdf
import pytest
from docx import Document
from typer.testing import CliRunner

from conftest import FIXTURES, requires_typst
from resumectl.cli import app
from resumectl.render import pdf_renderer
from resumectl.render.docx_renderer import render_docx
from resumectl.render.layout import Layout, clean_link_text
from resumectl.render.page_fit import (
    ats_audit,
    docx_audit,
    drop_lowest_priority,
    extract_text,
    fit_to_pages,
    render_all,
)
from resumectl.schemas import BulletDraft


def _bloat(resume, n=14):
    """Push the fixture onto page 2 with low-priority filler bullets."""
    sec = resume.experience[0]
    for i in range(n):
        sec.bullets.append(BulletDraft(
            text=f"Reviewed {i + 10} pull requests per sprint for the checkout and copilot services, flagging latency, retry-storm and idempotency regressions before they reached production",
            source_brag_id="acme-checkout-2025", source_quote="on-call primary", priority_score=1 + (i % 3)))
    return resume


# --------------------------------------------------------------------------- pure / docx


def test_clean_link_text():
    assert clean_link_text("https://www.linkedin.com/in/user/") == "linkedin.com/in/user"
    assert clean_link_text("http://github.com/u") == "github.com/u"


def test_layout_never_below_floors():
    l = Layout(body_pt=8, margin_in=0.2).clamped()
    assert l.body_pt == 9.5 and l.margin_in == 0.45


def test_docx_is_ats_safe(tmp_path, tailored):
    path = render_docx(tailored, tmp_path / "r.docx")
    assert docx_audit(path) == []
    doc = Document(str(path))
    assert doc.tables == []
    texts = [p.text for p in doc.paragraphs]
    assert texts[0] == "Jordan Rivera"  # name in body, first
    assert "jordan.rivera@example.com" in texts[1]  # contact in body (hyperlink runs included)
    headers = [t for t in texts if t in {"SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION"}]
    assert headers == ["SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION"]
    body_xml = doc.element.body.xml
    assert "w:hyperlink" in body_xml and "https://" not in "".join(texts)
    sec = doc.sections[0]
    assert round(sec.page_width.inches, 2) == 8.5 and round(sec.left_margin.inches, 2) == 0.55
    # every bullet text present verbatim
    for _, b in tailored.all_bullets():
        assert b.text in texts


def test_drop_lowest_priority_keeps_two_per_entry(tailored):
    dropped = drop_lowest_priority(tailored, lines_needed=100)
    assert all(len(s.bullets) >= 2 for s in tailored.sections())
    assert [b.priority_score for b in dropped] == [7, 8]  # only Acme had >2 bullets


def test_pdf_fallback_errors_clearly_without_any_engine(tmp_path, tailored, monkeypatch):
    monkeypatch.setattr(pdf_renderer, "typst_available", lambda: False)
    monkeypatch.setattr(pdf_renderer, "soffice_binary", lambda: None)
    with pytest.raises(pdf_renderer.RenderError, match="brew install typst"):
        pdf_renderer.render_pdf(tailored, tmp_path / "r.pdf", docx_path=tmp_path / "r.docx")


# --------------------------------------------------------------------------- typst-backed


@requires_typst
def test_render_one_page_clean_text_and_order(tmp_path, tailored, rubric):
    out = render_all(tailored, tmp_path)
    assert out.engine == "typst" and out.pages == 1
    rep = ats_audit(out.pdf, rubric, target_pages=1, expected_name="Jordan Rivera",
                    contact_markers=["jordan.rivera@example.com", "(555) 010-4477"])
    assert rep.ok, rep.errors
    assert rep.slop_hits == []
    assert len(rep.keywords_matched) >= 8  # fixture mirrors most rubric keywords
    text = re.sub(r"\s+", " ", extract_text(out.pdf))
    for _, b in tailored.all_bullets():
        assert b.text in text  # selectable, in-order, unmangled
    with pymupdf.open(out.pdf) as doc:
        uris = {l["uri"] for l in doc[0].get_links()}
    assert {"mailto:jordan.rivera@example.com", "https://github.com/jrivera-dev"} <= uris
    assert "https://" not in text


@requires_typst
def test_page_fit_compresses_overflow_to_one_page(tmp_path, tailored):
    resume = _bloat(tailored)
    calls = []

    def shorten(bullets):
        calls.append(len(bullets))
        return [b.text.replace(" for the checkout and copilot services", "") for b in bullets]

    report = fit_to_pages(resume, tmp_path, target_pages=1, shorten_fn=shorten)
    assert report.iterations >= 2 and report.fits, report.actions
    assert calls == [3]
    assert "shortened" in report.actions[0] and "dropped" in report.actions[1]
    # high-priority bullets survived; docx + pdf rendered from the final state
    texts = [b.text for _, b in resume.all_bullets()]
    assert any("p99" in t for t in texts)
    doc_texts = {p.text for p in Document(str(report.output.docx)).paragraphs}
    assert set(texts) <= doc_texts


@requires_typst
def test_cli_render_and_audit(tmp_path, workspace, monkeypatch):
    monkeypatch.chdir(workspace.root)
    src = tmp_path / "build" / "tailored.json"
    src.parent.mkdir()
    src.write_text((FIXTURES / "sample_tailored.json").read_text())
    runner = CliRunner()
    res = runner.invoke(app, ["render", str(src)])
    assert res.exit_code == 0, res.output
    assert "PASS" in res.output and "coverage" in res.output
    assert (src.parent / "resume.pdf").exists() and (src.parent / "resume.docx").exists()

    res = runner.invoke(app, ["audit", str(src.parent / "resume.pdf"),
                              "--target", "founding-engineer-applied-ai-series-a"])
    assert res.exit_code == 0, res.output
    assert "PASS" in res.output
