# Stage 5 refactor: from per-record tagging to spot-check review

**Status: PLAN — approved by Ian 2026-12-03.** Design of record for the refactor until each phase
lands; present-state docs (`STAGE5_FILTER_DESIGN.md`, `ACQUISITION_PIPELINE.md`, `METHODOLOGY.md`)
change only as the code does. Corrections are appended and dated, not rewritten in place.
Evidence: `2026-12-01-acquisition-pipeline-audit.md` and the `2026-12-01/02-*-measure.py` scripts in
this folder; `docs/research/fresh_look_20261202/README.md`.

Covers, end to end: blockers, #864 (Stage 3 DOM sidecar), the Council Lab, and the Stage 5 refactor.
Focal requirement: REQ-168 (one human's time), without giving up REQ-165 (auditability) or REQ-166.

## Context

Ian labels every Stage 5 record by hand at gate@5. Measurements on 2026-12-01/02 showed that this is
no longer necessary and where the real risks are:

- Stage 7 costs about $0.76 per 1,000 documents; Stage 5 does not exist to save money.
- Deterministic signals answer "has times" (970/972 positives) but not "bell-schedule times" (best
  fitted classifier 69% specificity at 95% recall).
- A plain yes/no two-model screen: 99.1% recall, 96.7% specificity, 5.2% disagreement. Asking for
  regions/tags made it worse; sending only a model-chosen region to the council loses 26% of facts.
- Wrong pages that reach the council become accepted facts 56% of the time (office-hours and
  other-schedule pages), so a screen is needed and gate@8 needs to see screen provenance.
- Tiers C/D are safe to discard on existing rules (4 both-model flags in 2,163 unlabelled records).
- No HTML/DOM is stored for the 5,193 existing HTML captures: a DOM sidecar is not retroactive.
- `google/gemini-2.5-flash` (image-council voter) has left OpenRouter's catalog and nothing noticed.

Outcome: Ian spot-checks a statistically sized sample and reviews at gate@8; no per-record tagging.

## Decisions already made (Ian, 2026-12-02/03)

1. Screen disagreements are arbitrated by council best practice, the same template Stage 7 uses:
   two cross-family voters, a third-family judge only when they disagree (the measured
   cost-effective shape). No human in that loop.
2. Acceptance is outcome-based (band values reaching `lct_db`), with thresholds ANCHORED IN MEASURED
   DATA, not proposed in advance — see "Thresholds" below.
3. No school-sampling stop rule or feedback loop; oversample; defensibility over efficiency.
4. Hand-tagging is paused; `batch_00058` and the #620 remainder are the first fresh population.
5. Stages 1–4 unchanged apart from #864. Models via OpenRouter only, independently benchmarked.
6. Verified truth = gate@8-approved facts written to `lct_db`.

## Thresholds (anchored in what has been measured; finalised after P0)

What exists today:
- Page level, single cheap model: recall 94.6–96.3%, specificity 94.5–97.9% (the "94–97%" range).
- Page level, two models with a human on disagreement: 99.1% recall / 96.7% specificity. Two models
  with a JUDGE on disagreement is NOT yet measured (first Council Lab job).
- Band level, harm from wrong pages: adding screen false-keeps unreviewed changed 6 of 160 written
  band values (96.3% unchanged; 98.1% counting voter-agreed facts only) — an upper bound.
- Band level, loss from screen rejects: NOT yet measured (P0).
- Reference points: the text council scored 95.2% band accuracy on `batch_00000`; re-extracting
  approved source documents reproduced 91% of approved facts, so some replay noise is the council's
  own and must not be charged to Stage 5.

How the bar is set:
1. P0 measures the NOISE FLOOR: replay the written districts with human labels INTACT. Whatever share
   of band values that reproduces is the ceiling any Stage 5 can reach.
2. The new Stage 5 must be NON-INFERIOR to that floor within a stated margin (the group-aware
   non-inferiority test in `stage5_filter/promotion_gate.py` is the existing tool), and lose no
   district.
3. Planning figures until P0 reports (expected, not promised): screen pair+judge ≥95% recall and
   ≥95% specificity at the lower Wilson bound; ≥95% of band values exact and ≥98% within 5 minutes.
   Ian sets the final numbers with the P0 table in front of him.

## Council rule (applies to Stage 5 screen and Stage 7 extraction)

What the code does today (`stage8_aggregate/aggregate.py:439-469`, `stage7_extract/requests.py`):
- Voters agree cross-family within ±15 min → accepted (`council_agree`).
- Voters disagree and the judge returned a row for that school → the JUDGE'S value is accepted
  outright (`method="judge"`), subject only to the 240–510 plausibility gate. There is NO requirement
  that the judge agree with either voter; no "2 of 3" rule exists.
- Voters disagree and the judge gave nothing → `unresolved`.
- Escalation to another council (7→6, e.g. text → image) fires when a sent representation yields
  ZERO accepted facts and an alternate captured rep exists — not on a failed 2-of-3. A band still
  not done routes 7→3 / 7→2 / 7→1.

Rule for this refactor (Ian, 2026-12-03): **a result stands only on 2-of-3 agreement; anything else
escalates.** A judge that matches neither voter, a judge that returns nothing for that school, and a
judge that errors are the SAME case — no agreement — and all three escalate.
- Stage 7: a judge fact is accepted only when it corroborates a voter within ±15 min on the pair.
  Otherwise the school is `unresolved` with reason `no_two_of_three`, and that is itself an escalation
  trigger (today only a rep with ZERO accepted facts escalates): the record goes to the other council
  via an alternate captured rep (7→6, text ↔ image) when one exists, else up the existing ladder
  (7→3 recapture, 7→2 / 7→1), bounded by the existing depth guard; whatever is still unresolved is
  shown at gate@8 with its reason.
- Stage 5 screen: yes/no, so a judge that ANSWERS necessarily sides with one voter. No answer or an
  unparseable answer = no agreement → the record is HELD and always enters the human spot-check
  queue; it is never silently kept or rejected.
- This amends REQ-056's judge clause. One zero-spend P0 measurement sizes the change before it is
  built: how many existing `judge` facts match neither voter, how many schools have a silent judge,
  how those fared at gate@8, and how many extra 7→6 dispatches the new trigger would create.

## Target design

**5a Coarse filter (exists).** Tiering stays deterministic. Unreviewed tier C and D reject
(today C holds for a label). A seeded sample is spot-checked.

**5c Screening council (new; built before 5b because it needs no new captures).**
- Two cross-family voters answer one yes/no question on exactly the text `best_send` would send; a
  third-family judge decides disagreements. Composition comes from the Council Lab, not from this plan.
- Runner: `process_governance/stage5_screen.py` (same layer as `stage7_run.py`; `stage5_filter` may not
  import the OpenRouter client). Standalone, idempotent, per district, own budget cap, explicit trigger
  (CLI + console endpoint). NOT hung on `ingest_batch` (would hold the batch lock and re-spend on
  re-ingest).
- Storage: new precious table `screen_verdict` in `stage5_filter/models.py`, keyed
  `(rec_key, screen_config_id, prompt_version, send_hash)`, holding each voter's verdict, judge verdict,
  final keep/reject, serving provider, cost, generation ids. Plus a run receipt via
  `common/receipts.py::write_receipt`. **Never written into `label`** — `label` stays human-only.
- Records with no usable text are not screened (a text model cannot judge them): they go to the image
  council and are always spot-checked.

**Release rule.** Extract a pure `release_core(label, out_of_window, tier, below_floor, screen_final,
has_usable_text) -> (decision, reason)` in `stage5_filter/release.py`; `decide()` = `release_core` +
`best_send`/`alternates`. Precedence: human label (a logged override) → human out-of-window hold →
tier C/D reject → tier A/B: screen keep → send; screen reject → reject `screen:reject`; no verdict →
hold `awaiting-screen`. The SQL in `server.py::handoff_candidates` stays (it is a set aggregate) but
joins `screen_verdict` and is pinned to `release_core` by a truth-table parity test. Gate@5 `auto`
selects this rule; `manual` keeps today's behaviour. `common/gate_mode.py` gets its first real reader.

**Spot-check (gate@5 becomes a review queue).** New `stage5_filter/spotcheck.py`, reusing the pure
helpers in `exploration_audit.py` (`select_audit_sample`, `rule_of_three_upper_bound`,
`next_license_state`, `resolve_gate_mode`); the existing module and REQ-120 tests are left alone.
- Strata, snapshotted per `screen_config_id`: voters-agree keep · voters-agree reject · judge-decided ·
  tier C/D discard · no-usable-text.
- Sampling is fixed and deliberately heavy, sized by the rule of three (300 zero-miss ≈ <1% at 95%):
  100% of judge-decided and no-usable-text; fixed fractions of the others until each stratum holds 300
  reviewed records for the current screen config. No automatic easing — reducing a fraction is Ian's
  logged decision. Wilson intervals are reported per stratum.
- A spot-check is a real human `label` row tagged `origin='spotcheck'` (new `_PRECIOUS_ALTERS` column,
  DDL declared twice with `server_default='census'`) so the skewed sample never biases the harness.
- A breach of a stratum's bound demotes gate@5 to manual (REQ-120's existing mechanism — it adds
  supervision, it never removes it).
- Console: reuse the FP/FN lanes, the `/api/exploration-audit` queue pattern and the detail pane in
  `static/app.js`; show the screen verdict beside the record.

**Substitutes for what the human label used to supply** — each measured before it is trusted:
- `band_grain` (only read at `aggregate.py:423`, degenerate school names): derive from Stage 1 band
  rosters or accept `unresolved`; measured by a label-masked replay first.
- Hub-priority / sibling holds (`stage6_dispatch.py:95,130,188,217`): add a deterministic tie-break;
  today all unlabelled records tie.
- `_pages_list` → existing `select_slice` harvest/floor slices; `needs_vision` → `visual_text_gap`
  routing; `out_of_window` → no automatic veto (#241 measured it harmful); stays a human override.
- `stage5_followup.py:65`, `attention.py`, `recompute_attention`: "complete" becomes "no record
  awaiting screen and the spot-check sample reviewed".

**Gate@8 guard.** Screen provenance (voters agreed / judge-decided / human-labelled / not screened) is
written into the handoff's `evidence_by_reckey` at the gate@6 freeze and flows to each school fact via
the existing `handoff_evidence` path (`closing_argument.py:160,293`, hash-qualified lookup at 802). A
fact supported only by judge-decided or unscreened records, or with no `rec_key`, is flagged.

**5b Region tagging (after #864).** Deterministic Python over the sidecar tags feed / calendar /
social / chrome regions; new signal "in-window times outside tagged regions"; page-type suppress
detectors (`lf_news_feed`, `lf_board`, `lf_sports`, `lf_district_homepage`) yield when such times
exist; tags are shown to the reviewer. The council's input is never trimmed. Measurable only on new
captures.

## Workstream B — #864 Stage 3 DOM sidecar

- One read, inside the existing `segmentChrome` evaluate (`capture_discovery.mjs:340`), emitted BEFORE
  `removeSel` runs, so sidecar, `full` and `main` are the same instant (avoids reproducing #863).
  Non-main frames are recorded at the earlier frame-read point with a `phase` tag.
- Content is generic render facts only (#643): per text node `{text, tag path, frame, landmark,
  visible/hidden, font size/weight, y}`; per container `{repeated-sibling count, article/time/
  role=feed, iframe host, link density}`. No policy in Node. Three-valued absence: a failed read
  records "absent", never a substitute.
- Written as `page.dom.json.gz` beside the flat files at capture time; flat files keep being written
  until a Node/Python parity case table passes, then one side is deleted.
- Python: `common/dom_sidecar.py` derives page / main / chrome / hidden-panel views; emergent-link
  anchors come from the sidecar (fixes the scan running after landmarks were removed).
- `categorizeEmbedHost` moves to config-as-data with a Python twin and parity cases.
- `arch-manifest.json` gains the sidecar edge.
- #685 recommendation: hidden text nodes live in the sidecar; the hidden-panel view is a derived rep
  scored at birth; scope = any hidden subtree carrying time strings.
- Step 0: measure sidecar size and evaluate time on a sample against `OP_TIMEOUT_MS`.
- Recommendation: decouple from #642 (a PDF vintage signal) and #622 (receipt renaming); neither
  touches this read. #864's "measure #642 first, ride #622" ordering is Ian's to relax.

## Workstream C — Council Lab

Build from this week's measurement machinery (response cache, cost ledger, budget governor, live
catalog fetch, pilot hold-out, Wilson statistics, calls to production `_call` / parser / consensus),
not from the unbuilt July design.
- Promote `process_governance/council_lab.py` to a package. Task types: `screen`, `extract-text`,
  `extract-image`. Reference set = gate@8-approved facts, fingerprinted. Output = a scorecard receipt
  (accuracy, cost, latency, escalation rate, schema validity, serving provider) + a ledger line.
- Promotion stays a human edit of `common/config/council_configs.json`, now with a required
  `provenance` block naming the lab run and reference fingerprint; `councils.validate()` checks it.
- Liveness: catalog check (injectable fetcher) at gate@6 freeze and Stage 7 start; `classify_error`
  (`stage7_extract/openrouter.py:89`) gains `model_unavailable` (not retried); a dead voter marks the
  council degraded; a dead judge gets its own marker; a frozen handoff naming a dead model is refused
  with a 7→6 re-freeze route. `doctor.py` and a scheduled check report roster staleness (#938).
- Call path gains provider pinning, strict output, seed, and records the serving provider (audit P11).
- First jobs, in order: replace the dead image-council voter · compose the screening council (voters
  and judge) · re-measure the screen's specificity at larger n by CMS/page type · re-benchmark the
  text council. Fix `council_lab.py:57` (#332) and the missing `context=` in replay on the way.
- Budget: see "Spend" below.

## Spend

Two different things, kept separate:

**Development measurement spend — $8 proposed, one-off.** It informs the build; it is not an
operating allowance. It comes out of the $13.74 left from the $25 authorised on 2026-12-01 ($11.26
spent). Every call goes through the lab's cost ledger and budget governor; when the $8 is used, work
stops and Ian reauthorises. Estimated from this week's measured per-document costs:

| Lab job | Estimate |
|---|---|
| Replace the dead image-council voter (image calls cost more) | $1.00 |
| Compose the screening council: voter pairs × judge candidates (mostly cached) | $2.00 |
| Re-measure screen specificity at larger n, by CMS and page type | $1.00 |
| Noise-floor and label-masked acceptance replays (screen + new extractions) | $2.00 |
| Provider pinning / strict output / seed test | $0.50 |
| Text council re-benchmark | $1.50 |

**Operating spend — governed by `common/config/budget.json`, not by the $8.** Existing caps stay
(per district $1, per district total $3, per run $25). The screen adds its own entries, proposed at
$0.25 per district and $5 per run, for Ian's approval in P2b. Expected screen cost is about $1 per
1,000 records (measured), i.e. roughly $0.02–0.03 per district at today's ~21 tier-A/B records per
district — an estimate, to be replaced by the lab's measured figure with providers pinned.

## Execution boundaries on model use

- **Fable (main chat): architect, supervisor, coordinator.** Owns the design, writes each brief,
  reviews every result, and verifies by re-running tests and scripts itself — never by trusting a
  subagent's summary. Does not hand off understanding.
- **Haiku:** mechanical, well-specified work — lookups, grep sweeps, issue drafting, doc
  cross-reference fixes, running a check and reporting its output.
- **Sonnet (default implementer):** scoped PRs with a clear spec and tests, measurement scripts,
  test writing, console changes.
- **Opus:** work where a subtle mistake is expensive — `release_core` + the parity test, the
  `capture_discovery.mjs` sidecar read, the consensus/judge rule change, spend-bearing lab code,
  and independent review of a finished change.
- **Step-up rule:** a result that fails main-chat review (a failing test or lint, an acceptance
  property not met, a re-run that does not reproduce, a brief not followed) gets one corrective
  message to the same agent; if it still fails, the task is re-executed by a fresh agent one tier
  up (Haiku → Sonnet → Opus), and the step-up is noted in the PR.
- **Run without interruption where possible.** Independent workstreams proceed in parallel and
  dependent branches stack; nothing waits on a merge it does not need. Work stops for Ian only at:
  the threshold decision after P0; requirement amendments; any spend beyond what is authorised;
  merging PRs; console stage runs (Ian drives the console); and anything irreversible.
- Each PR: fast gate green, `/code-review --max-findings all`, every verified finding filed as an
  issue, one closing keyword per issue.

## Workstream A — blockers and issues

- No open issue blocks 5a or 5c. #864/#643 block 5b only. #685 needs the design call above.
- Adjacent, to coordinate: #921/#922 (ingest trigger, re-ingest pane), #923 (label orphans — replay
  depends on labels surviving), #917, #675, #1006, #219 (guardrail activation checklist — absorbed).
- Defects to verify and file on approval: retired `gemini-2.5-flash` in the image council; 404 "no
  endpoints" classified transient; `council_degraded` blind to a dead judge; no catalog liveness
  check; `decide()` and its SQL twin disagree on tier-A-no-usable-rep; `label.status='unsure'`
  ignored at dispatch and counted as resolved; `readAnchors` after landmark removal; unanchored
  `x\.com` embed pattern; dead `google\.com\/calendar` alternative; three doc drifts
  (`iframe_srcs`, top-document-only, #863 described as live).

## Workstream E — requirements and docs

- Amend REQ-113 (detectors stay deterministic; the screen is a separate, logged model step), REQ-120
  (audit population = strata), REQ-108 (what gate@5 auto does), REQ-094, REQ-116, REQ-167 (criterion
  names the Council Lab, not `cost_benchmark`), REQ-168. REQ-059 is unchanged (truth stays human).
- Add: the screening council invariant (yes/no only; verdicts never enter `label`); catalog liveness;
  the outcome acceptance bar. Rewrite `STAGE5_FILTER_DESIGN.md:49`.
- Freeze, do not delete, until the end: `frontier`, `tuning_ledger`, `drift`, `promotion_flow`,
  `promotion_pointers` (label-stream tuning). Keep `harness` as the 5a regression gate.
- This note is the plan of record; the epic and one issue per phase track execution on GitHub.

## Sequence (one PR per step, Ian merging)

- **P0** File defects. Step-0 measurements, in parallel, zero or near-zero spend: label-masked replay
  (band_grain, hub ties); the replay NOISE FLOOR with labels intact; band-value loss from screen
  rejects; how many `judge` facts match neither voter and their gate@8 fate; sidecar size/time; what
  share of sends change rep under masked `best_send`. Ian then sets the thresholds.
- **P1** Council Lab minimum + liveness + error classification → image council repaired, screening
  council composed. (Paid; budget above.)
- **P2a** `release_core` extraction + truth-table parity test. No behaviour change.
- **P2b** `screen_verdict` + runner in SHADOW mode (writes verdicts, changes no dispatch) + the
  acceptance replay.
- **P3** Gate@5 auto, spot-check queue, gate@8 provenance. First fresh run: `batch_00058`, Ian driving
  the console and spot-checking.
- **P4** #864 sidecar — parallel with P2/P3.
- **P5** 5b region tagging on new captures.
- **P6** Requirements/doc reconciliation; retire frozen machinery.

## Acceptance properties (each can fail)

1. Label-masked replay of every written district is non-inferior to the measured noise floor at the
   margin Ian sets after P0 (planning figures: ≥95% exact, ≥98% within 5 min), loses no district — AND a hand-checked seeded sample of records the new rule sends
   but the old pipeline did not contains no accepted wrong-page fact. (The replay alone cannot see
   wrong-page facts; reused `school_fact` rows are valid only when `send_hash` matches.)
2. `release_core` and the SQL agree on every row of the truth table.
3. No dispatched record is `awaiting-screen`; no frozen handoff holds evidence with neither a screen
   verdict nor a human label.
4. Inserting a screen verdict leaves the `label` row count unchanged.
5. Every gate@8 fact carries screen provenance; judge-only, unscreened and `rec_key`-less facts are
   flagged.
6. A forced "no endpoints" error yields `model_unavailable`, is not retried, and marks the council;
   a handoff naming a model absent from the catalog is refused.
7. Each reject stratum reaches the rule-of-three sample; the sample is identical across two runs
   with the same seed.
8. Sidecar `full` text equals the persisted late read on every sampled capture; `main` ⊆ `full`.
9. Flat-file and derived views agree on the parity table before either is deleted.
10. On `batch_00058`, Ian reviews under a quarter of its 252 records (estimate: ~40) and no district
    needs a hand-edit.

## Verification

- Baseline stays green at every step: `lint-imports` (5 kept / 0 broken), `pytest -q -m "not
  integration"`, `pytest -q -m govdb`, `npm test` in `infrastructure/scraper`.
- New precious column verified against a THROWAWAY governance DB (PR #641 invariant).
- Replay and spot-check measurements are rerunnable scripts in
  `docs/technical-notes/production-quality-control-research/`, importing production functions, each
  with a `NOTHING MEASURED` verdict.
- Console work is Playwright-verified against real records on :8015.

## Accepted at approval (2026-12-03), with what remains open

- Relax #864's "#642 first, ride #622" ordering.
- #685: store hidden text in the sidecar, score the derived view, scope beyond tabs.
- Keep REQ-120 demotion-to-manual on breach; no automatic easing of sampling.
- Final thresholds, set after P0.
- The 2-of-3-or-escalate rule is decided; P0 sizes its effect before it is built.
- Development measurement budget: $8 (one-off; see "Spend"). Screen operating caps set in P2b.

---

## P0 results (2026-12-03; all three scripts re-run by the supervisor, outputs reproduced)

Scripts, all read-only and zero-spend, in this folder: `2026-12-03-stage5-replay-floor-measure.py`,
`2026-12-03-judge-two-of-three-measure.py`, `2026-12-03-dom-sidecar-probe-measure.mjs` (cache-only by
default; `--fetch` reloads pages).

### Replay floor (160 written bands, 57 districts)

| Replay | Exact vs written | Bands missing |
|---|---|---|
| Stored `school_fact` rows | 160/160 (1.000 [.977, 1]) | 0 |
| Consensus re-run, dispatch-time labels | 143/160 (.894 [.836, .933]) | 9 |
| Consensus re-run, Stage-1 roster off (diagnostic) | 154/160 (.963) | 2 |
| Consensus re-run, labels masked | 142/160 (.887) | 10 |
| Stored facts, screen-rejected records dropped (56 districts, 157 bands) | 154/157 (.981 [.945, .994]) | 2 |

- The 17 consensus-re-run misses are not Stage 5's: 13 are today's roster-based school matching
  applied to old receipts, 3 are overrides that no longer re-attach because `norm_school` changed,
  1 other. **Consequence: "written values" is the wrong comparator for a re-run; the acceptance replay
  must be PAIRED — new Stage 5 vs the same replay without it, same code, same day.**
- Masking labels costs 1 band (0509000 elementary, `band_referent` → `degenerate_school_name`). The
  degenerate-name stand-in catches 0 of 3 hub-by-band reps, so it is not a substitute.
- Screen rejects cost 3 bands in 2 districts under every policy (both-reject only; plus
  disagreements; either model alone); no district is lost. All 7 rejected/disputed records carry a
  human target label, i.e. they are screen false rejects.
- Without hub labels, 41 of 131 districts have no hub winner and 416 held sends are released
  (573 sends → 870 under today's rule with labels removed). The hub tie-break is required work,
  not optional.
- `best_send` with facets removed changes the pick on 5 of 530 records (all `needs_vision`); today's
  pick already differs from what was sent on 50, so stored facts are reusable for ~90% of records.
- Not measured without spend: council re-extraction noise, wrong-page facts from newly sent records,
  the judge's verdict on the 4 disagreements.

### Judge 2-of-3 (production receipts, 80 districts, 552 reps)

- 190 judge-accepted groups: 151 match a voter, **20 match neither**, 19 unclassifiable. 10 of the 20
  are in written receipts; none was touched at gate@8; demoting them changes **0 of 160** band values.
- **The silent judge is the larger effect:** 425 judge-eligible groups got no judge row; in 389 the
  judge returned rows but none keyed to that school's normalised name (the judge renamed the school;
  only `jgroups[jkey][0]` is read). Fix the keying BEFORE silence becomes an escalation trigger, or the
  rule escalates on a naming artefact.
- New escalations: up to 80 records (all have an alternate rep; 76 text→text), about $0.09. Upper bound.

### DOM sidecar probe (48 live pages loaded of 50; 2 Cloudflare challenges, not retried)

- Cost: cold read median 67 ms, p90 279 ms, max 1.8 s (4% of `OP_TIMEOUT_MS`); gzip median 6.5 KB,
  max 59 KB; est. 34–51 MB for a 5,193-capture corpus. Not a constraint.
- Fidelity: visible-node text equals `innerText` on 41/48 pages only after ignoring case and
  whitespace. Causes: CSS `text-transform`, inline text split across nodes, `<select>` options.
  **Acceptance property 8 as written (sidecar `full` equals the late read) is not achievable by
  reconstruction — store the `innerText` strings in the sidecar alongside the nodes.**
- Hidden clock times: 177 on 5 pages; 56 behind plain `display:none`, not `role=tabpanel` (Cedar
  Rapids reproduces production's 54 of 110). Supports the #685 scope "any hidden subtree with times".
- Region signal: a bare repeated-sibling container is on nearly every page (useless alone);
  `<time>` / article lists / calendar-social iframes never appear on positives but flag ≤30% of
  feed pages. 47% of clock times sit outside every landmark. 5b will be high-precision, low-recall —
  it confirms "tag, never trim" and that the screen, not 5b, carries the load.

### Threshold recommendation (Ian's decision)

1. Acceptance replay is paired (see above). Bar: ≥97% of bands unchanged against the paired
   baseline, Wilson lower bound ≥93%, and no district losing all bands. Measured today: 98.1% [94.5, 99.4].
2. Screen (pair + judge), on labelled records: recall ≥97% and specificity ≥95% at the point estimate,
   lower Wilson bounds ≥95% / ≥93%. Measured for the pair with a human on disagreements: 99.1% / 96.7%.
3. Every band changed or lost by a screen reject is listed at gate@8 with the rejected record, so the
   loss is visible rather than silent.

### Correction (2026-12-03, Ian): what the acceptance replay measures from

The 98.1% band figure above is measured from the 254 records that supplied facts to written bands —
records a human tagged as targets. It sees only loss from screen rejects, never pages the new rule
would newly admit. It is a one-sided planning figure, not the acceptance measure.

**The acceptance replay starts from the full Stage 4 output** for the written districts, labels hidden:
tiers → screen → hub tie-break decide the send set; stored facts are reused where `send_hash` matches,
newly sent records get a fresh extraction (paid, inside the $8).

- **Primary measure (Ian): how many districts end with every band they serve complete** — whether or
  not the supporting representations are the ones a human tagged.
- Secondary: band values against the paired baseline (same code, same day), counting both bands lost
  and bands changed by newly admitted pages; plus the hand-checked seeded sample of newly sent records
  that produced accepted facts.
- The band bar stays OPEN until this replay runs in P2b; 97% is a planning figure. The screen bar
  (item 2 above) can be set now — it was measured on kept and rejected records alike.

### Decision (2026-12-03, Ian): the screening council holds disagreements for a human

Supersedes "Decisions already made" item 1 and the Stage 5 clause of "Council rule" for the SCREEN
only (Stage 7 extraction keeps 2-of-3-or-escalate). Measured by the Council Lab on a held-out set of
1,274 human-labelled tier A/B records (74 districts), receipt
`council_lab_screen.20261204T045524Z.py-6b57cd0c.json`:

| Rule on voter disagreement (deepseek-v4.1-flash + gemini-3.1-flash-lite) | Recall | Specificity | To a human |
|---|---|---|---|
| Third-family judge decides | .940 [.917, .957] | .956 [.938, .968] | 0.3% |
| Either voter's yes keeps | .982 [.967, .990] | .914 [.891, .932] | 0.9% |
| Disagreement held for a human | .982 [.967, .990] | .970 [.954, .980] | 6.6% |

- **Rule:** both voters yes → keep; both no → reject; disagreement or an unparseable answer → HOLD for
  the human spot-check queue. No judge in the screen. Reasoning (Ian): Stage 5 exists to raise Stage 7's
  yield, and holding one resource rarely blocks a band at Stage 8, so the conservative rule costs little.
- The spot-check stratum "judge-decided" becomes "voters disagreed" (100% reviewed); the others stand.
- Composition to promote (human edit, with provenance): voters `deepseek/deepseek-v4.1-flash` (provider
  pinned) and `google/gemini-3.1-flash-lite`. gemini-3.1-flash-lite must be in the pair: without it
  25–37 of 553 real schedules are rejected.
- Screen bar met at the point estimate and the lower bounds (recall ≥97%/≥95%, specificity ≥95%/≥93%).
- Image-council voter: NOT decided — Ian asked for a wider test (first run: 4 candidates, one fixed
  voter and judge; every council scored below its best single reader).
- Production OpenRouter calls stop sending `HTTP-Referer` / `X-Title` (Ian).

### Requirement (2026-12-04, Ian): Stage 5 identifies topology

Stage 5 must identify how a district publishes its schedules, deterministically and without a human
label, so that dispatch (Stage 6) and council choice (Stage 7) can differ by it. At minimum it
separates **district hubs**, **sets of school-level pages** and **handbooks**; these may warrant
different councils. Basis: Ian's hands-on review experience at gate@5.

What prompted it (`2026-12-04-unresolved-group-band-cost-measure.py`, 80 production districts):
- 46 of the 79 district-bands that are not complete hold no unresolved council group.
- Accepting every unresolved group at a single voter's time (an upper bound) completes 11 bands and
  moves districts with every served band complete from 36 to 40. Name matching is therefore lower
  priority than dispatch construction.

What the follow-up measured (`2026-12-04-dispatch-page-scope-measure.py`, corrected after review,
#1247-#1253). Of the 79 not-complete bands:
- 38 have an unsent tier-A/B record naming one of the band's schools. Classed by strongest reason,
  19 are behind a Stage 6 hold and 16 are sendable and never dispatched; with the order flipped it
  is 7 and 28. Only 9 of the 19 sit behind a record that was itself dispatched.
- 37 have no unsent candidate (23 only human-rejected, 14 none). This is NOT a discovery or capture
  gap: 33 of the 37 already had a record sent that names a school of the band, and 10 hold
  unresolved groups. For most of them evidence reached the council and did not become a fact.
- Hub-priority's "the hub covers every band" presumption was tested in 29 districts (winner sent)
  and failed in 6.
- Unresolved rate by schools a representation returns (latest run, per-voter maximum): 16.2% for
  one school, 40.8% for two or more.

What exists today:
- Page level, single cheap model: recall 94.6–96.3%, specificity 94.5–97.9% (the "94–97%" range).
- Page level, two models with a human on disagreement: 99.1% recall / 96.7% specificity. Two models
  with a JUDGE on disagreement is NOT yet measured (first Council Lab job).
- Band level, harm from wrong pages: adding screen false-keeps unreviewed changed 6 of 160 written
  band values (96.3% unchanged; 98.1% counting voter-agreed facts only) — an upper bound.
- Band level, loss from screen rejects: NOT yet measured (P0).
- Reference points: the text council scored 95.2% band accuracy on `batch_00000`; re-extracting
  approved source documents reproduced 91% of approved facts, so some replay noise is the council's
  own and must not be charged to Stage 5.

How the bar is set:
1. P0 measures the NOISE FLOOR: replay the written districts with human labels INTACT. Whatever share
   of band values that reproduces is the ceiling any Stage 5 can reach.
2. The new Stage 5 must be NON-INFERIOR to that floor within a stated margin (the group-aware
   non-inferiority test in `stage5_filter/promotion_gate.py` is the existing tool), and lose no
   district.
3. Planning figures until P0 reports (expected, not promised): screen pair+judge ≥95% recall and
   ≥95% specificity at the lower Wilson bound; ≥95% of band values exact and ≥98% within 5 minutes.
   Ian sets the final numbers with the P0 table in front of him.

## Council rule (applies to Stage 5 screen and Stage 7 extraction)

What the code does today (`stage8_aggregate/aggregate.py:439-469`, `stage7_extract/requests.py`):
- Voters agree cross-family within ±15 min → accepted (`council_agree`).
- Voters disagree and the judge returned a row for that school → the JUDGE'S value is accepted
  outright (`method="judge"`), subject only to the 240–510 plausibility gate. There is NO requirement
  that the judge agree with either voter; no "2 of 3" rule exists.
- Voters disagree and the judge gave nothing → `unresolved`.
- Escalation to another council (7→6, e.g. text → image) fires when a sent representation yields
  ZERO accepted facts and an alternate captured rep exists — not on a failed 2-of-3. A band still
  not done routes 7→3 / 7→2 / 7→1.

Rule for this refactor (Ian, 2026-12-03): **a result stands only on 2-of-3 agreement; anything else
escalates.** A judge that matches neither voter, a judge that returns nothing for that school, and a
judge that errors are the SAME case — no agreement — and all three escalate.
- Stage 7: a judge fact is accepted only when it corroborates a voter within ±15 min on the pair.
  Otherwise the school is `unresolved` with reason `no_two_of_three`, and that is itself an escalation
  trigger (today only a rep with ZERO accepted facts escalates): the record goes to the other council
  via an alternate captured rep (7→6, text ↔ image) when one exists, else up the existing ladder
  (7→3 recapture, 7→2 / 7→1), bounded by the existing depth guard; whatever is still unresolved is
  shown at gate@8 with its reason.
- Stage 5 screen: yes/no, so a judge that ANSWERS necessarily sides with one voter. No answer or an
  unparseable answer = no agreement → the record is HELD and always enters the human spot-check
  queue; it is never silently kept or rejected.
- This amends REQ-056's judge clause. One zero-spend P0 measurement sizes the change before it is
  built: how many existing `judge` facts match neither voter, how many schools have a silent judge,
  how those fared at gate@8, and how many extra 7→6 dispatches the new trigger would create.

## Target design

**5a Coarse filter (exists).** Tiering stays deterministic. Unreviewed tier C and D reject
(today C holds for a label). A seeded sample is spot-checked.

**5c Screening council (new; built before 5b because it needs no new captures).**
- Two cross-family voters answer one yes/no question on exactly the text `best_send` would send; a
  third-family judge decides disagreements. Composition comes from the Council Lab, not from this plan.
- Runner: `process_governance/stage5_screen.py` (same layer as `stage7_run.py`; `stage5_filter` may not
  import the OpenRouter client). Standalone, idempotent, per district, own budget cap, explicit trigger
  (CLI + console endpoint). NOT hung on `ingest_batch` (would hold the batch lock and re-spend on
  re-ingest).
- Storage: new precious table `screen_verdict` in `stage5_filter/models.py`, keyed
  `(rec_key, screen_config_id, prompt_version, send_hash)`, holding each voter's verdict, judge verdict,
  final keep/reject, serving provider, cost, generation ids. Plus a run receipt via
  `common/receipts.py::write_receipt`. **Never written into `label`** — `label` stays human-only.
- Records with no usable text are not screened (a text model cannot judge them): they go to the image
  council and are always spot-checked.

**Release rule.** Extract a pure `release_core(label, out_of_window, tier, below_floor, screen_final,
has_usable_text) -> (decision, reason)` in `stage5_filter/release.py`; `decide()` = `release_core` +
`best_send`/`alternates`. Precedence: human label (a logged override) → human out-of-window hold →
tier C/D reject → tier A/B: screen keep → send; screen reject → reject `screen:reject`; no verdict →
hold `awaiting-screen`. The SQL in `server.py::handoff_candidates` stays (it is a set aggregate) but
joins `screen_verdict` and is pinned to `release_core` by a truth-table parity test. Gate@5 `auto`
selects this rule; `manual` keeps today's behaviour. `common/gate_mode.py` gets its first real reader.

**Spot-check (gate@5 becomes a review queue).** New `stage5_filter/spotcheck.py`, reusing the pure
helpers in `exploration_audit.py` (`select_audit_sample`, `rule_of_three_upper_bound`,
`next_license_state`, `resolve_gate_mode`); the existing module and REQ-120 tests are left alone.
- Strata, snapshotted per `screen_config_id`: voters-agree keep · voters-agree reject · judge-decided ·
  tier C/D discard · no-usable-text.
- Sampling is fixed and deliberately heavy, sized by the rule of three (300 zero-miss ≈ <1% at 95%):
  100% of judge-decided and no-usable-text; fixed fractions of the others until each stratum holds 300
  reviewed records for the current screen config. No automatic easing — reducing a fraction is Ian's
  logged decision. Wilson intervals are reported per stratum.
- A spot-check is a real human `label` row tagged `origin='spotcheck'` (new `_PRECIOUS_ALTERS` column,
  DDL declared twice with `server_default='census'`) so the skewed sample never biases the harness.
- A breach of a stratum's bound demotes gate@5 to manual (REQ-120's existing mechanism — it adds
  supervision, it never removes it).
- Console: reuse the FP/FN lanes, the `/api/exploration-audit` queue pattern and the detail pane in
  `static/app.js`; show the screen verdict beside the record.

**Substitutes for what the human label used to supply** — each measured before it is trusted:
- `band_grain` (only read at `aggregate.py:423`, degenerate school names): derive from Stage 1 band
  rosters or accept `unresolved`; measured by a label-masked replay first.
- Hub-priority / sibling holds (`stage6_dispatch.py:95,130,188,217`): add a deterministic tie-break;
  today all unlabelled records tie.
- `_pages_list` → existing `select_slice` harvest/floor slices; `needs_vision` → `visual_text_gap`
  routing; `out_of_window` → no automatic veto (#241 measured it harmful); stays a human override.
- `stage5_followup.py:65`, `attention.py`, `recompute_attention`: "complete" becomes "no record
  awaiting screen and the spot-check sample reviewed".

**Gate@8 guard.** Screen provenance (voters agreed / judge-decided / human-labelled / not screened) is
written into the handoff's `evidence_by_reckey` at the gate@6 freeze and flows to each school fact via
the existing `handoff_evidence` path (`closing_argument.py:160,293`, hash-qualified lookup at 802). A
fact supported only by judge-decided or unscreened records, or with no `rec_key`, is flagged.

**5b Region tagging (after #864).** Deterministic Python over the sidecar tags feed / calendar /
social / chrome regions; new signal "in-window times outside tagged regions"; page-type suppress
detectors (`lf_news_feed`, `lf_board`, `lf_sports`, `lf_district_homepage`) yield when such times
exist; tags are shown to the reviewer. The council's input is never trimmed. Measurable only on new
captures.

## Workstream B — #864 Stage 3 DOM sidecar

- One read, inside the existing `segmentChrome` evaluate (`capture_discovery.mjs:340`), emitted BEFORE
  `removeSel` runs, so sidecar, `full` and `main` are the same instant (avoids reproducing #863).
  Non-main frames are recorded at the earlier frame-read point with a `phase` tag.
- Content is generic render facts only (#643): per text node `{text, tag path, frame, landmark,
  visible/hidden, font size/weight, y}`; per container `{repeated-sibling count, article/time/
  role=feed, iframe host, link density}`. No policy in Node. Three-valued absence: a failed read
  records "absent", never a substitute.
- Written as `page.dom.json.gz` beside the flat files at capture time; flat files keep being written
  until a Node/Python parity case table passes, then one side is deleted.
- Python: `common/dom_sidecar.py` derives page / main / chrome / hidden-panel views; emergent-link
  anchors come from the sidecar (fixes the scan running after landmarks were removed).
- `categorizeEmbedHost` moves to config-as-data with a Python twin and parity cases.
- `arch-manifest.json` gains the sidecar edge.
- #685 recommendation: hidden text nodes live in the sidecar; the hidden-panel view is a derived rep
  scored at birth; scope = any hidden subtree carrying time strings.
- Step 0: measure sidecar size and evaluate time on a sample against `OP_TIMEOUT_MS`.
- Recommendation: decouple from #642 (a PDF vintage signal) and #622 (receipt renaming); neither
  touches this read. #864's "measure #642 first, ride #622" ordering is Ian's to relax.

## Workstream C — Council Lab

Build from this week's measurement machinery (response cache, cost ledger, budget governor, live
catalog fetch, pilot hold-out, Wilson statistics, calls to production `_call` / parser / consensus),
not from the unbuilt July design.
- Promote `process_governance/council_lab.py` to a package. Task types: `screen`, `extract-text`,
  `extract-image`. Reference set = gate@8-approved facts, fingerprinted. Output = a scorecard receipt
  (accuracy, cost, latency, escalation rate, schema validity, serving provider) + a ledger line.
- Promotion stays a human edit of `common/config/council_configs.json`, now with a required
  `provenance` block naming the lab run and reference fingerprint; `councils.validate()` checks it.
- Liveness: catalog check (injectable fetcher) at gate@6 freeze and Stage 7 start; `classify_error`
  (`stage7_extract/openrouter.py:89`) gains `model_unavailable` (not retried); a dead voter marks the
  council degraded; a dead judge gets its own marker; a frozen handoff naming a dead model is refused
  with a 7→6 re-freeze route. `doctor.py` and a scheduled check report roster staleness (#938).
- Call path gains provider pinning, strict output, seed, and records the serving provider (audit P11).
- First jobs, in order: replace the dead image-council voter · compose the screening council (voters
  and judge) · re-measure the screen's specificity at larger n by CMS/page type · re-benchmark the
  text council. Fix `council_lab.py:57` (#332) and the missing `context=` in replay on the way.
- Budget: see "Spend" below.

## Spend

Two different things, kept separate:

**Development measurement spend — $8 proposed, one-off.** It informs the build; it is not an
operating allowance. It comes out of the $13.74 left from the $25 authorised on 2026-12-01 ($11.26
spent). Every call goes through the lab's cost ledger and budget governor; when the $8 is used, work
stops and Ian reauthorises. Estimated from this week's measured per-document costs:

| Lab job | Estimate |
|---|---|
| Replace the dead image-council voter (image calls cost more) | $1.00 |
| Compose the screening council: voter pairs × judge candidates (mostly cached) | $2.00 |
| Re-measure screen specificity at larger n, by CMS and page type | $1.00 |
| Noise-floor and label-masked acceptance replays (screen + new extractions) | $2.00 |
| Provider pinning / strict output / seed test | $0.50 |
| Text council re-benchmark | $1.50 |

**Operating spend — governed by `common/config/budget.json`, not by the $8.** Existing caps stay
(per district $1, per district total $3, per run $25). The screen adds its own entries, proposed at
$0.25 per district and $5 per run, for Ian's approval in P2b. Expected screen cost is about $1 per
1,000 records (measured), i.e. roughly $0.02–0.03 per district at today's ~21 tier-A/B records per
district — an estimate, to be replaced by the lab's measured figure with providers pinned.

## Execution boundaries on model use

- **Fable (main chat): architect, supervisor, coordinator.** Owns the design, writes each brief,
  reviews every result, and verifies by re-running tests and scripts itself — never by trusting a
  subagent's summary. Does not hand off understanding.
- **Haiku:** mechanical, well-specified work — lookups, grep sweeps, issue drafting, doc
  cross-reference fixes, running a check and reporting its output.
- **Sonnet (default implementer):** scoped PRs with a clear spec and tests, measurement scripts,
  test writing, console changes.
- **Opus:** work where a subtle mistake is expensive — `release_core` + the parity test, the
  `capture_discovery.mjs` sidecar read, the consensus/judge rule change, spend-bearing lab code,
  and independent review of a finished change.
- **Step-up rule:** a result that fails main-chat review (a failing test or lint, an acceptance
  property not met, a re-run that does not reproduce, a brief not followed) gets one corrective
  message to the same agent; if it still fails, the task is re-executed by a fresh agent one tier
  up (Haiku → Sonnet → Opus), and the step-up is noted in the PR.
- **Run without interruption where possible.** Independent workstreams proceed in parallel and
  dependent branches stack; nothing waits on a merge it does not need. Work stops for Ian only at:
  the threshold decision after P0; requirement amendments; any spend beyond what is authorised;
  merging PRs; console stage runs (Ian drives the console); and anything irreversible.
- Each PR: fast gate green, `/code-review --max-findings all`, every verified finding filed as an
  issue, one closing keyword per issue.

## Workstream A — blockers and issues

- No open issue blocks 5a or 5c. #864/#643 block 5b only. #685 needs the design call above.
- Adjacent, to coordinate: #921/#922 (ingest trigger, re-ingest pane), #923 (label orphans — replay
  depends on labels surviving), #917, #675, #1006, #219 (guardrail activation checklist — absorbed).
- Defects to verify and file on approval: retired `gemini-2.5-flash` in the image council; 404 "no
  endpoints" classified transient; `council_degraded` blind to a dead judge; no catalog liveness
  check; `decide()` and its SQL twin disagree on tier-A-no-usable-rep; `label.status='unsure'`
  ignored at dispatch and counted as resolved; `readAnchors` after landmark removal; unanchored
  `x\.com` embed pattern; dead `google\.com\/calendar` alternative; three doc drifts
  (`iframe_srcs`, top-document-only, #863 described as live).

## Workstream E — requirements and docs

- Amend REQ-113 (detectors stay deterministic; the screen is a separate, logged model step), REQ-120
  (audit population = strata), REQ-108 (what gate@5 auto does), REQ-094, REQ-116, REQ-167 (criterion
  names the Council Lab, not `cost_benchmark`), REQ-168. REQ-059 is unchanged (truth stays human).
- Add: the screening council invariant (yes/no only; verdicts never enter `label`); catalog liveness;
  the outcome acceptance bar. Rewrite `STAGE5_FILTER_DESIGN.md:49`.
- Freeze, do not delete, until the end: `frontier`, `tuning_ledger`, `drift`, `promotion_flow`,
  `promotion_pointers` (label-stream tuning). Keep `harness` as the 5a regression gate.
- This note is the plan of record; the epic and one issue per phase track execution on GitHub.

## Sequence (one PR per step, Ian merging)

- **P0** File defects. Step-0 measurements, in parallel, zero or near-zero spend: label-masked replay
  (band_grain, hub ties); the replay NOISE FLOOR with labels intact; band-value loss from screen
  rejects; how many `judge` facts match neither voter and their gate@8 fate; sidecar size/time; what
  share of sends change rep under masked `best_send`. Ian then sets the thresholds.
- **P1** Council Lab minimum + liveness + error classification → image council repaired, screening
  council composed. (Paid; budget above.)
- **P2a** `release_core` extraction + truth-table parity test. No behaviour change.
- **P2b** `screen_verdict` + runner in SHADOW mode (writes verdicts, changes no dispatch) + the
  acceptance replay.
- **P3** Gate@5 auto, spot-check queue, gate@8 provenance. First fresh run: `batch_00058`, Ian driving
  the console and spot-checking.
- **P4** #864 sidecar — parallel with P2/P3.
- **P5** 5b region tagging on new captures.
- **P6** Requirements/doc reconciliation; retire frozen machinery.

## Acceptance properties (each can fail)

1. Label-masked replay of every written district is non-inferior to the measured noise floor at the
   margin Ian sets after P0 (planning figures: ≥95% exact, ≥98% within 5 min), loses no district — AND a hand-checked seeded sample of records the new rule sends
   but the old pipeline did not contains no accepted wrong-page fact. (The replay alone cannot see
   wrong-page facts; reused `school_fact` rows are valid only when `send_hash` matches.)
2. `release_core` and the SQL agree on every row of the truth table.
3. No dispatched record is `awaiting-screen`; no frozen handoff holds evidence with neither a screen
   verdict nor a human label.
4. Inserting a screen verdict leaves the `label` row count unchanged.
5. Every gate@8 fact carries screen provenance; judge-only, unscreened and `rec_key`-less facts are
   flagged.
6. A forced "no endpoints" error yields `model_unavailable`, is not retried, and marks the council;
   a handoff naming a model absent from the catalog is refused.
7. Each reject stratum reaches the rule-of-three sample; the sample is identical across two runs
   with the same seed.
8. Sidecar `full` text equals the persisted late read on every sampled capture; `main` ⊆ `full`.
9. Flat-file and derived views agree on the parity table before either is deleted.
10. On `batch_00058`, Ian reviews under a quarter of its 252 records (estimate: ~40) and no district
    needs a hand-edit.

## Verification

- Baseline stays green at every step: `lint-imports` (5 kept / 0 broken), `pytest -q -m "not
  integration"`, `pytest -q -m govdb`, `npm test` in `infrastructure/scraper`.
- New precious column verified against a THROWAWAY governance DB (PR #641 invariant).
- Replay and spot-check measurements are rerunnable scripts in
  `docs/technical-notes/production-quality-control-research/`, importing production functions, each
  with a `NOTHING MEASURED` verdict.
- Console work is Playwright-verified against real records on :8015.

## Accepted at approval (2026-12-03), with what remains open

- Relax #864's "#642 first, ride #622" ordering.
- #685: store hidden text in the sidecar, score the derived view, scope beyond tabs.
- Keep REQ-120 demotion-to-manual on breach; no automatic easing of sampling.
- Final thresholds, set after P0.
- The 2-of-3-or-escalate rule is decided; P0 sizes its effect before it is built.
- Development measurement budget: $8 (one-off; see "Spend"). Screen operating caps set in P2b.

---

## P0 results (2026-12-03; all three scripts re-run by the supervisor, outputs reproduced)

Scripts, all read-only and zero-spend, in this folder: `2026-12-03-stage5-replay-floor-measure.py`,
`2026-12-03-judge-two-of-three-measure.py`, `2026-12-03-dom-sidecar-probe-measure.mjs` (cache-only by
default; `--fetch` reloads pages).

### Replay floor (160 written bands, 57 districts)

| Replay | Exact vs written | Bands missing |
|---|---|---|
| Stored `school_fact` rows | 160/160 (1.000 [.977, 1]) | 0 |
| Consensus re-run, dispatch-time labels | 143/160 (.894 [.836, .933]) | 9 |
| Consensus re-run, Stage-1 roster off (diagnostic) | 154/160 (.963) | 2 |
| Consensus re-run, labels masked | 142/160 (.887) | 10 |
| Stored facts, screen-rejected records dropped (56 districts, 157 bands) | 154/157 (.981 [.945, .994]) | 2 |

- The 17 consensus-re-run misses are not Stage 5's: 13 are today's roster-based school matching
  applied to old receipts, 3 are overrides that no longer re-attach because `norm_school` changed,
  1 other. **Consequence: "written values" is the wrong comparator for a re-run; the acceptance replay
  must be PAIRED — new Stage 5 vs the same replay without it, same code, same day.**
- Masking labels costs 1 band (0509000 elementary, `band_referent` → `degenerate_school_name`). The
  degenerate-name stand-in catches 0 of 3 hub-by-band reps, so it is not a substitute.
- Screen rejects cost 3 bands in 2 districts under every policy (both-reject only; plus
  disagreements; either model alone); no district is lost. All 7 rejected/disputed records carry a
  human target label, i.e. they are screen false rejects.
- Without hub labels, 41 of 131 districts have no hub winner and 416 held sends are released
  (573 sends → 870 under today's rule with labels removed). The hub tie-break is required work,
  not optional.
- `best_send` with facets removed changes the pick on 5 of 530 records (all `needs_vision`); today's
  pick already differs from what was sent on 50, so stored facts are reusable for ~90% of records.
- Not measured without spend: council re-extraction noise, wrong-page facts from newly sent records,
  the judge's verdict on the 4 disagreements.

### Judge 2-of-3 (production receipts, 80 districts, 552 reps)

- 190 judge-accepted groups: 151 match a voter, **20 match neither**, 19 unclassifiable. 10 of the 20
  are in written receipts; none was touched at gate@8; demoting them changes **0 of 160** band values.
- **The silent judge is the larger effect:** 425 judge-eligible groups got no judge row; in 389 the
  judge returned rows but none keyed to that school's normalised name (the judge renamed the school;
  only `jgroups[jkey][0]` is read). Fix the keying BEFORE silence becomes an escalation trigger, or the
  rule escalates on a naming artefact.
- New escalations: up to 80 records (all have an alternate rep; 76 text→text), about $0.09. Upper bound.

### DOM sidecar probe (48 live pages loaded of 50; 2 Cloudflare challenges, not retried)

- Cost: cold read median 67 ms, p90 279 ms, max 1.8 s (4% of `OP_TIMEOUT_MS`); gzip median 6.5 KB,
  max 59 KB; est. 34–51 MB for a 5,193-capture corpus. Not a constraint.
- Fidelity: visible-node text equals `innerText` on 41/48 pages only after ignoring case and
  whitespace. Causes: CSS `text-transform`, inline text split across nodes, `<select>` options.
  **Acceptance property 8 as written (sidecar `full` equals the late read) is not achievable by
  reconstruction — store the `innerText` strings in the sidecar alongside the nodes.**
- Hidden clock times: 177 on 5 pages; 56 behind plain `display:none`, not `role=tabpanel` (Cedar
  Rapids reproduces production's 54 of 110). Supports the #685 scope "any hidden subtree with times".
- Region signal: a bare repeated-sibling container is on nearly every page (useless alone);
  `<time>` / article lists / calendar-social iframes never appear on positives but flag ≤30% of
  feed pages. 47% of clock times sit outside every landmark. 5b will be high-precision, low-recall —
  it confirms "tag, never trim" and that the screen, not 5b, carries the load.

### Threshold recommendation (Ian's decision)

1. Acceptance replay is paired (see above). Bar: ≥97% of bands unchanged against the paired
   baseline, Wilson lower bound ≥93%, and no district losing all bands. Measured today: 98.1% [94.5, 99.4].
2. Screen (pair + judge), on labelled records: recall ≥97% and specificity ≥95% at the point estimate,
   lower Wilson bounds ≥95% / ≥93%. Measured for the pair with a human on disagreements: 99.1% / 96.7%.
3. Every band changed or lost by a screen reject is listed at gate@8 with the rejected record, so the
   loss is visible rather than silent.

### Correction (2026-12-03, Ian): what the acceptance replay measures from

The 98.1% band figure above is measured from the 254 records that supplied facts to written bands —
records a human tagged as targets. It sees only loss from screen rejects, never pages the new rule
would newly admit. It is a one-sided planning figure, not the acceptance measure.

**The acceptance replay starts from the full Stage 4 output** for the written districts, labels hidden:
tiers → screen → hub tie-break decide the send set; stored facts are reused where `send_hash` matches,
newly sent records get a fresh extraction (paid, inside the $8).

- **Primary measure (Ian): how many districts end with every band they serve complete** — whether or
  not the supporting representations are the ones a human tagged.
- Secondary: band values against the paired baseline (same code, same day), counting both bands lost
  and bands changed by newly admitted pages; plus the hand-checked seeded sample of newly sent records
  that produced accepted facts.
- The band bar stays OPEN until this replay runs in P2b; 97% is a planning figure. The screen bar
  (item 2 above) can be set now — it was measured on kept and rejected records alike.

### Decision (2026-12-03, Ian): the screening council holds disagreements for a human

Supersedes "Decisions already made" item 1 and the Stage 5 clause of "Council rule" for the SCREEN
only (Stage 7 extraction keeps 2-of-3-or-escalate). Measured by the Council Lab on a held-out set of
1,274 human-labelled tier A/B records (74 districts), receipt
`council_lab_screen.20261204T045524Z.py-6b57cd0c.json`:

| Rule on voter disagreement (deepseek-v4.1-flash + gemini-3.1-flash-lite) | Recall | Specificity | To a human |
|---|---|---|---|
| Third-family judge decides | .940 [.917, .957] | .956 [.938, .968] | 0.3% |
| Either voter's yes keeps | .982 [.967, .990] | .914 [.891, .932] | 0.9% |
| Disagreement held for a human | .982 [.967, .990] | .970 [.954, .980] | 6.6% |

- **Rule:** both voters yes → keep; both no → reject; disagreement or an unparseable answer → HOLD for
  the human spot-check queue. No judge in the screen. Reasoning (Ian): Stage 5 exists to raise Stage 7's
  yield, and holding one resource rarely blocks a band at Stage 8, so the conservative rule costs little.
- The spot-check stratum "judge-decided" becomes "voters disagreed" (100% reviewed); the others stand.
- Composition to promote (human edit, with provenance): voters `deepseek/deepseek-v4.1-flash` (provider
  pinned) and `google/gemini-3.1-flash-lite`. gemini-3.1-flash-lite must be in the pair: without it
  25–37 of 553 real schedules are rejected.
- Screen bar met at the point estimate and the lower bounds (recall ≥97%/≥95%, specificity ≥95%/≥93%).
- Image-council voter: NOT decided — Ian asked for a wider test (first run: 4 candidates, one fixed
  voter and judge; every council scored below its best single reader).
- Production OpenRouter calls stop sending `HTTP-Referer` / `X-Title` (Ian).

### Requirement (2026-12-04, Ian): Stage 5 identifies topology

Stage 5 must identify how a district publishes its schedules, deterministically and without a human
label, so that dispatch (Stage 6) and council choice (Stage 7) can differ by it. At minimum it
separates **district hubs**, **sets of school-level pages** and **handbooks**; these may warrant
different councils. Basis: Ian's hands-on review experience at gate@5.

What prompted it (`2026-12-04-unresolved-group-band-cost-measure.py`, 80 production districts):
- 46 of the 79 district-bands that are not complete hold no unresolved council group. Council
  non-agreement is not what blocks them; whether the evidence was never captured or was captured and
  then held by a Stage 6 rule is being measured.
- Accepting every unresolved group at a single voter's time (an upper bound) completes 11 bands and
  moves districts with every served band complete from 36 to 40. Name matching is therefore lower
  priority than dispatch construction.

What exists today:
- Hub identity is a human label only (`HUB_LABELS`, `stage6_dispatch._hub_priority_holds`). With
  tagging paused nothing is a hub (P0: 41 of 131 districts lose their hub winner).
- `district.guessed_topology` is a coarse deterministic guess from `roster_school_names_hit`, which
  the code itself calls noisy; nothing downstream acts on it.

Decided (Ian, 2026-12-04): **record grain.** The requirement is on the record, not the district.
- Stage 5 records each record's **coverage**: which roster schools, and so which bands, it names.
  Today only the count is stored (`roster_school_names_hit`); the set is what is needed.
- Stage 6's hub rule becomes a coverage rule: send the best record, keep sending until every served
  band is covered. A band that is not complete while a held sibling names one of its schools is a
  7→6 trigger (#1242).
- A second record-level fact, "names more than one school", is what Stage 7 council choice reads.
  Handbook stays a record-level class.
- District topology is derived from its records' coverage and is not a separate input.
- A per-record "is a hub" label is NOT the mechanism. Measured
  (`2026-12-04-dispatch-page-scope-measure.py`): from roster-name counts it reaches at most 29%
  precision against all labelled pages, because rejected pages name as many schools as hubs do and
  29% of labelled hubs name no roster school.

Known limit: naming a school is not carrying its times. Coverage is a claim about what a record
could yield, checked by what Stage 7 returns.

Open, not decided here:
- **How coverage is read.** Measured (`2026-12-04-record-coverage-vs-extracted-measure.py`,
  corrected after review, #1254-#1259), on one matched population of 426 representations sent to
  Stage 7 (306 productive after setting aside zero-roster-key districts and off-roster-only pages):
  - The stored signal (Stage 5 roster, de-chromed text) names 352 of 668 extracted schools and is
    blind on 78 of 306 productive pages.
  - The same roster matched against the text actually SENT names 414 of 668 and is blind on 33 of
    306. With Stage 7's roster: 512 of 668, blind on 27.
  - Full record text is no better on blindness (22 to 29 of 306) and names every school in site
    navigation.
  - Set aside, and each needs its own handling: 42 productive pages in districts whose roster key
    list is empty (mostly single-school districts, where the page's school is known without
    matching), and 77 whose only accepted facts match no roster school. On the latest run 292 of
    1,006 accepted facts are off-roster.
  - The rosters differ in 25 of 80 districts; `discovery.json` holds the Stage 1 sample, so the gap
    is a sampling cap in large districts (#1246).
  So a free list built from the sent text covers most pages, and whether a model step is needed for
  the remainder is NOT settled. Naming is still not carrying times. The data flow is to be agreed
  with Ian before anything is built.
- **Different councils per class** is a Council Lab question (composition is never guessed).
- **Ledger entry.** Not yet written to `REQUIREMENTS.yaml`; whether this amends REQ-113 / REQ-116
  or stands alone is Ian's call once the data flow is agreed.
