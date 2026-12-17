# BUILD SPECIFICATION: `resumectl` — Interactive CLI Resume Compiler & Hype Engine

You are an expert Staff Python Engineer and AI Systems Architect. Build a production-grade, local-first CLI tool called **`resumectl`** that:
1. Ingests a user's raw background (existing resumes, notes, brain dumps) into a structured local Master Profile ("Brag Bank").
2. Actively **interrogates** the user in the terminal about vague experiences to extract metrics, defensible proxies, technical depth, and business impact.
3. Analyzes target roles and job descriptions to construct a **Standout Rubric** (modeling what top 5% candidates in that exact role emphasize to get shortlisted).
4. **Hypes and reframes** the user's real experience into high-signal, non-slop, ATS-optimized resume bullets tailored to the target role—guarded by an interactive **Defensibility Gate** and deterministic anti-slop validators.
5. Compiles a single validated `tailored.json` into layout-clean, single-column **PDF** and **Word (`.docx`)** files, running an automated **page-fit compression loop** and **ATS text-extraction audit**.

Follow this specification strictly. Build iteratively across the 5 Phases defined below, passing every Verification Gate before advancing.

---

## 1. Tech Stack & Runtime Requirements

- **Language & Packaging:** Python 3.11+ managed with `uv` (`pyproject.toml` with console script entrypoint `resumectl = "resumectl.cli:app"`).
- **CLI & Terminal UI:** `typer`, `rich`, `questionary` (clean subcommands, streaming/spinners, colored side-by-side diffs, keyboard-driven review prompts).
- **LLM Orchestration & Structured Outputs:** `pydantic-ai` + `pydantic>=2.7` (model-agnostic; default configurable via `RESUMECTL_MODEL`, e.g., `anthropic:claude-sonnet-4-5` or `openai:gpt-4o`, reading standard API key env vars).
- **Optional Role Research:** `duckduckgo-search` (or pluggable search adapter) for pulling live hiring signals/leveling expectations during `target` analysis; MUST degrade gracefully to LLM domain knowledge when `--offline` is passed or search fails.
- **Storage:** Human-readable, git-friendly YAML (`ruamel.yaml` or `pyyaml`) for `profile.yaml` and `targets/*.yaml`; JSON for frozen build snapshots (`tailored.json`).
- **Document Generation (Dual Deterministic Pipeline):**
  - **Word (`.docx`):** Programmatically generated via `python-docx` from `tailored.json`. DO NOT depend on pre-built binary `.docx` template files.
  - **PDF (`.pdf`):** Compiled from `tailored.json` via a deterministic **Typst** template (`templates/resume.typ`) using the `typst` CLI (`subprocess.run(["typst", "compile", ...])`).
  - **PDF Fallback:** If `typst` is not installed on `PATH`, automatically fall back to headless LibreOffice (`soffice --headless --convert-to pdf`) converting the generated `.docx`, and print a clear hint showing how to install `typst` for superior typography.
- **PDF Inspection & ATS Audit:** `pymupdf` (`fitz`) to check exact page count and extract raw plain text reading order.
- **Testing:** `pytest` with `pydantic_ai.models.test.TestModel` / `FunctionModel` so the entire test suite runs offline, deterministically, and in under 5 seconds.

---

## 2. Repository Structure

Create this exact layout:

```text
resumectl/
├── pyproject.toml
├── README.md
├── .env.example
├── src/
│   └── resumectl/
│       ├── __init__.py
│       ├── cli.py                 # Typer app & subcommand wiring
│       ├── config.py              # Settings, paths, model config, env loading
│       ├── schemas.py             # All Pydantic v2 data contracts
│       ├── storage.py             # Atomic YAML/JSON read-write helpers
│       ├── ingest.py              # Parse .pdf/.docx/.md/.txt into MasterProfile
│       ├── prompts/
│       │   ├── interrogator.py    # System prompts & slot logic for `grill`
│       │   ├── rubric.py          # System prompts for `target` Standout Rubric
│       │   └── writer.py          # System prompts for `build` Hype Engine (levels 1-5)
│       ├── agents/
│       │   ├── grill_agent.py     # Stateful multi-turn interview loop
│       │   ├── target_agent.py    # JD + role standout-signal analyzer
│       │   └── build_agent.py     # Selection, hype rewriting, compression passes
│       ├── validator.py           # Deterministic anti-slop, length, verb & provenance checks
│       ├── review_ui.py           # Interactive Rich diff & Defensibility Gate
│       ├── render/
│       │   ├── docx_renderer.py   # Programmatic ATS-safe python-docx builder
│       │   ├── pdf_renderer.py    # Typst compiler + LibreOffice fallback
│       │   ├── page_fit.py        # Page-count check, compression loop & ATS text audit
│       │   └── templates/
│       │       └── resume.typ     # Crisp, single-column ATS-safe Typst template
│       └── cheat_sheet.py         # Generates interview_cheat_sheet.md from build
└── tests/
    ├── fixtures/
    │   ├── sample_profile.yaml
    │   └── sample_jd.txt
    ├── test_schemas_storage.py
    ├── test_validator.py
    ├── test_grill_agent.py
    ├── test_build_pipeline.py
    └── test_render_and_fit.py
---

## 3. Core Data Contracts (`schemas.py`)

Implement strict Pydantic v2 models. Every LLM call MUST return one of these typed schemas (never untyped prose).

- **ContactInfo & EducationEntry & SkillCategory:** Standard structured resume metadata (name, email, phone, location, `links: dict[str, str]`, etc.).
- **BragEntry** (the atomic unit of the Master Profile):
  - `id: str` (stable slug, e.g., `acme-checkout-2025`)
  - `entry_type: Literal["experience", "project", "leadership", "other"]`
  - `organization: str`, `title: str`, `location: Optional[str]`
  - `start_date: str` (e.g., `2025-01`), `end_date: str` (e.g., `Present` or `2025-11`)
  - `raw_dump: str` (the user's original vague description, always preserved verbatim)
  - `context_problem: str` (what was broken, slow, manual, or missing before)
  - `technical_mechanisms: list[str]` (exact stack, architecture, constraints, bugs solved)
  - `metrics_and_proxies: list[str]` (hard numbers OR defensible proxies like "~16 hrs/wk saved for 2 reps", "p99 < 80ms", "shipped in 10 days")
  - `business_impact: str` (revenue, pilots, cost reduction, reliability, user adoption)
  - `ownership_level: str` (e.g., "sole architect & builder", "owned end-to-end", "led 3 engineers")
  - `defensibility_notes: list[str]` (concrete interview talking points extracted during grilling)
  - `signal_completeness: dict[str, bool]` (tracks whether problem, mechanisms, metrics_or_proxy, impact, and ownership are filled)
- **MasterProfile:** `contact: ContactInfo`, `career_narrative: str`, `skills_inventory: dict[str, list[str]]`, `education: list[EducationEntry]`, `brags: list[BragEntry]`
- **StandoutRubric** (saved to `targets/<slug>.yaml`): `slug`, `target_role`, `company_or_tier: Optional[str]`, `raw_jd: Optional[str]`, `top_problems_to_solve: list[str]` (3–5), `top_5_percent_signals: list[str]`, `must_have_keywords: list[str]` (preserving JD phrasing), `preferred_framing_angle: str`, `weak_framing_red_flags: list[str]`
- **BulletDraft** (inside TailoredResume): `text`, `source_brag_id` (MUST match a real `BragEntry.id`), `source_quote`, `priority_score: int` (1–10, page-fit trimmer drops lowest first), `is_stretch: bool`, `stretch_reason: Optional[str]`, `interview_defense: str`
- **TailoredResume:** `target_slug`, `hype_level: int` (1–5), `contact`, `summary: Optional[str]` (2-line max), `skills: list[SkillCategory]` (ordered by JD relevance), `experience: list[TailoredSectionEntry]`, `projects: list[TailoredSectionEntry]`, `education: list[EducationEntry]`

## 4. Detailed Command & Feature Specifications

### Command 1: `resumectl init` & `resumectl ingest <file>`
- **init:** Creates local workspace (`./data/profile.yaml`, `./data/targets/`, `./builds/`) and runs a quick interactive setup for ContactInfo if `profile.yaml` does not exist.
- **ingest <path>:** Accepts `.pdf`, `.docx`, `.md`, or `.txt`. Extracts text (pymupdf for PDF, python-docx for DOCX), uses an LLM extraction pass to populate MasterProfile without inventing facts, merges safely into `profile.yaml`, and flags every imported BragEntry with incomplete `signal_completeness` slots.

### Command 2: `resumectl grill [--id <brag_id> | --new]`
- `--new` prompts for basic metadata (title, org/project, dates, raw vague brain dump).
- Evaluates `signal_completeness` across 5 slots: problem, mechanisms, metrics_or_proxy, impact, ownership.
- Ask ONE sharp question at a time; target the highest-leverage missing slot first; reject vague replies politely and suggest defensible proxies; cap at 6 questions per entry (`/done` or `/skip` any time).
- After every answer, update the BragEntry and atomically save `profile.yaml`.
- End with a Rich summary panel of the newly unlocked ammunition.

### Command 3: `resumectl target --role "<title>" [--jd <file_or_dash>] [--company "<tier/name>"] [--offline]`
- Optional JD from file or stdin `-`.
- Online (default): 2–3 targeted web searches for hiring expectations, leveling signals, resume keywords.
- Synthesizes a StandoutRubric (how top 5% candidates differentiate — not generic advice).
- Prints rubric with Rich tables/panels; user can edit or confirm before saving.

### Command 4: `resumectl build --target <slug> [--hype 1..5] [--pages 1] [--out <dir>] [--no-review]`
- **Hype dial (default 4):** 1–2 conservative Google XYZ; 3 strong ownership + JD keyword mirroring; 4 aggressive standout positioning (lead with outcome/scale, technical depth, ordered against `top_5_percent_signals`); 5 max founder intensity — still anchored to `source_brag_id`, never fabricates; aggressive proxies MUST set `is_stretch=True`.
- **Validator (`validator.py`)** runs on every generated TailoredResume; failures trigger targeted LLM retry (max 3):
  - Banned terms (case-insensitive): spearheaded, leveraged, synergized, cutting-edge, passionate, dynamic, innovative, results-driven, utilizing, utilized, various, helped with, assisted with, responsible for, worked on, delved, tapestry, robust, seamless, game-changing.
  - Length < 65 or > 185 chars.
  - Provenance: `source_brag_id` not in `MasterProfile.brags`.
  - Verb repetition: same opening verb > 1× within a role/project or > 2× across the resume.
  - Weak opening: not a strong past-tense (or present-tense for current roles) action verb.
- **Defensibility Gate (`review_ui.py`)**, skipped with `--no-review`: stretch bullets first (or all with `--review-all`); Rich panel Raw Fact vs Hyped Bullet, yellow `[STRETCH]` badge with reason and defense; actions `[a]` approve, `[t]` tone down (hype-1), `[h]` hype harder (hype+1), `[e]` edit, `[d]` drop, `[q]` approve remaining.
- **Rendering & page-fit:** writes `tailored.json` to `--out` (default `./builds/<slug>_<YYYYMMDD_HHMM>/`), renders `resume.docx` + `resume.pdf`. If pages > target (max 3 iterations): pass 1 LLM-shortens the 3 longest bullets by ~20–30 chars keeping numbers/keywords; later passes drop the lowest-priority bullet (keep ≥ 2 per role). Re-render both formats each time. Never body font < 9.5pt or margins < 0.45in.
- **ATS audit:** extract text from PDF, check reading order (Name → Contact → Section Headers), flag extraction errors/empty text, report keyword coverage (X / Y must_have_keywords).
- Writes `interview_cheat_sheet.md` mapping every hyped/[STRETCH] bullet to its raw fact and interview defense.

### Command 5: `resumectl render <tailored.json>` & `resumectl audit <resume.pdf> --target <slug>`
- **render:** re-compile docx + pdf from an edited `tailored.json` in < 1 s with zero LLM calls; re-run page-count + ATS check.
- **audit:** standalone ATS extraction, page count, anti-slop scan, JD keyword coverage on any PDF.

## 5. Resume Best Practices Hardcoded Into Renderers
Both `docx_renderer.py` and `templates/resume.typ` MUST enforce identically:
- Single-column only; no sidebars, text boxes, graphics, icons, headshots.
- No layout tables: right-aligned tab stops (docx) / `#h(1fr)` (Typst) for dates and locations.
- Contact info in body, NOT Word headers/footers.
- Section headers SUMMARY (optional), SKILLS, EXPERIENCE, PROJECTS, EDUCATION — uppercase, bold, 10.5–11pt, thin bottom rule.
- US Letter, margins 0.5–0.6in, sans-serif (Inter / Calibri / Arial), Name 16–18pt bold, body 10pt, line height ~1.12–1.18, bold only on role titles and skill labels.
- Clickable hyperlinks with clean visible text (github.com/user), no raw `https://`.

## 6. Phased Execution Plan & Verification Gates
1. **Skeleton, Schemas & Storage** — Gate 1: `uv run pytest tests/test_schemas_storage.py` passes; atomic YAML round-trips cleanly.
2. **Deterministic Renderers, Page-Fit & ATS Audit** (wire `render`/`audit` first) — Gate 2: `resumectl render` on a fixture produces valid docx + pdf; pymupdf confirms 1 page, selectable text, correct section order, no table/header traps; `tests/test_render_and_fit.py` passes.
3. **Validator, Ingest & Interrogator** — Gate 3: `tests/test_validator.py tests/test_grill_agent.py` pass with mocked models (vague answers → targeted follow-ups, `/done` exits, state persists every turn).
4. **Standout Rubric, Hype Engine & Defensibility Gate** — Gate 4: `tests/test_build_pipeline.py` passes: (a) slop triggers retry, (b) page-2 overflow triggers compression to 1 page, (c) cheat sheet, tailored.json, docx, pdf generated and consistent.
5. **CLI Polish, E2E Smoke Test & Docs** — `--help` everywhere, clear errors for missing API keys / typst, `--dry-run` demo mode, README + `.env.example`. Gate 5: full `uv run pytest` passes; every `--help` runs; E2E fixture build outputs verified docx + pdf + cheat sheet.

## 7. Strict Engineering Non-Negotiables
- **Zero hallucinated credentials:** every bullet carries a valid `source_brag_id`; never invent companies, degrees, dates, or tools. Aggressive framing only via scope/outcome emphasis or proxies tagged `is_stretch=True`.
- **Crash-safe state:** writes to `profile.yaml` go to a temp file then `os.replace`.
- **No silent failures:** after 3 failed validation retries, surface exact validator errors; never write broken output.
- **Separation of concerns:** prompts in `src/resumectl/prompts/`, validation deterministic in `validator.py`, rendering LLM-free in `src/resumectl/render/`.
