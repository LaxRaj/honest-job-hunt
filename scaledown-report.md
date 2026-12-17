# ScaleDown Migration Plan — reshape-resume

> Generated: 2026-12-16T23:21:09.964Z
> Report version: 1

## Current AI Architecture

resumectl routes Claude calls through run_structured() (pydantic-ai, Anthropic Haiku/Sonnet) and, since 2026-12-16, ScaleDown SLM calls through agents/scaledown.py (extract-1, classify, decisions, summarize-1). Each migrated step is a pipeline of narrow ScaleDown calls plus local pre-processing/merging, with a per-item Claude fallback. Writing steps (resume drafts, rewrites, outreach, free-text answers, market themes, project ideas) stay on Claude.

| Usage Pattern | Provider | Files | Purpose |
|---|---|---|---|
| Job requirements (backlog) | scaledown (fallback anthropic) | `src/resumectl/jobs/sd_requirements.py`, `src/resumectl/jobs/market.py` | Skills/years/degree/domains/phrases per job via ~10 narrow calls |
| Fit pre-check | scaledown + anthropic | `src/resumectl/jobs/sd_gate.py`, `src/resumectl/jobs/rank.py` | Verified authorization blocks skip Haiku; hints for the rest |
| Form questions | scaledown + anthropic | `src/resumectl/jobs/sd_forms.py`, `src/resumectl/jobs/answers.py` | Route reworded questions to the user's own rules; reworded-fact matching (off) |
| Market gap triage | scaledown (fallback anthropic) | `src/resumectl/jobs/market.py` | ask vs missing per unproven skill |
| Resume import | anthropic + scaledown (off) | `src/resumectl/ingest.py` | Verbatim contact/education refinement |
| Writing | anthropic | `src/resumectl/agents/build_agent.py`, `src/resumectl/jobs/outreach.py` | Resume and outreach generation (not a ScaleDown fit) |

## Summary

| Metric | Value |
|---|---|
| Files scanned | 71 |
| Files with AI API calls | 5 |
| Total integration opportunities | 5 |
| Providers detected | scaledown |

### Call Complexity Breakdown

| Complexity | Count |
|---|---|
| complex | 1 |
| moderate | 2 |
| simple | 2 |

## Prompt tuning status

> **Do not ship prompts, rubrics or tool descriptions written for another model as-is** (GPT, Claude, Jev, ...). They are drafts. Run `/slm-agent:optimize` on each call site against your own samples, then use the tuned winner. A call site is only **Ready** once it is Tuned (or you explicitly waive tuning).

**1 of 5 call sites are untuned.**

| File | Line | Opportunity | Status |
|---|---|---|---|
| `src/resumectl/jobs/sd_requirements.py` | 1 | extraction | Tuned (`scaledown-eval/optimization-report.md`) |
| `src/resumectl/jobs/sd_gate.py` | 1 | classification | Tuned (`scaledown-eval/optimization-report.md`) |
| `src/resumectl/jobs/sd_forms.py` | 1 | classification | Tuned (`scaledown-eval/optimization-report.md`) |
| `src/resumectl/jobs/market.py` | 272 | classification | Tuned (`scaledown-eval/optimization-report.md`) |
| `src/resumectl/ingest.py` | 1 | extraction | **Untuned** |

## 1. Replace Classification Calls with `sd_classify`

**Estimated savings: ~95% per call**

| File | Line | Complexity | Confidence |
|---|---|---|---|
| `src/resumectl/jobs/sd_gate.py` | 1 | moderate (3/5) | high |
| `src/resumectl/jobs/sd_forms.py` | 1 | simple (2/5) | high |
| `src/resumectl/jobs/market.py` | 272 | simple (2/5) | medium |

## 2. Replace Extraction Calls with `sd_extract`

**Estimated savings: ~95% per call**

| File | Line | Complexity | Confidence |
|---|---|---|---|
| `src/resumectl/jobs/sd_requirements.py` | 1 | complex (4/5) | high |
| `src/resumectl/ingest.py` | 1 | moderate (3/5) | medium |

## 3. Complex Call Decompositions

### `src/resumectl/jobs/sd_requirements.py` (line 1)

**Complexity:** complex (4/5)
**Reasons:** Several fields with different granularity from one posting

| Step | Purpose | Handler | Notes |
|---|---|---|---|
| 1 | Tag each line | ScaleDown `sd_classify → POST /classify` | requirement/preferred/responsibility/about/other |
| 2 | Skills per group | ScaleDown `sd_extract → POST /v1/chat/completions (model: extract)` | tech and business, must and nice: 4 calls |
| 3 | Years, degree, domains, proof lines | ScaleDown `sd_classify → POST /classify` | extract + decide + multi-label classify |
| 4 | Short phrases | ScaleDown `sd_summarize → POST /v1/chat/completions (model: summarize)` | summarize-1 |

## 4. Model limits and what is NOT a fit

| Model | Endpoint | Limits |
|---|---|---|
| `sd_classify` | POST /classify (also POST /v1/scaledown) | Up to 20 labels (16 multi-label). Rubric per label. `chunks` up to 50 (objects `{id, text}`). Send `reasoning: false`. |
| `sd_extract` | POST /v1/chat/completions (model: extract) | `response_format` json_schema or `entities`. Up to 30 values per type. No `$ref`/`$defs`. Observed 2026-12-16: frequent hollow 200s (all fields empty, billed) — retry before believing an empty result. |
| `sd_summarize` | POST /v1/chat/completions (model: summarize) | `max_tokens` capped. |
| `sd_toolcall` | POST /v1/chat/completions (model: toolcall) | One tool call per response; no streaming. |
| `sd_compress` | POST /compress/raw/ | Check `results.success`. |

**Keep these on a frontier LLM:** free-form generation, chat, reasoning chains (resume drafts, rewrites, outreach, free-text form answers, market themes, project ideas).

## ScaleDown HTTP API

**Base URL:** `https://api.scaledown.ai` · **Auth:** `x-api-key: $SCALEDOWN_API_KEY` · **Docs:** https://docs.scaledown.ai/api-reference/ — see the full shapes in `src/resumectl/agents/scaledown.py` (verified live 2026-12-16).

---
*Generated by ScaleDown Migration Agent at 2026-12-16T23:21:09.964Z · Report schema v1*
