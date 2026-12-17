import os
import shutil
from pathlib import Path

import pytest

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.pop("SCALEDOWN_API_KEY", None)   # tests never call the real ScaleDown API (fake transports only)

FIXTURES = Path(__file__).parent / "fixtures"

requires_typst = pytest.mark.skipif(shutil.which("typst") is None, reason="typst not installed")


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def profile():
    from resumectl.storage import load_profile

    return load_profile(FIXTURES / "sample_profile.yaml")


@pytest.fixture
def rubric():
    from resumectl.storage import load_rubric

    return load_rubric(FIXTURES / "sample_rubric.yaml")


@pytest.fixture
def tailored():
    from resumectl.storage import load_tailored

    return load_tailored(FIXTURES / "sample_tailored.json")


@pytest.fixture
def workspace(tmp_path: Path):
    """An initialized workspace with the sample profile + rubric copied in."""
    from resumectl.config import Settings

    s = Settings(root=tmp_path, model="test")
    s.ensure_workspace()
    shutil.copy(FIXTURES / "sample_profile.yaml", s.profile_path)
    shutil.copy(FIXTURES / "sample_rubric.yaml", s.target_path("founding-engineer-applied-ai-series-a"))
    return s
