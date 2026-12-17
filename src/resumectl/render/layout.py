"""Shared layout constants + helpers so DOCX and Typst stay visually identical. LLM-free."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from ..schemas import ContactInfo

SECTION_ORDER = ("SUMMARY", "SKILLS", "EXPERIENCE", "PROJECTS", "EDUCATION")

MIN_BODY_PT = 9.5
MIN_MARGIN_IN = 0.45
MAX_BODY_PT = 11.5
MAX_MARGIN_IN = 0.9
FONT_CHAIN = ("Inter", "Calibri", "Arial", "Helvetica")


@dataclass(frozen=True)
class Layout:
    body_pt: float = 10.0
    name_pt: float = 17.0
    header_pt: float = 10.5
    margin_in: float = 0.55
    line_height: float = 1.15
    page_width_in: float = 8.5
    page_height_in: float = 11.0
    gap: float = 1.0  # multiplier on the space between sections, entries and bullets

    def clamped(self) -> "Layout":
        """Hard floor: never below 9.5pt body or 0.45in margins. Ceilings keep a sparse resume from looking padded."""
        return Layout(
            body_pt=min(max(self.body_pt, MIN_BODY_PT), MAX_BODY_PT),
            name_pt=min(max(self.name_pt, 16.0), 20.0),
            header_pt=min(max(self.header_pt, 10.5), 12.0),
            margin_in=min(max(self.margin_in, MIN_MARGIN_IN), MAX_MARGIN_IN),
            line_height=min(max(self.line_height, 1.12), 1.22),
            page_width_in=8.5,
            page_height_in=11.0,
            gap=min(max(self.gap, 0.75), 2.2),
        )

    def as_dict(self) -> dict:
        return asdict(self.clamped())


# Single-column, ATS-safe variations: only type size, margins and breathing room change, never the structure.
# Ordered roomiest first; auto-fit picks the roomiest one that still fits the page target.
PRESETS: dict[str, Layout] = {
    "airy": Layout(body_pt=11.5, name_pt=20.0, header_pt=12.0, margin_in=0.9, line_height=1.22, gap=2.1),
    "spacious": Layout(body_pt=11.0, name_pt=19.0, header_pt=11.5, margin_in=0.8, line_height=1.2, gap=1.65),
    "roomy": Layout(body_pt=10.5, name_pt=18.0, header_pt=11.0, margin_in=0.65, line_height=1.17, gap=1.3),
    "standard": Layout(),
    "compact": Layout(body_pt=9.5, name_pt=16.0, header_pt=10.5, margin_in=0.5, line_height=1.12, gap=0.8),
}
PRESET_LABELS = {
    "airy": "Airy: big type, wide margins (for a short resume)",
    "spacious": "Spacious: larger type, more space between roles",
    "roomy": "Roomy: slightly larger type and spacing",
    "standard": "Standard",
    "compact": "Compact: smallest readable type (9.5pt), tight spacing",
}


def preset(name: str | None) -> Layout:
    return PRESETS.get(name or "standard", PRESETS["standard"])


def clean_link_text(url: str) -> str:
    """https://www.linkedin.com/in/user/ -> linkedin.com/in/user"""
    text = re.sub(r"^[a-z]+://", "", url.strip(), flags=re.I)
    text = re.sub(r"^www\.", "", text, flags=re.I)
    return text.rstrip("/")


def normalize_url(url: str) -> str:
    url = url.strip()
    if url.startswith("mailto:") or re.match(r"^[a-z]+://", url, re.I):
        return url
    return "https://" + url


def contact_items(c: ContactInfo) -> list[tuple[str, str | None]]:
    """Ordered (display_text, href) pairs for the contact line."""
    items: list[tuple[str, str | None]] = []
    if c.email:
        items.append((c.email, f"mailto:{c.email}"))
    if c.phone:
        items.append((c.phone, None))
    if c.location:
        items.append((c.location, None))
    for _label, url in c.links.items():
        if url:
            items.append((clean_link_text(url), normalize_url(url)))
    return items


def date_range(start: str | None, end: str | None) -> str:
    start, end = (start or "").strip(), (end or "").strip()
    if start and end:
        return f"{start} – {end}"
    return start or end


def degree_line(degree: str, field: str | None) -> str:
    return f"{degree} {field}".strip() if not field else f"{degree}, {field}"
