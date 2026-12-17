"""Programmatic, ATS-safe .docx builder (no templates, no tables, no headers/footers). LLM-free."""

from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from ..schemas import TailoredResume, TailoredSectionEntry
from .layout import FONT_CHAIN, Layout, contact_items, date_range, degree_line

FONT = FONT_CHAIN[1]  # Calibri; Word substitutes Arial-like metrics when missing
LINK_COLOR = RGBColor(0x1F, 0x3A, 0x8A)


# --------------------------------------------------------------------------- low-level helpers


def _set_run_font(run, size: float | None = None, bold: bool | None = None) -> None:
    run.font.name = FONT
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), FONT)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.bold = bold


def _fmt(p, layout: Layout, before: float = 0, after: float = 0) -> None:
    pf = p.paragraph_format
    pf.space_before = Pt(before * layout.gap)
    pf.space_after = Pt(after * layout.gap)
    pf.line_spacing = layout.line_height


def _add_run(p, text: str, layout: Layout, bold: bool = False, size: float | None = None):
    r = p.add_run(text)
    _set_run_font(r, size or layout.body_pt, bold)
    return r


def _add_hyperlink(p, text: str, url: str, layout: Layout) -> None:
    r_id = p.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    fonts = OxmlElement("w:rFonts")
    for attr in ("w:ascii", "w:hAnsi", "w:cs"):
        fonts.set(qn(attr), FONT)
    rpr.append(fonts)
    color = OxmlElement("w:color")
    color.set(qn("w:val"), str(LINK_COLOR))
    rpr.append(color)
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(int(round(layout.body_pt * 2))))
    rpr.append(sz)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    link.append(run)
    p._p.append(link)


def _bottom_rule(p) -> None:
    ppr = p._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")  # 0.75pt
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "444444")
    pbdr.append(bottom)
    ppr.append(pbdr)


def _right_tab(p, layout: Layout) -> None:
    width = layout.page_width_in - 2 * layout.margin_in
    p.paragraph_format.tab_stops.add_tab_stop(Inches(width), WD_TAB_ALIGNMENT.RIGHT)


# --------------------------------------------------------------------------- blocks


def _header(doc, title: str, layout: Layout) -> None:
    p = doc.add_paragraph()
    _fmt(p, layout, before=7, after=3)
    p.paragraph_format.keep_with_next = True
    _add_run(p, title.upper(), layout, bold=True, size=layout.header_pt)
    _bottom_rule(p)


def _left_right(doc, left_bold: str, left_rest: str, right: str, layout: Layout, before: float = 3):
    p = doc.add_paragraph()
    _fmt(p, layout, before=before)
    p.paragraph_format.keep_with_next = True
    _right_tab(p, layout)
    _add_run(p, left_bold, layout, bold=True)
    if left_rest:
        _add_run(p, left_rest, layout)
    if right:
        _add_run(p, "\t" + right, layout)
    return p


def _bullet(doc, text: str, layout: Layout) -> None:
    p = doc.add_paragraph(style="List Bullet")
    _fmt(p, layout, after=0.5)
    pf = p.paragraph_format
    pf.left_indent = Inches(0.2)
    pf.first_line_indent = Inches(-0.13)
    _add_run(p, text, layout)


def _entry(doc, e: TailoredSectionEntry, layout: Layout) -> None:
    rest = f", {e.organization}" if e.organization else ""
    if e.location:
        rest += f" — {e.location}"
    _left_right(doc, e.title, rest, date_range(e.start_date, e.end_date), layout)
    for b in e.bullets:
        _bullet(doc, b.text, layout)


# --------------------------------------------------------------------------- public


def render_docx(resume: TailoredResume, out_path: Path, layout: Layout | None = None) -> Path:
    layout = (layout or Layout()).clamped()
    doc = Document()

    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.PORTRAIT
    sec.page_width, sec.page_height = Inches(layout.page_width_in), Inches(layout.page_height_in)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Inches(layout.margin_in))
    sec.header_distance = sec.footer_distance = Inches(0.3)

    normal = doc.styles["Normal"]
    normal.font.name = FONT
    normal.font.size = Pt(layout.body_pt)
    normal.paragraph_format.space_after = Pt(0)
    normal.paragraph_format.line_spacing = layout.line_height

    props = doc.core_properties
    props.title = f"{resume.contact.name} — Resume"
    props.author = resume.contact.name

    # Name + contact live in the BODY (ATS parsers often skip Word headers).
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _fmt(p, layout, after=1)
    _add_run(p, resume.contact.name, layout, bold=True, size=layout.name_pt)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _fmt(p, layout, after=2)
    for i, (text, href) in enumerate(contact_items(resume.contact)):
        if i:
            _add_run(p, "  |  ", layout)
        if href:
            _add_hyperlink(p, text, href, layout)
        else:
            _add_run(p, text, layout)

    if resume.summary:
        _header(doc, "Summary", layout)
        p = doc.add_paragraph()
        _fmt(p, layout, before=2)
        _add_run(p, resume.summary, layout)

    if resume.skills:
        _header(doc, "Skills", layout)
        for cat in resume.skills:
            p = doc.add_paragraph()
            _fmt(p, layout, before=1)
            _add_run(p, f"{cat.category}: ", layout, bold=True)
            _add_run(p, ", ".join(cat.skills), layout)

    if resume.experience:
        _header(doc, "Experience", layout)
        for e in resume.experience:
            _entry(doc, e, layout)

    if resume.projects:
        _header(doc, "Projects", layout)
        for e in resume.projects:
            _entry(doc, e, layout)

    if resume.education:
        _header(doc, "Education", layout)
        for ed in resume.education:
            rest = f" — {ed.location}" if ed.location else ""
            _left_right(doc, ed.institution, rest, date_range(ed.start_date, ed.end_date), layout)
            line = degree_line(ed.degree, ed.field_of_study)
            extras = ([f"GPA: {ed.gpa}"] if ed.gpa else []) + list(ed.details)
            if extras:
                line += " · " + " · ".join(extras)
            p = doc.add_paragraph()
            _fmt(p, layout)
            _add_run(p, line, layout)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path
