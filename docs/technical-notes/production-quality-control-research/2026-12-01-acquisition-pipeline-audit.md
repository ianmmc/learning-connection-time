# Acquisition pipeline audit — quality and efficiency opportunities (2026-12-01)

**Status: AUDIT + PROPOSALS. Nothing below is decided unless it sits under "Decisions already made".**
Every proposal (P1–P14) awaits Ian's call. No pipeline code, config, requirement or design note was
changed. Corrections, when they come, are appended as dated "Correction" bullets, never rewritten in place.

Scope: all nine stages, reviewed against the four commandments (REQ-165 auditability, REQ-166 minimise
bad data at scale, REQ-167 tight cash, REQ-168 one human's time). Code was treated as ground truth; the
design notes as context.

## 1. Summary

1. **Stage 5 guards a cost that has turned out to be negligible.** Stage 7 has cost about $1 in total
   across 80 production districts (median $0.0052 per district). The human gate that protects it is the
   pipeline's bottleneck. The case for Stage 5 now rests on quality and on gate@8 workload, not on spend.
2. **No screen measured here reaches the 99.7% specificity bar, and the current labels could barely
   certify it if one did.** The best chat models reach 94.5–97.9% specificity alone. With 1,610 labeled
   negatives, 99.7% is certifiable only at zero false advances.
3. **The 95% recall bar is reachable with roughly a twentieth of today's review.** Two cheap models from
   different families, with a human reading only their disagreements, measured 98.4% recall and 98.1%
   specificity while sending 5.0% of documents to the human (124 documents, against 1,833 in tiers A
   and B today).
4. **Jev 1.14 is on OpenRouter, cheap and repeatable, but it did not beat the cheap chat-model pairs on
   this task.** A second decision model, `liquid/d1.3-ultra`, scored better than Jev and came closest
   to the specificity bar of anything measured.
5. **Stage 7's real losses are structural, not model quality.** 97% of unresolved "disagreements" are
   schools that only one voter reported. Large documents overflow because the whole document is
   extracted in one call. Replies are unstructured text. The judge re-reads the whole document without
   seeing the dispute.
6. **Every model in the councils has cheaper successors with far larger output limits**, and OpenRouter
   has added batch pricing, strict structured outputs, provider pinning and response caching. None of
   that is measured on this task; that is the Council Lab's job, and the Council Lab is dormant.
7. **Coverage is the largest gap of all**: 163 of about 17,842 districts have ever been queued.

Recommended order of work is in section 10.

## 2. How this audit was done

- **Seven read-only audits and research passes** ran in parallel as subagents: a model inventory, three
  stage audits (1–4, 5, 6–9) against code and the live databases, and three web-research passes
  (classifiers; models, discovery and readers; the old-workhorse hardware). An eighth researched
  custom-model platforms. Models were matched to the job: Haiku for inventory, Sonnet for stage audits
  and research, Opus for the Stage 5 audit and the bake-off.
- **Two measurements were run and committed as rerunnable scripts** (section 11). Each prints its own
  check-map; run the script rather than trusting the numbers quoted here.
- **Paid spend: $5.33** of the $25 approved, all on OpenRouter, all in the Stage 5 bake-off. The key's
  usage moved from $34.0294 to $39.3551, matching the script's ledger.
- **Limits.** Web research findings carry the date 2026-12-01 and were fetched that day, but prices and
  model lists move. Several claims are an agent's inference and are marked "estimate" or "unmeasured"
  where they appear. No pipeline stage was run. Accuracy against the hand-verified ground truth was not
  re-measured; the 95.2% figure in the Stage 7 design note dates from 2026-07 and predates the current
  prompts and consensus code.

## 3. Decisions already made (Ian, 2026-12-01)

- **No custom-trained models.** The pipeline stays on independently benchmarked, off-the-shelf models.
  Fine-tuning is at most a learning exercise after the full set of districts is processed (section 9).
- **OpenRouter stays the single gateway** unless a persuasive case appears. None did.
- **The report is committed to main without a PR.**

## 4. Stage 5 — Filter

### 4a. What the code does today

- Screening is entirely deterministic: about 15 regex-and-count detectors feed an ordered rule cascade
  (`stage5_filter/detectors.py`, `combiner.py:59-119`) that assigns tier A (send), B or C (review) or
  D (suppress). No model is called. The design note states this as a binding constraint: "NO
  paid/subscription AI in Stage 5 itself" (`STAGE5_FILTER_DESIGN.md:49`).
- `sort_score` is only an ordering within a tier. It takes 27 distinct values and adds nothing beyond
  the tier letter (AUC 0.929 for both).
- Nothing feeds labels back into scoring automatically. The tuning harness, drift check and promotion
  gate exist but are advisory or dormant. `gate_mode` is empty, so every gate is manual.
- The automatic tier-A send has never run in production. Every dispatched record was human-labeled first.

### 4b. Baseline: the current tiers against the labels

Script: `2026-12-01-stage5-tier-vs-label-baseline-measure.py`. Population: canonical, non-benchmark
labeled records (1,380 labeled, 317 positive, 104 districts).

| Operating point | Recall | Specificity | False advances |
|---|---|---|---|
| Tier A advances (today's auto point) | 78.9% | 95.1% | 52 |
| Tiers A, B and C advance | 99.4% | 58.1% | 445 |
| Ian's bar | 95% | 99.7% | about 5 allowed |

| Tier | Labeled | Positive | Negative | Share labeled |
|---|---|---|---|---|
| A | 307 | 252 | 55 | 92% |
| B | 440 | 63 | 377 | 81% |
| C | 13 | 0 | 13 | 77% |
| D | 620 | 2 | 618 | 55% |

- **Tier B is the false-keep problem.** 377 of its 440 labeled records are negative. Of those, 253 are
  tagged `news_feed` and 131 `community_calendar`.
- **Tier D is nearly clean on what was labeled** (2 positives in 620), but those labels came from
  attention-sorted review, not a random sample. The live random tier-D audit has 28 of 152 items done
  and can only bound the miss rate at 12%.
- **Workload:** a labeled district has a median of 2 positive documents (mean 3.5). 26 of 90 labeled
  districts have none.
- **The district-yield bar reads 80 of 80**, but every one of those dispatches was screened by a human
  first, so it says nothing about an automatic gate. At record level, 28% of human-approved records
  still produced no accepted fact.

### 4c. Bake-off: model screens against the same labels

Script: `2026-12-01-stage5-classifier-bakeoff-measure.py`. Evaluation set: 875 positive and 1,610
negative canonical records across both cohorts, with six seeded pilot districts held out. One prompt,
frozen before the full run and never revised. Payload: the text the council would read, capped at
60,000 characters, with the URL prepended. Recall and specificity below are on that set.

| Screen | Recall | Specificity | Sent to human | Cost per 1,000 docs |
|---|---|---|---|---|
| Tier A send (baseline, same set) | 71.4% | 91.3% | – | $0 |
| `deepseek/deepseek-v4.1-flash-1017` | 94.6% | 97.9% | – | $0.33 |
| `google/gemini-3.1-flash-lite` | 96.3% | 94.5% | – | $0.79 |
| `anthropic/claude-haiku-5.5` | 92.3% | 96.7% | – | $0.48 |
| `openai/gpt-oss-120b` | 87.5% | 95.5% | – | $0.10 |
| `typesafe/jev-1.14` at 0.5 | 88.3% | 96.5% | – | $0.11 |
| Jev, TypeSafe's 0.3/0.7 band | 91.1% | 97.8% | 4% | $0.11 |
| `liquid/d1.3-ultra`, cross-validated band | 96.7% | 99.7% | 20% | $0.10 |
| DeepSeek + Gemini, human on disagreement | 98.4% | 98.1% | 5.0% | about $1.12 |
| DeepSeek + Haiku, human on disagreement | 96.1% | 98.5% | 4.3% | about $0.81 |
| All four chat models unanimous, human otherwise | 98.7% | 98.6% | 9.4% | about $1.70 |
| Pair with a third model as tiebreak (best) | 94.5% | 97.3% | about 1% | – |

What the numbers say:

- **Nothing certifies 99.7% specificity.** The Liquid band comes closest: 5 false advances in 1,610
  negatives, with recall certified (interval 95.3–97.7%), but it sends a fifth of documents to the
  human and its specificity interval (99.3–99.9%) still straddles the bar.
- **The Liquid decision model is the strongest single scorer measured** (AUC 0.989). Its lowest
  probability decile holds 1,405 documents with a 0.5% positive rate, so it is a candidate cheap first
  pass in front of a chat-model pair. That cascade was not measured.
- **Recall is certified for the best pairs.** DeepSeek + Gemini has a 95% interval of 97.3–99.1%.
- **A third model as tiebreak is worse than a human on the split.** It removes almost all review but
  drops recall below the bar.
- **Repeatability was good.** Of 150 repeat calls per model, verdicts flipped once for DeepSeek, Gemini
  and gpt-oss and never for Haiku, Jev or Liquid. DeepSeek was served by 19 different providers, with no
  provider pinning.
- **Unlabeled tiers C and D look nearly empty.** Gemini read 300 random unlabeled tier-D documents and
  all 23 unlabeled tier-C ones and flagged one (a summer-site schedule). This is one model's read, listed
  in `…-bakeoff-unlabeled-probe.csv` for audit.
- **The labels over-state the difficulty and under-state the unknowns.** Labeled negatives over-represent
  tiers A and B, so specificity is pessimistic for the whole population. Recall is over labeled positives
  only, so it is an upper bound.

**Jev specifically.** Jev 1.14 is called through OpenRouter's Decisions API (alpha) with the existing
key, at $0.042 per million input tokens. It ranks documents well (AUC 0.982) and was the fastest arm
(0.35 s per call). Its probabilities run low between 0.1 and 0.3 (actual positive rate 33–37% against a
predicted 13–25%). Documents up to about 42,000 tokens were served without the long-context header. It
is a credible cheap first-pass scorer, but on this task it adds nothing a cheap chat-model pair lacks.

**The disagreements.** 168 records have at least two models contradicting the label
(`…-bakeoff-disagreements.csv`). The bake-off agent read 26 of them. Its categorisation is a
probabilistic read for Ian to adjudicate; no label was changed.

| Category | Count | Examples |
|---|---|---|
| Genuine model error | 11 | footer "School Hours" mixed with office hours; e-learning days called positive |
| Definition gap | 7 | summer school, pre-K hours, drop-off and pick-up times |
| Payload gap | 5 | labeled from an image, or from a page past the 60,000-character cap |
| Probable label error | 3 | a bell-times table inside a news feed |

### 4d. The reframing this forces

Stage 5 exists to limit Stage 7 spend. The measured numbers no longer support that purpose:

- A council extraction costs about $0.76 per 1,000 documents (measured: $0.643 over 850 documents).
- A two-model screen costs about $0.81–1.12 per 1,000 documents (measured).

Screening a document with two chat models costs about as much as extracting it. Either way the whole
corpus costs hundreds of dollars, not thousands. What is scarce is Ian's time.

So the two errors at gate@5 are not symmetric, and REQ-168's own test separates them:

- **A false keep** is spend-conservative (under a tenth of a cent), observable (it yields no facts, or
  its facts surface at gate@8) and reversible. It qualifies for automatic action today.
- **A false drop** is not observable. A dropped document is never seen again.

The one unmeasured risk in a false keep is quality, not cost: a look-alike document (office hours, a
summer schedule) could yield plausible wrong facts that survive consensus. That needs measuring before
any auto mode (P3).

### 4e. Proposals for Stage 5

- **P1. Restate the gate@5 bars** (Ian's call). Proposed: keep recall at 95% or better, certified from
  the interval. Replace the 99.7% specificity bar with two measured quantities: the share of documents
  sent to the human, and the rate at which false keeps produce accepted wrong facts downstream.
- **P2. Replace per-URL human review with a two-model, cross-family screen, with the human reading only
  disagreements.** This mirrors the Stage 7 council rule (REQ-056). Starting composition to test in the
  Council Lab: DeepSeek V4.1 Flash + Gemini 3.1 Flash Lite. Tier D keeps its automatic reject; adding it
  to the pair cost 0.3 points of recall in the bake-off. This overturns the design note's "no paid AI in
  Stage 5" constraint, so it needs an explicit decision and a requirement change.
- **P3. Measure false-keep harm before any auto mode.** Replay the bake-off's false advances through the
  council in the Council Lab and count how many yield accepted facts that pass the plausibility and
  consensus guards. Falsifier: if more than a handful do, false keeps are not safe to automate and the
  guard belongs in Stage 8.
- **P4. Make each screen verdict a receipt.** Store model id, the provider that served it, prompt
  version, payload hash, verdict, `schedule_kind` and the evidence quote. Pin the provider and set a seed
  where the model accepts one. The logged verdict, not a re-run, is the record (REQ-165).
- **P5. Let the screen produce the facets.** The models already return a `schedule_kind` and an evidence
  quote per document. That is the facet tagging Ian does by hand today, and it accrues on every document.
- **P6. Fix the payload gaps the disagreements exposed**: documents whose schedule is in an image, in a
  footer block, or past the 60,000-character cap. Truncated documents erred at 6–9 in 97.
- **P7. Finish the random tier-D audit** (124 items pending). With zero misses it bounds the miss rate
  below about 2%. Proving below 1% needs 300 with zero misses.
- **P8. Adjudicate the 168 disagreements and write down the definition** for summer school, pre-K hours,
  drop-off and pick-up times, and virtual schools. These are label-semantics calls only Ian can make.

Ramp, per the high-supervision-first posture: run P2 in shadow against Ian's labels on `batch_00058`,
then human-on-disagreement, then ease further only if P3 shows false keeps are harmless.

**Acceptance properties for P2** (each can fail):
1. On a held-out set of at least 25 districts, recall has a 95% interval lower bound of 95% or better.
2. The human reads 10% or fewer of documents.
3. A second run over the same documents changes 1% or fewer of verdicts.
4. Every verdict can be reconstructed from its receipt without calling a model.

## 5. Stages 6–9 — Dispatch, Extract, Aggregate, Incorporate

Measured from the governance DB and production receipts (80 production districts, 850 documents).

| Measure | Value |
|---|---|
| Total production spend | $0.643 |
| Cost per district | median $0.0052, p90 $0.034, max $0.080 |
| Documents escalated to the judge | 45% (the cost model assumes 50%) |
| Judge share of spend | 38% |
| Schools accepted by consensus / by judge / unresolved (latest runs) | 767 / 154 / 493 |
| Unresolved `disagree` rows reported by one voter only | 385 of 395 (97%) |
| Mistral Small calls lost to context-window errors | 26 |
| Districts with at least one accepted fact (latest run) | 76 of 80 |
| gate@8 decisions | 57 approved, 3 sent back |

Findings:

- **The whole document goes out in one call, with no chunking.** Orange's single large table produced 6
  accepted and 118 unresolved schools: one voter's 32,000-token reply was truncated and parsed to zero
  facts, the other was cut at 16,384 tokens.
- **No structured output, seed or provider pinning.** Replies are plain text parsed with salvage regexes.
  The receipt does not record which provider served a call.
- **The judge is blind to the dispute.** It fires per document, re-reads everything, and never sees the
  voters' answers. It cannot fix a school only one voter found.
- **The effective text-council ceiling is 16,384 output tokens**, set by its weakest members, not the
  32,000 clamp (#823).
- **`cost_benchmark` does not exist as a file**, and the Council Lab has been dormant since 2026-07-04.
  Council membership has never been re-benchmarked on clean data, which its own config comment requires.
- **Stage 8 and 9 are in good shape.** Fingerprinted approvals, staleness detection, the benchmark wall
  and read-back verification are all in code.

Proposals:

- **P9. Chunk large documents before the voters** (by page, table or row block) and merge in code. This
  bounds output size by construction and makes the #823 ceiling question moot for most districts.
- **P10. Reconcile one-voter-only schools deterministically, then with a targeted call.** First align
  names against the roster before grouping. Then ask the voter that missed a school for that school only.
  This targets 97% of unresolved facts, which is most of the gate@8 workload.
- **P11. Adopt strict JSON-schema outputs with `require_parameters`, provider pinning and a seed**, and
  record the serving provider in the receipt. Keep the plain-text path as the fallback.
- **P12. Revive the Council Lab and re-benchmark on today's corpus.** It is the precondition for P2, P3
  and any model swap. Candidates with current prices are in section 7. Re-scoping the judge to disputed
  schools only belongs in the same measurement.

## 6. Stages 1–4 — Queue, Discover, Capture, Process

Measured from the governance DB (133 districts through discovery).

| Measure | Value |
|---|---|
| Districts ever queued | 163 of about 17,842 |
| Search results kept by the Stage 2 gate | 11,739 of 12,846 (91%) |
| Schools returning exactly the 10-result cap | 59% |
| Labeled records that are negative | about 64% |
| Positives among search-discovered / page-link-discovered records | 35% / 46% |
| Capture failures | 197 of 5,898 (107 are WAF blocks, in 7 districts) |
| Documents Stage 4 finds unusable | 140 of 5,702 (2.5%) |

Findings:

- **Nothing before Stage 5 tests relevance.** Stage 2's gate checks the domain only. Stage 3 captures
  every candidate with a full render, screenshot and PDF. Stage 4's "usable" means "has text".
- **Search titles and snippets are discarded.** The providers return them; the code keeps only links.
- **Search rank does not predict relevance.** Positives are spread evenly across ranks 1–10, so cutting
  to five results would lose about 47% of positive hits.
- **Stage 4 runs every tool on every document.** Camelot contributes 0.21% of unique clock times by the
  design note's own measurement, but no per-tool timing exists (#890), so nothing is safe to drop yet.
- **Throughput is bound by batch size 12 and a manual gate@1.**

Proposals:

- **P13. Keep the search title and snippet, and test a pre-capture relevance score on the labeled set.**
  If URL, title and snippet separate tier-D-shaped pages, most irrelevant captures never happen. Measure
  first; this is unproven.
- **P14. Raise Stage 1 throughput once gate@5 stops being the bottleneck**: larger batches, then an
  automatic gate@1. This is a policy call, not a code finding.

Smaller items, not numbered: use the approved PDF, handbook and "school hours" query templates on first
runs; record capture and per-tool timing (#890) before pruning Stage 4; test raising the 25-link cap on
page-discovered links, which have the better precision on a small sample (328 labeled).

## 7. Models and gateway

Current council members, all set between June and August 2026:

| Role | Text council | Image council |
|---|---|---|
| Voters | `google/gemini-2.5-flash-lite`, `mistralai/mistral-small-24b-instruct-2501` | `google/gemini-2.5-flash`, `mistralai/mistral-large-2512` |
| Judge | `qwen/qwen3-235b-a22b-2507` | `qwen/qwen3-vl-235b-a22b-instruct` |

Candidates for the Council Lab, from OpenRouter's catalog on 2026-12-01 (price per million tokens, input / output):

| Model | Price | Max output | Notes |
|---|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | $0.02 / $0.20 | 384k | text + image; best single screen in the bake-off |
| `google/gemini-3.1-flash-lite` | $0.25 / $1.50 | 65k | seed supported; best recall in the bake-off |
| `anthropic/claude-haiku-5.5` | $0.10 / $0.50 | 128k | no temperature or seed on its endpoints |
| `openai/gpt-6-luna` | $0.10 / $0.50 | 128k | seed supported; not tested here |
| `qwen/qwen3.8-flash` | $0.15 / $0.47 | 131k | text + image; not tested here |
| `mistralai/mistral-small-2603` | $0.15 / $0.60 | 210k | 262k context, replaces the 32k-context voter |
| `anthropic/claude-sonnet-5.5`, `openai/gpt-6.2-sol` | $2 / $10 | 128k | judge candidates; a judge sees little volume |

Quality on extraction is unmeasured for every row. Per-provider output caps were not checked.

Gateway features worth adopting, all on OpenRouter:

- **Batch API**: `:batch` model variants at about half price with a 24-hour window. Stage 7 is not
  real-time. It cannot be combined with zero-data-retention routing.
- **Strict structured outputs** with `provider.require_parameters`, so only providers that enforce the
  schema are used.
- **Provider pinning, quantization filters and seed**, for reproducibility.
- **Response caching** (`X-OpenRouter-Cache`), which replays an identical request at zero cost.
- **Decision models** (about 20, including Jev), through the alpha Decisions API.
- **Embeddings**, for example `baai/bge-m3` at $0.01 per million tokens.

Discovery: the research found no independent long-tail recall benchmark for small K-12 sites, so the
project's own bake-off remains the best evidence and no provider change is proposed.

Reading: a cheap vision model reading a page is estimated at well under $1 per 1,000 pages, which would
make the tesseract tier optional. That is an estimate; the 22% unique-time yield of `tesseract_raster`
argues for measuring before removing anything.

## 8. The old-workhorse server

Measured on the machine (read-only): i7-7920HQ, 4 cores and 8 threads with AVX2, 16 GB RAM, 916 GB
free, Radeon Pro 560 with 4 GB, macOS 13.7.8, battery at 757 cycles and "Normal". Nothing is installed.

Security state as found: the macOS firewall is off, FileVault is off, SSH accepts password login, the
login account is an admin, and File Sharing, Remote Management and Remote Apple Events are on. System
sleep is set to 1 minute.

Research findings (web, 2026-12-01):

- Ventura appears to be out of security support, and current Ollama requires macOS 14 or newer, which
  this model cannot officially run. Ollama on Intel Macs is CPU-only.
- Ubuntu Server 26.04 LTS is supported to about 2031. The parts reported broken on this model under
  Linux (Touch Bar, Touch ID, suspend) do not matter headless. Those compatibility reports date from
  2022–2024 and were not checked against 26.04.

CPU benchmark: still running when this note was first committed. Its measured numbers will be
appended here as a dated bullet; until then, treat every throughput figure for this machine as unmeasured.

**Benchmark, appended 2026-12-01 (measured on the machine, CPU only, on mains power).** Tools:
onnxruntime 1.23.2 on a standalone CPython 3.11, and the prebuilt llama.cpp `macos-x64` release. Inputs
were synthetic public-domain text. "Days for 750k" is pure compute for 750,000 documents, one at a time.

| Model and document length | Rate | Days for 750k |
|---|---|---|
| `bge-small-en-v1.5` embedding, 512 tokens (its limit) | 7.1 docs/s | 1.2 |
| `nomic-embed-text-v1.5` int8 embedding, 1,000 tokens | 1.06 docs/s | 8.2 |
| `nomic-embed-text-v1.5` int8 embedding, 4,000 tokens | 0.144 docs/s | 60 |
| Gemma 3 1B (Q4), 1,000-token prompt | 152 tokens/s | 57 |
| Gemma 3 1B (Q4), 4,000-token prompt | 141 tokens/s | 246 |
| Gemma 3 4B (Q4), 1,000-token prompt | 46 tokens/s | 186 |
| Gemma 3 4B (Q4), 4,000-token prompt | 44 tokens/s | about 790 |

- The Radeon Pro 560 was not used: the prebuilt llama.cpp release for Intel Macs has no Metal backend. A
  Metal build was not attempted.
- Four threads matched or beat eight, and batching did not help.
- A 4,000-token embedding batch of 8 pushed swap to about 18 GB and was killed.
- Under seven minutes of sustained load, throughput fell about 11% and then held. macOS reported no
  thermal warning.
- The machine went to sleep mid-install (the 1-minute sleep setting), which took SSH down for about
  15 minutes.
- Left on the machine: `~/lct-bench` (4.2 GB of models, a Python environment and logs). Nothing was
  installed system-wide and nothing is listening.

These numbers confirm the assessment below: generative models are impractical on this machine for bulk
work, and only a small truncating embedding model finishes in days.

Assessment: with no custom models (section 3) and hosted screening of the whole corpus costing a few
hundred dollars, this pipeline has no workload that needs the machine. It is not on the path of any
proposal above. If it is put to use for other projects, the setup should be: wipe to Ubuntu Server
26.04, key-only SSH, a non-admin service account, host firewall allowing SSH on the wired interface
only, automatic security updates, any model server bound to localhost and reached over an SSH tunnel,
lid-close and sleep disabled, and the battery inspected or removed.

## 9. Custom-model platforms (decided: no)

Researched at Ian's request and closed by his decision in section 3. For the record:

- **Prime Intellect** sells reinforcement-learning post-training of LLMs against a reward function,
  billed per GPU-hour (H100 at $3.50/hr). It is not aimed at a small classifier on 2,600 labels.
- **Managed fine-tuning** (Together from $4 a job, Fireworks) needs a dedicated endpoint to serve the
  result. OpenAI's fine-tuning is closed to new users. No documented way was found to serve one's own
  fine-tuned weights through OpenRouter.
- **Extraction** should not use a custom model in any case: a model trained on the council's own outputs
  is not independent of the council.

The bake-off's two label-fitted arms are reference points only: a logistic regression on the existing
signals reached 94.8% recall at 68.9% specificity, and embeddings with a trained head did worse.

## 10. Proposed order of work

1. **P8 and P7** — Ian adjudicates the disagreements, writes the definition, and finishes the tier-D
   audit. No code; it sharpens every later measurement.
2. **P12** — revive the Council Lab. Everything model-related depends on it.
3. **P3, then P2 with P4 and P5** — measure false-keep harm, then shadow the two-model screen on
   `batch_00058`.
4. **P9, P10, P11** — the Stage 7 structural fixes, each measured against the ground-truth districts.
5. **P1** — restate the gate@5 bars once P3 has a number.
6. **P13, P6, P14** — upstream relevance, payload gaps, then throughput.

What would change this order: if P3 shows false keeps produce accepted wrong facts, a Stage 8 guard
comes before P2. If the Council Lab shows the current council already matches newer models, model swaps
drop out and only the structural fixes remain.

## 11. Evidence

| File (this directory) | What it is |
|---|---|
| `2026-12-01-stage5-tier-vs-label-baseline-measure.py` | Tiers against labels; read-only, about 2 s |
| `2026-12-01-stage5-classifier-bakeoff-measure.py` | The bake-off; default mode reads the cache and spends nothing (about 2 min); `--spend --budget-usd N` makes paid calls |
| `2026-12-01-stage5-classifier-bakeoff-disagreements.csv` | 168 records where two or more models contradict the label |
| `2026-12-01-stage5-classifier-bakeoff-unlabeled-probe.csv` | The one unlabeled tier-C/D document a model flagged |

The bake-off's response cache is at `data/cache/stage5-bakeoff/` (97 MB, gitignored). Without it the
script reports `NOTHING MEASURED` until re-run with `--spend`.

## Corrections

- **2026-12-01.** An early research pass reported that Jev was not on OpenRouter. That was wrong: Ian
  pointed to `openrouter.ai/typesafe`, and `typesafe/jev-1.13` and `jev-1.14` are listed. They are
  absent from the default model list because their output type is "decisions". Jev was then added to the
  bake-off.
- **2026-12-02 (Ian).** This note treats the 27 curated districts as the accuracy yardstick in three
  places: section 2 ("accuracy against the hand-verified ground truth was not re-measured"), section 5
  (P9–P11 "measured against the ground-truth districts") and P12 (re-benchmarking). That framing is
  obsolete. The verified truth is what has cleared gate@8 and been written to `lct_db` (57 districts,
  160 band rows on 2026-12-02), backed by the frozen approval receipts. Read each of those passages as
  "measured against the gate@8-approved facts". The bake-off's BENCH cohort is unaffected: it is only a
  split of the gate@5 labels by which batch a district first entered through.
