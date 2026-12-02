## Fresh design: CCD row to district instructional minutes

No local files were read and no web research was done; prices are the brief's, and every volume, yield and threshold below is my assumption or guess.

**Shared spine (all three).** The stored fact is a per-school observation: `(school_id, start, end, school_year, evidence_sha, verbatim_quote, readers, code_version)`. Code computes minutes, band and the per-band mode. Captured bytes are content-addressed on disk; every model call is stored raw (model, provider, seed, prompt hash, response). Each district ends in one of three recorded states: `published`, `not_published` (search exhausted, with the attempt log) or `blocked` (one attempt, challenge page stored).

### A. Search-first document funnel (unit: the document)

**a. Mechanism**
1. Code builds each district's roster and bands from CCD and issues 2–3 SERP queries; raw SERP JSON is stored.
2. Code ranks URLs (domain match to the CCD URL, title lexicon, year tokens) and fetches about 8: plain HTTP, then Playwright if text is thin (click every collapsed control), `pdftotext`, OCR, and vision only when text recovery fails.
3. A $0.04/M classifier labels each document: regular-day, a look-alike type, year, hub or single school.
4. Two cheap readers from different model families return rows `{school, grades, start, end, label, year_text, quote}`.
5. Code decides acceptance: the quote must occur in the captured text, times regex-parsed from the quote must equal the claimed times, the school must fuzzy-match the CCD roster, and both families must agree within ±5 minutes. A third-family judge runs only on disagreement.
6. Code checks coverage. For a thin band it issues per-school queries on an enrollment-weighted sequential sample: 3 per band, stop if they agree, extend to 10 if not.
7. Code aggregates and writes the mode with `n_observed/N`.

**b. Hard parts**
- **Finding:** Google's index does it; a hub page makes large districts one document.
- **Scattered districts:** sample, don't census.
- **Look-alikes:** the classifier plus a `label` field, with code rejecting early-release, pre-K and office-hours labels.
- **Stale years:** an explicit year string or PDF metadata is required; otherwise the fact is stored as `undated, captured <date>` in a lower confidence tier, never silently current.
- **Nothing found:** `not_published` with the queries and URLs tried.

**c. Principles**
- **#1 Auditability:** strong — every fact resolves to bytes, a quote and two model receipts.
- **#2 Bad data:** quote presence, regex equality, cross-family agreement, a plausibility range set from the ground-truth distribution, a year gate and a roster match.
- **#3 Cash:** it is a cascade by construction, with per-stage caps.
- **#4 Human time:** this is the strain — search misses are silent, so the automated guards protect precision, not recall.

**d. Human.** Reviews a random audit of about 30 accepted facts per batch plus the judge-resolved queue, never districts. Remove the audit when its error rate stays under 2% for about 10 consecutive batches; remove judge review when judge-versus-human agreement exceeds 95%.

**e. Cost (assumed volumes)**

| Item | Volume | Cost |
|---|---|---|
| District SERP | 53k queries | $53 |
| Per-school SERP | about 60k queries | $60 |
| Classifier | 140k docs × 3k tokens | $17 |
| Two readers | 50k docs × 15k tokens, batch-priced | about $110 |
| Vision and judge | — | about $40 |
| **Total** | | **about $300** |

Wall-clock is 2–4 weeks, limited by polite capture on the quad-core box. The main risks are multi-schedule pages (the reader picks the wrong row) and same-named schools in different states.

**f. Experiment.** Run all 27 ground-truth districts end to end (under $2), holding 9 out from tuning. Kill it if accepted-fact precision is under 97% within ±5 minutes, if the district-band mode is wrong in more than 10% of bands, or if fewer than 60% of the 943 schools are reached. Also run 200 random CCD districts for yield only: the ground-truth set probably skews large and hub-rich, so it cannot estimate national coverage.

### B. Crawl-and-mine (unit: the website; no search engine)

**a. Mechanism**
1. Code resolves the district domain (one SERP query only if the CCD URL is dead), detects the CMS vendor by HTML signature, and reads the "Schools" directory to get school sites.
2. A bounded polite crawl runs per host: sitemap plus navigation links matching a lexicon (bell, hours, schedule, handbook), depth 2 or less, 30 pages or fewer.
3. A deterministic miner regexes time pairs with context windows and scores them against a look-alike lexicon.
4. Models see only 500-token candidate snippets and answer "regular day? which school and grades? year?", with two families.
5. Aggregation is the same as A.

**b. Hard parts**
- **Finding:** structural, not probabilistic, so a site-wide miss is real evidence for `not_published`.
- **Images and scans:** invisible to regex unless every lexicon-matched image and PDF is OCR'd.
- **Handbooks:** mined page by page.
- **Large districts:** one crawl each.
- **Blocked sites:** fatal for that host, with no second index to fall back on.

**c. Principles**
- **#1 Auditability:** the best of the three — the miner is deterministic and re-runnable on stored bytes.
- **#2 Bad data:** same guards as A, plus a negative-evidence record.
- **#3 Cash:** about $30–60.
- **#4 Human time:** strains badly as developer time — vendor adapters, lexicon tuning and crawl babysitting.

**d. Human.** Maintains the lexicon and adapters from a miss report. Removable once miner recall is stable across two vendor-stratified samples.

**e. Cost.** About 60k hosts × 30 pages is 1.8M fetches, which I guess at 3–6 weeks on the old box. The risks are adapter rot, Drive-hosted documents off-domain, and school sites that cannot be discovered.

**f. Experiment.** Crawl the 27 districts with no model calls and measure whether the correct time pair appears among each school's top 5 candidates. Kill it if candidate recall is under 85% of schools whose schedule is actually on-site, or if school-site resolution is under 80%.

### C. Cited-claim agent with a deterministic verifier (unit: the district task)

**a. Mechanism**
1. A tool-using agent gets the roster and must return claims `{school, start, end, year, url, quote}` or "not found", with its trail.
2. Code trusts nothing: it re-captures each cited URL with its own stack and applies A's quote, regex and roster checks plus one cheap second-family read of that document.
3. Aggregation is the same.

**b. Hard parts.** The agent handles navigation, accordions, hub-versus-scattered and odd layouts natively, which is its whole appeal. Large districts blow up its context unless it is forced to stop at a hub or a sample.

**c. Principles**
- **#1 Auditability:** the fact is auditable (the verifier's capture is the evidence), but the path is not reproducible.
- **#2 Bad data:** verified positives are as safe as A's, but "not found" is an unverifiable model judgment — exactly the unobservable failure commandment #4 warns about.
- **#3 Cash:** fails with a frontier agent. At a guessed $0.50–1.50 per district that is $9k–27k. A cheap-model loop of about 300k tokens is roughly $0.05 per district, or $900, with unknown reliability.
- **#4 Human time:** the least build effort of the three.

**d. Human.** Samples "not found" verdicts. Removable only if those agree with an independent method (A or B) more than 95% of the time.

**e. Cost.** $900 (cheap loop, guessed) up to five figures (frontier); days of wall-clock. The risks are loops, spend variance, and model drift between runs.

**f. Experiment.** Run the 27 districts with both a cheap and a frontier agent under a hard per-district token cap. Kill it if the verified-claim rate is under 80%, if the cheap agent's verified school recall is below A's, or if median cost exceeds $0.10 per district.

### Comparison

| | A. Search funnel | B. Crawl-and-mine | C. Agent + verifier |
|---|---|---|---|
| Core mechanism | Google index, then readers | Site structure, then regex | Model navigation |
| Cash | about $300 | about $50 | $900 to $20k+ |
| Wall-clock | 2–4 weeks | 3–6 weeks | days |
| Build effort | medium | high | low |
| Precision guard | strong | strong | strong (same verifier) |
| Evidence for "nothing published" | weak | strong | none |
| Reproducibility of finding | SERP receipt | full | none |

### What I would build first

Build A, with two borrowings. A is first because the index solves the finding problem for $53, the district hub page makes the common case one document, and the full ground-truth experiment costs under $2.

- **From C, the verifier:** quote presence and regex equality are the cheapest hallucination guards available, and they make any reader interchangeable.
- **From B, the bounded navigation crawl:** used only as the second attempt for districts where search returns nothing. That turns a silent search miss into a recorded site-level absence.
- **A frontier agent:** only as a capped residual (say $100) on the highest-enrollment unresolved districts.

### Premises I would question

- **The 100% coverage target.** Districts are heavy-tailed: a few thousand hold most students, and roughly half have three or fewer schools (my recollection, unverified). Target enrollment-weighted coverage, e.g. 90% of students, and report `not_published` honestly.
- **Per-school granularity as a goal.** It is a means. With a hub, take every school; otherwise stop sampling when three agree, and store `n_observed/N` so consumers can filter.
- **The mode as the aggregate.** An LCT calculation probably wants the enrollment-weighted mean; store the per-school facts and make the aggregate a view.
- **Three bands.** K-8 and K-12 schools break them; define assignment from the CCD grade span in code before any extraction.
- **"Done" as a one-time state.** Schedules change yearly, so done should mean a fact with a school year and an expiry, and annual re-verification should cost a hash-diff of stored URLs.
- **Websites as the only source.** For high-enrollment `not_published` districts, one templated email per district is a logged, auditable human-sourced fact and may beat any crawler.
- **Tolerance and thresholds.** The ±5 minutes, the plausibility range and the 97% bar are my guesses; set them from the ground-truth distribution, not by fiat.
