"""Typer app & subcommand wiring."""

from __future__ import annotations

import os
import shutil
import sys
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Iterator, Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .config import TYPST_INSTALL_HINT, ConfigError, Settings, get_settings, typst_available

app = typer.Typer(
    name="resumectl",
    help="Interactive CLI resume compiler & hype engine.\n\n"
    "Workflow: [bold]init[/] → [bold]ingest[/] / [bold]grill[/] → [bold]target[/] → [bold]build[/] → "
    "([bold]render[/] | [bold]audit[/]).  Try [bold]resumectl demo[/] for a zero-setup walkthrough.\n\n"
    "Job search: [bold]setup-apply[/] → [bold]hunt[/] (discover → fetch → score → tailor → apply) → "
    "[bold]apply status[/] / [bold]answers[/] / [bold]apply manual[/].",
    no_args_is_help=True,
    rich_markup_mode="rich",
    pretty_exceptions_show_locals=False,
    add_completion=False,
)
console = Console()
err = Console(stderr=True)

DRY_RUN_HELP = "Use the offline demo model instead of a real LLM (no API key needed). Also: RESUMECTL_DEMO=1."


def _fail(msg: str, code: int = 1) -> None:
    err.print(f"[bold red]error:[/] {msg}")
    raise typer.Exit(code)


@contextmanager
def guarded() -> Iterator[None]:
    """Turn known failures into clear one-line errors + non-zero exit codes (no tracebacks, no silence)."""
    from .agents.llm import LLMError
    from .ingest import IngestError
    from .render.pdf_renderer import RenderError
    from .validator import ValidationFailed

    try:
        yield
    except ConfigError as e:
        _fail(str(e), 1)
    except ValidationFailed as e:
        err.print(f"[bold red]Validation failed after {e.attempts} attempt(s).[/] Nothing was written. Exact errors:")
        for i in e.issues:
            err.print(f"  [red]✗[/] {i}")
            if i.text:
                err.print(f"      [dim]{i.text}[/]")
        raise typer.Exit(3)
    except LLMError as e:
        _fail(f"LLM call failed: {e}", 4)
    except (IngestError, RenderError) as e:
        _fail(str(e), 5)


def resolve_model(settings: Settings, dry_run: bool, purpose: str = "main"):
    """`--dry-run` / RESUMECTL_DEMO=1 → offline demo model; otherwise the configured model string.
    purpose="fit" uses RESUMECTL_FIT_MODEL (high-volume scoring); "light" uses RESUMECTL_LIGHT_MODEL (bulk side tasks)."""
    from .agents.llm import set_usage_log

    set_usage_log(None if (dry_run or os.environ.get("RESUMECTL_DEMO") == "1") else settings.data_dir / "usage.jsonl")
    if dry_run or os.environ.get("RESUMECTL_DEMO") == "1":
        from .agents import scaledown
        from .agents.demo import demo_model, demo_scaledown_transport

        scaledown.set_transport(demo_scaledown_transport)   # dry-run never reaches api.scaledown.ai either

        if purpose == "main":
            console.print("[dim]dry-run: using the offline demo model (no API calls)[/]")
        return demo_model()
    from .config import require_api_key

    from .config import verify_api_key

    name = {"fit": settings.fit_model, "light": settings.light_model}.get(purpose, settings.model)
    require_api_key(name)
    verify_api_key(name)  # one cheap call per process: a bad key fails now, not after minutes of work
    return name


def _load_profile(settings: Settings):
    from .storage import load_profile

    return load_profile(settings.require_profile())


def _load_rubric_or_none(settings: Settings, slug: str | None):
    from .storage import load_rubric

    if not slug:
        return None
    path = settings.target_path(slug)
    if not path.exists():
        known = sorted(p.stem for p in settings.targets_dir.glob("*.yaml")) if settings.targets_dir.exists() else []
        hint = f" Known targets: {', '.join(known)}." if known else ""
        _fail(f"No target '{slug}' at {path}. Run `resumectl target --role ...` first.{hint}")
    return load_rubric(path)


# --------------------------------------------------------------------------- shared printers


def print_render_summary(out, audit, docx_issues: list[str], target_pages: int | None) -> None:
    t = Table(show_header=False, box=None, padding=(0, 2))
    t.add_row("[bold]DOCX[/]", str(out.docx))
    t.add_row("[bold]PDF[/]", f"{out.pdf}  [dim]({out.engine})[/]")
    pages_style = "green" if target_pages is None or out.pages <= target_pages else "red"
    t.add_row("[bold]Pages[/]", f"[{pages_style}]{out.pages}[/]" + (f" / target {target_pages}" if target_pages else ""))
    console.print(t)
    if out.hint:
        console.print(f"[yellow]hint:[/] {out.hint}")
    print_audit(audit, docx_issues)


def print_audit(audit, docx_issues: list[str] | None = None) -> None:
    status = "[bold green]PASS[/]" if audit.ok and not docx_issues else "[bold red]FAIL[/]"
    console.print(f"\n[bold]ATS audit:[/] {status}  ({audit.pages} page(s), {audit.chars} chars extracted)")
    for e in audit.errors:
        console.print(f"  [red]✗[/] {e}")
    for e in docx_issues or []:
        console.print(f"  [red]✗[/] DOCX: {e}")
    for w in audit.warnings:
        console.print(f"  [yellow]![/] {w}")
    if audit.keywords_matched or audit.keywords_missing:
        console.print(f"  JD keyword coverage: [bold]{audit.coverage}[/]")
        if audit.keywords_missing:
            console.print(f"  [dim]missing:[/] {', '.join(audit.keywords_missing)}")


def print_rubric(rubric) -> None:
    head = f"[bold]{rubric.target_role}[/]" + (f"  ·  {rubric.company_or_tier}" if rubric.company_or_tier else "")
    console.print(Panel(f"{head}\n[dim]slug:[/] {rubric.slug}\n\n[bold]Framing angle:[/] {rubric.preferred_framing_angle}",
                        title="Standout Rubric", border_style="magenta"))
    t = Table(show_header=True, header_style="bold", expand=True)
    t.add_column("Problems this hire fixes")
    t.add_column("Top 5% signals")
    t.add_column("Red flags", style="red")
    rows = max(len(rubric.top_problems_to_solve), len(rubric.top_5_percent_signals), len(rubric.weak_framing_red_flags))
    for i in range(rows):
        def g(lst):
            return f"• {lst[i]}" if i < len(lst) else ""
        t.add_row(g(rubric.top_problems_to_solve), g(rubric.top_5_percent_signals), g(rubric.weak_framing_red_flags))
    console.print(t)
    console.print(f"[bold]Must-have keywords:[/] {', '.join(rubric.must_have_keywords)}\n")


def print_brag_status(profile, ids: list[str] | None = None) -> None:
    t = Table(title="Brag Bank signal completeness", header_style="bold")
    t.add_column("id")
    t.add_column("title @ org")
    for slot in ("problem", "mechanisms", "metrics_or_proxy", "impact", "ownership"):
        t.add_column(slot.replace("_or_proxy", "/proxy"), justify="center")
    for b in profile.brags:
        if ids is not None and b.id not in ids:
            continue
        comp = b.compute_signal_completeness()
        t.add_row(b.id, f"{b.title} @ {b.organization}", *("[green]✓[/]" if comp[s] else "[red]·[/]" for s in comp))
    console.print(t)


# --------------------------------------------------------------------------- init / ingest


@app.command()
def init(
    name: Optional[str] = typer.Option(None, help="Full name (skips the prompt)"),
    email: Optional[str] = typer.Option(None),
    phone: Optional[str] = typer.Option(None),
    location: Optional[str] = typer.Option(None),
    github: Optional[str] = typer.Option(None, help="GitHub URL"),
    linkedin: Optional[str] = typer.Option(None, help="LinkedIn URL"),
    website: Optional[str] = typer.Option(None, help="Personal site URL"),
) -> None:
    """Create the workspace (./data/profile.yaml, ./data/targets/, ./builds/) and set up contact info."""
    from .schemas import ContactInfo, MasterProfile
    from .storage import save_profile

    settings = get_settings()
    settings.ensure_workspace()
    if settings.profile_path.exists():
        console.print(f"[green]Workspace ready.[/] Profile already exists at {settings.profile_path}")
        return
    if name is None:
        import questionary

        if not sys.stdin.isatty():
            _fail("No --name given and stdin is not interactive. Pass --name/--email/... flags.")
        ask = lambda q, d=None: (questionary.text(q, default=d or "").ask() or "").strip() or None  # noqa: E731
        name = ask("Full name:")
        if not name:
            _fail("A name is required.")
        email, phone, location = ask("Email:"), ask("Phone:"), ask("City, State:")
        github, linkedin, website = ask("GitHub URL (optional):"), ask("LinkedIn URL (optional):"), ask("Website (optional):")
    links = {k: v for k, v in (("github", github), ("linkedin", linkedin), ("website", website)) if v}
    profile = MasterProfile(contact=ContactInfo(name=name, email=email, phone=phone, location=location, links=links))
    save_profile(settings.profile_path, profile)
    console.print(Panel(f"Profile: {settings.profile_path}\nTargets: {settings.targets_dir}\nBuilds:  {settings.builds_dir}\n\n"
                        "Next: [bold]resumectl ingest my_resume.pdf[/] or [bold]resumectl grill --new[/]",
                        title="[green]Workspace initialized[/]"))
    if not typst_available():
        console.print(f"[yellow]hint:[/] {TYPST_INSTALL_HINT}")


@app.command()
def ingest(
    path: Path = typer.Argument(..., exists=True, dir_okay=False, help=".pdf, .docx, .md or .txt resume / brain dump"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Extract an existing resume or brain dump into the Brag Bank (merges safely, never invents facts)."""
    from .ingest import ingest_into
    from .storage import load_profile, save_profile

    settings = get_settings()
    with guarded():
        settings.ensure_workspace()
        model = resolve_model(settings, dry_run)
        existing = load_profile(settings.profile_path) if settings.profile_path.exists() else None
        with console.status(f"Extracting {path.name}…"):
            from .cli_jobs import _engine

            merged, new_ids, _ = ingest_into(existing, path, model,
                                             use_scaledown=_engine("auto", "ingest", settings, dry_run) == "scaledown")
        if not merged.contact.name:
            _fail("Could not find a name in the document. Run `resumectl init --name ...` first, then ingest.")
        save_profile(settings.profile_path, merged)
    console.print(f"[green]Imported {len(new_ids)} new entr{'y' if len(new_ids) == 1 else 'ies'}[/] into {settings.profile_path}")
    if new_ids:
        print_brag_status(merged, new_ids)
        incomplete = [b.id for b in merged.brags if b.id in new_ids and b.missing_slots]
        if incomplete:
            console.print(f"Grill next: [bold]resumectl grill --id {incomplete[0]}[/]"
                          + (f"  ({len(incomplete) - 1} more incomplete)" if len(incomplete) > 1 else ""))


# --------------------------------------------------------------------------- grill


def _prompt_new_entry(profile):
    import questionary

    from .agents.grill_agent import new_entry_id
    from .schemas import BragEntry

    kind = questionary.select("Type:", choices=["experience", "project", "leadership", "other"]).ask()
    if kind is None:
        raise typer.Exit(1)
    title = questionary.text("Title / role:").ask() or ""
    org = questionary.text("Organization or project name:").ask() or ""
    start = questionary.text("Start (YYYY-MM):").ask() or ""
    end = questionary.text("End (YYYY-MM or Present):", default="Present").ask() or "Present"
    console.print("[bold]Brain dump[/] — describe it however vaguely. Finish with an empty line.")
    lines = []
    while True:
        line = console.input("")
        if not line.strip():
            break
        lines.append(line)
    if not (title and org):
        _fail("Title and organization are required.")
    entry = BragEntry(id=new_entry_id(org, title, start, profile.brag_ids), entry_type=kind, organization=org,
                      title=title, start_date=start, end_date=end, raw_dump="\n".join(lines))
    profile.brags.append(entry.refresh_completeness())
    return entry


@app.command()
def grill(
    id: Optional[str] = typer.Option(None, "--id", help="Brag entry id to interrogate"),
    new: bool = typer.Option(False, "--new", help="Create a new entry from a brain dump, then grill it"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Interrogate one experience, one question at a time, until it has metrics, impact and ownership.

    Type /done to stop or /skip to skip a question. Progress is saved after every answer.
    """
    import questionary

    from .agents.grill_agent import GrillSession
    from .storage import save_profile

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        model = resolve_model(settings, dry_run)
        if new:
            entry = _prompt_new_entry(profile)
            save_profile(settings.profile_path, profile)
            id = entry.id
        if id is None:
            if not profile.brags:
                _fail("Your Brag Bank is empty. Use `resumectl ingest <file>` or `resumectl grill --new`.")
            ranked = sorted(profile.brags, key=lambda b: -len(b.missing_slots))
            id = questionary.select(
                "Which entry?",
                choices=[questionary.Choice(f"{b.id}  ({len(b.missing_slots)} missing)", value=b.id) for b in ranked],
            ).ask()
            if id is None:
                raise typer.Exit(1)
        if profile.brag(id) is None:
            _fail(f"No entry '{id}'. Known: {', '.join(sorted(profile.brag_ids))}")

        before = profile.brag(id).missing_slots
        console.print(Panel(profile.brag(id).raw_dump or "(no raw dump)", title=f"Grilling {id}",
                            subtitle="/done to finish · /skip to skip", border_style="cyan"))

        def ask(q: str) -> str:
            console.print(f"\n[bold cyan]?[/] {q}")
            return console.input("[bold]> [/]")

        session = GrillSession(profile, settings.profile_path, id, model, ask=ask,
                               say=lambda m: console.print(f"[yellow]{m}[/]"))
        try:
            res = session.run()
        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted — everything up to your last answer is saved.[/]")
            raise typer.Exit(130)

    entry = res.entry
    lines = []
    for field, items in res.unlocked.items():
        for it in items:
            lines.append(f"[green]+[/] [bold]{field}[/]: {it}")
    filled = [s for s in before if s not in entry.missing_slots]
    summary = "\n".join(lines) or "[dim]No new facts captured this session.[/]"
    summary += f"\n\n[bold]Slots unlocked:[/] {', '.join(filled) or 'none'}"
    summary += f"\n[bold]Still missing:[/] {', '.join(entry.missing_slots) or '[green]none — fully loaded[/]'}"
    console.print(Panel(summary, title=f"New ammunition · {res.questions_asked} question(s) · {res.exit_reason}",
                        border_style="green"))


# --------------------------------------------------------------------------- target


def _read_jd(jd: Optional[str]) -> Optional[str]:
    if jd is None:
        return None
    if jd == "-":
        return sys.stdin.read()
    p = Path(jd)
    if not p.exists():
        _fail(f"JD file not found: {jd}")
    from .ingest import extract_text

    return extract_text(p) if p.suffix.lower() in {".pdf", ".docx"} else p.read_text(encoding="utf-8")


@app.command()
def target(
    role: str = typer.Option(..., "--role", "-r", help='Target role title, e.g. "Founding Engineer"'),
    jd: Optional[str] = typer.Option(None, "--jd", help="Job description file (.txt/.md/.pdf/.docx) or '-' for stdin"),
    company: Optional[str] = typer.Option(None, "--company", "-c", help='Company or tier, e.g. "Series A AI startup"'),
    offline: bool = typer.Option(False, "--offline", help="Skip web research; use model domain knowledge only"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Save without the confirm/edit prompt"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP + " Implies --offline."),
) -> None:
    """Build a Standout Rubric: what the top 5% of candidates for this role show on paper."""
    from .agents.target_agent import build_rubric
    from .schemas import StandoutRubric
    from .storage import dump_yaml, save_rubric

    settings = get_settings()
    with guarded():
        settings.ensure_workspace()
        model = resolve_model(settings, dry_run)
        jd_text = _read_jd(jd)
        with console.status("Researching hiring signals…" if not (offline or dry_run) else "Synthesizing rubric…"):
            res = build_rubric(role, model, jd=jd_text, company=company, offline=offline or dry_run)
        for n in res.notes:
            console.print(f"[dim]{n}[/]")
        if res.hits:
            console.print(f"[dim]used {len(res.hits)} web results from {len(res.queries)} searches[/]")
        rubric = res.rubric
        while True:
            print_rubric(rubric)
            if yes or not sys.stdin.isatty():
                break
            import questionary

            choice = questionary.select("Save this rubric?", choices=["Save", "Edit in $EDITOR", "Cancel"]).ask()
            if choice in (None, "Cancel"):
                console.print("[yellow]Not saved.[/]")
                raise typer.Exit(1)
            if choice == "Save":
                break
            edited = typer.edit(dump_yaml(rubric.model_dump(mode="json")), extension=".yaml")
            if edited:
                from ruamel.yaml import YAML

                try:
                    rubric = StandoutRubric.model_validate(YAML(typ="safe").load(edited))
                except Exception as e:
                    console.print(f"[red]Invalid rubric, keeping previous version:[/] {e}")
        path = settings.target_path(rubric.slug)
        save_rubric(path, rubric)
    console.print(f"[green]Saved[/] {path}\nNext: [bold]resumectl build --target {rubric.slug}[/]")


# --------------------------------------------------------------------------- build


@app.command()
def build(
    target: str = typer.Option(..., "--target", "-t", help="Target slug (see data/targets/)"),
    hype: int = typer.Option(4, "--hype", min=1, max=5, help="1-2 factual XYZ · 3 strong ownership · 4 aggressive standout · 5 founder intensity"),
    pages: int = typer.Option(1, "--pages", min=1, max=3, help="Target page count"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output dir (default ./builds/<slug>_<YYYYMMDD_HHMM>/)"),
    no_review: bool = typer.Option(False, "--no-review", help="Skip the interactive Defensibility Gate"),
    review_all: bool = typer.Option(False, "--review-all", help="Review every bullet, not just [STRETCH] ones"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Hype Engine → anti-slop validator → Defensibility Gate → DOCX + PDF → page-fit → ATS audit → cheat sheet."""
    from functools import partial

    from .agents.build_agent import bullet_problems, default_out_dir, rewrite_bullet, run_build
    from .review_ui import review_resume

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        rubric = _load_rubric_or_none(settings, target)
        if not profile.brags:
            _fail("Your Brag Bank is empty. Run `resumectl ingest` or `resumectl grill --new` first.")
        model = resolve_model(settings, dry_run)
        if not typst_available():
            console.print(f"[yellow]typst not found — PDF will use the LibreOffice fallback.[/] {TYPST_INSTALL_HINT}")
        out_dir = out or default_out_dir(settings.builds_dir, rubric.slug)

        review = None
        if not no_review:
            if not sys.stdin.isatty():
                _fail("The Defensibility Gate needs an interactive terminal. Re-run with --no-review.")

            def review(resume):
                rw = lambda b, h, d: rewrite_bullet(b, profile, rubric, model, h, d)  # noqa: E731
                resume, stats = review_resume(resume, rw, check=bullet_problems, review_all=review_all, console=console)
                console.print(f"[dim]review: {stats.approved} approved, {stats.auto_approved} auto-approved, "
                              f"{stats.rewritten} rewritten, {stats.edited} edited, {stats.dropped} dropped[/]")
                return resume

        status = console.status(f"Drafting at hype {hype}/5…")
        status.start()

        def on_attempt(n, issues):
            if issues:
                status.update(f"Attempt {n} failed {len(issues)} check(s) — retrying with targeted feedback…")
                console.print(f"[yellow]attempt {n}:[/] {len(issues)} validator issue(s): "
                              + ", ".join(sorted({i.code for i in issues})))
            else:
                status.stop()
                console.print(f"[green]✓ draft passed all validator checks[/] (attempt {n})")

        try:
            res = run_build(profile, rubric, model, out_dir, hype=hype, target_pages=pages,
                            review=review, on_attempt=on_attempt)
        finally:
            status.stop()

    for a in res.fit.actions:
        console.print(f"[cyan]page-fit[/] {a}")
    if not res.fit.fits:
        console.print(f"[red]Still {res.fit.final_pages} pages after {res.fit.iterations} compression passes.[/] "
                      f"Edit {res.tailored_json} and run `resumectl render` or rebuild with fewer roles.")
    for n in res.generation.notes:
        console.print(f"[dim]{n}[/]")
    for i in res.post_review_issues:
        console.print(f"[yellow]! after review:[/] {i}")
    print_render_summary(res.fit.output, res.audit, res.docx_issues, pages)
    stretch = sum(b.is_stretch for _, b in res.resume.all_bullets())
    console.print(Panel(
        f"tailored.json          {res.tailored_json}\n"
        f"resume.docx            {res.fit.output.docx}\n"
        f"resume.pdf             {res.fit.output.pdf}\n"
        f"interview_cheat_sheet  {res.cheat_sheet}\n\n"
        f"{len(res.resume.all_bullets())} bullet(s) · {stretch} [STRETCH] · hype {hype}/5",
        title="[green]Build complete[/]", border_style="green"))
    if not res.audit.ok:
        raise typer.Exit(2)


# --------------------------------------------------------------------------- render / audit


@app.command()
def render(
    tailored_json: Path = typer.Argument(..., exists=True, dir_okay=False, help="Path to a tailored.json"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output dir (default: next to tailored.json)"),
    pages: int = typer.Option(1, "--pages", help="Target page count for the check"),
    target: Optional[str] = typer.Option(None, "--target", "-t", help="Target slug for JD keyword coverage"),
) -> None:
    """Re-compile resume.docx + resume.pdf from an edited tailored.json. Zero LLM calls."""
    from .render.page_fit import ats_audit, docx_audit, render_all
    from .storage import load_tailored

    settings = get_settings()
    try:
        resume = load_tailored(tailored_json)
    except Exception as e:  # pydantic/json errors
        _fail(f"{tailored_json} is not a valid tailored.json:\n{e}")
    rubric = _load_rubric_or_none(settings, target or None)
    if rubric is None and settings.target_path(resume.target_slug).exists():
        rubric = _load_rubric_or_none(settings, resume.target_slug)
    if settings.profile_path.exists():
        from .validator import validate_resume

        for i in validate_resume(resume, _load_profile(settings)):
            console.print(f"[yellow]! validator:[/] {i}")
    with guarded():
        out_res = render_all(resume, out or tailored_json.parent)
    audit = ats_audit(out_res.pdf, rubric, target_pages=pages, expected_name=resume.contact.name,
                      contact_markers=[m for m in (resume.contact.email, resume.contact.phone) if m])
    print_render_summary(out_res, audit, docx_audit(out_res.docx), pages)
    if not audit.ok:
        raise typer.Exit(2)


@app.command()
def audit(
    pdf: Path = typer.Argument(..., exists=True, dir_okay=False, help="Any resume PDF"),
    target: Optional[str] = typer.Option(None, "--target", "-t", help="Target slug for JD keyword coverage"),
    pages: int = typer.Option(1, "--pages", help="Expected max page count"),
    name: Optional[str] = typer.Option(None, "--name", help="Expected name on the first line (default: from profile)"),
) -> None:
    """ATS text-extraction audit, page count, anti-slop scan and JD keyword coverage for any PDF."""
    from .render.page_fit import ats_audit

    settings = get_settings()
    rubric = _load_rubric_or_none(settings, target)
    if name is None and settings.profile_path.exists():
        name = _load_profile(settings).contact.name
    rep = ats_audit(pdf, rubric, target_pages=pages, expected_name=name)
    print_audit(rep)
    if not rep.ok:
        raise typer.Exit(2)


# --------------------------------------------------------------------------- demo


@app.command()
def demo(
    directory: Path = typer.Argument(Path("resumectl-demo"), help="Where to create the demo workspace"),
) -> None:
    """Zero-setup walkthrough: sample Brag Bank + rubric → offline dry-run build (no API key)."""
    from .agents.build_agent import run_build
    from .agents.demo import demo_model
    from .storage import load_profile, load_rubric

    settings = Settings(root=directory.resolve())
    settings.ensure_workspace()
    data = resources.files("resumectl") / "demo_data"
    if not settings.profile_path.exists():
        shutil.copy(str(data / "sample_profile.yaml"), settings.profile_path)
    rubric_path = settings.target_path("founding-engineer-applied-ai-series-a")
    shutil.copy(str(data / "sample_rubric.yaml"), rubric_path)
    shutil.copy(str(data / "sample_jd.txt"), settings.root / "sample_jd.txt")
    profile, rubric = load_profile(settings.profile_path), load_rubric(rubric_path)
    console.print(f"[dim]demo workspace: {settings.root}[/]")
    print_brag_status(profile)
    with guarded(), console.status("Building with the offline demo model…"):
        res = run_build(profile, rubric, demo_model(), settings.builds_dir / "demo", hype=4)
    for a in res.fit.actions:
        console.print(f"[cyan]page-fit[/] {a}")
    print_render_summary(res.fit.output, res.audit, res.docx_issues, 1)
    console.print(Panel(
        f"Artifacts in {res.out_dir}\n\nTry next (inside {settings.root}):\n"
        "  resumectl grill --id evalkit-oss-2024 --dry-run\n"
        "  resumectl target --role \"Founding Engineer\" --jd sample_jd.txt --dry-run -y\n"
        "  resumectl build --target founding-engineer-applied-ai-series-a --dry-run --no-review\n"
        "Then set ANTHROPIC_API_KEY (or OPENAI_API_KEY + RESUMECTL_MODEL) and drop --dry-run.",
        title="[green]Demo complete[/]", border_style="green"))


from .cli_jobs import register as _register_jobs  # noqa: E402  (needs the helpers above)

_register_jobs(app)


if __name__ == "__main__":  # pragma: no cover
    app()
