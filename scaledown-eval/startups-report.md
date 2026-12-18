# Startups pipeline: ScaleDown checks (2026-12-17)

All items are real (Google News RSS, TechCrunch, Crunchbase News, HN Algolia, yc-oss, public X results). The labels below were set by hand.

## Triage: what kind of item is this? (`classify`, 4 labels)
**Sample:** 60 random news items and 20 Hacker News items.

| | Result |
|---|---|
| Funding precision | about 0.96: 2 errors out of roughly 52 items labelled funding |
| Funding recall | about 0.98: 1 miss |

**The two false funding labels:**
- a "European $40M rounds" roundup article;
- a hiring post.

**The miss:** "Nadella backs startup …", labelled other at p = 0.63.

**Other errors:**
- A big-company product launch (a pharma antibiotic) was labelled a startup launch.
- 4 real "Who is hiring" comments scored below 0.5 and would have been dropped.
  - **Fix shipped:** Launch HN and Who-is-hiring items keep the kind their thread already gives them.

Round (pre-seed / seed / Series A / later) comes from the words in the headline when they are present, which are ground truth. ScaleDown decides only when the text doesn't say.

## Facts (`extract`: 2 calls per item; local money / country checks)
**Sample:** 19 kept news / X companies, checked against their headlines.

- **Names:** 19 of 19 right after two fixes.
  - "SpaceX alum raises …" no longer becomes SpaceX.
  - "Retail Data Startup CenterCheck" becomes CenterCheck.
- **Amounts:** before the fix, 4 were missed ("$7-MM", "$15.5-million" and rupee amounts).
  - **Fixed:** the parser now handles hyphens and "MM". Amounts in rupees, euros, pounds or Canadian dollars mark the company as non-US.
- **Non-US filter:** caught 31 of the first 816 items. Two slipped through ("Australian", "Rs … Cr"); both were fixed and covered by tests.

## People
- **YC companies:** founders come from the company's YC page, which is allowed by robots.txt. On the first run, a public LinkedIn search for "Operon" had matched people at an unrelated company with the same name.
  - **Fix shipped:** public LinkedIn search runs only when no trusted source (YC, SEC, news article, company site) names anyone. Trusted people are emailed first.
- **Emails:** 5 of 5 enriched contacts got an Icypeas "ultra_sure" email through Composio (free at the moment).

## Emails
- The 3 drafts I read end to end all passed the quality gate: 89–114 words, no banned phrasing, no exclamation marks.
- Every specific in them is sourced:
  - the funding fact comes from the headline or post;
  - the "what they build" line is ScaleDown's summary of their site or their YC one-liner;
  - the Brag Bank line is your entry's own words;
  - the hiring line appears only when a role was read.
- One email per company by default, so co-founders don't receive copy-pasted messages.

## Not used, and why
- **`/v1/batches`:** a 2-item batch took about 45 s, and the output endpoint timed out at 120 s. It is off by default (`startups.use_batches`), with a realtime fallback.
- **The `toolcall` enrichment router:** not built. The fixed order (free sources first, paid only when allowed) covers the same steps.
- **SEC Form D:** the parser and filters are covered by tests on a recorded filing. It runs live once you set `SEC_CONTACT_EMAIL`.

## First live send (2026-12-17): bounces and fixes
- 15 emails sent; **5 bounced**: 4 "address not found", 1 blocked. **All 5 were guessed addresses**; none of the 8 Icypeas-verified addresses bounced (2 other guesses were delivered).
- 3 delivered or bounced contacts weren't really at the company: a testimonial (real estate agent), the CEO of another company, and a consultant. They came from the company site's people lines and public search.
- 2 people received the email twice: duplicate Gmail drafts left over from testing.
- **Fixes shipped:**
  - drafts only go to confirmed addresses;
  - contacts must have a known role, with no other employer in their title (local rule), and untrusted sources must pass a ScaleDown `classify` "works here / elsewhere" check;
  - `startups sync` reads Gmail bounces and sent mail;
  - a draft is skipped when Gmail already has one for that address;
  - one draft per address, ever.

## Second live run (2026-12-18): sanitation layer
- 11 drafts, all to Icypeas-verified addresses (no bounces expected). A read-through found:
  - 1 wrong company: legal-AI "Parachute" matched to parachutehealth.com;
  - 1 established company from a Form D: Onfleet;
  - 4 non-US companies: Brazil, India ×2, Canada;
  - non-engineering roles in the hiring line: "Sales Agent", "Head of Commercialization", "Senior Product Designer";
  - an unsourced "led by";
  - fragments in the "what they build" line.
- `startups vet` on the same 11: **6 blocked** (exactly the wrong-company / not-early / non-US ones), **4 outdated** (cleaned wording), 1 clean.
- ScaleDown's US judgement sits near 0.35 when a site doesn't say where the company is. It now blocks only below 0.15, or alongside a concrete signal.

## ScaleDown inside the sanitation layer (2026-12-18)

**Six ScaleDown calls per company and contact, on top of the local rules:**

| Call | Type | What it checks |
|---|---|---|
| identity | `classify` | Is the website the company in the news? |
| company | `decide`, 3 questions | early-stage? own raise? US / outside / unclear? |
| building | `classify` | Is the "what they build" line clear? |
| roles | `classify_many` | Is the role an engineering role? |
| contact | `decide` | Does this person currently work there? (asked only for people no trusted source named) |
| email | `decide`, one question per claim | Are the funding, product and role claims supported? Does the email read cleanly? |

**Calibration on the 11 drafts of 2026-12-18:**
- 6 bad / 5 good, two runs each: **11/11 correct both times.**
- Separation between good and bad companies:
  - `early`: Onfleet 0.45–0.49 vs good 0.63–0.92;
  - identity `p_same`: Parachute 0.01–0.41 vs good ≥0.61.

**Tampered copies of one good email:**
- Caught:
  - fake round: funding 0.40, clean 0.25;
  - fake product: clean 0.32;
  - broken grammar: clean 0.27.
- Not caught by the email check:
  - fake investor (0.48);
  - fake role (0.61).

  Both are blocked earlier by rules: "led by" appears only when a source says it, and only extracted engineering roles are named.
- Asking about a claim the email doesn't make returns about 0.5 (noise), so only claims actually present are asked about.

**Thresholds** (block only when clearly negative):
- early < 0.2, own raise < 0.2, outside-US confidence ≥ 0.6;
- works-here < 0.25;
- per-claim support < 0.45, clean < 0.33;
- building clear < 0.35.

**Where it runs:**
- the company half during `enrich`, before any contact or email lookup;
- the full layer plus the email read in `draft` and `startups vet`.

**First live enrich with it:** 2 of 8 held.
- Grip: the news is about compost robots, grip.events is an events platform.
- Stag: the news is about code simulation, stag.pl is a Polish auto-gas company.
