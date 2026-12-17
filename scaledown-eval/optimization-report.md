# ScaleDown optimization report — reshape-resume (2026-12-16)

The design: each step is split into many narrow ScaleDown calls with local pre-processing and merging, instead of one big prompt. Every step falls back to the existing Claude path when ScaleDown fails, never to a guess. All samples are the user's own data: postings, Haiku outputs and form questions. The exception is 18 topic examples in `eval_topics.py`, written by hand.

## Service behaviour found while testing (affects every extract call)
- **Hollow 200s.** `extract-1` frequently returned HTTP 200 with every field empty in under 1 second, still billed and with no error flag. This happened on 7 of 8 identical concurrent calls, and on most sequential calls during the session. The same input succeeds on retry, taking 2–25 s.
  - The client retries an all-empty extract up to 4 times before believing it.
  - Steps that can avoid extract do so: the gate uses local sentence selection plus classify.
- **Whole posting vs focused lines.** Extraction over a whole job posting returned nothing (9,000 and 3,000 characters), while focused line groups worked. This confirms the narrow-call design.
- **`/classify` and `/v1/scaledown` (decisions)** never returned hollow results.
- **Chunks.** `/classify` chunks must be objects `{id, text}`; the docs' prose implies strings.

## 1. Job requirements (`jobs/sd_requirements.py`): ON
About 10 calls per job, in this order:
1. Tag every line (classify chunks).
2. Technical skills, required lines.
3. Technical skills, preferred lines.
4. Business skills, required lines.
5. Business skills, preferred lines.
6. Years (extract).
7. Degree (decide, only if a degree is mentioned).
8. Domains (multi-label classify, fixed vocabulary).
9. Proof-signal lines (classify).
10. Two summaries.

60 postings stratified across the 10 tracks. The baseline is Haiku's stored `job_requirements`.

| Version | Loose skill F1 | Recall | In-text recall | Zero-skill | Years (bal.) | Degree (bal.) | Top-30 market overlap |
|---|---|---|---|---|---|---|---|
| v1: one extract call | 0.416 | 0.364 | n/a | 19/59 | 0.802 | 0.731 | n/a |
| p1: multi-call pipeline | 0.542 | 0.660 | 0.766 | 0 (8 → Claude) | 0.891 | 0.821 | 0.833 |
| **p2: + generic-word filter** | 0.538 | 0.643 | 0.759 | 0 (8 → Claude) | 0.891 | 0.821 | **0.867** |

**Why it ships:**
- The decisive downstream number, the market profile's top skills, matches Haiku on 26 of 30.
- Every skill is a span copied from the posting.
- Empty or failed jobs go to Claude rather than recording "no skills".

**Remaining gap:**
- 26% of Haiku's skills are its own inferred names (not in the text), which no extractor can copy.
- Some of Haiku's "skills" are wrong: Python listed for postings that never mention it.

## 2. Fit pre-check (`jobs/sd_gate.py`): ON
**Calls:**
- One Decisions request: no-sponsorship / citizens-only / clearance yes-no, plus seniority and work mode.
- Candidate sentences selected locally by authorization wording.
- One classify per sentence: citizens_only / no_sponsorship / clearance / other, at ≥ 0.8.
- The quote must be in the posting.

**Sample:** 40 jobs with an explicit Haiku block (a quote that says it) and 60 jobs with no such block. The candidate needs sponsorship.

| Version | Skips | Precision (vs Haiku) | Recall |
|---|---|---|---|
| g1: decide ≥ 0.8 + extract quote | 7 | 0.86 | 0.15 |
| g2: + noul sentence check | 10 | 1.00 | 0.25 |
| g3: extract evidence + 4-label sentence classify | 17 | 0.82 | 0.35 |
| **g4: local sentence pick + 4-label classify** | 43 | 0.84 → **1.00 by policy** | **0.90** |

**About g4's 7 "false" skips:** all are real blocks for this candidate that Haiku let through: SpaceX/Northwood ITAR "U.S. citizen or permanent resident" lines, and Anduril "obtain and maintain a Secret clearance". Counted by the app's own rule, precision is 43 of 43.

**Misses:**
- Eurofins "without restriction or sponsorship" and Eureka "unable to support any work visa". The labels are right, but the scores (0.77 and 0.48) fall below the 0.8 bar.
- Two non-US residency lines.

A miss costs nothing: Haiku scores that job as before.

**Baseline finding:** 97 older fit results carry sponsorship "dealbreakers" with no quote ("the JD doesn't mention sponsorship"). They predate the quote rule; those jobs have since been re-queued or filtered.

## 3. Form topics (`jobs/sd_forms.route_topic`): ON
**Calls:**
- Two classify calls (personal/legal topics; work-logistics topics; each ≤ 20 labels including "none").
- The rule's own exclude regex plus an experience/interview guard.
- One narrow Decisions yes/no confirm at ≥ 0.9.

ScaleDown only picks which of the user's rules applies. The rule produces the answer, with all its block checks.

| Version | Known questions (regex label = truth) | Wrong | Unknown questions routed (74) |
|---|---|---|---|
| t1: classify ≥ 0.85 | 29/32 | 0 | 5, of which ≥ 3 wrong (e.g. "helped customers implement SaaS" → essential functions) |
| **t2: + exclude/guard + confirm** | 20/32 | **0** | **0** |

Ships at precision 1.0. Coverage is modest by design: a wrong auto-answer gets submitted under the user's name.

## 4. Gap triage (`market.triage_sd`): ON
- Decisions requests of 10 yes-no questions each, against the profile digest.
- It can only say ask / missing; "evidenced" stays a literal Brag Bank match.
- 160 skills that Haiku triaged across 10 tracks: agreement 0.64 at p ≥ 0.6, **0.825 at p ≥ 0.4** (shipped).
- Low stakes: "ask" only asks the user, and their answer is stored verbatim.

## 5. Not turned on
- **fact_match** (reworded questions): only 1 positive in `data/question_matches.json`, which is too little data to measure. The code and tests exist; Haiku keeps doing it.
- **ingest:** a verbatim-only contact and education refinement with tests, not yet run on a real resume. Turn it on with `scaledown.ingest: true`.

## Reproduce
```
uv run python scaledown-eval/run_eval.py --prompt pipeline --concurrency 2   # requirements
uv run python scaledown-eval/eval_gate.py                                    # fit pre-check
uv run python scaledown-eval/eval_topics.py                                  # form topics
```
The key is read from `SCALEDOWN_API_KEY` in the environment (shell profile), never from a file in the repo.
