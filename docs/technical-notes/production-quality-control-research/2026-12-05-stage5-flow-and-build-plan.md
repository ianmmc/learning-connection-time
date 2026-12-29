# Stage 5 flow and build plan (2026-12-05)

Successor to `2026-12-03-stage5-refactor-plan.md`, which is now frozen. Where the two differ, this
note governs. Epic: #1139. Focal requirement: REQ-168 (Ian spot-checks instead of tagging), without
giving up REQ-165 (auditability).

**To resume from a cold start:** read this note, then the epic #1139 body, then the drawing.
Nothing else from the planning conversation is needed.

## 1. The agreed flow

The drawing is `docs/diagrams/LCT_Stage_5.drawio.xml` (uncompressed draw.io XML; nine working
versions are in git on the branch that added this note). Ian drew it; it is the shared picture of
Stage 5, not a specification. Vocabulary: the drawing's **resource** is a `record` in the code; a
**representation** is a `representation` row (one reading of that resource: page text, PDF text,
OCR, a page slice, an image).

Read as numbered steps (version 9, with the three corrections in §1a applied):

1. Stage 4's representations of one resource enter Stage 5.
2. **Tier scripts run** (the existing detectors and combiner, on today's text). Tier C or D: the
   resource is set aside. Tier A or B: continue.
3. **Resource type.** Web page or image file: go to step 4. Multi-page document (PDF, DOCX): slice
   it by the existing page and text-block rules; each slice is a representation and joins at step 6.
   Anything else: the resource is set aside.
4. **Per representation: is it text (OCR output included)?** If not: an image is *marked as a
   fallback candidate* and set aside; any other kind is *flagged for human investigation* and set
   aside.
5. **Suppress confounders using the DOM** (embedded news feed, social feed, calendar widget). Used
   for counting only; see §2.
6. **Count times** in what remains. No times: the representation is set aside.
7. **Record school names** matched against the roster, and **count schedule keywords**. Neither is a
   gate.
8. After the last representation: if none survived, the resource is set aside. Otherwise **rank**
   the survivors with scripts.
9. **Screening council reads the top-ranked representation only.** Two models from different
   families answer one yes/no question. Both yes: the resource is kept. Both no: the resource is set
   aside. Disagreement or no answer: the resource is **held for Ian's spot-check**.
10. After the last resource: if at least one resource was kept, the district is approved for
    Stage 6. If none was kept but image candidates exist, the district is queued for an image
    dispatch that needs human approval. If neither, the district is set aside and flagged for human
    review.

"Set aside" means: not sent, kept in the database, available later. Nothing is deleted.

**A held resource never blocks anything (Ian, 2026-12-05).** On disagreement the resource is flagged
for later human follow-up and processing moves straight on to the next *resource*. The district is
approved on its other kept resources and proceeds through Stages 6 to 9 without waiting. If Ian later
says yes to a held resource, that is a logged override and it is dispatched then. A district waits on
Ian only when it has nothing kept at all, or when it reaches Stage 8 with a band still incomplete.

### 1a. Where the drawing (version 9) still differs from what was agreed

These are drawing defects, noted so nobody builds them:

- **Disagreement loops.** "Do voters agree?" No leads to "Representation set aside", which re-enters
  the ranking and screens the next representation. Agreed behaviour is step 9: hold the resource for
  spot-check. Screening one representation after another until one passes was rejected (§2).
- **The spot-check has no box.** It is the human step of this stage.
- **"Is this the last resource *required* for this LEA?"** The word "required" should go: every
  resource is processed (§2).
- One unlabelled exit ("is this an image file?" No).

## 2. Decisions

All Ian's, 2026-12-04 or 2026-12-05, reached while working through the drawing.

| # | Decision | Basis |
|---|---|---|
| D1 | **Rank with scripts; screen only the top-ranked representation; the verdict belongs to the resource.** No floor beyond tier A/B, usable text and at least one time. | The screen's scorecard was measured on exactly the text that would be sent. Asking the council to choose among representations is an unmeasured job and breaks "models read, code decides". Screening one after another until a yes multiplies the false-keep rate. A script floor costs real schedules: the best fitted classifier reached 69% specificity at 95% recall. |
| D2 | **Alternates stay in reserve, unscreened.** If extraction gets nothing from the top one, the next gets its own verdict before it is sent. | `screen_verdict` is keyed on `send_hash`, so a different text needs its own row. The 7→6 route already exists. |
| D3 | **Document slices are separate content.** Each slice that would be sent gets its own verdict. | A handbook's pages differ; representations of a web page do not. |
| D4 | **School names are recorded, not gated on, and not a ranking key.** | G1: requiring a name loses 98 of 425 productive sends on the sent text (23.1%), 159 of 425 on the stored signal a gate would actually read (37.4%), and leaves 43 of 158 text-supported written bands with no surviving unit (27.2%). G2: a name does not separate targets (60.1%) from non-targets (57.9%); the same holds on canonical records and per district, and naming three or more schools runs the wrong way (9.3% vs 19.2%). |
| D5 | **Keywords need no new step.** The 18 `stage5_positive_kw` phrases already feed the tier. | G2: keyword present on 81.1% of targets, 34.1% of non-targets. |
| D6 | **No paid school-lister.** Schools are listed by script. Reopen only on a measurement showing need. | A script list from sent text covers about 9 pages in 10 (#1245's script). |
| D7 | **Suppress, then count.** Confounding regions are removed before times are counted. The text sent to the council is never trimmed. | Replaces "negative detectors lower the tier". Sending only a chosen region lost 26% of facts (2026-12-01). |
| D8 | **Sequencing of suppression.** Districts already at Stage 5 proceed without it. It must be built before any NEW batch enters the pipeline. | Suppression needs the capture sidecar (#864). **Corrected 2026-12-05:** the sidecar capture and its Python reader are already merged (PR #1166, `page.dom.json.gz`, `common/dom_sidecar.py`), but no capture has run since, so ZERO sidecar files exist on disk and none can be produced for the 5,193 existing web captures without recapturing. |
| D9 | **Everything goes through Stage 5.** No stop rule; choosing what to send is Stage 6's job and "enough" is Stage 8's. | Script steps are free; screening costs about a tenth of a cent a record. |
| D10 | **Images are a hole-driven fallback**, with human approval. Text first; an image is used to fill a band that text left incomplete at Stage 8. | Image council test recall .696, precision .950. G3 (corrected after review, #1280): 11 of 505 sends are image, 3 of them productive; 1 of 160 written bands rests only on image facts. The share is itself a product of today's `best_send` policy. Cost of the change per affected record: one text send that by construction missed the content, then a Stage 8 hole, then a human approval. Issue #1275. |
| D11 | **No district is incorporated unless every served band is complete, or a logged human override.** | Ian's rule. NOT a coded requirement today: see §3 and #1276. |
| D12 | **Hub first when a hub exists (REQ-116), and a hub is identified from record-grain coverage** (schools named plus times), not from a label. | Replaces the "hub tie-break: dropped or interim?" open item of the frozen note. Issues #1274, #1242. |

Carried forward unchanged from the frozen note and its 2026-12-04 section: the screening council is
two cross-family voters with no judge, held on disagreement (`screen-v1@d9e0b1f1`, shadow mode,
PR #1265); screen verdicts never enter `label`; a human label is a logged override that outranks
everything; tier C/D are set aside with a seeded sample spot-checked; no automatic easing of
sampling; Stage 7's rule becomes 2-of-3-or-escalate (decided, not built); the image council
composition accepted 2026-12-04; acceptance is a full-Stage-4 replay scored on "districts with
every served band complete", baseline 35 of 57 written districts.

## 3. What the code does today, against the decisions

Checked on main `8beffe0`, 2026-12-05.

| Decision | Today | Anchor |
|---|---|---|
| D1 | The screen verdict is inert. `release_core(..., screen_final=None)` raises on any other value. Unlabelled tier A sends; B and C hold for a label; D rejects. | `stage5_filter/release.py:344-390` |
| D1 | Ranking exists as "densest text" inside `best_send`; the pool is `sendable_text_reps`. | `release.py:114-260` |
| D4 | Only a COUNT of names is stored, against the Stage 1 sample roster on de-chromed text. | `build_signals.py` ~1023; #1246 |
| D5 | Keywords stored per record as `positive_kw`. | `build_signals.py:98, 1013, 1085` |
| D7 | The sidecar is written by new captures (PR #1166) but no capture carries one yet (0 files on disk) and nothing in production reads it (#1181). Chrome is split off at capture (`main` vs `full`); feed and calendar evidence lowers the tier but its times are still counted. | `capture_discovery.mjs` `writeDomSidecar`; `common/dom_sidecar.py`; `combiner.py` |
| D10 | An image is the FIRST send when `visual_text_gap` or the human `needs_vision` facet is set. | `release.py:200` |
| D11 | Stage 9 writes on gate@8 approval; an unsatisfied band is written as `statutory_fallback`. The rule holds only because gate@8 is manual. | `stage9_incorporate/incorporate.py`; REQ-049 |
| D12 | Hub-first keys on a human hub label or tier A; "covers all bands" is a presumption (failed 6 of 29). | `process_governance/stage6_dispatch.py`; REQ-116 |

## 4. Build sequence

One PR per step, Ian merging. Model use, review practice and the step-up rule are as in the frozen
note ("Execution boundaries on model use").

**Done:** P0 (#1131), P1 (#1132), P2a (#1133), and P2b's code (#1134, PR #1265: `screen_verdict`,
`screen_call`, the shadow runner, caps, the acceptance replay script).

| Step | Issue | What | Blocked on |
|---|---|---|---|
| B1 | #1134 | Ian runs the shadow screen on `batch_00058` (`python3 -m infrastructure.acquisition.process_governance.stage5_screen --batch batch_00058 --spend`); then `2026-12-04-screen-shadow-acceptance-replay-measure.py` reports. **Ran twice 2026-12-05; both halted, 0 verdicts: the pinned DeepSeek provider failed 6 of 6 calls (#1285).** | Ian's composition decision on #1285 |
| C1 | #1274 | Record-grain coverage: store the set of schools and bands per record; fixes #1246. **Built, reviewed and merged: PR #1288 (2026-12-28)** (whole-token matching; its blind-rate bar was restated, 27 to 32 of 306, with a unit-by-unit reconciliation). Then a Stage 5 re-ingest populates existing records. | Ian re-ingests; then the stored-set measure checks C1 |
| C2 | #1135 | gate@5 auto over the flow in §1: `release_core` reads the verdict (D1–D3), spot-check queue, gate@8 screen provenance, the two human flags of step 4 and step 10. | B1 reported; Ian sets the pass mark |
| C3 | #1275 | Images as hole-driven fallback (D10). | the owed hole count; #1276 wording |
| C4 | #1276 | The incorporation rule (D11) as a requirement, then the gate@8 auto precondition. | Ian approves wording |
| C5 | #1242 | Hub selection from coverage (D12). **Measure first:** a dispatched unit's set holds a median of 1 school (90th percentile 22), of which a median of 0 (90th percentile 1) has an accepted fact, so "names many schools" is mostly mention. Names shared by two schools stay unresolved (#1287). | C1; its own measurement; #1287 |
| D0 | #1277 | Draw and agree the Stage 6→7 flow, including the 2-of-3 rule (#1217). | Ian draws |
| E1 | #1136 | Capture sidecar (#864): capture + reader MERGED (PR #1166). Left: the hidden-panel view (#685), flat-file parity then deletion, a first production reader (#1181). | none |
| E2 | #1137 | Suppress-then-count on the sidecar (D7). | **Build:** unblocked. 181 sidecars from a side recapture of `batch_00058` (2026-12-05) sit in `data/cache/dom-sidecar-recapture/batch_00058-20261205/` (not pipeline state). **Measure:** needs sidecars on LABELLED districts, which do not exist; a side capture of those is Ian's call. |
| F | #1138 | Requirement and doc reconciliation; retire the frozen label-tuning machinery. | all above |

**Sequencing rule (D8):** `batch_00058` and the #620 remainder run on C1–C5 without suppression. No
new Stage 1 batch is created until E1 and E2 are live.

**Remaining Council Lab jobs** (not blocking): text council re-benchmark; screen specificity at
larger n by CMS and page type; scoring the pinned screening pair as a pair. Development measurement
spend: $2.7353 of the $8 authorised is used; none was spent on 2026-12-05.

## 5. Acceptance properties (each can fail)

Properties 2, 4, 6, 8 and 9 of the frozen note stand as written. These replace or add to the rest.

1. **Outcome.** On the full-Stage-4 replay of the written districts with labels masked, the number
   of districts with every served band complete is not below the baseline of 35 of 57 by more than
   the margin Ian sets when B1 reports. No pass mark is recorded yet.
2. **One verdict per send.** Every record the new rule sends has exactly one `screen_verdict` row
   for the current composition whose `send_hash` matches the text sent; no record is sent on a
   verdict made against a different text.
3. **No approval shopping.** For a web-page record, at most one representation is screened unless a
   prior send of that record produced zero accepted facts.
4. **Disagreement is never silent.** Every record whose voters disagree, or where a voter gave no
   answer, appears in the spot-check queue and is neither sent nor counted as rejected.
5. **Names are not a gate.** Removing every stored school-name signal changes no release decision.
6. **Images never lead.** With no human label on the record, `best_send` returns no image entry;
   an image is dispatched only by a hole-driven dispatch that carries a human approval.
7. **Completeness.** With gate@8 in auto, no district with an unsatisfied served band is written
   without a `stage8_approval` row recording a human override.
8. **Sequencing.** No batch is created at Stage 1 after this note's date while the sidecar is absent
   from new captures. (A guard in Stage 1 is the deterministic form; whether to build one is open.)
9. **Review load.** On `batch_00058`, Ian reviews under a quarter of its 252 records and no district
   needs a hand-edit (carried from the frozen note).

## 6. Requirement amendments — PROPOSED, not confirmed

Nothing here is settled until Ian approves the wording; no `REQUIREMENTS.yaml` edit has been made.

- **REQ-116** — "covers all bands" is computed from record-grain coverage, not presumed from a label.
- **REQ-113 / REQ-094** — the release rule gains the screen verdict; the screen is a separate, logged
  model step; detectors stay deterministic.
- **REQ-114** — the `needs_vision` facet no longer makes an image the first send by itself; it
  remains a logged human override.
- **REQ-149 / REQ-049** — D11: incorporation needs every served band satisfied or a logged override;
  statutory fallback is written only under that override.
- **REQ-056** — the 2-of-3 judge clause (from the frozen note).
- **REQ-120, REQ-108, REQ-167, REQ-168, REQ-051, REQ-164, REQ-103** — as listed in the frozen note
  and in PR #1265's body.
- **New** — record-grain coverage; the suppress-then-count invariant (the council's input is never
  trimmed); image use is hole-driven and human-approved.
- **CLAUDE.md precious-state list** gains `screen_verdict` and `screen_call` (Ian's edit).

## 7. Open, not decided

- **The pass mark** for property 1.
- **The Stage 6→7 flow** (#1277), where the larger measured loss is.
- **Image trigger details** and whether the image council changes for this use (#1275).
- **Where models run** (#1244): OpenRouter, a cloud instance, or the self-hosted server.
- **How many open band holes an image could fill** — owed measurement.
- **A Stage 1 guard for D8**, or a rule kept by practice.
- **Which existing districts to recapture** so suppress-then-count (E2) has sidecars to be measured
  on, and what a recapture does to their Stage 5 records and labels (#923).
- **D11's exact wording** (#1276). The strict reading is CONFIRMED (Ian, 2026-12-05: stay conservative
  at gate@8 and Stage 9 while Stages 6 to 7 are re-engineered): a district with one image-only band
  waits for the fallback or an override; it is not written band-by-band, and gate@8 stays manual.

## 8. Measurements this note relies on

| Script (same directory) | What it supports | Reviewed |
|---|---|---|
| `2026-12-05-stage5-gate-signals-measure.py` | D4, D5, D10 (G0–G3) | Yes, 2026-12-05 (#1280–#1284): all three decisions survive; figures corrected |
| `2026-12-04-record-coverage-vs-extracted-measure.py` | D6, #1274 | Yes (#1254–#1259) |
| `2026-12-04-dispatch-page-scope-measure.py` | #1277, D12 | Yes (#1247–#1253) |
| `2026-12-04-screen-shadow-acceptance-replay-measure.py` | B1, property 1 | Yes (PR #1265) |

G1 sees only representations that were dispatched, and reads today's files: 76 of the 425 productive
units' files changed after their send (the loss on unchanged files is 72 of 349). 37 of the 98 lost
units are in 15 districts whose school shares the district's name, where no name can match. G2's
labelled population may be selected on the keyword signal. Read each script's docstring before
quoting it.

## 9. Working agreements for this workstream

Beyond CLAUDE.md:

- Ian merges every PR and runs anything that spends (`--spend`) or drives the console.
- Subagents implement; the main session verifies by re-running in the main checkout. Agent
  worktrees have no `.venv`; nothing is symlinked into them from the main checkout; pushes go from
  the main checkout. Force-push is not used.
- In an agent worktree the governance DB connects through built-in defaults, but the LCT DB
  needs the main checkout's `.env`, which a worktree does not have and must not be given. Any
  script that reads the LCT DB is therefore run by the main session, in the main checkout.
- Council composition changes are human edits, except where Ian authorises one explicitly.
- Every PR gets an independent review; every verified finding becomes an issue; one closing keyword
  per issue in the PR body.
- Present-state documents (the stage design notes, METHODOLOGY, ACQUISITION_PIPELINE) are updated
  when a step lands, not ahead of it.
