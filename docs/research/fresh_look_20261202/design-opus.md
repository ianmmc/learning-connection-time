# Three ways to get daily instructional minutes for every U.S. district

I read no local files and made no web calls. Every price comes from the brief, and every number marked (guess) is an estimate.

**Shared spine for all three approaches**
- **Evidence store.** Every fetched byte is stored by sha256, with URL, timestamp, HTTP status and fetcher version.
- **Model-call receipts.** Each call records model id, pinned provider, seed, prompt hash, schema version and the raw JSON response. The record is the truth; a re-run is never treated as the truth.
- **Event log.** Every state transition is an append-only event carrying the git SHA of the code that made it.
- **Division of labour.** Models only read `{school_name, start, end, grade_hint, year_hint, schedule_kind}`. Code does everything else:
  - matches schools to CCD IDs by deterministic fuzzy matching;
  - computes gross minutes;
  - applies the plausibility guards: 240–510 min, start 06:30–09:45, end 13:00–16:45;
  - applies the year guard: the year comes from the document text, URL or Last-Modified header, and anything earlier than 2023-24 is rejected;
  - rejects look-alikes: a `schedule_kind` other than "regular", or a duration under 240 minutes;
  - takes the per-band mode and writes the row.
- **Two "done" states.** A district is done as either `measured` or `searched_not_found`. `searched_not_found` is a first-class result with its own receipt.

---

## A. Search-led document funnel (unit = document)

**a. Mechanism**
1. From each CCD row, build about 4 templated SERP queries: district name + state + "bell schedule" / "school hours" / "start and end times", plus `site:` the district domain.
2. A deterministic scorer ranks the results by domain match, URL tokens and snippet terms. The top 5–10 are fetched.
3. The reader cascade runs: plain HTML → PDF text → OCR → vision.
4. A cheap classifier labels each document as hub / single-school / look-alike / irrelevant. The label is recorded.
5. Two model families extract times. Code accepts a school only when both families agree within ±5 min. When they disagree, a judge from a third family decides.
6. Per band, code takes the mode over accepted schools. A band is written when either:
   - a hub document covers at least 80% of the CCD schools in that band, or
   - at least min(3, n) schools agree.

**b. Hard parts**
- **Hub vs scattered.** Hubs fall out naturally. Scattered districts get a second round of per-school queries, capped at 3 schools per band.
- **JS-rendered pages.** Playwright handles them.
- **Blocked sites.** One attempt. A WAF challenge is logged as `blocked` and the district goes to the residual.
- **Large districts (100+ schools).** Usually have hubs. Otherwise the k-per-band sampling cap applies.
- **Nothing published.** After the query budget is spent, the district is marked `searched_not_found`.

**c. Against the four principles**
- **#1 Auditability:** strong. Every hop is a receipt.
- **#2 Bad data:** strong. Cross-family agreement plus the deterministic guards.
- **#3 Spend:** SERP is the fixed cost.
- **#4 Human time:** strained. Ranking misses are hard to see, because a wrong page that passes every guard (last year's page with a deleted date, for example) looks clean. It also has many moving parts for one person to maintain.

**d. Human touchpoint.** Spot-check a stratified random 2% of accepted districts, plus every judge-decided disagreement. Remove the touchpoint once 500 spot-checks show at least 98% agreement.

**e. Cost and risks**
| Item | Assumption | Cost |
|---|---|---|
| SERP | 71k queries, plus 20% follow-up | about $85 |
| Classifier | 180k documents × 5k tokens at $0.04/M | about $40 |
| Extraction | about 50k documents × 2 models × 15k tokens at about $0.10/M with batch pricing | about $80 |
| Vision for about 10% of documents | | about $30 |
| **Total** | | **about $250** |

Wall-clock is about 1–2 weeks on the Linux box at 4–8 parallel browsers (guess). The main risks are SERP ranking against long-tail districts and stale pages that carry no year.

**f. Smallest experiment.** Run all 27 ground-truth districts blind, with no human help.
- Measure precision on accepted per-school facts (within ±5 min) and exact-match on the district band mode.
- **Kill it if** accepted-fact precision is below 95%, or fewer than 60% of bands are measured.

---

## B. Site-crawl with CMS vendor adapters (unit = district website)

**a. Mechanism**
1. Start from the CCD URL. Resolve redirects and record the final domain.
2. Fingerprint the CMS vendor deterministically (meta generator tags, asset hosts).
3. Run a vendor adapter. Finalsite, Apptegy, Edlio and Blackboard have regular URL patterns, sitemaps and school-subsite structures. The adapter enumerates school subsites and maps them to CCD schools by name.
4. Crawl breadth-first with a budget of about 80 pages per district plus 15 per school subsite. Link scoring is deterministic: anchor text and URL tokens such as `bell`, `hours`, `schedule`, `handbook`.
5. Embeddings rank candidate pages. Only the top N go to the same two-family extractor and guards as in A.
6. SERP is used only when the domain is missing, dead or yields nothing. This makes A a fallback, not the engine.

**b. Hard parts**
- **Scattered districts.** Handled better than A, because the adapters enumerate school subsites directly.
- **JS and accordions.** The rendered DOM is captured with all collapsed sections expanded by script.
- **PDFs, Google Docs and Drive links.** Followed one hop.
- **Stale years.** The crawl also sees the page's sibling pages, so "2025-26" vs "2023-24" handbooks can be compared deterministically and the newest kept.
- **Blocked sites.** One polite request per page with rate limits per host. A WAF challenge stops the crawl for that domain.
- **Large districts.** Cost grows with the number of subsites, so they are capped at k schools per band.

**c. Against the four principles**
- **#1 Auditability:** best of the three. The crawl frontier is reproducible from the logged link graph.
- **#2 Bad data:** the same guards as A.
- **#3 Spend:** near-zero SERP spend.
- **#4 Human time:** strained. Vendor adapters need maintenance, and the long tail of bespoke sites falls back to generic crawling, which has lower recall. Bandwidth and politeness make it slow.

**d. Human touchpoint.** Approve each new vendor adapter by checking its school-enumeration recall against CCD on 20 districts. After that, the same spot-check regime as A.

**e. Cost and risks**
- **Pages:** about 1.5–2.5M fetched. Roughly 80% plain HTTP and 20% Playwright.
- **Wall-clock:** about 2–3 weeks at polite rates (guess). Bandwidth is about 300 GB.
- **Models:** about $100–150.
- **SERP fallback:** about $20.
- **Total:** about $150.
- **Risks:** a stale CCD URL silently crawls the wrong site; per-school sites hosted on separate domains; schedules that exist only in social media posts or images.

**f. Smallest experiment (no model spend).** For the ground-truth districts' known source documents, measure what fraction the crawler reaches within the page budget.
- **Kill it if** reach is below 70%, or vendor fingerprinting covers fewer than half the districts.

---

## C. Measure a stratified sample, estimate the rest (unit = stratum)

**a. Mechanism**
- **Sample.** Draw about 2,500 districts, stratified by state × locale × size, and include all of the roughly 500 largest districts (guess: about 40% of students). Measure them with A or B at a stricter bar, plus the human spot-checks.
- **Model.** For every unmeasured district, a deterministic, versioned estimator predicts band minutes: state × locale × band medians, a hierarchical shrinkage model, plus any partial facts found. Each row is written with `provenance=estimated`, the estimator version and a prediction interval. Measured and estimated rows are never conflated.
- **Expand later.** The residual is measured opportunistically, in descending order of enrollment-weighted value of information.

**b. Hard parts** are concentrated where the stakes are. "Nothing published" becomes a clean outcome: the district gets an estimate with honest error bars.

**c. Against the four principles**
- **#1 Auditability:** estimates are fully reproducible from code version + inputs.
- **#2 Bad data:** strains here. An estimate is not an observation. The research claim, that students are getting shortchanged, needs outliers, and imputation shrinks outliers away. Estimated rows must be excluded from district-level equity rankings.
- **#3 Spend:** best of the three.
- **#4 Human time:** best of the three.

**d. Human touchpoint.** Choose the sample design once. Validate the estimator's calibration on a held-out measured set: the 90% interval should cover 90% of held-out values.

**e. Cost.** About $40–60 and about 3 days to measure the sample with A. The estimator is free. The risk is described under #2: it suits national and state statistics but is poor for naming individual districts.

**f. Smallest experiment (no spend).** Two checks:
1. Leave-one-district-out on the ground truth: does a state/locale median predict a band within ±10 min? This needs more districts than 27, so treat it as a smoke test.
2. Subsampling the ground truth's 943 schools: how often does the mode over k = 1, 2 or 3 schools per band equal the full-district mode?
- **Kill condition:** if prediction error is about as large as the real spread across districts, this approach is only a reporting aid.

---

## Comparison

| | A: search funnel | B: crawl + adapters | C: sample + estimate |
|---|---|---|---|
| Core unit | document | website | stratum |
| Cash for 17.8k districts | about $250 | about $150 | about $60 |
| Wall-clock | 1–2 weeks | 2–3 weeks | days |
| Recall on scattered districts | medium | high (on known vendors) | n/a |
| Audit replayability | good | best | best |
| Maintenance burden | medium | high (adapters) | low |
| District-level truth | yes | yes | sample only |

**Build first: A's extractor and guard spine, with B's vendor adapters added as A's *first* discovery tier, and SERP behind them.**

The extractor and guard spine is shared by A and B and is where correctness lives. Prove it on the 27 districts before spending anything on discovery breadth.

Order discovery by measured yield: run the vendor adapters on the CCD domain (cheap, high recall on hubs and subsites), then SERP for the residual. Run C's school-subsampling experiment *before anything else*. It costs nothing, and it decides how many schools per band you must find, which is the main driver of cost in A and B.

## Premises worth questioning

1. **Per-school granularity.** If the k = 2 subsampled mode matches the full mode at least 95% of the time, stop at 2 agreeing schools per band. A hub counts as complete. This roughly halves fetch and extraction work in scattered districts.
2. **100% district coverage.** Use enrollment-weighted coverage as the primary target. About 9,000 districts have under 1,000 students, and many are single-school or K-8 only. Report national figures weighted by students; the long tail barely moves them.
3. **Definition of "done."** Make it three-valued: `measured`, `searched_not_found` (with a receipt of what was searched) and `blocked`. Never "pending forever." Re-search on a schedule each school year rather than chasing recall now.
4. **The mode as the district figure.** Consider storing the enrollment-weighted mean alongside the mode. Both are deterministic, and the mean better reflects what a typical student actually receives.
5. **Bands.** CCD grade spans already define each school's band. Combined schools (K-8, 6-12) should be one more stratum, not split by inference.

