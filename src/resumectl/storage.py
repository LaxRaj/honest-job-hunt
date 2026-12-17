"""Atomic, crash-safe YAML/JSON persistence."""

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import LiteralScalarString

from .schemas import MasterProfile, StandoutRubric, TailoredResume

M = TypeVar("M", bound=BaseModel)


def _yaml() -> YAML:
    y = YAML()
    y.default_flow_style = False
    y.allow_unicode = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def atomic_write_text(path: Path, text: str) -> None:
    """Write to a temp file in the same directory, fsync, then os.replace (atomic on POSIX)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _literalize(obj: Any) -> Any:
    """Use YAML block scalars for multi-line strings so diffs stay readable."""
    if isinstance(obj, dict):
        return {k: _literalize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_literalize(v) for v in obj]
    if isinstance(obj, str) and "\n" in obj:
        return LiteralScalarString(obj)
    return obj


def dump_yaml(data: Any) -> str:
    buf = io.StringIO()
    _yaml().dump(_literalize(data), buf)
    return buf.getvalue()


def load_yaml(path: Path) -> Any:
    with open(path, encoding="utf-8") as fh:
        return YAML(typ="safe").load(fh)


def save_model_yaml(path: Path, model: BaseModel) -> None:
    atomic_write_text(path, dump_yaml(model.model_dump(mode="json")))


def load_model_yaml(path: Path, cls: type[M]) -> M:
    return cls.model_validate(load_yaml(path) or {})


# ---- profile


def save_profile(path: Path, profile: MasterProfile) -> None:
    for b in profile.brags:
        b.refresh_completeness()
    save_model_yaml(path, profile)


def load_profile(path: Path) -> MasterProfile:
    profile = load_model_yaml(path, MasterProfile)
    for b in profile.brags:
        b.refresh_completeness()
    return profile


# ---- rubric


def save_rubric(path: Path, rubric: StandoutRubric) -> None:
    save_model_yaml(path, rubric)


def load_rubric(path: Path) -> StandoutRubric:
    return load_model_yaml(path, StandoutRubric)


# ---- tailored (frozen JSON snapshot)


def save_tailored(path: Path, resume: TailoredResume) -> None:
    atomic_write_text(path, resume.model_dump_json(indent=2) + "\n")


def load_tailored(path: Path) -> TailoredResume:
    return TailoredResume.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))


# ---- merging (ingest)


def merge_profile(existing: MasterProfile, incoming: MasterProfile) -> tuple[MasterProfile, list[str]]:
    """Merge without clobbering user-curated data. Returns (merged, ids_of_new_brags).

    - contact: fill only empty fields; links are unioned.
    - brags: new ids appended; existing ids only get empty fields filled / lists unioned.
    """
    merged = existing.model_copy(deep=True)

    c = merged.contact
    for field in ("email", "phone", "location"):
        if not getattr(c, field) and getattr(incoming.contact, field):
            setattr(c, field, getattr(incoming.contact, field))
    if not c.name.strip():
        c.name = incoming.contact.name
    c.links = {**incoming.contact.links, **c.links}

    if not merged.career_narrative.strip():
        merged.career_narrative = incoming.career_narrative

    for cat, skills in incoming.skills_inventory.items():
        cur = merged.skills_inventory.setdefault(cat, [])
        lower = {s.lower() for s in cur}
        cur.extend(s for s in skills if s.lower() not in lower)

    known_edu = {(e.institution.lower(), e.degree.lower()) for e in merged.education}
    merged.education.extend(
        e for e in incoming.education if (e.institution.lower(), e.degree.lower()) not in known_edu
    )

    new_ids: list[str] = []
    for nb in incoming.brags:
        cur = merged.brag(nb.id)
        if cur is None:
            merged.brags.append(nb.model_copy(deep=True))
            new_ids.append(nb.id)
            continue
        for field in ("context_problem", "business_impact", "ownership_level", "raw_dump", "location"):
            if not (getattr(cur, field) or "").strip() and getattr(nb, field):
                setattr(cur, field, getattr(nb, field))
        for field in ("technical_mechanisms", "metrics_and_proxies", "defensibility_notes"):
            lst = getattr(cur, field)
            lst.extend(x for x in getattr(nb, field) if x not in lst)

    for b in merged.brags:
        b.refresh_completeness()
    return merged, new_ids
