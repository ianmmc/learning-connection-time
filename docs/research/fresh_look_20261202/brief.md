You are a systems designer asked for a FRESH, first-principles design. Do NOT read any local files or repositories — work only from this brief (you may do web research if it helps you check feasibility or current prices; today is 2026-12-02; send no personal information anywhere). An existing implementation exists but you are deliberately not being shown it, so that your thinking is not anchored. Do not try to guess or reconstruct it.

THE PROBLEM
A solo developer runs a research project that computes "Learning Connection Time" for U.S. public school districts. The one missing input is DAILY INSTRUCTIONAL MINUTES. The end goal: for each U.S. local education agency (LEA / school district; about 17,800 of them, about 100,000 schools), write to a Postgres database the district's regular-school-day length in minutes — gross "bell-to-bell" (school end time minus school start time, no deductions) — per grade band (elementary / middle / high), with the school year it applies to and its provenance.

ESTABLISHED PREMISES (treat as settled)
1. The only viable source is information posted on school district websites — sometimes one district "hub" page or PDF listing all schools' start/end times, sometimes scattered across individual school websites, handbooks, or bell-schedule pages. State education agencies and federal datasets do NOT publish actual daily minutes (only statutory minimums).
2. The federal NCES Common Core of Data (CCD) is the authoritative input: for every LEA it gives the district name, ID, state, district website URL (of varying quality; some missing or stale), and the list of its schools with names, grade spans, enrollment and school type. School-level website URLs are not reliably present.
3. Schools within a district often differ (a district may have several elementary start times), so the district figure is an aggregate (e.g. the most common value per band) over per-school facts; how many schools must be observed per band is a design choice.

FACTS ABOUT THE TERRAIN (properties of the world, not of any design)
- District/school sites are mostly on K-12 CMS vendors (Finalsite, Apptegy, Edlio, Blackboard/Anthology, SchoolMessenger…), often JavaScript-rendered; schedules appear as HTML tables, prose ("school hours 8:05–3:10"), PDFs (handbooks, flyers), images/scans, Google Docs/Drive links, and sometimes inside accordions/tabs. A minority of sites sit behind Cloudflare/WAF challenges; the project's ethics rule is ONE polite attempt, no evasion.
- Look-alike content is abundant: academic calendars, athletics schedules, office hours, bus times, early-release/half-day/summer schedules, pre-K hours, prior-year pages. Only current-or-recent regular-day schedules count (school years 2023-24 onward; 2019-20 to 2022-23 are excluded as COVID-abnormal).
- As of today, cheap hosted LLMs cost roughly $0.02–$0.30 per million input tokens (text and vision), have ~1M-token context and 65k–900k max output, support strict JSON-schema outputs, and are available through one gateway (OpenRouter) which also offers ~50%-off batch variants, provider pinning, seeds, response caching, embeddings, cheap "decision/classifier" models (~$0.04 per million tokens) and web-search plugins. Google SERP APIs cost ~$1 per 1,000 queries. Reading one web document with two cheap models costs well under a tenth of a cent. Hosted browser/crawl services and local headless browsers (Playwright) are both available. Frontier "agentic" models that can browse and use tools exist at ~$2–10 per million tokens.
- A hand-verified ground-truth set exists: 27 districts, 943 schools, each with verified start/end times. It can be used to measure any design's accuracy.
- Hardware: one laptop plus an old always-on quad-core Linux box; no GPU of note. Budget: tight — think low hundreds of dollars for the whole country, not thousands, though this is a guideline to be traded off openly.

THE FOUR GOVERNING PRINCIPLES ("commandments") — every design must be argued against each
#1 AUDITABILITY (north star): every stored fact, decision and state transition must be reconstructable later from durable records — what was decided, by which actor (code version / model / human), from what evidence. Provenance is derived from receipts, never inferred. A probabilistic model judgment is acceptable only if it is recorded so the record, not a re-run, is the truth; deterministic code should make every decision it can (e.g. models read times; code computes minutes and aggregates).
#2 MINIMIZE BAD DATA AT SCALE: correctness across ~18k districts must come from automated guards (plausibility ranges, cross-source or cross-model-family agreement, temporal validity), never from a human eyeballing each district; accuracy is measured against the ground truth, not assumed.
#3 TIGHT CASH SPEND: cheapest-viable-first cascades, declared budget caps, no speculative spend before a cheaper path is exhausted.
#4 ONE HUMAN'S TIME: the single operator is the scarcest resource. Start with high supervision and ease gates to automatic as reliability is proven; a human touchpoint is justified only where an automatic action's failure would be unobservable, irreversible, or costly. Per-document or per-district human review does not scale.

YOUR TASK
Propose 2–3 MATERIALLY DIFFERENT end-to-end ways to get from the CCD input to district-level instructional minutes loaded in the database. "Materially different" means different in their core mechanism or unit of work (not the same pipeline with a different model). For each approach give:
 a. The mechanism in plain steps, from CCD row to database row; the unit of work; where models are used and where deterministic code decides.
 b. How it handles the hard parts: finding the right page(s), JS/PDF/image content, look-alikes, hub-vs-scattered districts, large districts (100+ schools), stale years, blocked sites, and districts where nothing is published.
 c. How it satisfies each of the four principles — and where it strains against one. Be specific about what is recorded for audit and what the automated correctness guards are.
 d. Where the human is in the loop, and what evidence would let that touchpoint be removed.
 e. A rough cost model for all ~17,800 districts (dollars and wall-clock), with your assumptions stated, and the main risks/failure modes.
 f. The smallest experiment (using the 27-district ground truth) that would tell whether the approach works, and what result would kill it.
Then: compare the approaches in a short table, say which you would build first and why, and name any premise or constraint above that you think should be questioned (for example: is per-school granularity needed, is 100% coverage the right target, what is the right definition of "done" for a district).

Be concrete and opinionated; avoid generic architecture boilerplate. Label assumptions and guesses as such. Length: at most 1,500 words.
<system-reminder>
Your final report is delivered through SubagentHandback: when your work is complete, call SubagentHandback({message: <your full report>}). The call ends your run, so make it your last step. Only a SubagentHandback call reaches your caller as your result; plain text you write at the end is not delivered. Do not also send the report with SendMessage: your caller would get it twice.
</system-reminder>
