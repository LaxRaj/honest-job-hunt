# resumectl

A local-first CLI that turns your messy background into a tailored, one-page, ATS-safe resume, without inventing anything.

1. **Brag Bank:** `ingest` existing resumes and notes into `data/profile.yaml`.
2. **Interrogator:** `grill` asks one sharp question at a time until each experience has a problem, mechanisms, metrics (or defensible proxies), impact and ownership.
3. **Standout Rubric:** `target` models what the top 5% of candidates for a specific role and company tier show on paper.
4. **Hype Engine:** `build` rewrites your real facts at a chosen intensity (`--hype 1..5`). A deterministic anti-slop validator and an interactive **Defensibility Gate** check every bullet.
5. **Compiler:** renders a matching `resume.docx` and `resume.pdf`, auto-compresses to fit the page count, runs an ATS text-extraction audit, and writes `interview_cheat_sheet.md`.

## Install

```bash
# Python 3.11+, uv
uv sync
uv run resumectl --help

# PDF engine (recommended): Typst
brew install typst                    # macOS
cargo install --locked typst-cli      # anywhere with Rust
# or download a binary: https://github.com/typst/typst/releases
```

Without Typst, PDFs are produced by headless LibreOffice (`soffice`) converting the generated `.docx`. If neither is installed, `build` and `render` fail with an install hint. `.docx` output never needs either.

## Try it with no API key

```bash
uv run resumectl demo            # sample Brag Bank → offline build in ./resumectl-demo/builds/demo/
```

Every command that calls an LLM accepts `--dry-run`, which uses a deterministic offline demo model. It exercises the whole pipeline but writes plain bullets, so use it to check the flow, not the writing.

## Quickstart (real model)

```bash
cp .env.example .env               # set ANTHROPIC_API_KEY (or OPENAI_API_KEY + RESUMECTL_MODEL)

resumectl init                     # creates data/profile.yaml, data/targets/, builds/
resumectl ingest old_resume.pdf    # .pdf / .docx / .md / .txt → Brag Bank (flags incomplete entries)
resumectl grill --id acme-checkout-2025   # or: resumectl grill --new
resumectl target --role "Founding Engineer" --company "Series A AI startup" --jd jd.txt
resumectl build --target founding-engineer-series-a-ai-startup --hype 4
```

Edit the resulting `tailored.json` by hand if you like, then re-render with no LLM calls:

```bash
resumectl render builds/<slug>_<timestamp>/tailored.json
resumectl audit any_resume.pdf --target <slug>       # page count, ATS order, slop scan, keyword coverage
```

## Job search and auto-apply

```bash
uv sync --extra apply && uv run playwright install chromium   # one-time: browser for filling forms
resumectl setup-apply                     # role tracks (e.g. AI engineer, SDR, Growth) + your answers to standard questions
resumectl jobs discover --source all --deep   # web search on 7 job-board domains + probe every hiring YC company
resumectl hunt --no-submit --max-apply 3  # full loop, stops before submit (screenshots saved)
resumectl hunt                            # real run: up to daily_cap applications, then outreach drafts
resumectl dashboard                       # live private page: applied, queued, needs-you, outreach, companies
resumectl answers                         # answer the questions that blocked jobs, once; reused everywhere
resumectl apply manual                    # each blocked job opens pre-filled; you finish and submit
```

**Role tracks.** `data/preferences.yaml` lists `tracks`. Each has a name, the `search` phrases used to find companies, the `titles` words it accepts, and `exclude_titles`. A job is kept if any track accepts its title, so engineering, SDR and Growth roles can all run at once. Run `resumectl jobs refilter` after editing.

`hunt` runs these steps, and is safe to stop and re-run:

1. **Discover.** Web-searches the hosted job boards of Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee and Breezy for every track. `--deep` adds phrasings like new grad, entry level, founding, junior and 2026. `jobs discover --source yc` probes the public board APIs for every YC company marked hiring. Misses are remembered, so no company is probed twice.
2. **Fetch.** Pulls every open job through each board's public JSON API, dropping duplicates and closed postings. LinkedIn and Indeed aren't used, because their terms forbid scraping.
3. **Filter (free).** Keeps jobs whose title matches a track. Removes only what a job states explicitly: "visa sponsorship is not available", "must be a U.S. citizen / U.S. person". SpaceX-style export-control text that still allows authorization is not treated as a block. Also removes clearance requirements, excluded companies or aggregators, and postings older than `max_age_days`.
4. **Score.** A fast model (`RESUMECTL_FIT_MODEL`, default Claude Haiku) scores jobs from 0 to 100, 8 at a time, most reachable first. Reachability is estimated for free from new-grad and junior titles, years required and recency. **Unknowns never block.** A JD that doesn't mention sponsorship is a risk that lowers the score, not a veto. A dealbreaker counts only if the model quotes it verbatim from the JD. Jobs at or above `min_fit` (default 40) go forward.
5. **Tailor and apply**, best fit first:
   - The next job's form check and tailored resume are prepared in the background while the current form is filled.
   - Auto-apply works on Greenhouse, Lever, Ashby and Workable. Other boards go to `apply manual`.
   - A job is marked submitted only after the confirmation page appears.
   - Every application is saved to `builds/applications/<company>_<role>/apply/`: answers, sources and screenshots.
6. **Outreach.** For each application it finds 1–3 people (recruiter, hiring manager, founder) from public search results and drafts an email (60–120 words) and a LinkedIn note. The dashboard has copy, open-in-mail and mark-sent buttons. **Nothing is ever sent for you.** LinkedIn itself is never fetched, and email addresses are labelled as unverified guesses.

**Cost controls** (defaults, all editable):
- **Models.** Fit scoring uses `RESUMECTL_FIT_MODEL` (Haiku). Form answers, role analysis, outreach and bullet shortening use `RESUMECTL_LIGHT_MODEL` (Haiku). Only the resume itself uses `RESUMECTL_MODEL` (Sonnet).
- **Effort.** Every bulk call runs at low effort, except resume writing at medium. Thinking tokens are most of the bill.
- **Caching.** Your Brag Bank sits in a cached system prompt, so repeat calls read it at 10% of the input price.
- **Selective tailoring.** Only jobs at or above `tailor_min_fit` (65) get a resume written for that posting. Lower-fit jobs reuse the best resume already built for their track, at zero model cost. Set it to 0 to tailor everything.
- **Outreach.** Runs only for jobs at or above `outreach_min_fit` (60).
- **Rough cost:** under $1 to score ~2,000 jobs, and about 1–5¢ per application.

**The dashboard** (`resumectl dashboard`, 127.0.0.1 only, updates live during a hunt) shows:
- Today's and this week's applications, companies applied to, the queued count and the days needed to clear it at your daily cap.
- The pipeline and a 14-day trend.
- Links for every job: posting, apply, resume, filled-form and confirmation screenshots, and answers.
- **Build tab:** a resume for any job, previewed in the page.
  - Input: paste a JD, give a posting link (LinkedIn and Indeed are not fetched), pick one of your scraped jobs, or give just a title.
  - Settings: hype 1–5, Sonnet or Haiku with an estimated cost, 1 or 2 pages, and dry run (free, offline).
  - Preview: the real PDF next to every bullet. Edit, tone down, punch up, rewrite with an instruction, or delete; each change re-renders the PDF. Edits keep the bullet's source fact and must pass the 65–185 character and banned-word checks.
  - Stretch bullets are flagged for you to review. They are not dropped automatically.
  - **Interview when your profile doesn't fit.** After reading the job it scores how well your Brag Bank covers the role (0–100).
    - Under 60, or when you tick "Talk to me first", it asks you about relevant experience one question at a time. Paid, informal and volunteer work all count, and "no" is a fine answer.
    - What you describe appears as editable entries. The ones you keep are saved to `data/profile.yaml`, with your messages kept verbatim and a backup of the profile written first. The next similar job won't need the chat.
    - The resume is then written only from entries and skill groups that fit the role. For example, a barback resume leaves out the engineering roles and programming skills.
  - **Ask for changes.** A chat beside the preview takes requests like "make the bullets shorter", "drop the summary", "put Pakwan first", "add that I trained 2 new barbacks" or "use a compact layout". The model proposes changes and the code checks each one before it lands:
    - a number must appear in your facts or your own message;
    - a new bullet's source must be quoted word for word from your Brag Bank or your message;
    - a skill must be shown by your entries, or you must say you have it.

    Refused changes are listed with the reason. New facts and skills you state there are saved to your Brag Bank, with a backup first.
  - **Fills the page.** After writing, it adds bullets from real facts the first draft skipped (only for roles already on the resume, at most 6 bullets each). It then picks the roomiest single-column, ATS-safe layout (airy, spacious, roomy, standard or compact) that still fits the page target. A layout menu overrides the choice, and **fill the space** runs it again.
  - **Role skills.** It lists the skills employers screen for in this role. Skills your entries already show are added automatically. The rest appear as chips: click **+** only for the ones you have (they're added and saved to your skills), or **×** to hide one.
  - Output goes to `builds/studio/<name>/`. Spend is logged as `studio:<id>` in `resumectl cost`.
- **Needs you** is where you act:
  - **Set a rule once for recurring kinds of question.** On-site/in-office (willing? which cities? how many days?), street address, English and other languages, GPA/test scores, salary, "referred by an employee?", "relatives here?", "over 18?", "full-time?", "essential functions?", "US hours?", "travel?", "worked here before?" all get one card each, which answers every wording, whether it's a radio, select, checkbox or text box. Each question's own city, day count, currency and company are checked against your rule. If it doesn't fit (an office in a city you didn't list, more days than you accept, pay asked monthly or in another currency, a company you actually worked at), the job goes to the manual queue rather than guessing.
  - **Reworded questions.** A one-off question you answered before is reused when it comes back in other words. A cheap model call decides whether it's the same question, and every differing detail (city, number, company...) rules a match out. Each wording is checked once, then remembered in `data/question_matches.json`.
  - **Contradictions are caught.** An answer that conflicts with your core answers (e.g. "Green Card holder" while you need sponsorship) is refused, never submitted, and flagged in red.
  - **Answer a blocking question once**, on the page. It's saved to `data/answers.yaml` as your own answer and reused on every future form. Jobs whose blockers are all answered go straight back to auto-apply.
  - **Upload a references document once.** It fills every "upload references" field.
  - **Not for me** skips every job a question blocks (e.g. 5 days on-site in a city you won't move to).
  - **Open pre-filled** opens a job's form in its own browser window with everything already filled. You finish it (CAPTCHA, essays), submit, then click **mark applied**. This works while `hunt` is running.
- Outreach drafts and every company.

**What is never automated:**

- **Answers you haven't given.** Work authorization, sponsorship, salary, relocation, office or hybrid attendance, start date and clearance come only from `data/answers.yaml`. If a required one is missing, the job goes to the manual queue.
- **Voluntary self-identification.** EEO and other self-ID questions default to "decline".
- **Personal statements.** AI-use declarations, "this application is true and *your own*", "write it yourself", bot-trap questions ("start your answer with the exact phrase…"), recording or AI-notetaker consent, "I personally completed this application" and e-signatures always need your own answer. Where a form has one of these, no AI-written free text is submitted to it. Other required acknowledgements are ticked only if you allowed it (`accept_acknowledgements`).
- **CAPTCHAs.** They are never solved or bypassed. Cookie banners are dismissed by declining optional cookies.
- **Excess volume.** Applications are capped per day (`daily_cap`) and per company (`max_per_company`, default 3 per 30 days), spaced 20–60s apart, and never sent twice for the same role.

## Cost, match and outreach

- **Where the money goes.** A tailored resume is about 99% of the cost of an application. A measured Sonnet tailoring cost $0.092; everything else (scoring, form answers, outreach) runs on Haiku for fractions of a cent.
- **Model tiers by fit** (in `data/preferences.yaml`):
  - jobs below `tailor_min_fit` (55) reuse the track's market base resume, at $0;
  - jobs from 55 up to `premium_max_fit` (84) get Sonnet, because wording your real experience in the employer's language matters most there;
  - jobs above 84 already match well, so Haiku writes them.
- **Hype 4 by default.** It leads with the outcome and scale of what you really did. It never adds claims you can't back.
- **`resumectl cost`** shows real spend from every model call (logged to `data/usage.jsonl`), per day, per step and per application. The dashboard's first tile shows today's spend.
- **Match %** appears next to each fit score on the dashboard: the share of the skills a posting names that its resume actually says. Hover to see what you have but the resume doesn't say (a tailoring could add it) and real gaps (never padded in). Fit = your odds; match = how well the document mirrors the posting.
- **Outreach for every application** (`outreach_min_fit: 0`). The dashboard's Outreach tab opens with **Send today** (10 a day, applied jobs first) and **Follow up**: sent 5+ days ago with no reply, with a ready short nudge. `resumectl outreach --today` prints the same lists.

## Market profile: reverse-engineer what employers want

```bash
resumectl market build                  # every track; or -t "AI engineer" --sample 150
resumectl market ask                    # things you've probably done but never wrote down
resumectl market resume                 # one validated base resume per track
```

`market build` reads the job descriptions you've already scraped. It uses one cheap Haiku call per description, cached, so a rerun costs nothing for jobs already read. It counts only jobs relevant to the track (fit ≥ 35, or the track's own word in the title) and builds:

- **The ideal candidate for the track.** Skills by share of jobs (required vs nice to have), years and degree asked for, and the recurring "what strong candidates have done" signals.
- **Where you stand.** A skill counts as **✓** only if it literally appears in your Brag Bank (decided in code). Otherwise a model marks it **? ask** (plausible from your background) or **✗ gap**.
- **Gaps ranked by jobs unlocked.** For each gap: how many jobs would become near-full matches (at most one common must-have missing) if you closed it.
- **Projects that make a gap true.** Small, specific, sized in hours, building on your existing work, with the resume line each earns *once done*.

Nothing is ever added to your resume that you haven't done. `market ask` records your own words, verbatim, into the Brag Bank. `market resume` aims only at skills you can prove. `hunt` reuses that base resume for lower-fit jobs in the track. The dashboard's **Market** tab shows it all. The full report is in `data/market/report.md`.

## Commands

| Command | What it does |
|---|---|
| `init` | Creates the workspace and asks for contact info. Flags such as `--name` and `--email` skip the prompts. |
| `ingest <file>` | Extracts text, runs an LLM pass that must not add facts, and merges into `profile.yaml` without overwriting existing data. |
| `grill [--id ID \| --new]` | Asks one question at a time, highest-value missing slot first. It pushes back on vague answers and suggests proxies. Stops after 6 questions, or earlier on `/done` or `/skip`. **Saves after every answer.** |
| `target --role R [--jd FILE\|-] [--company C] [--offline]` | Runs 2–3 web searches (DuckDuckGo via `ddgs`), falling back to model knowledge offline or if search fails. Shows the rubric and lets you confirm, edit, or cancel. |
| `build --target SLUG [--hype 1-5] [--pages N] [--out DIR] [--no-review] [--review-all]` | Generates, validates (max 3 targeted retries), reviews, renders, fits to the page, audits, and writes the cheat sheet. |
| `render <tailored.json>` | Re-renders DOCX and PDF with zero LLM calls, then re-runs the page and ATS checks. |
| `audit <pdf> [--target SLUG]` | Standalone ATS audit of any PDF. |
| `demo [DIR]` | Runs a sample workspace through an offline build. |
| `setup-apply` | Writes `data/preferences.yaml` and `data/answers.yaml`, asking for each value. |
| `hunt [--max-apply N] [--no-submit] [--no-discover] [--headless]` | Runs the full discover → fetch → filter → score → tailor → apply loop. |
| `jobs discover [--source search\|yc\|all] [--deep] \| add \| fetch \| score \| rescore \| refilter \| tailor \| list \| show` | Runs each `hunt` step on its own. |
| `outreach [--limit N]` | Finds contacts and drafts messages for applications; nothing is sent. |
| `dashboard [--port 8765]` | Opens the live private dashboard. |
| `apply run \| manual \| status` | Applies to queued jobs, walks the manual queue, or shows progress. |
| `answers` | Asks the questions that blocked applications once, saves them, and re-queues the affected jobs. |

### Hype levels

| Level | Style |
|---|---|
| 1–2 | Conservative, factual Google XYZ ("Accomplished X, measured by Y, by doing Z"). |
| 3 | Strong ownership, crisp outcomes, tight JD keyword mirroring. |
| **4 (default)** | Aggressive standout positioning: lead with the outcome or scale, name exact bottlenecks and trade-offs, order everything by the rubric's top-5% signals. |
| 5 | Founder intensity. Any derived or aggressive number must be tagged `is_stretch`. |

### Defensibility Gate

By default it shows only `[STRETCH]` bullets; `--review-all` shows every bullet, `[STRETCH]` first. Each bullet appears as a Raw Fact vs. Hyped Bullet panel. Press a single key:
`a` approve · `t` tone down (hype −1) · `h` hype harder (hype +1) · `e` edit · `d` drop · `q` approve the rest.

## Guarantees

- **No invented credentials.** Every bullet carries a `source_brag_id` that must exist in your profile, and a fact from one employer can't be placed under another. Contact info, education, organization names, titles and dates are copied from your profile, not from the model. Skills that don't appear anywhere in your profile are dropped.
- **Anti-slop validator** (`validator.py`, no LLM). It rejects banned phrases ("spearheaded", "leveraged", "robust", "responsible for", …) and bullets outside 65–185 characters. It also rejects weak or gerund openings and repeated opening verbs (more than once per role, or more than twice in the whole resume). After 3 failed attempts, it prints the exact errors and writes nothing.
- **Crash-safe state.** Every write goes to a temp file and is swapped in with `fsync` + `os.replace`, so Ctrl+C during `grill` loses nothing.
- **ATS-safe layout**, identical in DOCX and PDF: single column, no tables, text boxes or graphics, and contact info in the body rather than the Word header. Dates are right-aligned with tab stops in DOCX and `#h(1fr)` in Typst. Clickable links show clean text (`github.com/you`). US Letter, 0.55in margins, 10pt sans-serif body.
- **Page fit never shrinks type.** Pass 1 asks the LLM to shorten the 3 longest bullets, keeping every number. Later passes drop the lowest-priority bullets, always keeping at least 2 per role. Body text never goes below 9.5pt and margins never below 0.45in.

## Layout

```text
src/resumectl/
  cli.py            Typer commands          schemas.py     Pydantic v2 contracts
  config.py         settings / env / keys   storage.py     atomic YAML/JSON
  ingest.py         file → MasterProfile    validator.py   deterministic checks
  review_ui.py      Defensibility Gate      cheat_sheet.py interview_cheat_sheet.md
  prompts/          interrogator, rubric, writer (all prompt text lives here)
  agents/           grill, target, build, llm wrapper, offline demo model
  render/           docx_renderer, pdf_renderer, page_fit, templates/resume.typ   (LLM-free)
  jobs/             sources (ATS APIs), discover, store (SQLite), rank, answers, tailor, pipeline
  apply/            forms (ATS form schemas), browser (Playwright filling), runner
  dashboard/        local live dashboard (stdlib server + one HTML page)
  cli_jobs.py       setup-apply / hunt / jobs / apply / answers / outreach / dashboard
```

## Development

```bash
uv run pytest        # fully offline: pydantic-ai FunctionModel mocks; Typst tests auto-skip if typst is missing
```

## ScaleDown small models (many narrow calls)

With `SCALEDOWN_API_KEY` in your shell profile, these steps run on ScaleDown's small models. Each is a sequence of narrow calls; any failure falls back to Claude for that item, never to a guess. Toggle them in `data/preferences.yaml` under `scaledown:`.

| Step | What ScaleDown does | Status |
|---|---|---|
| `requirements` | `market build`: ~10 calls per job (tag lines → skills per group → years, degree, domains, phrases) | on |
| `fit_gate` | Before Haiku scores a job: finds an explicit no-sponsorship / citizens-only / clearance sentence; a verified quote skips Haiku | on |
| `form_topics` | Picks which of *your* rules a reworded question belongs to (confirmed twice); your rule gives the answer | on |
| `gap_triage` | Market: "worth asking you" vs "missing" for skills you haven't proven | on |
| `fact_match` | Reworded questions → your earlier answers | off (not enough data to measure yet) |
| `ingest` | Resume import: contact and education copied verbatim | off (not tried on a real resume yet) |

`resumectl market build --engine scaledown|claude --reread` forces an engine. `resumectl cost` shows ScaleDown spend per step. Eval scripts and results are in `scaledown-eval/` (`optimization-report.md`).

### ScaleDown-only mode (`scaledown.only: true`)

No Claude calls while hunting or applying, and no Anthropic key is needed:
- **Fit score:** ScaleDown pre-check, then reads the requirements, then judges the match (`jobs/sd_fit.py`). It's blunter than Haiku: rank correlation 0.53, and it agrees on 70% of fit-40 decisions (`scaledown-eval/calibrate_blend.py`).
- **Resumes:** every job reuses its track's base resume. A track without one goes to "Needs you". Build base resumes once with `resumectl market resume`, which uses Claude.
- **Outreach:** a fixed template whose one specific line is copied word for word from your Brag Bank.
- **Forms:** your rules and ScaleDown routing still answer. Free-text questions ("why us?") go to you.
- **Market:** themes come from local grouping plus ScaleDown summaries; project ideas are plain per-gap templates.

Profile building (`grill`, `ingest`, `build`, `market resume`) still uses Claude when you run it.

## Funded-startup outreach (`resumectl startups`)

Recently funded Seed / Series A companies grow fast and hire smart people early. This finds them, reads everything public about them with ScaleDown's small models, finds the right person, and drafts a personal email into your Gmail. You read it and press send.

```bash
resumectl startups find      # funding news, YC, Hacker News, X, SEC Form D → companies
resumectl startups enrich    # site, what they build, tech, open roles, founders, emails, fit
resumectl startups draft     # personal emails → your Gmail drafts (daily cap; nothing is sent)
resumectl startups run       # all three
resumectl startups sync      # read Gmail: mark bounced addresses and the drafts you sent
resumectl startups vet       # re-check unsent drafts; --delete removes blocked ones, --redo replaces outdated ones
resumectl startups list | show NAME | skip NAME | dnc NAME
```

**Sources (all free):**
- Google News / TechCrunch / Crunchbase News RSS
- Y Combinator companies (yc-oss API, plus founders from the company's YC page)
- Hacker News "Launch HN" posts and "Who is hiring" comments (Algolia API)
- X: public search results, plus X's official MCP if you connect it
- SEC EDGAR Form D filings. Set `SEC_CONTACT_EMAIL` in your shell profile; the SEC asks automated clients for a contact.
- Optional, paid: Fundable deals.

**ScaleDown steps:**
- triage (classify);
- round (classify; headline words win);
- facts (extract: name, amount, location, investors, founders);
- site lines (classify);
- tech, team and roles (extract);
- "what they build" (summarize);
- hiring, US, track and fit (one Decisions request);
- title kinds and Brag Bank pick (classify).

Every specific in an email has a source. A slot without one is dropped.

**People and emails:**
- From the YC page, SEC filing, news article or company site first. Public LinkedIn search results are used only when those name no one.
- Emails come from the company site, the Icypeas finder via Composio (free at the moment) or the company's email pattern. As a last resort they are guessed and labelled as guesses.
- **Only confirmed addresses get a draft:** printed on the company's own site, or verified by Icypeas. In the first live run, 5 of 7 guessed addresses bounced and none of the 8 verified ones did; bounces hurt your Gmail's sender reputation. `startups.allow_unverified_emails: true` turns guesses back on.
- **Only people who work there:** a draft goes to a founder, CTO, engineering lead or recruiter, and never to someone whose title names another employer ("CEO - Skyroot Aerospace" for a different company). People who weren't named by a trusted source (YC page, Form D, the article) also pass a ScaleDown check that the title is about this company, not a testimonial, advisor or same-name person.
- **Sanitation layer (`startups/vet.py`):** every draft is re-checked against its sources just before it's written. It is held back when the website we found describes a different business than the funding news (ScaleDown classify), the company isn't early-stage (Series B+, or a Form D filer that registered with the SEC years ago), there's a concrete non-US signal (a country LinkedIn subdomain, "mn" / crore / CAD wording, a non-US location), or the contact's role is unknown. It cleans what it can without inventing: round and amount are recounted from the headlines (hiring-post salaries ignored), "led by X" stays only when a source says so, a fragment becomes "X works on ...", only an engineering role is named, only well-formed Brag Bank lines are quoted, and the final text is checked for None / placeholders / doubled words.
- **Bounces and duplicates:** every `draft` run first reads Gmail (`startups sync`). Bounced addresses are flagged and never used again, sent drafts are marked `sent`, and no draft is created when Gmail already has a draft or sent mail to that address.

**Setup:**
- `SCALEDOWN_API_KEY` (and optionally `SEC_CONTACT_EMAIL`) in your shell profile.
- `composio login` and `composio link gmail`, then set `startups.gmail_account` in `data/preferences.yaml`.

**Hard limits (by design):**
- **No logged-in LinkedIn or X scraping**, and no burner-account scrapers. Data comes from public search results and from data providers.
- robots.txt is respected on every company site, and the SEC rate limit is respected.
- US companies only by default (`startups.countries`).
- One email per company, a daily draft cap, a "don't contact" list, and an opt-out line in every email.
- **Nothing is ever sent automatically.**
- Paid Composio tools (Limadata, Fundable) are off unless you set `startups.allow_paid` and a budget.

Results and checks: `scaledown-eval/startups-report.md`.

## License

MIT. See `LICENSE`. Example configs are in `examples/`.
