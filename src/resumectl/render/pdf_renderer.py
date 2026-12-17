"""PDF compilation: Typst primary, headless LibreOffice fallback. LLM-free."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from ..config import TYPST_INSTALL_HINT, soffice_binary, typst_available
from ..schemas import TailoredResume
from .layout import Layout


class RenderError(RuntimeError):
    pass


@dataclass
class PdfResult:
    path: Path
    engine: str  # "typst" | "libreoffice"
    hint: str | None = None


def template_path() -> Path:
    return Path(str(resources.files("resumectl.render") / "templates" / "resume.typ"))


def _typst(resume: TailoredResume, out_pdf: Path, layout: Layout) -> None:
    cmd = [
        "typst", "compile",
        "--input", "data=" + resume.model_dump_json(),
        "--input", "layout=" + json.dumps(layout.as_dict()),
        str(template_path()), str(out_pdf),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RenderError(f"typst compile failed:\n{proc.stderr.strip()}")


def _libreoffice(docx_path: Path, out_pdf: Path) -> None:
    soffice = soffice_binary()
    if not soffice:
        raise RenderError(
            "Cannot produce a PDF: neither `typst` nor LibreOffice (`soffice`) is installed.\n"
            + TYPST_INSTALL_HINT
        )
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmp, str(docx_path)],
            capture_output=True, text=True, timeout=120,
        )
        produced = Path(tmp) / (docx_path.stem + ".pdf")
        if proc.returncode != 0 or not produced.exists():
            raise RenderError(f"LibreOffice conversion failed:\n{proc.stderr.strip() or proc.stdout.strip()}")
        shutil.move(str(produced), out_pdf)


def render_pdf(
    resume: TailoredResume,
    out_pdf: Path,
    layout: Layout | None = None,
    docx_path: Path | None = None,
    engine: str = "auto",
) -> PdfResult:
    layout = (layout or Layout()).clamped()
    out_pdf = Path(out_pdf)
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    if engine in ("auto", "typst") and typst_available():
        _typst(resume, out_pdf, layout)
        return PdfResult(out_pdf, "typst")
    if engine == "typst":
        raise RenderError("`typst` not found on PATH. " + TYPST_INSTALL_HINT)
    if docx_path is None:
        raise RenderError("LibreOffice fallback needs the rendered .docx path.")
    _libreoffice(Path(docx_path), out_pdf)
    return PdfResult(out_pdf, "libreoffice", hint="Rendered via LibreOffice fallback. " + TYPST_INSTALL_HINT)
