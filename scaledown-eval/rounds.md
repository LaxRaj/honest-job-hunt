# Tuning rounds: market.py JobRequirements -> sd_extract

Baseline: Haiku 5.5 output stored in job_requirements (60 stratified samples, 6 per track).

| Version | Set | Change | Loose skill F1 | Strict F1 | Skills/job | Zero-skill jobs | Years bal. | Degree bal. | Verdict |
|---|---|---|---|---|---|---|---|---|---|
| v1 | full (59/60, 1 timeout) | first draft: instruction-style entity descriptions + system message | 0.416 | 0.358 | 7.7 vs 15.1 | 19 | 0.802 | 0.731 | bar |

## Diagnosis notes
- Zero-output postings are repeatable with v1 (4/4 re-run still empty), not API noise.
- Dropping the system message recovered output on 3 of 5 empty postings probed (reddit, helloprint, rockstar); 2 stayed empty (encord, incident).
- `threshold: 0.2` made it worse (empty).

## Requirements step: multi-call pipeline (jobs/sd_requirements.py)

| Version | Set | Change | Loose F1 | Recall | In-text recall | Skills/job | Zero-skill / fallback | Years | Degree | Top-30 overlap | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|
| v1 | full 59 | one extract call per job | 0.416 | 0.364 | n/a | 7.7 | 19 empty | 0.802 | 0.731 | n/a | bar |
| p1 | full 52 (+8 fallback) | ~10 narrow calls: tag lines → tech/business skills per group → years → degree (decide) → domains (multi-label) → proof lines → summarize | 0.542 | 0.660 | 0.766 | 24.4 | 0 empty; 8 handed to Claude | 0.891 | 0.821 | 0.833 | win |
| p2 | same 52, offline rescore | drop generic words ("communication", "email", "customer"...) | 0.538 | 0.643 | 0.759 | 23.3 | same | same | same | 0.867 | win (downstream) |
| p3 | n/a (rule) | both must-have calls empty on a >300-char requirements section → Claude reads that job | | | | | | | | | safety |

Notes
- Service issue found 2026-12-16: extract often returns HTTP 200 with every field empty in <1 s, billed (7/8 identical concurrent calls; most sequential ones too). Retrying succeeds (2–25 s). Client retries an all-empty extract up to 4× before believing it.
- Whole-JD extraction returns nothing (9000 and 3000 chars both empty) while focused line groups work → confirms the narrow-call design.
- Some "misses" are baseline errors: Haiku listed Python for Pika and Forgepoint, where the posting never says Python.
- Remaining gap: Haiku names inferred skills (26% of its skills are not literally in the text); an extractor cannot copy those.
