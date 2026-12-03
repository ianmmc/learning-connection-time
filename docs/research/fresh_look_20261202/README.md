# Fresh look at the acquisition pipeline (2026-12-02)

**Status: design exploration for discussion. Nothing here is decided and no code changed.**

## What this is

Ian asked for 2–3 ways to get from the NCES CCD input to LEA-level instructional minutes in `lct_db`,
judged against the four commandments (REQ-165–168), without the current design shaping the answer.

Three subagents on different models (Opus, Sonnet, Fable) were each given the same brief (`brief.md`):
the goal, the settled premises, facts about the terrain, and the four commandments. None was shown the
repository, the nine-stage design, or the 2026-12-01 audit. Their reports are saved verbatim:
`design-opus.md`, `design-sonnet.md`, `design-fable.md`. Every cost, yield and threshold in them is the
designer's guess; none did web research.

The synthesis below compares them and checks each idea against what the audit measured
(`docs/technical-notes/production-quality-control-research/2026-12-01-acquisition-pipeline-audit.md`).

## Where three independent designers agreed

- **The same spine.** Models read times; code computes minutes, applies plausibility and year guards,
  requires agreement across model families, and aggregates. Every step leaves a receipt. This is what
  Stages 7–9 already do.
- **No human reviews documents or districts.** All three put the human on a random audit sample and a
  disagreement queue, and name the evidence that removes even that. None proposed a per-URL gate.
- **Sample schools, do not census them.** Stop when two or three schools in a band agree; treat a hub
  page as complete. The current queue takes up to 12 schools per band.
- **"Done" has three recorded values:** measured, searched-and-not-found (with the attempt log), and
  blocked. Coverage is targeted by enrollment, not by district count.
- **Verify the quote in code** (two of three): the model's evidence quote must occur in the captured
  text, and times parsed from the quote by regex must equal the claimed times.

## The three mechanisms

| | 1. Search-led document funnel | 2. Site crawl from the CCD URL | 3. Agent with a deterministic verifier |
|---|---|---|---|
| Unit of work | document | website | district task |
| How pages are found | search engine index | site structure: CMS vendor, school directory, sitemap, navigation links | a tool-using model browses |
| Proposed by | all three | Opus, Fable | Sonnet, Fable |
| Designers' cost guess | $100–300 | $50–150 | $150–900 cheap model; $1,500–27,000 frontier |
| Evidence that nothing is published | weak (a search miss is silent) | strong (the site was walked) | none (a model's say-so) |
| Main strain | #4: silent search misses | #4: adapter and lexicon upkeep | #1 and #3: path not reproducible, spend variance |

A fourth idea came from Opus only: **measure a stratified sample and estimate the rest**, with estimated
rows marked as such. It is the cheapest, but an estimate shrinks exactly the outliers the project exists
to show, so it suits national summaries and not district-level findings.

## How each holds up against the audit's measurements

- **Mechanism 1 is the current pipeline minus its human gate.** The audit measured why its discovery is
  noisy: the Stage 2 gate keeps 91% of search results, about 64% of labeled documents are negative, and
  search rank does not predict relevance.
- **Mechanism 2 has one supporting measurement.** Links found on captured pages were 46% positive
  against 35% for search results, on a small sample (328 labeled). Crawl reach itself is unmeasured.
  The known obstacles are real: content hidden in tabs (#685), WAF blocks in 7 districts, off-domain
  Drive documents (#871).
- **Mechanism 3 resembles the existing Wave 2**, a `claude -p` web search on the residual, which was
  invoked for 40 schools and has weak evidence of value. The verifier idea is separable and cheap.
- **The sampling rule is testable at zero spend**: subsample the 943 ground-truth schools and count how
  often the mode over 1, 2 or 3 schools per band equals the full-district mode.

## Synthesis

All three designers recommended the same hybrid: build mechanism 1's extraction and guard spine, put
mechanism 2's crawl in the discovery path, and keep mechanism 3 as a capped last resort. They differ
on whether the crawl goes before search (Opus) or after it as the fallback (Fable, Sonnet).

## Premises the designers questioned

- Per-school facts are evidence, not the deliverable.
- 100% district coverage is the wrong target; enrollment-weighted coverage with an honest
  not-published state is better.
- The mode hides split districts; consider storing spread or an enrollment-weighted mean alongside it.
- The 27 ground-truth districts probably skew large and hub-rich; national yield needs a random sample.
- "Done" should carry a school year and expire, with yearly re-verification by hash-diff of stored URLs.
- For large districts that publish nothing, one templated email is a logged, human-sourced fact (Fable).

## Experiment results (2026-12-02)

Three zero-model-spend measurements, all scored against the confirmed-fact base (the 57 districts and
160 band rows in `bell_schedules`, per-school facts from the frozen gate@8 receipts). Scripts are in
`docs/technical-notes/production-quality-control-research/`; each prints its own check-map and caveats,
so run the script rather than trusting this summary.

**Ian's reading (2026-12-02), which frames all three:** "collect widely, parse locally and filter
locally, interpret via OpenRouter cheaply" stays the shape. Harvesting costs time and disk, which are
no longer tight, so none of these results argues for collecting less. What they inform is how
Stages 5–7 work on what has been harvested.

### 1. School sampling rule (`2026-12-02-school-sampling-rule-measure.py`)

Recomputing every band from its receipt with the production `aggregate_band` matches the written value
in 160 of 160 rows. Bands are small: 65 rest on one school, 29 on two, 66 on three or more.

| Rule | Schools read (mean) | Exact | Within ±5 min | Exact, bands with 9+ schools |
|---|---|---|---|---|
| Fixed k=1 (95 bands testable) | 1 | 80.1% | 86.9% | 80.4% |
| Fixed k=2 (66) | 2 | 69.4% | 82.0% | 70.8% |
| Fixed k=3 (51) | 3 | 86.9% | 91.2% | 83.4% |
| Fixed k=5 (36) | 5 | 91.0% | 94.6% | 89.8% |
| Stop at 2 agreeing exactly | 1.79 | 98.6% | 99.4% | 92.3% |
| Stop at 3 agreeing exactly | 2.30 | 99.4% | 99.9% | 96.0% |

- No fixed sample size reaches 95%. Two schools is worse than one because a disagreeing pair falls back
  to the mean, which matches neither.
- The stop-rule totals are inflated by the 94 one- and two-school bands, which match by construction.
  The 9+ column is the real test; only three-agree clears 95% there.
- Enrollment-weighted (77 bands with a weight), exact falls to 91.5% (two-agree) and 94.4%
  (three-agree); three-agree holds 99.6% within ±5 minutes.
- Largest-school-first ordering was untestable: school enrollment joins completely for 36 of 160 bands.

### 2. Stop-rule review load (`2026-12-02-stop-rule-review-load-measure.py`)

Replays 55 districts (154 bands, 2,222 records; two districts dropped for untraceable schools) in the
production order `release.record_order()`, crediting each record with the schools it supplied to the
approved receipt. The human labelled 1,492 of those records; 252 supplied a school (212 tier A, 40 tier
B, none in C or D).

| Three-agree, giving up on an unresolved band… | Records reviewed | Saving vs 1,492 | Bands exact |
|---|---|---|---|
| never (whole list) | 1,384 | 7% | 154 / 154 |
| after 10 consecutive records that add nothing | 703 | 53% | 154 / 154 |
| after 5 | 528 | 65% | 150 / 154 |
| with perfect foresight (bound, not a policy) | 455 | 70% | 154 / 154 |

- The give-up rule carries the saving: 96 of 154 bands never reach three agreeing schools.
- The saving is concentrated in large districts (69% for the 19 with 35+ records, about 11% for the
  rest) and in districts with a hub record (73% against 38%).
- It depends on the Stage 5 ordering: in random order the saving is 11% and accuracy 94.6% exact; in
  reverse order the rule costs more than it saves.
- It requires a loop that does not exist: "this record added nothing" is known only after extraction,
  and the flow today is one-way 5→6→7.
- Tier D alone: 335 labelled, 4 positive, none supplied a school to a receipt.

### 3. Crawl reach from the CCD URL (`2026-12-02-crawl-reach-measure.py`)

Plain-HTTP crawl (no JavaScript), depth ≤ 3, ≤ 150 pages per district, robots honoured, about 8,600
requests; cache in gitignored `data/cache/crawl-reach/`. Targets are the 254 source documents behind
the approved facts. Rates are over all 57 districts.

| Page budget | Targets reached (breadth-first) | Districts with ≥1 target | Districts with all bands covered |
|---|---|---|---|
| 10 | 50 (20%) | 17 (30%) | 10 (18%) |
| 30 | 61 (24%) | 19 (33%) | 13 (23%) |
| 80 | 79 (31%) | 22 (39%) | 17 (30%) |
| 150 | 91 (36%) | 23 (40%, Wilson 95% 29–53%) | 18 (32%) |

- Ordering links by schedule keywords was no better than breadth-first (66 targets at 150 pages).
- PDFs and one-hop documents are where it is weakest: 5 of 42 PDFs, 5 of 44 documents the pipeline had
  found by following a link from a captured page, 1 of 19 on other hosts.
- Why targets were missed (188 under keyword ordering): 79 behind a "Client Challenge" bot interstitial
  on the home page (15 districts), 75 beyond the page budget in large districts, 11 where robots.txt
  disallows everything, 8 dead since capture (404), 15 other. Of 154 targets missed by both orderings, 124
  are still live, so the misses are the crawl's, not link rot.
- Candidate load: 893 keyword-matching URLs at 150 pages against 2,385 records from search for the same
  51 districts — smaller only because the crawl reaches less.
- This agrees with the June 2026 Crawlee probe (PROJECT_HISTORY 2026-06-13: "blind crawling fails") on
  14 times the districts and a real yardstick. A plain crawl cannot replace search. Not determined:
  whether a Chromium crawl passes the interstitial, and whether budgets above 150 pages close the
  large-district gap.
- Side finding: the capture's `CHALLENGE_MARKERS` do not recognise the "Client Challenge" interstitial.
  Whether Stage 3's Chromium capture is served it has not been checked.

### What the three say together

- **Discovery stays search-led.** The crawl tier all three designers proposed is not supported as a
  first tier.
- **"Sample schools, stop at agreement" holds, as a rule about reading, not finding.** Three exact
  agreements plus a give-up rule would have roughly halved gate@5 labelling on this base with no band
  value changed.
- **The mechanism it implies is a feedback loop** — extract from the top of the ranked list first, and
  ask for human review only on bands not yet in agreement — which inverts today's label-then-extract
  order. That is a design decision, not something these measurements settle.

## Stage 5 experiments (2026-12-02/03)

Four further measurements, prompted by Ian's question of how little Stage 5 could do. Scripts in
`docs/technical-notes/production-quality-control-research/`; total model spend $5.93.

- **Oracle sieve** (`2026-12-02-stage5-sieve-oracle-measure.py`, zero spend). "Has in-window times"
  keeps 970 of 972 positives and drops 35% of negatives. 181 of 972 positives also carry a feed or
  calendar facet, so a feed screen must reject regions, not resources. With perfect feed/calendar
  rejection (human facets as oracle) 422 negatives still pass: other schedules, board, office hours,
  academic calendars, sports, transportation.
- **False-keep harm from existing data** (`2026-12-02-false-keep-harm-measure.py`, zero spend).
  NOTHING MEASURED: no labelled negative has ever reached the council (Stage 6 refuses non-target
  labels). By-product: the best classifier fitted on Stage 5 signals reaches 69% specificity at 95%
  recall, against 95-98% for a cheap model.
- **Tier C/D audit** (`2026-12-02-stage5-cd-tier-audit-measure.py`, $1.37). Of 2,163 unlabelled
  low-tier records with text, both models flag 4 and either flags 11; one district's only evidence is
  such a record (a news article). 34 records with no usable text were not audited. Review list:
  `2026-12-02-stage5-cd-tier-audit-flagged.csv`.
- **Model sieve** (`2026-12-02-stage5-model-sieve-measure.py`, $4.56).
  - Two-model screen, human on disagreement: plain yes/no 99.1% recall / 96.7% specificity / 5.2% to
    the human; structured output (regions + tags) 98.0% / 96.9% / 7.4%. Structure did not help.
  - Region-only extraction reproduces 186 of 287 approved facts against 261 for the full document.
  - 200 labelled negatives through the production council: of the 68 the screen would keep, 56% end
    with accepted facts; adding them unreviewed changes 6 of 160 written band values (upper bound).
    Office-hours and other-schedule pages are the harmful kinds; board, sports and unfaceted pages
    produced none.
  - A third-family referee sided with the two cheap models on 29 of the 33 records where both
    disagreed with the human label (`…-model-sieve-referee.csv`, for human review).
  - Found in passing: `google/gemini-2.5-flash`, a voter in the production image council, is no
    longer in OpenRouter's catalog.

These led to the Stage 5 refactor plan (`2026-12-03-stage5-refactor-plan.md` in the same folder).

## Corrections

- **2026-12-02 (Ian).** The brief told the designers that "a hand-verified ground-truth set exists: 27
  districts, 943 schools" and asked for experiments against it. That framing is obsolete. The verified
  truth is what has cleared gate@8 and been written to `lct_db`: today 57 districts, 160 band rows in
  `bell_schedules`, each backed by a frozen approval receipt. The 27 were re-run through the ordinary
  pipeline under #617/#620 (16 of 27 written so far); the curated corpus is a fixed harness input, not
  the yardstick (PROJECT_HISTORY 2026-07-25).
  Consequences for what is written above:
  - Every "27 ground-truth districts" experiment in the three design reports should be read as "the
    gate@8-approved districts written to `lct_db`". The reports are left verbatim.
  - The sampling-rule experiment subsamples the per-school accepted facts in the frozen gate@8 receipts,
    not the 943 curated schools.
  - The crawl-reach experiment uses the source URLs recorded in those receipts.
  - The designers' caution that the yardstick "skews large and hub-rich" applies less: 41 of the 57
    written districts came through first-run batches, which are seeded draws stratified by enrollment
    quartile. It still holds for coverage: every written district is one the current search-led
    discovery found, so this base can score precision and reach, but cannot credit a new mechanism for
    finding districts the current one missed.
  - One premise the designers questioned is already built: `bell_schedules` stores the mode, the
    enrollment-weighted mean, the minimum and the maximum per band.
    **Corrected the same day:** the columns exist (`minutes_mode`, `minutes_weighted_mean`,
    `minutes_min`, `minutes_max`, `schools_in_sample`, `enrollment_in_sample`) but are NULL in all 160
    rows, so the spread is not stored in practice.
