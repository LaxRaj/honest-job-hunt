import json

import pytest
from typer.testing import CliRunner

from conftest import FIXTURES, requires_typst
from resumectl.cli import app
from resumectl.storage import load_profile, load_rubric

runner = CliRunner()
COMMANDS = ["init", "ingest", "grill", "target", "build", "render", "audit", "demo"]


def test_root_help_lists_every_command():
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for c in COMMANDS:
        assert c in res.output


@pytest.mark.parametrize("cmd", COMMANDS)
def test_subcommand_help(cmd):
    res = runner.invoke(app, [cmd, "--help"])
    assert res.exit_code == 0, res.output
    assert "Usage" in res.output


def test_missing_api_key_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("RESUMECTL_DEMO", raising=False)
    monkeypatch.setenv("RESUMECTL_MODEL", "anthropic:claude-sonnet-5-5")
    res = runner.invoke(app, ["target", "--role", "SWE", "--offline", "-y"])
    assert res.exit_code == 1
    assert "ANTHROPIC_API_KEY" in res.output and "--dry-run" in res.output


def test_build_without_profile_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["build", "--target", "x", "--dry-run", "--no-review"])
    assert res.exit_code == 1 and "resumectl init" in res.output


def test_unknown_target_lists_known(workspace, monkeypatch):
    monkeypatch.chdir(workspace.root)
    res = runner.invoke(app, ["build", "--target", "nope", "--dry-run", "--no-review"])
    assert res.exit_code == 1 and "founding-engineer-applied-ai-series-a" in res.output


@requires_typst
def test_end_to_end_dry_run_flow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    res = runner.invoke(app, ["init", "--name", "Sam Lee", "--email", "sam@example.com",
                              "--github", "https://github.com/samlee"])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "data" / "profile.yaml").exists() and (tmp_path / "builds").is_dir()

    notes = tmp_path / "notes.md"
    notes.write_text("Payments platform work\nCut refund processing from 3 days to 4 hours for 12k merchants.\n")
    res = runner.invoke(app, ["ingest", str(notes), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "Imported 1 new entry" in res.output and "grill --id imported-notes" in res.output

    res = runner.invoke(app, ["grill", "--id", "imported-notes", "--dry-run"], input=(
        "Cut refund processing from 3 days to 4 hours for ~12k merchants\n"
        "Refunds were batch CSV jobs run by hand by 2 ops people\n"
        "/done\n"))
    assert res.exit_code == 0, res.output
    assert "New ammunition" in res.output
    brag = load_profile(tmp_path / "data" / "profile.yaml").brag("imported-notes")
    assert brag.metrics_and_proxies == ["Cut refund processing from 3 days to 4 hours for ~12k merchants"]
    assert brag.business_impact.startswith("Refunds were batch")  # 2nd question targeted 'impact'

    res = runner.invoke(app, ["target", "--role", "Founding Engineer", "--company", "Series A AI startup",
                              "--jd", str(FIXTURES / "sample_jd.txt"), "--dry-run", "-y"])
    assert res.exit_code == 0, res.output
    slug = "founding-engineer-series-a-ai-startup"
    rubric = load_rubric(tmp_path / "data" / "targets" / f"{slug}.yaml")
    assert "FastAPI" in rubric.must_have_keywords and rubric.raw_jd

    out = tmp_path / "builds" / "e2e"
    res = runner.invoke(app, ["build", "--target", slug, "--dry-run", "--no-review", "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert "Build complete" in res.output and "PASS" in res.output
    for f in ("tailored.json", "resume.docx", "resume.pdf", "interview_cheat_sheet.md"):
        assert (out / f).exists(), f

    # hand-edit tailored.json, re-render with zero LLM calls
    data = json.loads((out / "tailored.json").read_text())
    data["summary"] = "Payments engineer who cut refund processing from 3 days to 4 hours for ~12k merchants."
    (out / "tailored.json").write_text(json.dumps(data))
    res = runner.invoke(app, ["render", str(out / "tailored.json")])
    assert res.exit_code == 0, res.output
    res = runner.invoke(app, ["audit", str(out / "resume.pdf"), "--target", slug])
    assert res.exit_code == 0, res.output
    assert "coverage" in res.output


@requires_typst
def test_demo_command(tmp_path):
    res = runner.invoke(app, ["demo", str(tmp_path / "d")])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "d" / "builds" / "demo" / "resume.pdf").exists()
    assert "Demo complete" in res.output
