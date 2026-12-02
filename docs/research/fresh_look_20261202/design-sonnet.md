DESIGN PROPOSAL (from the brief only; no files read, no web research; all numbers are my guesses unless stated)

Shared skeleton (all three): CCD row -> candidate evidence -> models read TIMES only -> code computes minutes (end-start), applies a 240-510 min plausibility gate, takes the per-band mode -> row in Postgres. Every step writes an append-only receipt (input hash, actor = code version or model id + seed, output). The DB row is derived from receipts, so it can be rebuilt. The three approaches differ in the unit of work and in how evidence is found.

APPROACH A: "Hub-first, document-centric" (the district is the unit; pages are the evidence)
a. Mechanism:
1. Crawl the CCD district URL one hop deep with polite HTTP, and render with Playwright only if the HTML is empty. Then run 2-4 SERP queries ("{district} bell schedule 2025-26 start end times"). Score each candidate URL with a cheap classifier (~$0.04/M tokens) on title, URL and first 2k tokens.
2. Fetch the top ~5 candidates. Convert to text: HTML to text, PDF via pdftotext, image or scan via a vision model.
3. Run 2 cross-family cheap LLMs over each document to extract rows {school, grade span, start, end, school year, document type}.
4. Code joins extracted school names to CCD schools by fuzzy match plus grade span. It computes minutes, applies the plausibility gate, requires cross-model agreement within 15 min, and takes the mode per band. Escalate to a third-family judge on disagreement.
5. A district is "done" when each band has at least k matched schools, or a coverage-weighted share of enrollment (my suggestion: at least 50% of the band's enrollment, or at least 3 schools).
b. Hard parts:
- Hub vs scattered: hub pages give high coverage cheaply. Scattered districts get a per-school fallback (Approach B) for the residual.
- Large districts: sample schools (stratified by band) instead of covering everything.
- Stale years: the extractor must emit the school year, and code rejects anything before 2023-24.
- Look-alikes: the classifier plus an extraction schema with a doc_type field. Early-release and bus times are rejected by code if they fail the plausibility gate or conflict with the mode.
- WAF: one request; log "blocked" as an outcome.
- Nothing published: a terminal state "no_evidence", with the queries and URLs tried recorded.
c. Principles:
- #1: receipts are doc hash -> extractions -> join -> aggregate. Strain: the SERP and classifier ranking are probabilistic, but both are recorded.
- #2: guards are the plausibility gate, cross-family agreement, the year check and the name-match threshold.
- #3: cascade (crawl, then SERP, then vision) with a per-district cap of about $0.05.
- #4: a human only reviews guard-failure samples, not every district.
d. Human: gate on the discovery stage first (confirm the chosen URLs for the first ~200 districts). Remove it when the guard-pass rate and the audited accuracy on a random 100-district sample are both at least 95% for two batches.
e. Cost: SERP 18k x 3 x $1/1k = ~$54. Fetch and render is free apart from time. LLM reads: 18k x 5 docs x ~15k tokens x 2 models, around $0.10/M, comes to ~$30. Vision fallback on ~15% of documents adds ~$20. Total ~$100-150. Wall clock is 2-4 days on the laptop plus the old box. Risks: wrong-page selection (the dominant error), school-name matching, and hub PDFs with multi-column layouts.
f. Experiment: run the 27 ground-truth districts end to end and score per-band mode within +/-10 min against ground truth. Kill if district-band accuracy is under 85% or fewer than 70% of districts are done.

APPROACH B: "School-centric, CCD-driven" (the school is the unit)
a. Mechanism:
1. For each sampled school (1-3 per band per district; choose the largest enrollment by default), build a query from the CCD school name and city. Look for the school URL by SERP, or follow links from the district site.
2. Fetch the school's home page, then its "about", "hours", "calendar" and "handbook" links, bounded to depth 2.
3. An LLM reads the pages and extracts that school's start and end time. Code computes minutes and takes the mode per band across the sampled schools.
4. Stop per band as soon as 2 independent schools agree within 10 min (sequential sampling). Expand the sample if they disagree.
b. Hard parts:
- Scattered districts are natively handled, since the school is the unit.
- Large districts: the sample size is capped, so cost does not grow with district size.
- Hub PDFs are only found incidentally, so a district hub that would have answered everything in one fetch is missed. Fix: if any school page links to a district-wide schedule, promote it to a hub read.
- The weakness is school sites that are missing, thin or blocked, and the many fetches per district (maybe 10-20).
c. Principles:
- #1: the receipt per school is URL -> hash -> times, so it is very clean and per-school facts match how the ground truth is stored.
- #2: the main guard is cross-school agreement (independent evidence, stronger than model agreement), plus the plausibility gate.
- #3: cost scales with bands sampled, not with district size, but it uses more fetches and tokens per district than A.
- #4: the human is a sample-based audit only.
d. Human: none at the document level. Review only districts that terminate as "disagree" (expected 5-10%) until the disagreement rate is stable. Remove it by letting those districts take a distinct status "contested" without aggregating.
e. Cost: ~8 school lookups x 18k districts, ~3 SERP queries each = ~$430 just for SERP if done naively. Mitigation: use the district site crawl first and SERP only on misses (~30%), which gives ~$130. LLM reads ~20k tokens x 3 pages x 8 x 18k x $0.1/M comes to ~$85. Total ~$200-300. Wall clock ~1 week. Risks: school-site discovery quality, rate limits, and long tail of tiny rural sites with no hours page.
f. Experiment: on the 27 districts sample 2 schools per band, and compare against the 943-school ground truth both at school level and at district-mode level. Kill if school-level start/end match within 10 min is under 80%, or if the cost per district exceeds $0.03 average.

APPROACH C: "Agentic per-district researcher with deterministic audit" (the district is the unit; an agent finds the evidence)
a. Mechanism:
1. A tool-using agent (search, fetch, render, read PDF) is given the district's CCD record and a task contract: return, per band, at least N schools' start and end times, each with a source URL and a verbatim quote.
2. Code verifies every claim. It re-fetches the URL, checks that the quote appears verbatim in the document, parses the times out of the quote itself with regexes, and only then computes minutes. A claim whose quote is not found is dropped.
3. A cheap cross-family model re-reads the quoted passages as a second opinion.
4. Aggregation is by code, with the same gates as A.
b. Hard parts:
- The agent navigates accordions, tabs and odd hub structures that the fixed crawlers in A and B miss. It decides when to stop.
- Look-alikes are filtered by the quote-and-verify step plus the model's own judgment; stale years are checked from the quoted text and the document date.
- Blocked sites: the agent is instructed to stop after one block and record it.
- Large districts: the agent samples.
c. Principles:
- #1: the agent's trajectory is probabilistic and not reproducible, but the verified quotes are the truth. A re-run is not needed, because the claim is re-checkable by anyone. Strain: the agent's reasoning is not auditable, only its outputs are, so the record holds claims, quotes and re-fetch hashes.
- #2: the verbatim-quote check kills hallucination. Plausibility, year and cross-model checks cover the rest.
- #3: the weakest. Agent runs at $2-10/M with 50-200k tokens per district: ~$0.10-1.50 each, so $2k-27k for the country unless used only on the residual. Hard-capped per district.
- #4: little human review, since the verifier is the guard.
d. Human: set the cap and review a sample of verifier failures. Remove it once the verification pass rate and a spot-audit of passed claims reach 98%.
e. Cost if used on all: too high. Used on the ~30% that A fails (5,000 districts) at ~$0.30 each: ~$1,500. At cheap-model agent prices (~$0.3/M) the run is ~$150. Wall clock ~1-2 weeks. Risks: runaway loops, rate limits, and the agent quoting a plausible but wrong document (a look-alike) that verifies mechanically.
f. Experiment: run 27 districts with a hard $0.50 cap each. Kill if the median cost is over $0.30 or if more than 2 of 27 produce a verified-but-wrong value.

COMPARISON
| | A hub-first | B school-centric | C agentic+verifier |
| Unit | district/documents | school | district/agent session |
| Cost (est.) | $100-150 | $200-300 | $150 cheap-model, $1.5k+ frontier |
| Strength | cheapest, fast on hubs | handles scattered, strong independent agreement | handles odd structure |
| Weakness | page selection | school-site discovery, many fetches | cost variance, lower reproducibility |
| Principle strain | #2 on wrong page | #3 | #1 and #3 |

RECOMMENDATION
Build A first, with B as its explicit fallback for the residual (hub missing or coverage short), and keep C only as a last-resort escalation on districts that A and B both leave unresolved, under a hard cap. A gives the cheapest path to most districts, and the A-then-B cascade is the cleanest fit to commandment #3. Making B the fallback means the same school-level fact schema, the same gates and the same receipts serve both.

PREMISES TO QUESTION
- Per-school granularity: it is only needed as the evidence unit. The deliverable is a per-band mode, so storing the school facts is for audit only. Enrollment-weighted coverage is a better done-criterion than a school count.
- 100% coverage is the wrong target. Define done as "band value with agreement from at least 2 independent sources, or at least 50% of band enrollment covered", and accept a published terminal state "no_public_evidence". A reported 70-85% coverage with a measured accuracy is more useful than 100% with unknown accuracy.
- Mode vs enrollment-weighted mean: the mode hides a split district (two start times). Consider also storing the spread (min/max) so the LCT story is not misleading.
- The ground truth is 27 districts, probably skewed toward large districts. Do not trust accuracy numbers on it for rural districts; draw a random held-out set (about 100) for the real audit.
- The year rule: "2023-24 onward" is fine, but the row should carry the actual year, and a stale-but-plausible value should be flagged, not dropped.
