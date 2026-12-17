"""Prompts for the market profile: extract what jobs ask for, cluster it, triage gaps, propose projects."""

from __future__ import annotations

EXTRACT_SYSTEM = """You read one job description and list what it asks for. Extract only what the text states.

- skills: every concrete skill, tool, language, framework, platform or method named (e.g. Python, React, Kubernetes,
  LLM evaluation, SQL, Salesforce, cold calling, outbound prospecting). Use short, common canonical names
  ("JavaScript" not "JS/ES6 experience"). must=false if the text marks it preferred / nice to have / bonus / plus.
  Do not list soft traits ("team player", "passionate") as skills.
- min_years: the smallest number of years of experience the text requires, else null.
- degree: the minimum degree it requires ("none" if it says no degree needed), else null.
- proof_signals: up to 5 short phrases naming things they want a candidate to have DONE ("shipped LLM features to
  production", "built and owned a data pipeline", "booked meetings through cold outbound").
- responsibilities: up to 5 short phrases for what the hire will do.
- domains: industries or problem areas (e.g. "fintech", "developer tools", "healthcare"), up to 3."""


def build_extract_prompt(title: str, company: str, description: str) -> str:
    return f"<job>\nTitle: {title}\nCompany: {company}\n\n{description[:7000]}\n</job>"


SYNTH_SYSTEM = """You group short phrases taken from many job descriptions of one role type into recurring themes.
Each input item has an id and a count (how many jobs said it). Return themes that a hiring manager would
recognise, each one plain sentence (no buzzwords), with the ids of the items that belong to it. Only group
items that truly mean the same thing. Prefer fewer, sharper themes; ignore one-off items."""


def build_synth_prompt(track: str, signals_json: str, responsibilities_json: str) -> str:
    return (f"Role type: {track}\n\n<proof_signals>\n{signals_json}\n</proof_signals>\n\n"
            f"<responsibilities>\n{responsibilities_json}\n</responsibilities>")


TRIAGE_SYSTEM = """You compare skills that employers ask for with a candidate's recorded background. None of these
skills appears word-for-word in their profile. For each, decide:
- "ask": the background makes it plausible they used it without writing it down (e.g. they built web backends,
  so they may well have used Docker). Worth asking them.
- "missing": nothing in the background suggests it.
Never claim they have it. Give a short reason. Return one item per skill given."""


def build_triage_prompt(track: str, digest: str, skills_json: str) -> str:
    return f"Role type: {track}\n\n<candidate>\n{digest}\n</candidate>\n\n<skills>\n{skills_json}\n</skills>"


PROJECT_SYSTEM = """You help a candidate close the gaps between their background and what employers in one role type
ask for most. For each gap given, propose ONE small, specific project or credential they could finish in at most
40 hours that would make the gap truthfully claimable. Prefer projects that extend work they have already done.
Give: what to build/earn, which existing work it builds on, honest hours, the exact resume line it would earn
ONCE DONE (concrete, no buzzwords like "leveraged", "spearheaded", "passionate", "cutting-edge"), and one sentence
on why that convinces a hiring manager for this role. Never suggest misrepresenting anything."""


def build_project_prompt(track: str, digest: str, gaps_json: str, signals: str) -> str:
    return (f"Role type: {track}\n\nWhat strong candidates show: {signals}\n\n<candidate>\n{digest}\n</candidate>\n\n"
            f"<gaps>\n{gaps_json}\n</gaps>")
