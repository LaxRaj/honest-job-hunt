"""`resumectl startups ...`: funded-startup outreach (find -> enrich -> draft). ScaleDown does the reading."""

from __future__ import annotations

import json
from typing import Optional

import typer
from rich.table import Table

from .cli import DRY_RUN_HELP, _fail, _load_profile, console, guarded
from .config import get_settings

startups_app = typer.Typer(help="Recently funded Seed / Series A startups: find them, read everything public, draft personal "
                                "emails into your Gmail (you press send).", no_args_is_help=True, rich_markup_mode="rich")


def _setup(dry_run: bool):
    from .agents import scaledown as sd
    from .agents.llm import set_usage_log
    from .cli_jobs import load_prefs
    from .integrations import composio

    settings = get_settings()
    prefs = load_prefs(settings)
    if dry_run:
        from .agents.demo import demo_scaledown_transport

        sd.set_transport(demo_scaledown_transport)
        composio.set_runner(lambda slug, data, acct: {"successful": True, "data": {}})
        set_usage_log(None)
    else:
        if not sd.available():
            _fail("SCALEDOWN_API_KEY is not set (startups use ScaleDown for every reading step).")
        set_usage_log(settings.data_dir / "usage.jsonl")
    composio.set_budget(prefs.startups.allow_paid, prefs.startups.paid_budget_usd)
    return settings, prefs


def _say(m: str) -> None:
    console.print(f"[dim]{m}[/]")


@startups_app.command("find")
def find(
    days: Optional[int] = typer.Option(None, help="Look back N days (default: preferences.startups.days)"),
    sources: Optional[str] = typer.Option(None, help="Comma list: news,yc,hn,sec,x,fundable"),
    max_items: int = typer.Option(150, help="News / HN / X items to read this run (the rest wait for the next run)"),
    dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP),
) -> None:
    """Collect funding news / filings / launches and read them with ScaleDown into a list of companies."""
    from .cli_jobs import open_store
    from .startups.pipeline import find as run_find

    settings, prefs = _setup(dry_run)
    sp = prefs.startups.model_copy(update={"days": days} if days else {})
    with guarded(), open_store(settings) as st, console.status("finding funded startups…"):
        rep = run_find(st, sp, sources.split(",") if sources else None, log=_say, max_items=max_items)
    console.print(f"[green]✓[/] {rep.items} items ({rep.new_items} new) → {rep.funding} funding announcements → "
                  f"{rep.kept} kept; {rep.companies} companies on file.")
    if rep.dropped:
        console.print("[dim]dropped: " + ", ".join(f"{k} {v}" for k, v in sorted(rep.dropped.items(), key=lambda x: -x[1])) + "[/]")


@startups_app.command("enrich")
def enrich(limit: int = typer.Option(20, help="Companies to enrich this run"),
           dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP)) -> None:
    """Website, what they build, tech, open roles, people and emails, and a fit score: all read by ScaleDown."""
    from .cli_jobs import open_store
    from .startups.pipeline import enrich as run_enrich

    settings, prefs = _setup(dry_run)
    profile = _load_profile(settings)
    with guarded(), open_store(settings) as st:
        rep = run_enrich(st, prefs.startups, profile, [t.name for t in prefs.tracks][:10], limit=limit, log=_say)
    console.print(f"[green]✓[/] enriched {rep.companies}: {rep.websites} websites, {rep.people} people, "
                  f"{rep.emails} with an email; {rep.held} held by the sanitation layer (see `startups list --status held`).")


@startups_app.command("draft")
def draft(limit: int = typer.Option(15, help="Max drafts this run (also capped per day)"),
          dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP)) -> None:
    """Write personal emails from real facts and put them in your Gmail drafts. Nothing is sent."""
    from .cli_jobs import open_store
    from .startups.email import draft as run_draft

    settings, prefs = _setup(dry_run)
    profile = _load_profile(settings)
    with guarded(), open_store(settings) as st:
        rep = run_draft(st, prefs.startups, profile, limit=limit, log=_say)
    console.print(f"[green]✓[/] {rep.drafted} draft(s), {rep.in_gmail} in Gmail; {rep.no_email} companies without a "
                  f"confirmed email or a known-role contact." + (f" {rep.skipped_existing} skipped (already in Gmail)."
                                                                 if rep.skipped_existing else ""))
    if rep.bounced:
        console.print(f"[yellow]bounced:[/] {', '.join(rep.bounced)} (never emailed again)")
    for h in rep.held[:5]:
        console.print(f"[yellow]held back:[/] {h}")


@startups_app.command("vet")
def vet_cmd(delete: bool = typer.Option(False, "--delete", help="Remove blocked drafts from Gmail and hold those companies"),
            redo: bool = typer.Option(False, "--redo", help="Also replace outdated drafts with their cleaned version")) -> None:
    """Re-check unsent drafts with the sanitation layer (wrong company, not early-stage, not US, unknown role,
    unsourced wording). Read-only unless --delete / --redo; nothing is ever sent."""
    from .cli_jobs import open_store
    from .startups.email import draft as run_draft, revet

    settings, prefs = _setup(False)
    profile = _load_profile(settings)
    with guarded(), open_store(settings) as st:
        rows = revet(st, prefs.startups, profile, delete=delete, redo=redo, log=_say)
        style = {"ok": "[green]ok[/]      ", "blocked": "[red]blocked[/] ", "outdated": "[yellow]outdated[/]"}
        for r in rows:
            console.print(f"{style[r['state']]} {r['company']} → {r['to']}" + ("  [dim](removed from Gmail)[/]" if r["removed"] else ""))
            for why in r["reasons"] + r["changes"]:
                console.print(f"           [dim]{why}[/]")
        drafts = [r for r in rows if r["id"] is not None]
        n = {k: sum(r["state"] == k for r in drafts) for k in ("ok", "blocked", "outdated")}
        held = sum(r["id"] is None for r in rows)
        console.print(f"Drafts: {n['ok']} clean, {n['blocked']} blocked, {n['outdated']} outdated."
                      + (f" {held} enriched compan{'y' if held == 1 else 'ies'} held before drafting." if held else ""))
        redone = sum(r["removed"] and r["state"] == "outdated" for r in drafts)
        if redo and redone:   # rewrite only what was removed; no new companies get drafted here
            rep = run_draft(st, prefs.startups, profile, limit=redone, log=_say)
            console.print(f"[green]✓[/] redrafted {rep.drafted} clean email(s), {rep.in_gmail} in Gmail.")
            for h in rep.held:
                console.print(f"[yellow]held back:[/] {h}")
        elif not (delete or redo) and (n["blocked"] or n["outdated"]):
            console.print("`resumectl startups vet --delete` removes blocked drafts; add `--redo` to replace outdated ones.")


@startups_app.command("sync")
def sync_cmd(days: int = typer.Option(30, help="Look back this many days in Gmail")) -> None:
    """Read your Gmail: mark bounced addresses (never emailed again) and drafts you sent. Reads only; sends nothing."""
    from .cli_jobs import open_store
    from .startups.gmail_sync import sync

    settings, prefs = _setup(False)
    if not prefs.startups.gmail_account:
        _fail("Set startups.gmail_account in data/preferences.yaml first.")
    with guarded(), open_store(settings) as st:
        rep = sync(st, prefs.startups.gmail_account, days, log=_say)
    console.print(f"[green]✓[/] {rep.sent} marked sent; {len(rep.bounced)} bounced"
                  + (f": {', '.join(rep.bounced)}" if rep.bounced else "."))


@startups_app.command("run")
def run(limit: int = typer.Option(20), drafts: int = typer.Option(15), dry_run: bool = typer.Option(False, "--dry-run", help=DRY_RUN_HELP)) -> None:
    """find → enrich → draft."""
    find(None, None, 150, dry_run)
    enrich(limit, dry_run)
    draft(drafts, dry_run)


@startups_app.command("list")
def list_(status: Optional[str] = typer.Option(None, help="new,enriched,held,drafted,contacted,replied,skipped"),
          limit: int = typer.Option(40)) -> None:
    from .cli_jobs import open_store
    from .startups import db

    settings = get_settings()
    with open_store(settings) as st:
        rows = db.listing(st, status.split(",") if status else None, limit=limit)
        t = Table(show_lines=False)
        for c in ("company", "round", "raised", "date", "fit", "status", "builds"):
            t.add_column(c)
        for s in rows:
            t.add_row(s["name"], s.get("round") or "", f"${s['amount_usd']:,}" if s.get("amount_usd") else "",
                      s.get("announced_at") or "", str(s.get("fit_score") or ""), s["status"], (s.get("building") or "")[:60])
    console.print(t)


@startups_app.command("show")
def show(name: str) -> None:
    from .cli_jobs import open_store
    from .startups import db

    settings = get_settings()
    with open_store(settings) as st:
        hits = db.search_name(st, name)
        if not hits:
            _fail(f"No startup matching '{name}'.")
        s = hits[0]
        console.print(f"[bold]{s['name']}[/] {s.get('website') or ''}  {s.get('round') or ''} "
                      f"{('$' + format(s['amount_usd'], ',')) if s.get('amount_usd') else ''} {s.get('announced_at') or ''}")
        for k in ("building", "location", "track", "fit_score", "status", "note"):
            if s.get(k):
                console.print(f"  {k}: {s[k]}")
        for k in ("investors", "tech", "hiring_roles"):
            if s.get(k):
                console.print(f"  {k}: {', '.join(s[k])}")
        for src in s.get("sources") or []:
            console.print(f"  [dim]source ({src['kind']}): {src.get('quote', '')[:100]} {src.get('url', '')}[/]")
        for p in db.people(st, s["id"]):
            console.print(f"  · {p['name']} ({p['title'] or '?'}, {p['kind']}) {p['linkedin_url'] or ''} "
                          f"{', '.join(e['address'] + ' [' + e['how'] + ']' for e in p['emails'])}")
        for o in db.outreach_rows(st, s["id"]):
            console.print(f"\n[bold]to {o['name']} <{o['to_email']}> ({o['status']})[/]\n{o['subject']}\n\n{o['body']}")


def _set_status(name: str, status: str) -> None:
    from .cli_jobs import open_store
    from .startups import db

    settings = get_settings()
    with open_store(settings) as st:
        hits = db.search_name(st, name)
        if not hits:
            _fail(f"No startup matching '{name}'.")
        db.update(st, hits[0]["id"], status=status)
    console.print(f"[green]✓[/] {hits[0]['name']} → {status}")


@startups_app.command("skip")
def skip(name: str) -> None:
    """Don't draft for this company."""
    _set_status(name, "skipped")


@startups_app.command("dnc")
def dnc(name: str) -> None:
    """Never contact this company (also added to preferences.startups.do_not_contact)."""
    from .cli_jobs import load_prefs
    from .storage import save_model_yaml

    _set_status(name, "do_not_contact")
    settings = get_settings()
    prefs = load_prefs(settings)
    if name not in prefs.startups.do_not_contact:
        prefs.startups.do_not_contact.append(name)
        save_model_yaml(settings.preferences_path, prefs)


def register(app: typer.Typer) -> None:
    app.add_typer(startups_app, name="startups")
