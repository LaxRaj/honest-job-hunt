"""Page-count check, compression loop, and ATS text-extraction audit. LLM-free.

The only LLM touchpoint is the optional ``shorten_fn`` callback injected by the caller.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pymupdf
from docx import Document

from ..schemas import BulletDraft, StandoutRubric, TailoredResume
from .docx_renderer import render_docx
from .layout import PRESETS, SECTION_ORDER, Layout, preset
from .pdf_renderer import render_pdf

MIN_BULLETS_PER_ENTRY = 2

ShortenFn = Callable[[list[BulletDraft]], list[str]]


# --------------------------------------------------------------------------- rendering


@dataclass
class RenderOutput:
    docx: Path
    pdf: Path
    engine: str
    pages: int
    hint: str | None = None


def render_all(resume: TailoredResume, out_dir: Path, layout: Layout | None = None) -> RenderOutput:
    """Render resume.docx and resume.pdf from the same TailoredResume (always kept in sync)."""
    out_dir = Path(out_dir)
    docx_path = render_docx(resume, out_dir / "resume.docx", layout)
    pdf = render_pdf(resume, out_dir / "resume.pdf", layout, docx_path=docx_path)
    return RenderOutput(docx_path, pdf.path, pdf.engine, page_count(pdf.path), pdf.hint)


def page_count(pdf_path: Path) -> int:
    with pymupdf.open(pdf_path) as doc:
        return doc.page_count


def extract_text(pdf_path: Path) -> str:
    with pymupdf.open(pdf_path) as doc:
        return "\n".join(page.get_text("text", sort=False) for page in doc)


def overflow_lines(pdf_path: Path, target_pages: int) -> int:
    """Number of text lines that spilled past ``target_pages``."""
    n = 0
    with pymupdf.open(pdf_path) as doc:
        for page in list(doc)[target_pages:]:
            for block in page.get_text("dict")["blocks"]:
                n += len(block.get("lines", []))
    return n


def page_fill(pdf_path: Path, margin_in: float = 0.55) -> float:
    """How much of the document is used, in pages: 0.62 = 62% of one page; 1.4 = a full page plus 40% of a second."""
    with pymupdf.open(pdf_path) as doc:
        last = doc[doc.page_count - 1]
        bottoms = [b["bbox"][3] for b in last.get_text("dict")["blocks"] if b.get("lines")]
        margin = margin_in * 72
        usable = last.rect.height - 2 * margin
        used = (max(bottoms) - margin) / usable if bottoms else 0.0
        return round(doc.page_count - 1 + min(max(used, 0.0), 1.0), 3)


@dataclass
class LayoutFit:
    name: str
    output: RenderOutput
    fill: float  # pages used, see page_fill

    @property
    def free_lines(self) -> int:
        """Roughly how many body lines of the last page are still empty at the standard layout."""
        return max(0, int((math.ceil(self.fill) - self.fill) * 58))


def auto_layout(resume: TailoredResume, out_dir: Path, target_pages: int = 1) -> LayoutFit:
    """Render with the roomiest preset that still fits ``target_pages``: a short resume gets larger type and
    more breathing room instead of a half-empty page; a long one tightens down to compact before overflowing.
    Every preset stays single-column and ATS-safe. The files left on disk are the chosen layout's."""
    fit = None
    for name in PRESETS:  # roomiest first
        out = render_all(resume, out_dir, preset(name))
        fit = LayoutFit(name, out, page_fill(out.pdf, preset(name).clamped().margin_in))
        if out.pages <= target_pages:
            return fit
    return fit  # even compact overflows: caller warns


def render_with(resume: TailoredResume, out_dir: Path, layout_name: str) -> LayoutFit:
    out = render_all(resume, out_dir, preset(layout_name))
    return LayoutFit(layout_name, out, page_fill(out.pdf, preset(layout_name).clamped().margin_in))


# --------------------------------------------------------------------------- compression


@dataclass
class FitReport:
    target_pages: int
    final_pages: int
    iterations: int = 0
    actions: list[str] = field(default_factory=list)
    output: RenderOutput | None = None

    @property
    def fits(self) -> bool:
        return self.final_pages <= self.target_pages


def _droppable(resume: TailoredResume) -> list[tuple[int, int, BulletDraft]]:
    """(section_idx, bullet_idx, bullet) for bullets whose entry keeps >= 2 after removal."""
    out = []
    for si, sec in enumerate(resume.sections()):
        if len(sec.bullets) > MIN_BULLETS_PER_ENTRY:
            out.extend((si, bi, b) for bi, b in enumerate(sec.bullets))
    return out


CHARS_PER_LINE = 100  # ~10pt sans on Letter with 0.55in margins, after the bullet indent


def bullet_lines(text: str) -> int:
    return max(1, math.ceil(len(text) / CHARS_PER_LINE))


def drop_lowest_priority(resume: TailoredResume, lines_needed: int = 0) -> list[BulletDraft]:
    """Drop lowest-priority bullets (ties: longest first) until ~lines_needed rendered lines are freed
    (always at least one bullet). Never takes an entry below 2 bullets."""
    dropped: list[BulletDraft] = []
    freed = 0
    while True:
        cands = _droppable(resume)
        if not cands:
            break
        si, bi, b = min(cands, key=lambda t: (t[2].priority_score, -len(t[2].text)))
        resume.sections()[si].bullets.pop(bi)
        dropped.append(b)
        freed += bullet_lines(b.text)
        if freed >= lines_needed:
            break
    return dropped


def shorten_longest(resume: TailoredResume, shorten_fn: ShortenFn, n: int = 3) -> list[tuple[str, str]]:
    """Ask the injected shortener to trim the n longest bullets. Only accepts strictly shorter text
    that preserves every number in the original."""
    bullets = sorted((b for _, b in resume.all_bullets()), key=lambda b: len(b.text), reverse=True)[:n]
    if not bullets:
        return []
    new_texts = shorten_fn(bullets)
    changes = []
    for b, new in zip(bullets, new_texts):
        new = (new or "").strip()
        nums = re.findall(r"\d[\d.,]*", b.text)
        if new and len(new) < len(b.text) and all(x in new for x in nums):
            changes.append((b.text, new))
            b.text = new
    return changes


def fit_to_pages(
    resume: TailoredResume,
    out_dir: Path,
    target_pages: int = 1,
    shorten_fn: ShortenFn | None = None,
    layout: Layout | None = None,
    max_iterations: int = 3,
    on_render: Callable[[TailoredResume], None] | None = None,
) -> FitReport:
    """Render, then compress until the PDF fits ``target_pages`` (max ``max_iterations`` passes).

    Pass 1: shorten the 3 longest bullets via ``shorten_fn`` (skipped if none given).
    Pass 2+: drop the lowest-priority bullet(s), keeping >= 2 bullets per entry.
    Every pass re-renders BOTH .docx and .pdf. Fonts/margins are never shrunk.
    ``resume`` is mutated in place so the caller's tailored.json matches the final documents.
    """
    if on_render:
        on_render(resume)
    out = render_all(resume, out_dir, layout)
    report = FitReport(target_pages, out.pages, output=out)

    while out.pages > target_pages and report.iterations < max_iterations:
        report.iterations += 1
        acted = False
        if report.iterations == 1 and shorten_fn is not None:
            changes = shorten_longest(resume, shorten_fn)
            if changes:
                acted = True
                saved = sum(len(a) - len(b) for a, b in changes)
                report.actions.append(f"pass {report.iterations}: shortened {len(changes)} bullets (-{saved} chars)")
        if not acted:
            dropped = drop_lowest_priority(resume, lines_needed=overflow_lines(out.pdf, target_pages))
            if not dropped:
                report.actions.append(f"pass {report.iterations}: nothing left to drop (all entries at 2 bullets)")
                break
            report.actions.append(
                f"pass {report.iterations}: dropped {len(dropped)} lowest-priority bullet(s) "
                f"(priority {', '.join(str(b.priority_score) for b in dropped)})"
            )
        if on_render:
            on_render(resume)
        out = render_all(resume, out_dir, layout)
        report.final_pages = out.pages
        report.output = out
    return report


# --------------------------------------------------------------------------- ATS audit


@dataclass
class AuditReport:
    pages: int
    chars: int
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    keywords_matched: list[str] = field(default_factory=list)
    keywords_missing: list[str] = field(default_factory=list)
    slop_hits: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def coverage(self) -> str:
        total = len(self.keywords_matched) + len(self.keywords_missing)
        return f"{len(self.keywords_matched)} / {total}"


def keyword_in_text(keyword: str, text: str) -> bool:
    kw = re.escape(keyword.strip()).replace(r"\ ", r"[\s\-]+")
    return re.search(rf"(?<![A-Za-z0-9]){kw}(?![A-Za-z0-9])", text, re.I) is not None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def ats_audit(
    pdf_path: Path,
    rubric: StandoutRubric | None = None,
    target_pages: int | None = 1,
    expected_name: str | None = None,
    contact_markers: list[str] | None = None,
) -> AuditReport:
    text = extract_text(pdf_path)
    rep = AuditReport(pages=page_count(pdf_path), chars=len(text.strip()))

    if rep.chars < 50:
        rep.errors.append("PDF has little or no extractable text (scanned/image PDF or broken fonts).")
        return rep
    if rep.chars < 600:
        rep.warnings.append(f"Only {rep.chars} characters of text — the resume looks very thin.")
    if "�" in text or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
        rep.errors.append("Extracted text contains replacement/control characters (font encoding issue).")
    if re.search(r"\(cid:\d+\)", text):
        rep.errors.append("Extracted text contains (cid:N) glyph codes — font is not text-mappable.")

    if target_pages is not None and rep.pages > target_pages:
        rep.errors.append(f"PDF is {rep.pages} pages; target is {target_pages}.")

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    low = _norm(text)

    # Reading order: Name -> Contact -> Section headers (canonical order)
    if expected_name:
        first = lines[0] if lines else ""
        if _norm(first) != _norm(expected_name):
            rep.errors.append(f"First extracted line is {first!r}, expected the name {expected_name!r}.")
    header_pos = {h: next((i for i, ln in enumerate(lines) if ln == h), None) for h in SECTION_ORDER}
    present = [(h, i) for h, i in header_pos.items() if i is not None]
    if not present:
        rep.errors.append("No standard section headers (SKILLS / EXPERIENCE / ...) found in extracted text.")
    else:
        positions = [i for _, i in present]
        if positions != sorted(positions):
            rep.errors.append("Section headers extract out of order: " + " → ".join(h for h, _ in sorted(present, key=lambda t: t[1])))
        first_header = min(positions)
        for m in contact_markers or []:
            idx = next((i for i, ln in enumerate(lines) if m.lower() in ln.lower()), None)
            if idx is None:
                rep.warnings.append(f"Contact detail {m!r} not found in extracted text.")
            elif idx > first_header:
                rep.errors.append(f"Contact detail {m!r} appears after the first section header.")
        for must in ("EXPERIENCE",):
            if header_pos[must] is None:
                rep.warnings.append(f"Missing {must} section header.")

    if rubric:
        for kw in rubric.must_have_keywords:
            (rep.keywords_matched if keyword_in_text(kw, low) else rep.keywords_missing).append(kw)

    from ..validator import scan_text_for_slop  # local import: validator is LLM-free too

    rep.slop_hits = scan_text_for_slop(text)
    if rep.slop_hits:
        rep.warnings.append("AI-slop terms present: " + ", ".join(sorted(set(rep.slop_hits))))
    return rep


def docx_audit(docx_path: Path) -> list[str]:
    """Return ATS 'trap' defects in a .docx: tables, header/footer text, text boxes, images."""
    doc = Document(str(docx_path))
    issues = []
    if doc.tables:
        issues.append(f"{len(doc.tables)} table(s) found — tables scramble legacy ATS parsers.")
    for sec in doc.sections:
        for part_name in ("header", "footer"):
            part = getattr(sec, part_name)
            if any(p.text.strip() for p in part.paragraphs):
                issues.append(f"Text found in Word {part_name} — many ATS parsers ignore it.")
    body = doc.element.body.xml
    if "w:txbxContent" in body or "v:textbox" in body:
        issues.append("Text box found — ATS parsers often skip text boxes.")
    if "<w:drawing" in body or "<w:pict" in body:
        issues.append("Image/graphic found in body.")
    if any(int(n) > 1 for n in re.findall(r'<w:cols\b[^>]*\bw:num="(\d+)"', body)):
        issues.append("Multi-column section layout found.")
    return issues
