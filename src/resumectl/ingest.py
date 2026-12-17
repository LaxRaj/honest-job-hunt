"""Parse .pdf/.docx/.md/.txt into a MasterProfile (LLM extraction, no invented facts)."""

from __future__ import annotations

from pathlib import Path

from .agents.llm import ModelLike, run_structured
from .prompts.interrogator import INGEST_SYSTEM
from .schemas import ContactInfo, IngestResult, MasterProfile, slugify, unique_slug
from .storage import merge_profile

SUPPORTED = {".pdf", ".docx", ".md", ".markdown", ".txt"}


class IngestError(RuntimeError):
    pass


def extract_text(path: Path) -> str:
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in SUPPORTED:
        raise IngestError(f"Unsupported file type '{ext}'. Use one of: {', '.join(sorted(SUPPORTED))}")
    if ext == ".pdf":
        import pymupdf

        with pymupdf.open(path) as doc:
            text = "\n".join(page.get_text("text") for page in doc)
    elif ext == ".docx":
        from docx import Document

        doc = Document(str(path))
        chunks = [p.text for p in doc.paragraphs]
        for table in doc.tables:  # old resumes often hide content in tables
            for row in table.rows:
                chunks.append(" | ".join(c.text for c in row.cells))
        text = "\n".join(chunks)
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    text = text.strip()
    if not text:
        raise IngestError(f"No extractable text in {path} (scanned PDF? try exporting as .docx or .txt).")
    return text


def extract_profile(text: str, model: ModelLike) -> IngestResult:
    prompt = f"Extract the Master Profile from this document:\n\n<document>\n{text}\n</document>"
    return run_structured(IngestResult, INGEST_SYSTEM, prompt, model)


def _normalize_ids(result: IngestResult, existing: set[str]) -> None:
    """Make every incoming id a valid, unique slug (models sometimes return junk ids)."""
    used: set[str] = set()  # ids taken by earlier entries in THIS import
    for b in result.brags:
        base = b.id if b.id and b.id == slugify(b.id, 12) else slugify(f"{b.organization} {b.title}", 4)
        # matching an existing profile id is intentional (merge); colliding within the import is not
        b.id = unique_slug(base, used)
        used.add(b.id)
        b.refresh_completeness()


CONTACT_PROPS = {
    "full name": {"type": "string", "description": "Find the full name of the person this resume belongs to"},
    "email": {"type": "string", "description": "Find the person's email address"},
    "phone": {"type": "string", "description": "Find the person's phone number"},
    "location": {"type": "string", "description": "Find the city and state or country where the person lives"},
    "linkedin": {"type": "string", "description": "Find the person's LinkedIn profile URL"},
    "github": {"type": "string", "description": "Find the person's GitHub profile URL"},
}
EDU_PROPS = {"education": {"type": "array", "items": {"type": "object", "properties": {
    "institution": {"type": "string", "description": "the university or school name"},
    "degree": {"type": "string", "description": "the degree, e.g. Bachelor of Science, MS, PhD"},
    "field_of_study": {"type": "string", "description": "the major or field"},
    "start_date": {"type": "string", "description": "start date as written"},
    "end_date": {"type": "string", "description": "end or graduation date as written"},
    "gpa": {"type": "string", "description": "GPA as written"}}},
    "description": "Find each school or university the person attended, with degree, field and dates"}}


def _verbatim(v, text: str) -> str | None:
    """Keep a value only if it is literally in the document (whitespace-insensitive)."""
    import re as _re

    if not isinstance(v, str) or not v.strip():
        return None
    squash = lambda s: _re.sub(r"\s+", " ", s).strip().lower()
    return v.strip() if squash(v) in squash(text) else None


def refine_with_scaledown(result: IngestResult, text: str) -> IngestResult:
    """Two narrow ScaleDown calls (contact scalars; education list). A value replaces Claude's only when it is copied
    verbatim from the document, so nothing can be invented. Claude keeps the brags, narrative and skills."""
    from .agents import scaledown as sd

    c = sd.extract(text[:20000], CONTACT_PROPS, purpose="ingest: contact")
    first = lambda k: next((x for x in (c.get(k) or []) if _verbatim(x, text)), None)
    contact = result.contact or ContactInfo(name="")
    contact.name = first("full name") or contact.name
    contact.email = first("email") or contact.email
    contact.phone = first("phone") or contact.phone
    contact.location = first("location") or contact.location
    for label in ("linkedin", "github"):
        url = first(label)
        if url:
            contact.links[label] = url if url.startswith("http") else f"https://{url}"
    result.contact = contact

    e = sd.extract(text[:20000], EDU_PROPS, purpose="ingest: education")
    entries = [x for x in (e.get("education") or []) if isinstance(x, dict) and _verbatim(x.get("institution"), text)]
    if entries:
        from .schemas import EducationEntry

        old = {ed.institution.lower(): ed for ed in result.education}
        new = []
        for x in entries:
            prev = old.get(x["institution"].strip().lower())
            new.append(EducationEntry(
                institution=x["institution"].strip(), degree=_verbatim(x.get("degree"), text) or (prev.degree if prev else ""),
                field_of_study=_verbatim(x.get("field_of_study"), text) or (prev.field_of_study if prev else None),
                start_date=_verbatim(x.get("start_date"), text) or (prev.start_date if prev else None),
                end_date=_verbatim(x.get("end_date"), text) or (prev.end_date if prev else None),
                gpa=_verbatim(x.get("gpa"), text) or (prev.gpa if prev else None),
                details=prev.details if prev else []))
        known = {n.institution.lower() for n in new}
        result.education = new + [ed for ed in result.education if ed.institution.lower() not in known]
    return result


def ingest_into(profile: MasterProfile | None, path: Path, model: ModelLike,
                use_scaledown: bool = False) -> tuple[MasterProfile, list[str], IngestResult]:
    """Returns (merged_profile, new_brag_ids, raw_result). Does not write to disk."""
    text = extract_text(path)
    result = extract_profile(text, model)
    if use_scaledown:
        from .agents.scaledown import ScaleDownError

        try:
            result = refine_with_scaledown(result, text)
        except ScaleDownError:
            pass  # Claude's extraction stands
    _normalize_ids(result, profile.brag_ids if profile else set())
    incoming = MasterProfile(
        contact=result.contact or ContactInfo(name=profile.contact.name if profile else ""),
        career_narrative=result.career_narrative,
        skills_inventory=result.skills_inventory,
        education=result.education,
        brags=result.brags,
    )
    if profile is None:
        return incoming, [b.id for b in incoming.brags], result
    merged, new_ids = merge_profile(profile, incoming)
    return merged, new_ids, result
