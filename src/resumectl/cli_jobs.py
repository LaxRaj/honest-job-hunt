"""CLI for job discovery and applying: `setup-apply`, `answers`, `jobs ...`, `apply ...`, `hunt`."""

from __future__ import annotations

import sys
from typing import Optional

import typer
from rich.panel import Panel
from rich.table import Table

from .cli import DRY_RUN_HELP, _fail, _load_profile, console, guarded, resolve_model
from .config import ConfigError, Settings, get_settings

jobs_app = typer.Typer(help="Find and rank jobs: discover → fetch → list/score/tailor.", no_args_is_help=True, rich_markup_mode="rich")
apply_app = typer.Typer(help="Apply to tailored jobs (Greenhouse, Lever, Ashby).", no_args_is_help=True, rich_markup_mode="rich")
market_app = typer.Typer(help="What employers ask for per role track, where you stand, and how to close the gaps honestly.",
                         no_args_is_help=True, rich_markup_mode="rich")


# --------------------------------------------------------------------------- loading


def load_prefs(settings: Settings, required: bool = False):
    from .jobs.schemas import Preferences
    from .storage import load_model_yaml

    if settings.preferences_path.exists():
        prefs = load_model_yaml(settings.preferences_path, Preferences)
    elif required:
        raise ConfigError(f"No {settings.preferences_path}. Run `resumectl setup-apply` first.")
    else:
        prefs = Preferences()
    from .jobs.answers import set_scaledown_steps

    set_scaledown_steps(prefs.scaledown)   # form steps use ScaleDown only if toggled on AND a key is set
    return prefs


def load_bank(settings: Settings):
    from .jobs.schemas import AnswerBank
    from .storage import load_model_yaml

    if not settings.answers_path.exists():
        raise ConfigError(f"No {settings.answers_path}. Run `resumectl setup-apply` first (it asks the questions applications need).")
    return load_model_yaml(settings.answers_path, AnswerBank)


def open_store(settings: Settings):
    from .jobs.store import JobStore

    settings.ensure_workspace()
    return JobStore(settings.jobs_db)


def _say(msg: str) -> None:
    console.print(msg)


# --------------------------------------------------------------------------- setup


def setup_apply(
    defaults: bool = typer.Option(False, "--defaults", help="Write editable default files without asking"),
) -> None:
    """Create data/preferences.yaml (what to apply for) and data/answers.yaml (your answers to standard questions)."""
    from .jobs.schemas import AnswerBank, Preferences
    from .storage import save_model_yaml

    settings = get_settings()
    settings.ensure_workspace()
    prefs = load_prefs(settings)
    try:
        bank = load_bank(settings)
    except ConfigError:
        bank = AnswerBank()
    if not defaults:
        if not sys.stdin.isatty():
            _fail("setup-apply asks questions; run it in a terminal, or use --defaults and edit the YAML files.")
        import questionary as q

        def ask_list(msg: str, cur: list[str]) -> list[str]:
            ans = q.text(msg + " (comma-separated)", default=", ".join(cur)).ask()
            return [x.strip() for x in (ans or "").split(",") if x.strip()]

        def yn(msg: str, cur: Optional[str]) -> Optional[str]:
            ans = q.select(msg, choices=["Yes", "No", "Skip (decide per application)"], default={"Yes": "Yes", "No": "No"}.get(cur or "", "Skip (decide per application)")).ask()
            return ans if ans in ("Yes", "No") else None

        def txt(msg: str, cur: Optional[str]) -> Optional[str]:
            ans = q.text(msg, default=cur or "").ask()
            return (ans or "").strip() or None

        console.print(Panel("Part 1/2: which jobs to go after", border_style="cyan"))
        from .jobs.schemas import Track

        names = ask_list("Role tracks to go after, e.g. 'AI engineer, Forward deployed engineer, SDR, Growth'",
                         [t.name for t in prefs.tracks])
        existing = {t.name.lower(): t for t in prefs.tracks}
        prefs.tracks = [existing.get(n.lower()) or Track.from_name(n) for n in names]
        for t in prefs.tracks:
            console.print(f"  [bold]{t.name}[/]: accepts titles with {', '.join(t.titles[:6])}"
                          + (f"; skips {', '.join(t.exclude_titles)}" if t.exclude_titles else ""))
        console.print("[dim]Fine-tune each track's titles / exclude_titles / search in data/preferences.yaml.[/]")
        prefs.locations = ask_list("Accepted locations (blank = anywhere)", prefs.locations)
        prefs.remote_ok = q.confirm("Include remote jobs?", default=prefs.remote_ok).ask()
        prefs.remote_only = q.confirm("Remote ONLY?", default=prefs.remote_only).ask()
        prefs.needs_sponsorship = q.confirm("Do you need visa sponsorship? (skips jobs that say they don't sponsor)", default=prefs.needs_sponsorship).ask()
        prefs.min_fit = int(q.text("Minimum fit score to apply (0-100)", default=str(prefs.min_fit)).ask() or prefs.min_fit)
        prefs.daily_cap = int(q.text("Max applications per day", default=str(prefs.daily_cap)).ask() or prefs.daily_cap)

        console.print(Panel("Part 2/2: your answers to standard application questions.\n"
                            "These are used verbatim; the tool never guesses them. Skip = that question sends the job to the manual queue.",
                            border_style="cyan"))
        bank.authorized_to_work = yn("Are you legally authorized to work in the country of the jobs you're targeting?", bank.authorized_to_work)
        bank.needs_sponsorship = yn("Will you now or in the future require visa sponsorship?", bank.needs_sponsorship)
        bank.willing_to_relocate = yn("Willing to relocate?", bank.willing_to_relocate)
        bank.current_location = txt("Current location (City, State/Region)", bank.current_location)
        bank.street_address = txt("Street address for 'Address' fields (blank = manual)", bank.street_address)
        ons = q.select("Willing to work on-site / hybrid?", choices=["Yes", "No", "Skip (decide per application)"],
                       default={True: "Yes", False: "No"}.get(bank.onsite_ok, "Skip (decide per application)")).ask()
        if ons in ("Yes", "No"):
            bank.onsite_ok = ons == "Yes"
        if bank.onsite_ok:
            bank.onsite_cities = ask_list("On-site in which cities? ('anywhere', 'anywhere in the US', or a list; 'Bay Area' works)",
                                          bank.onsite_cities or ["anywhere in the US"]) or ["anywhere in the US"]
            bank.onsite_max_days = int(q.select("Most office days per week you accept", choices=["1", "2", "3", "4", "5"],
                                                default=str(bank.onsite_max_days or 5)).ask() or 5)
        lvl = q.select("Your English level", choices=["Native", "C2", "C1", "B2", "B1", "A2", "Skip"],
                       default=bank.english_level if bank.english_level in ("Native", "C2", "C1", "B2", "B1", "A2") else "Skip").ask()
        bank.english_level = None if lvl in (None, "Skip") else lvl
        bank.phone_country = txt("Country for your phone number", bank.phone_country)
        bank.earliest_start = txt("Earliest start date (YYYY-MM-DD, or text like 'Two weeks notice')", bank.earliest_start)
        bank.salary_expectation = txt("Salary expectation to state on forms (blank = leave to manual)", bank.salary_expectation)
        bank.notice_period = txt("Notice period", bank.notice_period)
        bank.how_did_you_hear = txt("'How did you hear about us?' answer", bank.how_did_you_hear)
        console.print("[dim]Voluntary EEO questions default to 'Decline to self-identify'; edit answers.yaml to change.[/]")
        bank.accept_acknowledgements = q.confirm(
            "Many forms REQUIRE ticking boxes like 'I have read the privacy notice', 'I certify my answers are true' or an "
            "arbitration agreement. Allow resumectl to tick those for you? (No = those jobs go to the manual queue. "
            "Either way it never ticks consent to recording/AI notetakers or 'I personally completed this application': "
            "answer those yourself once via `resumectl answers`.)",
            default=bank.accept_acknowledgements,
        ).ask()
    save_model_yaml(settings.preferences_path, prefs)
    save_model_yaml(settings.answers_path, bank)
    console.print(f"[green]✓[/] wrote {settings.preferences_path}\n[green]✓[/] wrote {settings.answers_path}")
    console.print("Next: [bold]resumectl hunt --no-submit --max-apply 3[/] to see it fill real forms without sending them.")


def answers(
    retry: bool = typer.Option(True, "--retry/--no-retry", help="Re-queue manual jobs whose questions you just answered"),
) -> None:
    """Answer the questions that sent jobs to the manual queue, once. Reused for every future application."""
    from .jobs.schemas import AnswerFact
    from .storage import atomic_write_text, dump_yaml, load_yaml, save_model_yaml

    settings = get_settings()
    path = settings.data_dir / "unanswered_questions.yaml"
    with guarded():
        bank = load_bank(settings)
    pending = (load_yaml(path) if path.exists() else None) or {}
    if not pending:
        console.print("[green]No unanswered questions.[/]")
        return
    if not sys.stdin.isatty():
        _fail("`answers` is interactive; run it in a terminal (or add facts to data/answers.yaml by hand).")
    import questionary as q

    console.print(f"{len(pending)} question(s) blocked applications. Answer truthfully; leave blank to skip.\n")
    from .dashboard.actions import _group, refresh_after_change
    from .jobs import topics
    from .jobs.answers import contradiction

    # 1) recurring kinds of question: one rule each, reused for every wording
    groups: dict[str, list[str]] = {}
    for key, item in pending.items():
        gid, t = _group(item.get("label", key), item, bank)
        if gid.startswith("topic:"):
            groups.setdefault(gid, []).append(item.get("label", key))
    rules_changed = False
    for gid, labels in groups.items():
        t = topics.BY_ID[gid.split(":")[1]]
        console.print(f"[bold cyan]{t.title}[/]  [dim]({len(labels)} wording(s), e.g. “{labels[0][:90]}”)[/]")
        values = {}
        for spec in topics.form_for(t, labels[0]):
            if spec["type"] == "choice":
                ans = q.select(spec["label"], choices=spec["options"] + ["(skip)"]).ask()
                ans = None if ans in (None, "(skip)") else ans
            else:
                ans = (q.text(spec["label"], default=spec.get("placeholder", "") if spec["attr"] == "onsite_cities" else "").ask() or "").strip() or None
            if ans:
                values[spec["attr"]] = ans
        if values:
            try:
                topics.apply_values(bank, values)
                rules_changed = True
            except ValueError as e:
                console.print(f"[yellow]not saved: {e}[/]")
    if rules_changed:
        save_model_yaml(settings.answers_path, bank)
        with open_store(settings) as st:
            res = refresh_after_change(st, settings, bank)
        console.print(f"[green]✓[/] rules saved: {res['cleared']} question(s) answered, {res['requeued']} job(s) re-queued.\n")
        pending = (load_yaml(path) if path.exists() else None) or {}

    # 2) one-off questions
    answered = []
    for key, item in list(pending.items()):
        label, opts = item.get("label", key), item.get("options") or []
        seen = ", ".join(item.get("seen_at", [])[:4])
        console.print(f"[bold]{label}[/]  [dim](asked by {seen})[/]")
        if opts:
            ans = q.select("Answer:", choices=opts + ["(skip)"]).ask()
            ans = None if ans in (None, "(skip)") else ans
        else:
            ans = (q.text("Answer:").ask() or "").strip() or None
        if ans is None:
            continue
        why = contradiction(ans, bank)
        if why:
            console.print(f"[red]Not saved: {why}.[/]")
            continue
        pattern = q.text("Match future questions containing:", default=label[:80]).ask() or label[:80]
        bank.facts.append(AnswerFact(question_pattern=pattern.strip(), answer=ans, question=label))
        answered.append(key)
        del pending[key]
    save_model_yaml(settings.answers_path, bank)
    atomic_write_text(path, dump_yaml(dict(pending)))
    console.print(f"[green]✓[/] saved {len(answered)} answer(s) to {settings.answers_path}")
    if retry and answered:
        with open_store(settings) as st:
            n = 0
            for row in st.jobs("needs_manual"):
                if row.reason and row.reason.startswith("unanswered required"):
                    st.set_status(row.key, "tailored" if row.build_dir else "scored", "re-queued after new answers")
                    n += 1
        console.print(f"[green]✓[/] re-queued {n} job(s); run `resumectl apply run` or `resumectl hunt`.")


# --------------------------------------------------------------------------- jobs


@jobs_app.command("discover")
def jobs_discover(
    query: Optional[list[str]] = typer.Option(None, "--query", "-q", help="Role keywords (default: your tracks)"),
    source: str = typer.Option("search", "--source", help="search = web search for job boards · yc = probe every hiring YC company · all = both"),
    deep: bool = typer.Option(False, "--deep", help="Many more search phrasings per track (new grad, entry level, founding, ...)"),
    max_results: int = typer.Option(20, help="Search results per query"),
) -> None:
    """Find companies hiring on Greenhouse/Lever/Ashby/Workable/SmartRecruiters/Recruitee/Breezy and add their boards."""
    from .jobs.discover import discover_companies, probe_companies, yc_companies

    settings = get_settings()
    prefs = load_prefs(settings)
    queries = query or prefs.search_queries
    with open_store(settings) as st:
        before = len(st.companies())
        if source in ("search", "all"):
            with console.status("Searching job boards…") as status:
                rep = discover_companies(st, queries, max_results=max_results, deep=deep,
                                         on_query=lambda q, n: status.update(f"{q}: +{n} new"))
            for e in rep.errors[:3]:
                console.print(f"[yellow]search error:[/] {e}")
            console.print(f"[green]✓[/] web search: {rep.queries} searches, {len(rep.new_companies)} new companies")
        if source in ("yc", "all"):
            with console.status("Loading YC companies that are hiring…"):
                companies = yc_companies()
            with console.status(f"Probing job boards for {len(companies)} YC companies…") as status:
                pr = probe_companies(st, companies, on_progress=lambda d, n, f: status.update(
                    f"Probing job boards: {d}/{n} companies, {f} boards found"))
            console.print(f"[green]✓[/] YC: {len(companies)} hiring companies → {len(pr.found)} new job boards")
        total = len(st.companies())
    console.print(f"[bold]{total - before}[/] new companies (total {total}). Next: [bold]resumectl jobs fetch[/]")


@jobs_app.command("add")
def jobs_add(boards: list[str] = typer.Argument(..., help="ats:token, e.g. greenhouse:anthropic ashby:openai, or a job-board URL")) -> None:
    """Add company job boards by hand."""
    from .jobs.discover import extract_token
    from .jobs.schemas import ATS_NAMES

    settings = get_settings()
    with open_store(settings) as st:
        for b in boards:
            tok = extract_token(b) if "/" in b else tuple(b.split(":", 1)) if ":" in b else None
            if not tok or tok[0] not in ATS_NAMES:
                console.print(f"[red]✗[/] {b}: use ats:token ({', '.join(ATS_NAMES)}) or a board URL")
                continue
            added = st.add_company(tok[0], tok[1], via="manual")
            console.print(f"{'[green]+[/]' if added else '[dim]=[/]'} {tok[0]}:{tok[1]}")


@jobs_app.command("fetch")
def jobs_fetch() -> None:
    """Pull every open job from all known boards, then apply your filters (free; no LLM)."""
    from .jobs.discover import fetch_all
    from .jobs.rank import apply_filters

    settings = get_settings()
    prefs = load_prefs(settings)
    with open_store(settings) as st:
        if not st.companies():
            _fail("No companies yet. Run `resumectl jobs discover` or `resumectl jobs add greenhouse:<company>`.")
        with console.status("Fetching boards…") as status:
            rep = fetch_all(st, on_board=lambda a, t, n: status.update(f"{a}:{t} → {n if n is not None else 'gone'}"),
                            want_description=lambda j: prefs.match_track(j.title)[0] is not None)
        kept, dropped = apply_filters(st, prefs)
    console.print(f"[green]✓[/] {rep.boards} boards ({rep.dead} gone): {rep.new_jobs} new jobs, {rep.duplicates} duplicates, "
                  f"{rep.closed} closed. Filters: {kept} candidates, {dropped} skipped.")
    _warn_aggregators(settings, prefs)
    for e in rep.errors[:5]:
        console.print(f"[yellow]{e}[/]")


@jobs_app.command("score")
def jobs_score(
    limit: int = typer.Option(2000, help="Max jobs to score this run (most reachable first)"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """LLM fit score (0-100) for each candidate job against your Brag Bank."""
    from .jobs.rank import score_candidates

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings)
        model = _model(settings, dry_run, purpose="fit")
        with open_store(settings) as st, console.status("Scoring…") as status:
            good, low = score_candidates(st, profile, prefs, model, limit=limit,
                                         gate=_engine("auto", "fit_gate", settings, dry_run) == "scaledown",
                                         engine="scaledown" if model is None else "claude",
                                         on_scored=lambda k, f, e: status.update(f"{k}: {f.score if f else e}"))
    console.print(f"[green]✓[/] {good} job(s) at or above fit {prefs.min_fit}, {low} below.")


@jobs_app.command("rescore")
def jobs_rescore(
    status: list[str] = typer.Option(["low_fit"], "--status", "-s", help="Which scored jobs to score again"),
) -> None:
    """Send already-scored jobs back to the queue so new scoring rules apply (then run `jobs score` or `hunt`)."""
    from .jobs.rank import rescore

    settings = get_settings()
    with open_store(settings) as st:
        n = rescore(st, tuple(status))
    console.print(f"[green]✓[/] {n} job(s) re-queued for scoring.")


@jobs_app.command("refilter")
def jobs_refilter() -> None:
    """Re-run the free filters over every unapplied job (after changing tracks, locations or rules)."""
    from .jobs.rank import apply_filters, refilter

    settings = get_settings()
    prefs = load_prefs(settings)
    with open_store(settings) as st:
        n = refilter(st, prefs)
        kept, dropped = apply_filters(st, prefs)
    console.print(f"[green]✓[/] re-filtered {n} job(s): {kept} candidates, {dropped} skipped.")


@jobs_app.command("tailor")
def jobs_tailor(
    limit: int = typer.Option(5, help="How many top-scored jobs to build resumes for"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Build a tailored resume for the top scored jobs (no applying)."""
    from .jobs.pipeline import tailor_row

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings)
        model = _model(settings, dry_run)
        with open_store(settings) as st:
            for row in st.jobs("scored", limit=limit):
                with console.status(f"Tailoring for {row.company_name} — {row.title}…"):
                    done = tailor_row(st, row, profile, model, settings, prefs.hype, _say,
                                      light_model=_model(settings, dry_run, purpose="light"),
                                      premium_max_fit=prefs.premium_max_fit)
                if done:
                    console.print(f"[green]✓[/] {row.company_name} — {row.title} → {done.build_dir}")


@jobs_app.command("list")
def jobs_list(
    status: Optional[list[str]] = typer.Option(None, "--status", "-s", help="Filter by status (repeatable)"),
    limit: int = typer.Option(30),
) -> None:
    """Show jobs, best fit first."""
    settings = get_settings()
    with open_store(settings) as st:
        rows = st.jobs(status or None, limit=limit)
        counts = st.counts()
    t = Table(show_lines=False)
    for c in ("fit", "status", "company", "title", "location", "note"):
        t.add_column(c, overflow="fold", max_width={"title": 40, "note": 40, "location": 22}.get(c))
    for r in rows:
        t.add_row(str(r.fit_score if r.fit_score is not None else ""), r.status, r.company_name, r.title,
                  ("🌐 " if r.remote else "") + r.location, (r.reason or "")[:120])
    console.print(t)
    console.print("[dim]" + " · ".join(f"{k}: {v}" for k, v in sorted(counts.items())) + "[/]")


@jobs_app.command("show")
def jobs_show(key: str = typer.Argument(..., help="Job key from `jobs list --status ...`, or a substring of company/title")) -> None:
    """Details, fit reasons and history for one job."""
    import json

    settings = get_settings()
    with open_store(settings) as st:
        row = st.get(key) or next((r for r in st.jobs() if key.lower() in f"{r.company_name} {r.title}".lower()), None)
        if not row:
            _fail(f"no job matching {key!r}")
        events = st.events(row.key)
    fit = json.loads(row.fit_json) if row.fit_json else {}
    console.print(Panel(
        f"[bold]{row.title}[/] · {row.company_name} · {row.location}\n{row.url}\n\n"
        f"status: {row.status} {('— ' + row.reason) if row.reason else ''}\nfit: {row.fit_score} {fit.get('reasons', '')}\n"
        f"dealbreakers: {fit.get('dealbreakers') or 'none'}\nbuild: {row.build_dir or '-'}\nkey: {row.key}\n\n"
        + "\n".join(f"{e['ts']}  {e['status']}  {e['note'] or ''}" for e in events),
        title="job"))


# --------------------------------------------------------------------------- apply


@apply_app.command("run")
def apply_run(
    limit: int = typer.Option(10, help="Max applications this run"),
    no_submit: bool = typer.Option(False, "--no-submit", help="Fill forms and screenshot them, but don't press submit"),
    headless: bool = typer.Option(False, "--headless", help="Hide the browser (sites are more likely to show CAPTCHAs)"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Apply to scored/tailored jobs, best fit first (tailors resumes as needed)."""
    from .jobs.pipeline import HuntLimits, apply_phase

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings, required=True)
        bank = load_bank(settings)
        model = _model(settings, dry_run)
        with open_store(settings) as st:
            rep = apply_phase(st, profile, prefs, bank, model, settings,
                              HuntLimits(max_apply=limit, submit=not no_submit, headless=headless), _say,
                              light_model=_model(settings, dry_run, purpose="light"))
    _print_hunt(rep, no_submit)


@apply_app.command("manual")
def apply_manual(
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Walk the manual queue: each form opens pre-filled; you finish it and submit, then mark it here."""
    from .apply.browser import browser_session
    from .apply.runner import open_for_manual
    from .jobs.pipeline import tailor_row
    from .jobs.store import now_iso

    settings = get_settings()
    if not sys.stdin.isatty():
        _fail("`apply manual` is interactive; run it in a terminal.")
    import click

    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings)
        bank = load_bank(settings)
        model = _model(settings, dry_run)
        with open_store(settings) as st:
            queue = st.jobs("needs_manual")
            if not queue:
                console.print("[green]Manual queue is empty.[/]")
                return
            console.print(f"{len(queue)} job(s) need you. The browser opens each one pre-filled.\n")
            with browser_session(settings.browser_dir, headless=False) as ctx:
                for i, row in enumerate(queue, 1):
                    if not row.build_dir:
                        row = tailor_row(st, row, profile, model, settings, prefs.hype, _say,
                                         light_model=_model(settings, dry_run, purpose="light"),
                                         premium_max_fit=prefs.premium_max_fit) or row
                    console.print(Panel(f"[bold]{row.company_name} — {row.title}[/]\nwhy manual: {row.reason}",
                                        title=f"[{i}/{len(queue)}]"))
                    page, rep, todo = open_for_manual(ctx, row, profile, bank, _model(settings, dry_run, purpose="light"))
                    if todo:
                        console.print("[yellow]Fill these yourself:[/] " + "; ".join(t[:70] for t in todo))
                    if row.build_dir:
                        console.print(f"[dim]resume: {row.build_dir}/resume.pdf[/]")
                    console.print("When done: [bold]s[/] I submitted it · [bold]k[/] skip for now · [bold]x[/] not applying · [bold]q[/] quit")
                    ch = click.getchar()
                    if ch == "s":
                        st.set_status(row.key, "submitted", "submitted by hand", applied_at=now_iso())
                    elif ch == "x":
                        st.set_status(row.key, "skipped", "declined in manual review")
                    if page and not page.is_closed():
                        page.close()
                    if ch in ("q", "\x03"):
                        break


@apply_app.command("open")
def apply_open(
    key: str = typer.Argument(..., help="Job key, e.g. ashby:acme:1234 (the dashboard passes it)"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Open one application pre-filled in its own browser window. You finish and submit; close the window when done."""
    from .apply.browser import browser_session
    from .apply.runner import open_for_manual

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        bank = load_bank(settings)
        model = _model(settings, dry_run, purpose="light")
        with open_store(settings) as st:
            row = st.get(key)
            if not row:
                _fail(f"No job {key}")
        # A separate browser profile, so this works while `hunt` holds the main one.
        with browser_session(settings.browser_dir.parent / "browser-manual", headless=False) as ctx:
            page, rep, todo = open_for_manual(ctx, row, profile, bank, model)
            console.print(f"{row.company_name} — {row.title}: opened pre-filled. Still yours to fill: {'; '.join(todo) or 'nothing'}")
            try:
                while any(not p.is_closed() for p in ctx.pages):
                    ctx.pages[0].wait_for_timeout(1000)
            except Exception:
                pass  # window closed


@apply_app.command("status")
def apply_status() -> None:
    """Pipeline counts and today's submissions."""
    settings = get_settings()
    prefs = load_prefs(settings)
    with open_store(settings) as st:
        counts = st.counts()
        today = st.submitted_today()
        recent = st.jobs("submitted", limit=10, order="recent")
        manual = st.jobs("needs_manual", limit=10, order="recent")
    order = ["discovered", "candidate", "scored", "tailored", "needs_manual", "submitted", "low_fit", "filtered_out", "skipped", "failed"]
    console.print("  ".join(f"{s}: [bold]{counts.get(s, 0)}[/]" for s in order if counts.get(s)))
    console.print(f"Submitted today: [bold]{today}[/] / {prefs.daily_cap}")
    if recent:
        console.print("\n[green]Recent submissions[/]")
        for r in recent:
            console.print(f"  {r.applied_at or ''}  {r.company_name} — {r.title}")
    if manual:
        console.print("\n[yellow]Needs you[/] (run `resumectl apply manual`, or `resumectl answers` for missing answers)")
        for r in manual:
            console.print(f"  {r.company_name} — {r.title}: [dim]{(r.reason or '')[:110]}[/]")


# --------------------------------------------------------------------------- outreach


def outreach(
    limit: int = typer.Option(20, help="How many applied/tailored jobs to find contacts for this run"),
    min_fit: Optional[int] = typer.Option(None, "--min-fit", help="Only jobs at or above this fit (default: preferences.outreach_min_fit)"),
    today: bool = typer.Option(False, "--today", help="Just print today's 'send these' list and due follow-ups"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Find 1-3 people per application (public search results only) and draft an email + LinkedIn note.
    Nothing is sent: open `resumectl dashboard` → Outreach to copy, send and mark them."""
    from .jobs.outreach import outreach_today, run_outreach

    settings = get_settings()
    if today:
        with open_store(settings) as st:
            t = outreach_today(st)
        console.print(f"[bold]Send today ({len(t['send'])} of {t['drafted_total']} drafted)[/]")
        for o in t["send"]:
            console.print(f"  {o['name']} ({o.get('contact_title') or o['kind']}) · {o['company_name']} — {o.get('job_title') or ''}"
                          f"  [dim]{o.get('linkedin_url') or ''}[/]")
        console.print(f"\n[bold]Follow up ({len(t['follow'])})[/]: sent 5+ days ago, no reply")
        for o in t["follow"]:
            console.print(f"  {o['name']} · {o['company_name']} — {o.get('job_title') or ''} [dim](sent {(o.get('sent_at') or o['updated_at'])[:10]})[/]")
        console.print("\nCopy the texts and mark them in [bold]resumectl dashboard[/] → Outreach.")
        return
    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings)
        model = _model(settings, dry_run, purpose="light")
        with open_store(settings) as st, console.status("Finding people to reach out to…") as status:
            rep = run_outreach(st, profile, model, limit=limit, min_fit=min_fit if min_fit is not None else prefs.outreach_min_fit,
                               on_job=lambda j, n: status.update(f"{j}: {n} contact(s)"))
    console.print(f"[green]✓[/] {rep.jobs} job(s): {rep.contacts} contact(s), {rep.drafts} draft(s). "
                  "Email addresses are unverified guesses. Open [bold]resumectl dashboard[/] → Outreach.")
    for n in rep.notes[:5]:
        console.print(f"[yellow]{n}[/]")


# --------------------------------------------------------------------------- hunt


def hunt(
    max_apply: int = typer.Option(None, "--max-apply", help="Max applications this run (default: preferences.daily_cap)"),
    no_submit: bool = typer.Option(False, "--no-submit", help="Do everything except press submit (screenshots saved)"),
    discover: bool = typer.Option(True, "--discover/--no-discover", help="Find new companies at the END of the run (for next time)"),
    score_limit: int = typer.Option(2000, help="Max jobs to LLM-score this run (most reachable first)"),
    headless: bool = typer.Option(False, "--headless", help="Hide the browser"),
    do_outreach: bool = typer.Option(True, "--outreach/--no-outreach", help="Find contacts + draft notes for today's applications"),
    deep: bool = typer.Option(False, "--deep", help="Many more discovery searches per track"),
    fresh_hours: float = typer.Option(6, help="Skip re-fetching boards checked within this many hours"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Apply first, explore later: refresh jobs → score just enough → tailor + apply → outreach →
    score the rest → discover new companies for the next run. Safe to stop (Ctrl+C) and re-run any time."""
    import time as _time

    from .jobs.discover import discover_companies, fetch_all
    from .jobs.pipeline import HuntLimits, apply_phase
    from .jobs.rank import apply_filters, score_candidates

    t0 = _time.time()
    el = lambda: f"[dim]({(_time.time() - t0) / 60:.1f} min)[/]"  # noqa: E731
    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings, required=True)
        bank = load_bank(settings)
        model = _model(settings, dry_run)
        fit_model = _model(settings, dry_run, purpose="fit")
        light = _model(settings, dry_run, purpose="light")
        target = max_apply or prefs.daily_cap
        with open_store(settings) as st:
            if not st.companies():
                _fail("No companies yet. Run `resumectl jobs discover` (or `jobs add greenhouse:<company>`) first.")

            # 1. refresh job lists (parallel; boards checked recently are skipped)
            with console.status("1/4 refreshing job boards…") as status:
                f = fetch_all(st, fresh_hours=fresh_hours,
                              on_board=lambda a, t, n: status.update(f"1/4 refreshing job boards… {a}:{t} → {n}"),
                              want_description=lambda j: prefs.match_track(j.title)[0] is not None)
            kept, dropped = apply_filters(st, prefs)
            console.print(f"[green]✓[/] 1/4 jobs: {f.boards} boards refreshed ({f.skipped_fresh} fresh, skipped), "
                          f"{f.new_jobs} new · filters kept {kept}, skipped {dropped} {el()}")
            _warn_aggregators(settings, prefs)

            # 2. score only enough to keep the browser busy; the rest waits until after applying
            def queued() -> int:
                return len(st.jobs(["scored", "tailored"]))

            batch = max(40, 3 * target)
            scored_now = 0
            with console.status("2/4 scoring the most reachable jobs…") as status:
                while queued() < 2 * target and scored_now < score_limit and st.jobs("candidate", limit=1):
                    good, low = score_candidates(st, profile, prefs, fit_model, limit=min(batch, score_limit - scored_now),
                                                 gate=_engine("auto", "fit_gate", settings, dry_run) == "scaledown",
                                                 engine="scaledown" if fit_model is None else "claude",
                                                 on_scored=lambda k, fs, e: status.update(
                                                     f"2/4 scoring… {k.split(':')[1]} → {fs.score if fs else e}"))
                    scored_now += good + low
                    if good + low == 0:
                        break
            console.print(f"[green]✓[/] 2/4 scored {scored_now} job(s); {queued()} ready to apply {el()}")

            # 3. apply
            console.print(f"3/4 applying, best fit first (up to {target}); follow along in `resumectl dashboard`…")
            rep = apply_phase(st, profile, prefs, bank, model, settings,
                              HuntLimits(max_apply=target, submit=not no_submit, headless=headless), _say, light_model=light)
            console.print(f"[green]✓[/] 3/4 applied {len(rep.submitted)}, filled {len(rep.filled)}, "
                          f"needs you {len(rep.manual)} {el()}")
            if do_outreach and (rep.submitted or rep.filled):
                from .jobs.outreach import run_outreach

                with console.status("finding people to reach out to…") as status:
                    o = run_outreach(st, profile, light, limit=len(rep.submitted) + len(rep.filled), min_fit=prefs.outreach_min_fit,
                                     on_job=lambda j, n: status.update(f"outreach: {j}: {n} contact(s)"))
                console.print(f"[green]✓[/] outreach: {o.contacts} contact(s), {o.drafts} draft(s) ready to send {el()}")

            # 4. background work for the NEXT run (safe to Ctrl+C: everything is saved as it goes)
            console.print("[dim]4/4 preparing the next run: scoring the rest + finding new companies. Safe to Ctrl+C.[/]")
            try:
                left = score_limit - scored_now
                if left > 0 and st.jobs("candidate", limit=1):
                    with console.status("4/4 scoring remaining jobs…") as status:
                        good, low = score_candidates(st, profile, prefs, fit_model, limit=left,
                                                     engine="scaledown" if fit_model is None else "claude",
                                                     gate=_engine("auto", "fit_gate", settings, dry_run) == "scaledown",
                                                     on_scored=lambda k, fs, e: status.update(f"4/4 scoring… {k.split(':')[1]}"))
                    console.print(f"[green]✓[/] scored {good + low} more ({good} good fit) {el()}")
                if discover:
                    with console.status("4/4 finding new companies…") as status:
                        d = discover_companies(st, prefs.search_queries, deep=deep,
                                               on_query=lambda q, n: status.update(f"4/4 {q}: +{n}"))
                    console.print(f"[green]✓[/] discovery: {len(d.new_companies)} new companies "
                                  f"({d.skipped_recent} searches skipped, run in the last 7 days) {el()}")
            except KeyboardInterrupt:
                console.print("[yellow]stopped; progress saved.[/]")
    _print_hunt(rep, no_submit)


# Phrases that mean "this posting is for a different company". (Not "client is" or bare "on behalf of":
# those match ordinary boilerplate like "client issues" or EEO footers.)
RECRUITER_PHRASES = ("our client is", "our client, a", "one of our clients", "on behalf of our client", "on behalf of a client",
                     "we are recruiting for", "we're recruiting for", "recruiting on behalf", "our client has", "our client seeks",
                     "our client needs", "our client, an")


def _warn_aggregators(settings: Settings, prefs) -> None:
    """Warn about boards that look like recruiters/aggregators: many postings written on behalf of other companies.
    Size alone isn't a signal (SpaceX and Anduril post thousands of their own jobs)."""
    excluded = {c.lower() for c in prefs.exclude_companies}
    like = " OR ".join("lower(description) LIKE ?" for _ in RECRUITER_PHRASES)
    with open_store(settings) as st:
        rows = st.db.execute(
            f"SELECT company_token, ats, MAX(company_name) AS name, COUNT(*) AS n, SUM(CASE WHEN {like} THEN 1 ELSE 0 END) AS thirdparty "
            "FROM jobs GROUP BY ats, company_token HAVING n >= 30",
            [f"%{p}%" for p in RECRUITER_PHRASES],
        ).fetchall()
    for r in rows:
        if r["company_token"].lower() in excluded or (r["name"] or "").lower() in excluded:
            continue
        share = (r["thirdparty"] or 0) / r["n"]
        if share >= 0.3:
            console.print(f"[yellow]![/] {r['name']} ({r['ats']}:{r['company_token']}): {share:.0%} of its {r['n']} postings are written "
                          "for other companies (\"our client\", \"recruiting on behalf of\"), so it looks like a recruiter or aggregator. "
                          "Add it to exclude_companies in data/preferences.yaml if you don't want to go through a middleman.")


def _print_hunt(rep, no_submit: bool) -> None:
    lines = [f"submitted: {len(rep.submitted)}"] if not no_submit else [f"filled (not submitted): {len(rep.filled)}"]
    lines += [f"needs you: {len(rep.manual)}", f"failed: {len(rep.failed)}", f"skipped (caps): {len(rep.skipped)}"]
    console.print(Panel("\n".join(lines) + "\n\nSee everything: `resumectl dashboard` · unblock: `resumectl answers` · finish by hand: `resumectl apply manual`",
                        title="[green]Hunt complete[/]", border_style="green"))


def dashboard(
    port: int = typer.Option(8765, help="Local port (bound to 127.0.0.1 only)"),
    no_open: bool = typer.Option(False, "--no-open", help="Don't open the browser"),
) -> None:
    """Live, private dashboard: applied jobs with links, what's queued, what needs you, outreach drafts, companies."""
    import webbrowser

    from .dashboard.server import make_server

    settings = get_settings()
    settings.ensure_workspace()
    with open_store(settings):
        pass  # creates / migrates the database
    srv = make_server(settings, port)
    url = f"http://127.0.0.1:{port}/"
    console.print(f"[green]Dashboard:[/] {url}  [dim](Ctrl+C to stop; updates live while hunt runs)[/]")
    if not no_open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


# --------------------------------------------------------------------------- market


def _market_tracks(st, wanted: Optional[list[str]], min_jobs: int = 15) -> list[str]:
    have = dict(st.tracks())
    if wanted:
        out = []
        for w in wanted:
            hit = next((t for t in have if t.lower() == w.lower()), None)
            if not hit:
                _fail(f"No jobs for track '{w}'. Tracks with jobs: {', '.join(have)}")
            out.append(hit)
        return out
    return [t for t, n in have.items() if n >= min_jobs]


def sd_only(settings) -> bool:
    """preferences: scaledown.only -> no Claude while hunting/applying."""
    try:
        return bool(load_prefs(settings).scaledown.only)
    except Exception:
        return False


def _model(settings, dry_run: bool, purpose: str = "main"):
    """The Claude model for this step, or None in ScaleDown-only mode (then no Claude key is needed or checked)."""
    if not sd_only(settings):
        return resolve_model(settings, dry_run, purpose=purpose)
    from .agents import scaledown as sd
    from .agents.llm import set_usage_log

    if dry_run:
        from .agents.demo import demo_scaledown_transport

        sd.set_transport(demo_scaledown_transport)
        set_usage_log(None)
    else:
        if not sd.available():
            _fail("ScaleDown-only mode is on (preferences: scaledown.only) but SCALEDOWN_API_KEY is not set.")
        set_usage_log(settings.data_dir / "usage.jsonl")
    if purpose == "main":
        console.print("[dim]ScaleDown-only mode: no Claude calls (preferences: scaledown.only)[/]")
    return None


def _engine(choice: str, step: str, settings, dry_run: bool) -> str:
    """auto -> the step's toggle in preferences (needs SCALEDOWN_API_KEY); dry-run always uses fakes, never the API.
    ScaleDown-only mode: every step is ScaleDown."""
    from .agents import scaledown as sd

    if sd_only(settings) and choice != "claude":
        return "scaledown"
    if dry_run:
        return "claude"
    if choice == "scaledown":
        if not sd.available():
            _fail("SCALEDOWN_API_KEY is not set. Get a key at https://scaledown.ai/dashboard and export it in your shell profile.")
        return "scaledown"
    if choice == "claude":
        return "claude"
    prefs = load_prefs(settings)
    return "scaledown" if getattr(prefs.scaledown, step, False) and sd.available() else "claude"


@market_app.command("build")
def market_build(
    track: Optional[list[str]] = typer.Option(None, "--track", "-t", help="Track(s) to analyse (default: every track with 15+ jobs)"),
    sample: int = typer.Option(400, help="Jobs per track to learn from (most reachable first)"),
    all_jobs: bool = typer.Option(False, "--all", help="Use every job in the track"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before spending"),
    engine: str = typer.Option("auto", help="Who reads the job descriptions: auto (preferences) | scaledown | claude"),
    reread: bool = typer.Option(False, "--reread", help="Read the sampled jobs again even if already read"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Mine the scraped job descriptions: the ideal candidate per track, your gaps, and projects to close them."""
    from .jobs.market import (
        analyze, estimate_cost, extract_requirements, load_declined, load_reqs, save_market, write_report,
    )

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        fit_model = _model(settings, dry_run, purpose="fit")
        main_model = _model(settings, dry_run)
        declined = load_declined(settings.data_dir)
        eng = _engine(engine, "requirements", settings, dry_run)
        markets = []
        with open_store(settings) as st:
            tracks = _market_tracks(st, track)
            plan = {t: st.track_sample(t, None if all_jobs else sample) for t in tracks}
            if reread:
                st.forget_requirements([r.key for rows in plan.values() for r in rows])
            todo, usd = 0, 0.0
            for rows in plan.values():
                n, c = estimate_cost(rows, st, "demo" if dry_run else settings.fit_model)
                todo, usd = todo + n, usd + c
            if eng == "scaledown":
                usd = todo * 0.0006
                console.print(f"{len(tracks)} track(s), {sum(len(r) for r in plan.values())} jobs; {todo} still to read "
                              f"with ScaleDown (~10 small calls per job, ≈ ${usd:.2f}; Claude only for jobs it can't read).")
            else:
                console.print(f"{len(tracks)} track(s), {sum(len(r) for r in plan.values())} jobs; {todo} still to read "
                              f"(≈ ${usd:.2f} on {settings.fit_model}, plus a few cents of {settings.model} per track).")
            if todo and not dry_run and not yes and sys.stdin.isatty() and not typer.confirm("Go?", default=True):
                raise typer.Exit(0)
            for t, rows in plan.items():
                with console.status(f"{t}: reading job descriptions…") as status:
                    rep = extract_requirements(st, rows, fit_model, engine=eng,
                                               on_done=lambda i, n, t=t: status.update(f"{t}: read {i}/{n}"))
                if eng == "scaledown" and rep.extracted:
                    console.print(f"[dim]{t}: ScaleDown read {rep.scaledown}, Claude fallback {rep.fallback}[/]")
                if rep.failed:
                    console.print(f"[yellow]{t}: {len(rep.failed)} job(s) failed to read, e.g. {rep.failed[0]}[/]")
                with console.status(f"{t}: building the market profile…"):
                    mp = analyze(profile, t, rows, load_reqs(st, rows), main_model, fit_model, declined,
                                 log=lambda m: console.print(f"[dim]{m}[/]"),
                                 triage_engine=_engine("auto", "gap_triage", settings, dry_run))
                save_market(settings.data_dir, mp)
                markets.append(mp)
                _print_market(mp)
        report = write_report(settings.data_dir, markets)
    console.print(f"\n[green]✓[/] report: {report}\n"
                  "Next: [bold]resumectl market ask[/] (record things you've done but never wrote down) · "
                  "[bold]resumectl market resume[/] (one strong base resume per track) · the dashboard's Market tab.")


def _print_market(mp) -> None:
    t = Table(title=f"{mp.track}: {mp.jobs_analyzed} jobs · {mp.near_full_matches} near-full matches today", show_lines=False)
    for col in ("skill", "in jobs", "required", "you"):
        t.add_column(col)
    for s in mp.skills[:15]:
        you = {"evidenced": f"[green]✓[/] {s.evidence}", "ask": "[yellow]? ask you[/]",
               "missing": f"[red]✗[/] unlocks {s.jobs_unlocked}"}[s.status]
        t.add_row(s.name, f"{s.share:.0%}", f"{s.must_share:.0%}", you)
    console.print(t)
    for p in mp.projects[:3]:
        console.print(f"  [bold]{p.gap}[/]: {p.project} [dim](~{p.hours}h)[/]")


@market_app.command("ask")
def market_ask() -> None:
    """Skills employers want that you may have used without writing down. Your answer goes into your Brag Bank verbatim."""
    from .jobs.market import add_declined, all_markets, ask_items, load_declined, record_new_project, record_used
    from .storage import save_profile

    settings = get_settings()
    if not sys.stdin.isatty():
        _fail("`market ask` is interactive; run it in a terminal.")
    import questionary as q

    with guarded():
        profile = _load_profile(settings)
    markets = all_markets(settings.data_dir)
    if not markets:
        _fail("No market profile yet. Run `resumectl market build` first.")
    items = ask_items(markets, load_declined(settings.data_dir), profile)
    if not items:
        console.print("[green]Nothing to ask.[/]")
        return
    console.print(f"{len(items)} skill(s) employers ask for that your background suggests you may have used. Answer truthfully.\n")
    added = 0
    for skill, tracks in items:
        choices = [q.Choice(f"Yes, at {b.organization} ({b.title})", value=b.id) for b in profile.brags]
        choices += [q.Choice("Yes, in a project / class not in my Brag Bank yet", value="__new__"),
                    q.Choice("No", value="__no__"), q.Choice("Skip for now", value="__skip__"), q.Choice("Stop", value="__stop__")]
        where = q.select(f"Have you used {skill}? (asked for in {', '.join(tracks)} jobs)", choices=choices).ask()
        if where in (None, "__stop__"):
            break
        if where == "__skip__":
            continue
        if where == "__no__":
            add_declined(settings.data_dir, skill)
            continue
        text = (q.text(f"In a sentence or two, what did you do with {skill}? (your words go in as written)").ask() or "").strip()
        if not text:
            continue
        if where == "__new__":
            name = (q.text("Project name:").ask() or "").strip() or f"{skill} project"
            entry = record_new_project(profile, name, skill, text)
        else:
            entry = record_used(profile, where, skill, text)
        save_profile(settings.profile_path, profile)
        added += 1
        console.print(f"[green]✓[/] added to {entry.id}. Deepen it later with [bold]resumectl grill --id {entry.id}[/].")
    console.print(f"\n{added} addition(s). Re-run [bold]resumectl market build[/] to refresh your standing (already-read jobs cost nothing).")


@market_app.command("resume")
def market_resume(
    track: Optional[list[str]] = typer.Option(None, "--track", "-t", help="Track(s) (default: every track with a market profile)"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """One strong, validated base resume per track, aimed at what the whole market asks for. `hunt` reuses it for lower-fit jobs."""
    from .jobs.market import all_markets, build_market_resume, save_market

    settings = get_settings()
    with guarded():
        profile = _load_profile(settings)
        prefs = load_prefs(settings)
        model = resolve_model(settings, dry_run)
        light = resolve_model(settings, dry_run, purpose="light")
        markets = [m for m in all_markets(settings.data_dir) if not track or m.track.lower() in {t.lower() for t in track}]
        if not markets:
            _fail("No market profile for that. Run `resumectl market build` first.")
        for mp in markets:
            with console.status(f"{mp.track}: writing the base resume…"):
                pdf = build_market_resume(profile, mp, model, settings.builds_dir, prefs.hype, light)
            mp.base_resume = str(pdf)
            save_market(settings.data_dir, mp)
            console.print(f"[green]✓[/] {mp.track}: {pdf}")


def cost(days: int = typer.Option(7, help="Look back this many days")) -> None:
    """What the model calls actually cost (logged from real token usage): per day, per step, per application."""
    from .jobs.costs import summary_for

    settings = get_settings()
    with open_store(settings) as st:
        c = summary_for(settings.data_dir, st, days)
    if not c.calls:
        console.print("No model calls logged yet. The meter starts with the next run (it logs to data/usage.jsonl).")
        return
    t = Table(title=f"Model spend, last {days} day(s)")
    t.add_column("day")
    t.add_column("USD", justify="right")
    for d, v in c.days.items():
        t.add_row(d, f"${v:.2f}")
    console.print(t)
    p = Table(title="By step")
    p.add_column("step")
    p.add_column("USD", justify="right")
    p.add_column("share", justify="right")
    for k, v in sorted(c.purposes.items(), key=lambda kv: -kv[1]):
        p.add_row(k, f"${v:.3f}", f"{v / c.total:.0%}" if c.total else "")
    console.print(p)
    console.print(f"Total ${c.total:.2f} over {c.calls} call(s)"
                  + (f" · {c.unpriced_calls} call(s) on models without a price" if c.unpriced_calls else ""))
    if c.applications:
        console.print(f"{c.applications} application(s): [bold]${c.effective_per_application:.3f}[/] per application all-in "
                      f"(includes scoring jobs you didn't apply to); ${c.own_per_application:.3f} for each one's own calls.")


def register(app: typer.Typer) -> None:
    app.command("dashboard")(dashboard)
    app.command("setup-apply")(setup_apply)
    app.command("answers")(answers)
    app.command("hunt")(hunt)
    app.command("outreach")(outreach)
    app.command("cost")(cost)
    app.add_typer(jobs_app, name="jobs")
    app.add_typer(apply_app, name="apply")
    app.add_typer(market_app, name="market")
    from .cli_startups import register as _register_startups

    _register_startups(app)
