"""Interactive Rich diff & Defensibility Gate."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .schemas import BulletDraft, TailoredResume, TailoredSectionEntry

ACTIONS = {
    "a": "Approve",
    "t": "Tone down (hype - 1)",
    "h": "Hype harder (hype + 1)",
    "e": "Edit inline",
    "d": "Drop bullet",
    "q": "Approve remaining",
}

# (bullet, new_hype, direction) -> rewritten bullet
RewriteFn = Callable[[BulletDraft, int, str], BulletDraft]
ChooseFn = Callable[[str], str]  # prompt -> action key (single char)
EditFn = Callable[[str], str]  # current text -> edited text
CheckFn = Callable[[str], list[str]]  # text -> problems (anti-slop / length)


@dataclass
class ReviewStats:
    approved: int = 0
    edited: int = 0
    rewritten: int = 0
    dropped: int = 0
    auto_approved: int = 0
    log: list[str] = field(default_factory=list)


def bullet_panel(sec: TailoredSectionEntry, b: BulletDraft, hype: int, idx: int, total: int, problems: list[str] | None = None) -> Panel:
    grid = Table.grid(expand=True, padding=(0, 2))
    grid.add_column(ratio=1)
    grid.add_column(ratio=1)
    grid.add_row(Text("RAW FACT", style="bold cyan"), Text("HYPED BULLET", style="bold magenta"))
    grid.add_row(Text(b.source_quote, style="cyan"), Text(b.text, style="bold"))
    parts: list = [grid, Text("")]
    meta = Text()
    if b.is_stretch:
        meta.append(" [STRETCH] ", style="bold black on yellow")
        meta.append(f" {b.stretch_reason or 'aggressive framing'}", style="yellow")
        meta.append("\n")
    meta.append("Defense: ", style="bold green")
    meta.append(b.interview_defense or "—", style="green")
    meta.append(f"\n{len(b.text)} chars · priority {b.priority_score}/10 · hype {hype}/5 · source ", style="dim")
    meta.append(b.source_brag_id, style="dim italic")
    parts.append(meta)
    if problems:
        parts.append(Text("⚠ " + "; ".join(problems), style="red"))
    return Panel(Group(*parts), title=f"[{idx}/{total}] {sec.title} — {sec.organization}", border_style="yellow" if b.is_stretch else "blue")




def _keypress_choose(prompt: str) -> str:
    """Single keypress (no Enter). Ctrl+C → approve remaining, so the build is never lost."""
    import click

    Console().print(f"{prompt}  " + "  ".join(f"[bold cyan]{k}[/] {v}" for k, v in ACTIONS.items()))
    try:
        ch = click.getchar()
    except (KeyboardInterrupt, EOFError):
        return "q"
    return "q" if ch in ("\x03", "\x04") else ch


def _questionary_edit(text: str) -> str:
    import questionary

    return (questionary.text("Edit bullet:", default=text).ask() or text).strip()


def review_resume(
    resume: TailoredResume,
    rewrite: RewriteFn,
    check: CheckFn,
    review_all: bool = False,
    choose: ChooseFn | None = None,
    edit: EditFn | None = None,
    console: Console | None = None,
) -> tuple[TailoredResume, ReviewStats]:
    """Walk [STRETCH] bullets first (all bullets with review_all). Mutates and returns the resume."""
    console = console or Console()
    choose = choose or _keypress_choose
    edit = edit or _questionary_edit
    stats = ReviewStats()

    queue = [(s, b) for s, b in resume.all_bullets() if b.is_stretch]
    if review_all:
        queue += [(s, b) for s, b in resume.all_bullets() if not b.is_stretch]
    if not queue:
        console.print("[green]No [STRETCH] bullets to review.[/] (use --review-all to review every bullet)")
        return resume, stats

    console.print(f"\n[bold]Defensibility Gate[/] — {len(queue)} bullet(s) to review\n")
    approve_rest = False
    for i, (sec, original) in enumerate(queue, 1):
        if approve_rest:
            stats.auto_approved += 1
            continue
        b, hype = original, resume.hype_level
        problems: list[str] = []
        while True:
            console.print(bullet_panel(sec, b, hype, i, len(queue), problems))
            action = (choose("Action?") or "a").strip().lower()[:1]
            if action == "a":
                stats.approved += 1
                break
            if action == "q":
                approve_rest = True
                stats.approved += 1
                break
            if action == "d":
                sec.bullets.remove(b)
                stats.dropped += 1
                stats.log.append(f"dropped: {b.text}")
                if not sec.bullets:
                    console.print(f"[yellow]Note:[/] {sec.organization} now has no bullets and will be omitted.")
                break
            if action in ("t", "h"):
                new_hype = max(1, min(5, hype + (-1 if action == "t" else 1)))
                if new_hype == hype:
                    console.print(f"[yellow]Already at hype {hype}.[/]")
                    continue
                direction = "tone down" if action == "t" else "hype harder"
                try:
                    with console.status(f"Rewriting at hype {new_hype}…"):
                        nb = rewrite(b, new_hype, direction)
                except Exception as e:
                    console.print(f"[red]Rewrite failed:[/] {e}")
                    continue
                sec.bullets[sec.bullets.index(b)] = nb
                b, hype = nb, new_hype
                stats.rewritten += 1
                problems = check(b.text)
                continue
            if action == "e":
                new_text = edit(b.text)
                if new_text and new_text != b.text:
                    nb = b.model_copy(update={"text": new_text})
                    sec.bullets[sec.bullets.index(b)] = nb
                    b = nb
                    stats.edited += 1
                    problems = check(b.text)
                continue
            console.print(f"[red]Unknown action '{action}'.[/] Choose one of: {', '.join(ACTIONS)}")

    resume.experience = [s for s in resume.experience if s.bullets]
    resume.projects = [s for s in resume.projects if s.bullets]
    return resume, stats
