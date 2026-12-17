"""Data contracts for job discovery, ranking and applying."""

from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

AtsName = Literal["greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "breezy"]
ATS_NAMES: tuple[str, ...] = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "breezy")

# Pipeline states, in order. Terminal: filtered_out, submitted, skipped.
JobStatus = Literal[
    "discovered", "filtered_out", "candidate", "scored", "low_fit", "tailored",
    "submitted", "needs_manual", "failed", "skipped",
]


KNOWN_AGGREGATORS = ("jobgether", "huzzle", "pavago", "crossover", "jobot", "dice", "hired", "remotehunter", "lensa")
AGGREGATOR_JOB_COUNT = 1000  # a single board with more open jobs than this is probably an aggregator


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")


class JobPosting(_Base):
    ats: AtsName
    company_token: str
    company_name: str
    job_id: str
    title: str
    location: str = ""
    remote: bool = False
    url: str
    apply_url: str
    description_text: str = ""
    posted_at: Optional[str] = None
    salary: Optional[str] = None
    departments: list[str] = Field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.ats}:{self.company_token}:{self.job_id}"


# Title words per role family. A track's `titles` decide which job titles it accepts.
SOFTWARE_TITLES = [
    "software", "swe", "sde", "backend", "back-end", "back end", "frontend", "front-end", "front end", "full stack", "full-stack",
    "fullstack", "platform engineer", "platform engineering", "infrastructure engineer", "infra engineer", "devops", "devsecops",
    "site reliability", "sre", "cloud engineer", "cloud infrastructure", "data engineer", "data platform", "analytics engineer",
    "web developer", "web engineer", "mobile engineer", "mobile developer", "ios", "android", "developer", "programmer",
    "api engineer", "implementation engineer", "integration engineer", "integrations engineer", "application engineer",
    "applications engineer", "application developer", "qa engineer", "test engineer", "sdet", "test automation",
    "quality engineer", "security engineer", "embedded software", "firmware", "systems software", "developer experience",
    "devex", "developer tools", "build engineer", "release engineer", "reliability engineer", "production engineer",
    "support engineer", "technical support engineer", "business systems", "developer advocate", "developer relations", "devrel",
    "content engineer", "community engineer", "tools engineer", "automation engineer", "integration developer",
]
TRACK_PRESETS: list[tuple[tuple[str, ...], dict]] = [
    (("sdr", "sales development", "bdr", "business development"), {
        "titles": ["sales development", "sdr", "bdr", "business development representative", "business development associate",
                   "account development", "sales development representative", "inside sales", "account executive"],
        "exclude_titles": ["director", "vp", "head of", "manager"],
        "search": ["sales development representative", "SDR", "BDR"],
    }),
    (("growth", "marketing", "demand gen"), {
        "titles": ["growth", "demand gen", "demand generation", "marketing engineer", "lifecycle", "performance marketing",
                   "gtm", "go-to-market", "marketing associate", "growth marketing"],
        "exclude_titles": ["director", "vp", "head of"],
        "search": ["growth", "growth engineer", "growth marketing"],
    }),
    (("software", "swe", "backend", "frontend", "full stack", "fullstack"), {
        "titles": SOFTWARE_TITLES,
        "exclude_titles": ["staff", "principal", "director", "vp", "head of", "distinguished", "fellow", "business developer"],
        "search": [],
    }),
    # Other engineering tracks accept only their own name (plus MTS). Never bare "engineer"/"developer": those also
    # match plumbing, civil, mechanical and aerospace jobs, which then cost a scoring call each.
    (("engineer", "developer", "ml", "ai", "deployed", "data", "research", "scientist"), {
        "titles": ["technical staff"],
        "exclude_titles": ["staff", "principal", "director", "vp", "head of", "distinguished", "fellow"],
        "search": [],
    }),
]
EARLY_CAREER_WORDS = ("new grad", "new graduate", "university", "graduate", "entry level", "entry-level", "junior", "associate",
                      "early career", "early-career", "apprentice", "residency", "rotational", "2026", "2027")


class Track(_Base):
    """One role family to go after (e.g. 'AI engineer', 'SDR', 'Growth')."""

    name: str
    search: list[str] = Field(default_factory=list, description="Discovery keywords (defaults to the name)")
    titles: list[str] = Field(default_factory=list, description="A job title containing any of these belongs to this track")
    exclude_titles: list[str] = Field(default_factory=list)

    @classmethod
    def from_name(cls, name: str) -> "Track":
        low = name.lower()
        preset = next((p for keys, p in TRACK_PRESETS if any(k in low.split() or k in low for k in keys)), None)
        if preset is None:
            return cls(name=name, search=[name], titles=[low])
        return cls(name=name, search=list(dict.fromkeys([name, *preset["search"]])),
                   titles=list(dict.fromkeys([low, *preset["titles"]])), exclude_titles=list(preset["exclude_titles"]))


DEFAULT_TRACKS = ["AI engineer", "Software engineer", "Machine learning engineer"]


class ScaleDownSteps(_Base):
    """Which steps use ScaleDown's small models (many narrow calls) instead of Claude. Needs SCALEDOWN_API_KEY.
    A step whose ScaleDown call fails falls back to Claude for that item, never to a guess."""

    requirements: bool = Field(False, description="Market: read each job's skills/years/degree/domains (~10 calls/job)")
    fit_gate: bool = Field(False, description="Before fit scoring: sponsorship/citizenship/clearance with quoted proof")
    form_topics: bool = Field(False, description="Form questions your rules miss: pick which saved rule applies")
    fact_match: bool = Field(False, description="Reworded questions: match to answers you already gave")
    gap_triage: bool = Field(False, description="Market: ask vs missing for skills you haven't proven")
    ingest: bool = Field(False, description="Resume import: read contact/education/roles from the file")
    only: bool = Field(False, description="ScaleDown only: no Claude calls while hunting/applying. Fit scored by ScaleDown, "
                       "every job gets its track's base resume, outreach uses templates, free-text questions go to you.")


class StartupPrefs(_Base):
    """Funded-startup outreach (`resumectl startups`). Emails are only ever drafted; you press send."""

    days: int = Field(45, description="Look back this many days for funding news / filings")
    rounds: list[str] = Field(default_factory=lambda: ["pre_seed", "seed", "series_a"])
    countries: list[str] = Field(default_factory=lambda: ["US"], description="Only companies here (empty = anywhere)")
    min_amount_usd: int = 250_000
    max_amount_usd: int = 30_000_000
    sources: list[str] = Field(default_factory=lambda: ["news", "yc", "hn", "sec", "x"])
    yc_months: int = Field(18, description="YC companies from batches in the last N months (seed stage)")
    areas: list[str] = Field(default_factory=lambda: ["AI", "developer tools"], description="Extra news queries: seed round <area>")
    daily_drafts: int = Field(15, ge=0, description="Max new email drafts per day")
    people_per_company: int = Field(2, ge=1, le=4, description="People to find emails for (backups)")
    emails_per_company: int = Field(1, ge=1, le=3, description="People to email at one company (1 = no copy-paste to co-founders)")
    gmail_account: Optional[str] = Field(None, description="Composio Gmail account (word id or alias) to create drafts in")
    allow_paid: bool = Field(False, description="Allow paid Composio tools (Limadata, Fundable)")
    paid_budget_usd: float = Field(1.0, ge=0, description="Max spend on paid tools per run")
    router: bool = Field(False, description="Let ScaleDown's toolcall model choose the enrichment steps")
    use_batches: bool = Field(False, description="Use ScaleDown /v1/batches for triage (slow; falls back to realtime)")
    do_not_contact: list[str] = Field(default_factory=list, description="Company names / domains never to email")
    allow_unverified_emails: bool = Field(False, description="Also draft to guessed / pattern emails (they bounce often; "
                                                             "bounces hurt your Gmail's sender reputation)")


class Preferences(_Base):
    """What jobs to go after. Lives in data/preferences.yaml; every field is user-editable."""

    tracks: list[Track] = Field(default_factory=lambda: [Track.from_name(n) for n in DEFAULT_TRACKS])
    locations: list[str] = Field(
        default_factory=list, description="Accepted location substrings, e.g. 'San Francisco', 'New York', 'United States'."
    )
    remote_ok: bool = True
    remote_only: bool = False
    needs_sponsorship: bool = False
    exclude_companies: list[str] = Field(
        default_factory=lambda: list(KNOWN_AGGREGATORS),
        description="Company names or board tokens to skip. Starts with known job aggregators / staffing agencies, "
        "which re-post other companies' jobs (applying there sends your data to a middleman).",
    )
    exclude_keywords: list[str] = Field(
        default_factory=lambda: ["active security clearance", "TS/SCI", "clearance required"],
        description="Skip jobs whose description contains any of these.",
    )
    max_age_days: int = Field(60, description="Ignore postings older than this.")
    min_fit: int = Field(40, ge=0, le=100)
    daily_cap: int = Field(50, ge=0)
    max_per_company: int = Field(3, ge=1, description="Max applications per company per 30 days.")
    hype: int = Field(4, ge=1, le=5, description="How hard your REAL facts are sold (4 = lead with outcome and scale). Never adds claims.")
    tailor_min_fit: int = Field(
        55, ge=0, le=100,
        description="Jobs at or above this fit get a resume written for that exact posting. Below it, the best resume "
        "already built for the same track is reused (no model calls). 0 = tailor every job.",
    )
    premium_max_fit: int = Field(
        84, ge=0, le=100,
        description="Tailored jobs up to this fit get the main (strongest) model: translating real experience into the "
        "employer's language matters most there. Above it the job already matches well, so the light model writes.",
    )
    outreach_min_fit: int = Field(0, ge=0, le=100, description="Find contacts and draft outreach only for jobs at or above this fit.")
    scaledown: ScaleDownSteps = Field(default_factory=ScaleDownSteps)
    startups: StartupPrefs = Field(default_factory=StartupPrefs)

    @model_validator(mode="before")
    @classmethod
    def _migrate(cls, data):
        """Old files had search_queries + title_include/title_exclude; turn them into tracks."""
        if not isinstance(data, dict) or data.get("tracks"):
            return data
        queries = data.pop("search_queries", None)
        include = data.pop("title_include", None) or []
        exclude = data.pop("title_exclude", None) or []
        if not queries and include:  # title words only: one track made of them
            queries = None
            data["tracks"] = [{"name": include[0], "search": [include[0]], "titles": [w.lower() for w in include],
                               "exclude_titles": [w.lower() for w in exclude] or ["staff", "principal", "director", "vp", "head of"]}]
        if queries:
            tracks = []
            for q in queries:
                t = Track.from_name(q)
                if any(w in t.titles for w in ("engineer", "developer")):  # an engineering track keeps the old title words
                    t.titles = list(dict.fromkeys(t.titles + [w.lower() for w in include]))
                t.exclude_titles = list(dict.fromkeys(t.exclude_titles + [w.lower() for w in exclude if w.lower() not in ("manager", "intern")]))
                tracks.append(t.model_dump())
            data["tracks"] = tracks
        return data

    @property
    def search_queries(self) -> list[str]:
        return list(dict.fromkeys(q for t in self.tracks for q in (t.search or [t.name])))

    def match_track(self, title: str) -> tuple[Optional[str], Optional[str]]:
        """(track name, None) if some track accepts the title, else (None, reason)."""
        low = title.lower()

        def has(w: str) -> bool:
            return re.search(rf"(?<![a-z0-9]){re.escape(w.lower())}(?![a-z0-9])", low) is not None

        excluded_by = None
        # most specific first: a track whose own name is in the title beats one matching a generic word
        # (if none is named in the title, your track order decides)
        ordered = sorted(enumerate(self.tracks), key=lambda it: (not has(it[1].name), -len(it[1].name) if has(it[1].name) else it[0]))
        ordered = [t for _, t in ordered]
        for t in ordered:
            hits = [w for w in t.titles or [t.name] if has(w)]
            if not hits:
                continue
            # an accepted phrase can contain an excluded word ("member of technical staff" vs "staff"): mask the
            # accepted multi-word phrases first, so "Staff Engineer" is still excluded but MTS roles are not
            masked = low
            for w in sorted((w for w in hits if " " in w.strip()), key=len, reverse=True):
                masked = re.sub(rf"(?<![a-z0-9]){re.escape(w.lower())}(?![a-z0-9])", " ", masked)
            bad = next((w for w in t.exclude_titles if re.search(rf"(?<![a-z0-9]){re.escape(w.lower())}(?![a-z0-9])", masked)), None)
            if bad:
                excluded_by = excluded_by or f"title contains '{bad}'"
                continue
            return t.name, None
        return None, excluded_by or "title doesn't match any track"


class FitScore(_Base):
    score: int = Field(ge=0, le=100, description="0-100 likelihood this candidate gets a first-round interview")
    reasons: list[str] = Field(default_factory=list, description="2-4 short reasons grounded in profile and JD")
    risks: list[str] = Field(
        default_factory=list,
        description="Uncertainties that lower the score but never block: unknown sponsorship policy, experience gap, etc.",
    )
    dealbreakers: list[str] = Field(
        default_factory=list,
        description="ONLY hard requirements the JD states explicitly (e.g. 'will not sponsor', 'U.S. citizens only'). "
        "Each must have its exact JD quote in dealbreaker_quotes.",
    )
    dealbreaker_quotes: list[str] = Field(default_factory=list, description="Verbatim JD sentence for each dealbreaker")


class AnswerFact(_Base):
    question_pattern: str = Field(description="Words that identify the question, e.g. 'notice period'")
    answer: str
    question: Optional[str] = Field(None, description="The full question you answered; lets reworded versions of it reuse the answer")


class FactMatch(_Base):
    key: str
    fact: Optional[int] = Field(None, description="id of the learned question that asks the same thing, or null")
    same_question: bool = False
    differing_details: list[str] = Field(default_factory=list, description="Any detail that differs: city, company, days, amount, currency, language, timeframe")


class FactMatchPlan(_Base):
    matches: list[FactMatch] = Field(default_factory=list)


class AnswerBank(_Base):
    """Your own answers to common application questions. Never invented by the tool."""

    authorized_to_work: Optional[str] = Field(None, description="e.g. 'Yes' (for the job's country)")
    needs_sponsorship: Optional[str] = Field(None, description="'Yes' or 'No'")
    willing_to_relocate: Optional[str] = None
    earliest_start: Optional[str] = None
    salary_expectation: Optional[str] = None
    notice_period: Optional[str] = None
    current_location: Optional[str] = None
    phone_country: Optional[str] = Field(None, description="Country for phone-number pickers, e.g. 'United States'")
    how_did_you_hear: Optional[str] = "Company careers page"
    pronouns: Optional[str] = None
    # EEO / voluntary self-identification. Default: decline.
    gender: str = "Decline to self-identify"
    race_ethnicity: str = "Decline to self-identify"
    veteran_status: str = "I don't wish to answer"
    disability_status: str = "I don't wish to answer"
    hispanic_latino: str = "Decline to self-identify"
    accept_acknowledgements: bool = Field(
        False,
        description="Allow ticking required 'I acknowledge / certify / consent / agree' boxes (privacy notices, "
        "arbitration agreements, accuracy certifications). Off = such forms go to the manual queue.",
    )
    references_file: Optional[str] = Field(None, description="Path to your own references document; used for 'upload references' fields")
    # ---- learned rules: answer a KIND of question once, in any wording (see jobs/topics.py). Unset = manual.
    onsite_ok: Optional[bool] = Field(None, description="Willing to work on-site / in-office / hybrid at all?")
    onsite_cities: list[str] = Field(default_factory=list, description="Cities you'd work on-site in; ['anywhere'] = any city")
    onsite_max_days: Optional[int] = Field(None, ge=1, le=5, description="Most in-office days per week you accept")
    street_address: Optional[str] = Field(None, description="Full street address for 'Address' fields")
    english_level: Optional[str] = Field(None, description="Native, C2, C1, B2, B1, A2 or A1")
    languages: dict[str, str] = Field(default_factory=dict, description="Other languages and your level, e.g. German: None, Hindi: Native")
    gpa: Optional[str] = Field(None, description="Overrides the GPA in your profile, e.g. 3.4")
    sat: Optional[str] = None
    act: Optional[str] = None
    gre: Optional[str] = None
    over_18: Optional[str] = None
    full_time_ok: Optional[str] = None
    essential_functions: Optional[str] = Field(None, description="Can perform the essential functions with/without accommodation")
    us_hours_ok: Optional[str] = Field(None, description="Can work / overlap with US business hours")
    travel_ok: Optional[str] = Field(None, description="Open to occasional travel (<=25%)")
    remote_productive: Optional[str] = Field(None, description="Productive working from home")
    referred: Optional[str] = Field(None, description="Usually 'No': were you referred by an employee?")
    relatives_employed: Optional[str] = Field(None, description="Usually 'No': relatives working at the company?")
    employers_complete: bool = Field(False, description="Your profile lists every employer you've had, so 'worked here before?' = No for others")
    non_compete: Optional[str] = None
    felony: Optional[str] = None
    terminated: Optional[str] = Field(None, description="Ever terminated or asked to resign?")
    facts: list[AnswerFact] = Field(default_factory=list)


class FormField(_Base):
    """One question on an application form, as scraped from the page."""

    key: str = Field(description="Stable identifier: input name/id")
    label: str
    kind: Literal["text", "textarea", "select", "radio", "checkbox", "file", "email", "tel", "url", "other"] = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list)
    raw_type: str = Field("", description="The ATS's own field type, used by the form filler")
    multi: bool = False


class FieldAnswer(_Base):
    key: str
    value: Optional[str] = Field(None, description="Answer text, or an exact option label for select/radio")
    source: Literal["contact", "answer_bank", "profile", "generated", "resume", "unanswerable"] = "unanswerable"
    note: str = ""


class AnswerPlan(_Base):
    """LLM output: answers for the questions deterministic matching could not resolve."""

    answers: list[FieldAnswer] = Field(default_factory=list)


# --------------------------------------------------------------------------- market profile (jobs/market.py)


class SkillReq(_Base):
    name: str = Field(description="One skill, tool, language, framework or method, short canonical name, e.g. 'Python', 'Kubernetes', 'cold calling'")
    must: bool = Field(True, description="True if required, False if 'nice to have' / 'bonus' / 'preferred'")


class JobRequirements(_Base):
    """What one job description asks for. Extracted, never inferred beyond the text."""

    skills: list[SkillReq] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list, description="Industry/problem domains, e.g. 'fintech', 'developer tools'")
    min_years: Optional[int] = Field(None, description="Minimum years of experience stated, else null")
    degree: Optional[Literal["none", "bachelor", "master", "phd"]] = Field(None, description="Minimum degree stated, else null")
    proof_signals: list[str] = Field(default_factory=list, description="Things they want to see a candidate has DONE (max 5), short")
    responsibilities: list[str] = Field(default_factory=list, description="Main things the hire will do (max 5), short")


class SignalCluster(_Base):
    text: str
    share: float = 0.0


class _Cluster(_Base):
    text: str = Field(description="One plain sentence naming the theme")
    members: list[int] = Field(default_factory=list, description="ids of the input items in this theme")


class MarketSynthesis(_Base):
    proof_signals: list[_Cluster] = Field(default_factory=list, description="6-10 recurring themes")
    responsibilities: list[_Cluster] = Field(default_factory=list, description="5-8 recurring themes")


class GapCall(_Base):
    name: str
    status: Literal["ask", "missing"] = Field(description="ask = plausible from their background, worth asking; missing = no sign of it")
    why: str = ""


class GapTriage(_Base):
    items: list[GapCall] = Field(default_factory=list)


class SkillStat(_Base):
    name: str
    share: float = Field(description="Share of the track's jobs that mention it")
    must_share: float = Field(0.0, description="Share that REQUIRE it")
    status: Literal["evidenced", "ask", "missing"] = "missing"
    evidence: str = Field("", description="Brag entry ids / profile section where it literally appears")
    why: str = ""
    jobs_unlocked: int = 0


class ProjectIdea(_Base):
    gap: str
    project: str = Field(description="What to build or earn, specific and small")
    builds_on: str = Field("", description="Which of the candidate's existing work it extends")
    hours: int = Field(20, ge=1, le=80)
    resume_line_once_done: str = Field(description="The resume bullet this would TRUTHFULLY earn after it is done")
    why_it_convinces: str = ""


class ProjectPlan(_Base):
    projects: list[ProjectIdea] = Field(default_factory=list)


class MarketProfile(_Base):
    track: str
    jobs_analyzed: int
    generated_at: str
    near_full_matches: int = Field(0, description="Jobs where at most one common must-have is not evidenced in your profile")
    skills: list[SkillStat] = Field(default_factory=list)
    years: dict[str, int] = Field(default_factory=dict)
    degree: dict[str, int] = Field(default_factory=dict)
    domains: list[SignalCluster] = Field(default_factory=list)
    proof_signals: list[SignalCluster] = Field(default_factory=list)
    responsibilities: list[SignalCluster] = Field(default_factory=list)
    projects: list[ProjectIdea] = Field(default_factory=list)
    base_resume: Optional[str] = None
