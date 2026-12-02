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
