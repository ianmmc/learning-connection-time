# Claude Code Project Briefing: Learning Connection Time

This is the first thing a fresh Claude Code session sees. It's a navigation hub + durable operating rules —
not a build log. For *why* this project exists, read `docs/PROJECT_CONTEXT.md`; for *what's built right
now*, read GitHub Issues (this repo uses them as the live tracker) — this file stays short on purpose so it
doesn't need constant rewriting.

## Project Mission

Transform student-to-teacher ratios into "Learning Connection Time" (LCT) metrics that tell the story of students getting shortchanged.

**Core Formula:**
```
LCT = (Daily Instructional Minutes × Instructional Staff) / Student Enrollment
```

**Example:** 5,000 students, 250 teachers, 360 min/day → LCT = 18 min/student/day

**Goal:** Analyze data from the largest U.S. school districts to identify educational equity disparities.
Full mission, reframe, and 6-phase roadmap: `docs/PROJECT_CONTEXT.md`. Currently in **Phase 1.5**: enriching
basic LCT with actual bell schedules acquired via the 9-stage acquisition pipeline
(`docs/ACQUISITION_PIPELINE.md`). Known methodological limitations (individualization fallacy,
time-as-quality assumption, averaging deception): `docs/METHODOLOGY.md`.

---

## Where to look for what

| You need... | Go to... |
|---|---|
| **What's currently built / in flight / next** | `gh issue list` (this repo's live tracker) — not this file |
| The mission, the story, the evolution roadmap | `docs/PROJECT_CONTEXT.md` |
| Dev setup, fresh-checkout orientation, conventions | `docs/GETTING_STARTED.md` |
| LCT calculation mechanics, SPED segmentation, QA | `docs/METHODOLOGY.md` |
| The 9-stage acquisition pipeline, end to end | `docs/ACQUISITION_PIPELINE.md` (the map) → `docs/technical-notes/acquisition-pipeline-stage-design-notes/STAGE*_DESIGN.md` (per-stage present state) |
| Cross-stage architecture: DB/state/gate model | `docs/technical-notes/PIPELINE_GOVERNANCE_AND_STATE.md` |
| Why a decision was made, project history | `docs/PROJECT_HISTORY.md` |
| Vocabulary | `docs/TERMINOLOGY.md` (read first) |

---

## Durable pipeline facts (settled architecture — rarely changes; NOT current-status)

**Metric = GROSS bell-to-bell minutes (end − start), NOT net.** No lunch/passing/recess deduction, no
*assumed* deductions. Ground truth is already gross; gross needs only two reliably-published numbers
(↑accuracy). Net is a deferred enhancement. Labeled `gross_bell_to_bell`. Plausibility gate 240–510 min.
(REQ-055; supersedes net in REQ-042/046.)

**INVARIANT — extractors read TIMES; deterministic code computes MINUTES + the MODE.** Council models
return only per-school `{start_time,end_time,grade_level,school_name}` facts; Python does `gross=end−start`
and the per-band exact-mode. Never ask a model to compute minutes or pick a "typical" schedule. (REQ-054.)

**Extraction = COUNCIL (correctness); Discovery = WAVES (recall).** Council: consensus is on the per-school
(start,end) pair, cross-family, ±15 min — same-family agreement is NOT consensus (REQ-056). Council
template: 2 cross-family voters → a 3rd-family judge on disagreement, enforced in `councils.validate()`.
Model composition is deferred to the council lab (`cost_benchmark`), never guessed. Discovery = a
deterministic SERP cascade, NOT agent waves: Wave 1 = Bright Data SERP + Serper failover (real Google
index) → Wave 2 = Claude WebSearch on the residual (a different index, speculative). The index predicts
recall — raw Google wins; own-index providers crater on long-tail K-12.

**The DB is the working store; disk holds binaries + receipts.** The governance Postgres DB is what every
stage actually reads/writes; per-stage JSON files (`discovery.json`, `stage5_filter.<ts>...`,
`handoff_*.json`, etc.) are regenerable, auditable receipts — never the transport between stages. Stages
5-9 write theirs via the ONE shared `common/receipts.py::write_receipt`, ALWAYS datetime-stamped
(`stage<N>_<stage_name>.<fs_stamp>.<writer>-<h8>.json`, unified naming 2026-07-23); stages 2-4 stay
fixed-filename handoffs whose EXISTENCE is a stage-done marker (REQ-164; conversion tracked #617/#622/#623).

**Batch-scoped stage done-ness has ONE home:** `DS.completed_by_batch(batch_id, stage_name, ids)` —
dispatched by THIS batch AND a stage outcome inside the window that dispatch owns (REQ-182, #671/#885).
Never re-key off `dispatched_by_batch` (retired) or a bare `batch_id = :b` filter (measured to withdraw
36 genuine completions — most historical outcomes predate the stamp). And (#670, REQ-189): a district
whose LATEST capture/process state_event is `failed` never renders `done`, artifact or not — gov_db
outranks disk; the stage-3 completion event carries the capture's intended-vs-achieved counts
(`fingerprints_json.capture_summary`).

**Human-in-the-loop gates are stage-numbered:** `gate@1` (Queue) · `gate@5` (Filter — the critical
per-URL review gate) · `gate@6` (Dispatch) · `gate@7` (Extract) · `gate@8` (Aggregate — Stage 9 then
auto-writes). Stages 2/3/4 + the Stage-9 write are ungated. Each gate is manual/auto (confidence-escalating).

**Ramp-up model (standing operating posture):** the pipeline is built **high-supervision-first** — every
gate manual now, easing toward auto (confidence-escalating) only as each gate's reliability is proven;
the destination is a self-governing app. **So present gate output as a recommendation for human sign-off,
not a done deal, until that gate is explicitly set to auto** — the human inspects real output at each gate
and catches real-data bugs code review misses. (governance §11b.)

**When working on bell schedule acquisition infrastructure, a robust pipeline — not harvesting the instructional time data — is the immediate goal.** The way that we get instructional time data extracted and integrated is by way of the pipeline.
Bell-schedule acquisition work targets the highly-automated, as-deterministic-as-possible pipeline in `ACQUISITION_PIPELINE.md`. A correct outcome
reached by hand-orchestration — reading captures by eye, watching district-by-district for whether a rule
triggers, re-adjudicating an already-approved gate@8 decision — is a **process failure even when the
number is right**: it violates commandments #2 + #4 (manual inspection of ~20k districts doesn't scale)
AND commandment #1 (a probabilistic model judgment isn't reproducible or auditable the way a deterministic
guard is — run at a different time/model and the "verdict" could differ). Trust the deterministic inputs
(the approved gate@8 receipt `stage8_approval.receipt_json` is authoritative; a note here or a
past-conversation breadcrumb is NOT — a terse imperative from present-me to future-me is an instruction
stripped of its rationale, and future-me fills that gap with fresh probabilistic judgment) and the
script's own guards (benchmark wall, TOCTOU, REQ-147 same-vintage staleness, REQ-026 temporal window,
foreign-collision fail-loud) as the ONLY legitimate gates. When an outcome is wrong or fragile, fix the
**pipeline** (a guard, a metadata gap) — never hand-fix the district. **A LOGGED human override is fine
and auditable** — a named human takes responsibility; what's barred is the unlogged hand-fix.
(2026-07-23, Ian.)

**Three batch types (Stage 1):** `first-run`, `follow-up`, and `benchmark` (see
`STAGE1_QUEUE_DESIGN.md` §2h).

**Verified truth = what has cleared gate@8 and been written to `lct_db`** (Ian, 2026-12-02): the
`bell_schedules` rows, each backed by a `stage8_approval` row + a frozen closing-argument receipt. This
**confirmed-fact base** is the reference for any accuracy measurement, experiment or benchmark, and it
grows with every approval — more confirmed facts means more to *learn from and improve with*, realized as
pipeline-improvement work. **The "27 ground-truth districts" are obsolete as a yardstick.** The curated
corpus (`data/benchmark/gt_curation_*/gt_proposals.json`, 940/943 schools human-verified across
`batch_00000`'s 27 districts; council *proposes*, human *verifies*, REQ-059) is a FIXED harness input:
gate@8 approvals do NOT append to it, and Stage 9 writes to the LCT production DB, never into it. Those 27
districts reach `lct_db` only by being re-run through the ordinary pipeline (#617/#620). The archived
`data/archive/gt-benchmark-20260622T152627Z/` is the OLD noisy pre-pipeline output — the motivation for
the pipeline, NOT a clean baseline; never use it as a yardstick.

**Reader-routing (format-route the reader, outcome-based):** Tier 1 plain text → Tier 2 `page.pdf()` +
`pdftotext -layout` (multi-column) → Tier 2.5 OCR a clean image → Tier 3 vision (reads JS/image/scan pages
all text paths miss). Trigger is "did the cheap reader recover usable content," not format.

**SEA central-data harvest is a dead end for daily minutes** (verified) — states publish only statutory
minimums / day-counts, not actual daily minutes. Web discovery + extraction is the primary acquisition
path. See `INSTRUCTIONAL_TIME_HARVEST.md`.

**Notes:** Local Ollama deleted; paid-cloud extraction is cheap (~$0.05–0.30/1M). Keys in gitignored
`config/secrets.local.json` + `.env`. Requirements are tracked in `docs/REQUIREMENTS.yaml` (some
superseded/retired — read that file's own status column, never a list or a ceiling here). **The ledger is
ENFORCED** by `tests/test_requirements_yaml_hygiene.py` (18 checks): five statuses only, `type:` is the
altitude axis (`principle` exempt from the evidence rule), delegation is `enforced_by:`, `tested` must
cite a resolvable test, no phantom REQ ids in the ledger OR in `infrastructure/`, and `last_updated`
must not lag the newest entry. Adding a REQ: spec/invariant only — a review finding AMENDS the REQ it
belongs to rather than getting its own.

---

## Fresh-session essentials

**Start:** `/catchup` → `pip install -e .` → **Docker up** (`docker-compose up -d`) → verify the
baseline. Fresh clone also needs `git config core.hooksPath .githooks` and poppler/tesseract/ghostscript
for Stage 4 (`GETTING_STARTED.md` §1a/§1b). **Then `python3 infrastructure/scripts/dev/doctor.py --quiet`**
(#1117): about 5 s, stdlib-only so it still runs when the venv is broken. It checks the venv, hooks, Docker
mounts and volume, migrations, non-empty DBs, the toolchain and the Claude memory key, and exits 1 on any FAIL.

**Verify the baseline — expected counts live in `GETTING_STARTED.md` §3, which is their ONE home.**
`lint-imports` + `pytest -q -m "not integration"` is the fast gate; add `pytest -q -m govdb` (Docker up)
and `npm test` in `infrastructure/scraper` when touching those layers. A count that DROPS is the signal;
they grow with every merged PR. Stage-5 re-ingest (~8.5 min, only after a scoring change or new
captures): §3a.

**Console:** `python3 -m infrastructure.acquisition.process_governance.server` → :8005. Scratch servers
go on **:8015 — never :8005**, Ian's working console. Playwright-verify UI work against real records
before shipping visuals; runbook, specimen records, and the clone-isolation trap (REQ-176):
`GETTING_STARTED.md` → "Running the governance console".

**Precious state:** `label` (incl. `facets_json`) / `cluster_split` / `followup_flag` / `handoff` + the
gate@8 human-judgment tables (`stage8_approval` incl. frozen receipts, `band_exclusion`,
`human_added_fact`, `slot_assignment`, `gate_mode`) live in the governance DB; `handoff_<hash>_<ts>.json`
under `data/acquisition/handoffs/` is immutable; `saved_view` holds UI prefs. The tracked
`.githooks/pre-commit` sweeps the git-backed JSON twins into every commit — **so any commit carries
whatever console state is live at that moment.**

**Ian drives the console; prepare and verify, don't execute stage runs.** Exceptions: the Stage 9 CLI,
the #716 replay, and the read-only measurement scripts.

**Operator CLIs:** `python3 -m infrastructure.acquisition.stage9_incorporate <did> [--dry-run]` (Stage 9
fires automatically on gate@8 approval — the CLI is the recovery/backfill path) ·
`…process_governance.stage8_sendback route <did> --route 8->1|8->6|unrouted [--dry-run]` ·
`…stage8_aggregate.rereview [<did> …]` · `…scripts.analyze.per_grade_lct_sample` (sign-off preview).

**Measurement scripts** (rerunnable, read-only, import the LIVE functions):
`docs/technical-notes/production-quality-control-research/` — see its README for the standing
watchdogs; each script's docstring carries its own check-map, so run the script rather than trusting
any summary of it.

**Current status (2026-12-28): the Stage 5 refactor (epic #1139) is the active track; its first build
step is in review.** Main `b12957a`. Plan of record:
`docs/technical-notes/production-quality-control-research/2026-12-05-stage5-flow-and-build-plan.md`
(§4 is the live build table; the 2026-12-03 note is FROZEN); agreed flow:
`docs/diagrams/LCT_Stage_5.drawio.xml`. Merged since 12-03: the flow drawing + plan (#1278), the
plan corrections (#1279), the reviewed gate-signals measure (#1286). **Open: PR #1288** (step C1,
record-grain coverage, #1274): CI green, independently reviewed, 6 of its 8 findings fixed in it,
#1291 and #1297 left open by design, #1294 a decision. The screening council exists in SHADOW mode but
**has never produced a verdict**: both 2026-12-05 runs halted on the pinned DeepSeek provider (#1285;
`screen_verdict` 0 rows, `screen_call` 6 failed rows, about $0.05 booked). **Hand-tagging at gate@5 is
paused** (Ian, 2026-12-03). The **pipeline has not moved since 2026-08-26** (`batch_00058` at Stage 5;
57 districts / 160 bands in `bell_schedules`; 35 of the 57 have every served band complete — the
acceptance baseline). The LCT-core track (A, #1022 T6) is parked exactly where 12-01 left it. The repo
lives on the external drive (path has a space). Baseline on main 2026-12-28: `lint-imports` **5 kept /
0 broken**, `pytest -q -m "not integration"` **3346 passed, 1 skipped** (3372 / 1 on #1288), Node
**131**, govdb **425**; migrations 34/34; doctor 18 pass / 1 warn (merged local branches). #938
(catalog drift) is the one red network test.

**Standing findings that change what to do next:**
- **#823's remedy is unreachable as designed.** `MAX_TOKENS_CEILING = 32000`
  (`common/model_families.py:127`, applied at `:163`) clamps every call — proved:
  `size_max_tokens(65535) → 32000`. A 65,535-token council would be issued 32k and *measured as 65k*.
  Raising it hits the ~86% of traffic unrelated to overflow, so it needs its own justification; the
  image council's declared ceiling is now 65,535 (PR #1260) but its calls are still clamped to 32,000 — #1261.
- **#115's demand trigger has NOT fired.** Live DB: **0** Drive *folder* URLs, **0**
  `needs_oauth_reauth`. The 50 Drive/Docs records are opaque `/file/d/` links = **#871's** population.
- **The #916 deferral chain STILL has zero measured instances.** `stage5_ingest_deferred` = 0
  corpus-wide, `batch_00058` included (correctly — `resolved == total` left nothing to defer). Real as
  code (`server.py:1974-1985`), never fired in production. Its falsifier is still owed.
- **Stage-5 state is DISTRICT-scoped, not batch-scoped.** `record` has no batch column, `label` keys on
  `rec_key`, `ingest_batch(district_ids)` already loops per district. **42% of districts (73/172, max
  6) sit in >1 batch.** A batch is a *selector that expands to districts*, never a scope of its own.
- **`districts.schools_count` is VESTIGIAL — never trust a read of it.** NULL for all 17,842 rows,
  never written (the CCD ingest's constructor omits it), never read. The in-scope school count is
  `nces_school_counts` in each Stage-1 batch receipt, from `school_sampling.school_index()`.

**Next (RESUME HERE — 2026-12-28).** The next chunk is **S, the Stage 5 refactor**. Read the plan note
(§4 build table, §7 open questions) and the epic #1139 body first — together they are a complete cold
start. A (#1022 T6) and B are parked.

**S. Stage 5 refactor (epic #1139) — Ian spot-checks instead of tagging (REQ-168).**
1. **Ian: merge #1288**, reading its "A bar that moved" section (blind rate restated 27 to 32 of 306,
   reconciled unit by unit). Then **Ian: Stage 5 re-ingest** (`GETTING_STARTED` §3a) so existing records
   carry `roster_coverage`; then `…/2026-12-05-record-coverage-stored-set-measure.py` checks stored vs
   derived (C1 prints NOTHING MEASURED until then). The re-ingest changes the `data` fingerprint of
   practically every record (#1294).
2. **Ian: decide #1285** — retry the pinned screen once, unpin (the configuration the scorecard was
   measured on), or re-pin after a small agreement check. Then B1 (#1134): the shadow screen on
   `batch_00058`, the acceptance replay, and **Ian sets the pass mark**. C2 (#1135, gate@5 auto) waits on it.
3. **Unblocked for Claude now:** E1 remainder (#1136: hidden-panel view #685, flat-file parity, first
   production reader #1181) and building E2 (#1137, suppress-then-count) on the 181 sidecars in
   `data/cache/dom-sidecar-recapture/batch_00058-20261205/`. Measuring E2 needs labelled sidecars (Ian's
   call; the 12-05 recapture met Cloudflare at Old Rochester `2509150` and Orangeburg `4503910` — never
   retry those). Also unblocked: the measurement #1242 needs before hub-from-coverage is built.
4. **D0 (#1277) — Ian draws the Stage 6→7 flow** (draw.io XML in `docs/diagrams/`, each version
   committed and read back as numbered steps). The larger measured loss is there (#1217, #681, #712).
5. **No NEW Stage 1 batch until E1 and E2 are live** (Ian, 2026-12-05). gate@8 and Stage 9 stay
   conservative (no band-by-band writes, gate@8 manual); a screen disagreement HOLDS a record without
   blocking its district.
- **Rules that are decided — do not re-derive (plan §2):** scripts rank and the council screens only the
  top-ranked representation, verdict per record, no approval shopping; two cross-family voters, no
  judge, disagreement HELD for spot-check; school names and keywords are never gates; the council's
  input is never trimmed; text first, images only to fill a band hole and only with human approval; no
  paid school-lister; hub-first stays (REQ-116), with the hub rule measured before it is built.
- **Proposed, NOT confirmed (plan §6):** every REQ amendment, including #1276 (no incorporation unless
  every served band is complete or a logged override — not coded today). `screen_verdict` and
  `screen_call` belong on the precious-state list once Ian adds them.
- **Ian's open housekeeping calls:** whether `data/acquisition/stage5_screen/receipts/` (untracked; 2
  spend-bearing receipts) is tracked like `council_lab/receipts/` and `extractions/`, or gitignored —
  don't sweep it into a commit meanwhile; and the stale agent worktrees under `.claude/worktrees/`
  (`agent-a210…` still holds the `feat/stage5-record-coverage` branch checkout).
- **Spend:** development allotment $2.7353 of $8 used; screen operating spend about $0.05 (caps in
  `budget.json`). `--spend` runs are Ian's unless he authorises one.
- **Worktree agents** reach the governance DB via built-in defaults but NOT the LCT DB (it needs the
  main checkout's `.env`, never to be given to a worktree): the main session runs LCT-DB scripts.

**A. #1022 → school-file band teacher scopes (epic #724).** Design of record:
`docs/technical-notes/production-quality-control-research/2026-11-01-school-file-band-scopes-plan.md`
(Revised Design block, "GenEd band variants", "Pre-K without a school key"; roadmap T1–T11; acceptance
A1–A7). METHODOLOGY stays present-state and gains the scopes only at T10.
1. **T6 (#1040) — derive `lea_school_staffing` / `lea_band_staffing` / `lea_grade_teacher_fte`** from the
   loaded `ccd_school_staffing` + `ccd_lea_059`: one function with `method_version`, the pipeline's own
   school bands (`grade_bands.primary_bands_for`; single-band schools whole, combined split by grade),
   D3 Pre-K (LEA-reported FTE, allocated by school Pre-K membership), D4 coverage, D5 unattributed FTE.
   - **Key-less districts (R1–R7, all decided):** no state gate; "outside" only when Σschool = LEA total
     − Pre-K within 0.1% in BOTH this vintage and the previous one; otherwise subtract at PK-offering
     schools (else elementary-band) ∝ teacher FTE BEFORE the grade split; Pre-K > hosts' FTE → no clip,
     elementary band unpublished + flagged; bounds derived (`GREATEST(0, pk − unattributed_fte)`), not
     stored. Measured by `…/2026-11-04-keyless-prek-measure.py` — import its universe rules, don't re-spell.
   - **Migration 035 ships with T6:** `lea_school_staffing.pk_membership` nullable (NULL when key-less),
     new `lea_pk_membership` (LEA-file count; `pk_zero_with_students` reads it). Declare in migration AND
     model (PR #641 invariant); T7's `chk_staff_scope` becomes 036. #1088 item 3 (run grouping,
     `method_version` vocabulary, LEA-input sha) is T6's to settle.
2. **Then T7 → T8 → T9 (stop for Ian's adoption call) → T10 → T11**, one PR each, Ian merging.
3. **#1023 phase 3** — retire the LEA pair once #1022 validates.
4. **Open nearby:** #1086 (item 3), #1092 (MA enrollment refresh — Ian's call), #1045, #1047 · #1018 ·
   #1019 · #1020 · #1021 · #1033 · #940 · #1004 step 2 · #1006. Infra: #941 · #938 · #935 · #936 · #937.
- **Review practice (Ian, 2026-11-03):** `/code-review … --max-findings all`; every verified finding is
  filed as an issue; one closing keyword PER issue in a PR body (`closes #1, closes #2`).

**B. Pipeline (parked behind S; resumes where 08-26 left it):**
1. **`batch_00058` gate@5 — tagging is PAUSED; it is S's first fresh population (shadow screen, then spot-check).** 12 fresh districts, 252 records; the **first
   unlabeled records to face the #828/#829/#865/#872 scoring**. Expected shapes, not regressions: the
   three single-school charters are thin by district shape (`2600296` 2 records, `3600049` 2,
   `4200018` 3), so a `manual_flag` there is ordinary. **One live finding to look at:** Alhambra
   `0600153` has 2 unusable docs, one of which is `ausd.us/apps/bell_schedules/printerfriendly.jsp` —
   every reader tier recovered ~100 chars; looks like a printer-friendly endpoint that needs query
   params. Not a pipeline defect; if the shape recurs it is a discovery-quality issue worth filing.
2. **Then Stage 6→9 for `batch_00058`.** #717's already-extracted delta should hold nothing (no prior
   production run for these districts) — that is its first clean-population test. **Note #947 landed
   meanwhile:** hub-winner selection is now order-independent (`record_order()` + a total key); the
   measured effect on existing frozen handoffs was nil (Lewiston unchanged, Elmbrook's two identical
   A-tier hubs now tie-break on `rec_key`).
3. **#620 stays OPEN until all 27 are written** (Ian, 08-25). **16/27.** The 11 left: **gate@8 review
   (4)** Orange · Cleveland · West Ada · Lincoln; **gate@5 tagging (6)** Baldwin · both New Havens ·
   Cedar Rapids · Mobile (69 of 141 unlabeled) · Lewiston (25 of 35); **blocked (1)** Broward, on #686.
   **Orange is `output_overflow`** (6 accepted / 118 unresolved — Council-Lab-gated, see #823, NOT a
   review error); **Cleveland returns a degenerate fact** (0 accepted, twice on 08-25) — **check #707
   before re-dispatching** or a re-send yields the same nothing.
4. **Path to epic #92:** #614 (REOPENED — never built: no `stage9view`, no `stage9.js`; re-scope to the
   REPORTING half, since #682's auto-write means approved/written sit at parity). Then #640 + #625,
   then **#617 closes at #620's 27th write**. #708 re-check AFTER — fresh extractions widen its thin
   `identity_json` coverage on their own.
5. **#723 track:** #622 → #645 → #624, plus #901. #622 owns BOTH renames + #623's resolver and inherits
   three named pins. **#645 to watch:** the frozen handoff's per-record payload is the SPEND path's only
   sent-rep source. **#901's trap:** enumerate the 20 undeclared consumer edges or grandfather them.
6. **Console/measurement queue:** **#922** (Settings re-ingest pane — its design content is the GLOBAL
   lock; `_acquire_batch_run` serializes per batch only) · **#923** (label-orphan visibility; 193
   orphans, 81 carrying human work, all `3173740` Millard — `--assert-floor` CANNOT see the loss, it
   joins `record ⋈ label`) · **#921** (the ingest trigger; narrowed to recovery) · #888 (RE-MEASURE
   first) · #887 · #890 · #260 · #449.
7. **Blocked on Ian's design calls:** #685 (the naive reveal recovered NOTHING — the vendor open-state
   class and `max-height` are load-bearing) · #871 (the gate must be able to KEEP an off-domain document
   first; also gates #115) · #917 (5→1 is per-BATCH but realized per-DISTRICT) · epic #80's live-spend
   experiments (#823-#825).

**Resume essentials:** `source .venv/bin/activate` (the project `.venv` is the ONE env — the git hooks
prefer it and the pre-push refuses a stale one, #955) · `pip install -r requirements.txt && pip install
-e .` · `docker-compose up -d` (Docker Postgres 16.15 — never `brew services`) · verify with
`lint-imports` (expect 5 kept / 0 broken) + `pytest -q -m "not integration"` (3346 passed, 1 skipped on main);
add `pytest -q -m govdb` (425) and `npm test` in `infrastructure/scraper` (131) when touching those
layers. Console: `python3 -m infrastructure.acquisition.process_governance.server` → :8005 (scratch
servers on **:8015**). Expected counts live in `GETTING_STARTED.md` §3 — their ONE home; §3a carries the
verified precious-tables `pg_dump` (it runs **inside** the container and must redirect with `>`, never
`-f`). Newest full backup of BOTH DBs, restore-verified (MATCH, 90 tables):
`data/backups/snapshot-20261201T050212Z/` (`python3 -m infrastructure.database.snapshot export --verify`
makes a new one). Older: precious `data/backups/precious-20261029T134609Z.sql`, LCT
`data/backups/lct-pre-ccd-load-20261103T212721Z.dump` (`pg_dump -Fc`; the last restore-verified one is
`lct-pre034-20261103T211805Z.dump`; all gitignored). Governance DB import is
`from infrastructure.acquisition.common import db as gdb` (NOT `gov_db`); every engine URL goes through
`infrastructure/utilities/db_url.py` (driver pinned to psycopg 3, auto-prepare OFF — never build an
engine around it); the LCT calc's DB rows come ONLY from `infrastructure/utilities/frames.db_records`.
Council configs at `common/config/council_configs.json`. Batch health check:
`python3 docs/technical-notes/production-quality-control-research/2026-08-25-batch44-ingest-recovery-measure.py <batch_id>`.
Stage-7 tests build SDK errors via `tests/openai_fakes.py` (the real SDK, never a hand-rolled exception).

Ian drives the console; prepare and verify, don't execute stage runs (Stage 9 CLI, the #716 replay, and
the read-only measurement scripts are the exceptions). *Falsifier unchanged: if any district needs a
hand-edit or a re-adjudicated gate@8 call, the mechanism is wrong — fix the pipeline, not the district.*

**Standing method rules** (the operative rules; consolidated instance catalogs + per-instance
detail now live in `docs/PROJECT_HISTORY.md`'s 2026-08-24 entry and the dated entries it indexes):

- **Measure the thing before fixing it** — 19 instances of an issue's (or review finding's)
  proposed fix overturned by measurement (#691 → #885; +`batch_00044`'s misattributed strand and
  `districts.schools_count`, a column documented but NEVER written — confirm something WRITES a
  value before reading meaning into it). Re-read an issue's premises against
  today's code before implementing (#672); a "design question" can be a wrong predicate (#671);
  close unreachable-in-practice findings as not-bugs WITH pins (#852/#868); re-run the measurement
  after the fix it motivated; before calling a divergence a bug, check whether it is INTENTIONAL
  (#841); a fix can remove a failure's VISIBILITY instead of the failure (#792); a marker without
  a consequence is decoration (#793).
- **Implemented-twice drifts** — 12 instances (+#926: a standing watchdog carrying its own copy of
  the timeout predicate, stale the moment #924 added a second exception name). An exception TYPE is
  a load-bearing interface: changing which one escapes is an API change, and a string-matched
  exception name is a drift waiting to happen (#924). ONE exported function in the base layer per rule
  (REQ-182), never a test locking two copies into agreement; a CLIENT mirror counts as a call site
  (pin it member-for-member); an identity assertion locks the FUNCTION, not its INPUTS — the input
  construction must be one function too, asserted at the call sites (#846).
- **A measurement that cannot fail is not a verdict** — 12 shapes (+a check for a filename REQ-164
  had retired; an `awk` verifier whose terminator never matched, so it could not SUCCEED; and a
  verdict hard-coded to one of its own two legitimate paths, which called the correct answer
  "unexpected" on the first healthy batch it saw — a verdict must be a function of the state, not
  of the author's situation when writing it). Every measurement script carries
  an explicit `NOTHING MEASURED` verdict instead of a green zero on an empty sweep; score on the
  axis that decides the question and measure the COMBINED effect; an identity assertion about
  CONSTANTS proves nothing about BEHAVIOUR (#866).
- **Blast radius is part of the fix** — commit the rerunnable script, never the recollection
  (#865/#870); a reassuring sentence in a comment is a claim — measure it or delete it. A
  measurement script is EVIDENCE held to the standard of what it measures: import the production
  predicate, never approximate it (#879), and a PROXY must have the property under test (#873).

**Schema invariant (bit us on PR #641):** a `_PRECIOUS_ALTERS` column's DDL must be declared TWICE,
identically — a SQLAlchemy `default=` never reaches the DDL, so a fresh `create_all()` DB diverges
from a migrated one and fails raw `text()` INSERTs **on CI only**. Always pair with `server_default=`.
Enforced DB-free by `tests/test_precious_alters_parity.py`. **Verify a new precious column against a
THROWAWAY governance DB — the local migrated one tests the path that isn't broken.**


---

## Current Data Years

**Current School Year:** derived automatically (July-1 rollover) by
`infrastructure/utilities/school_year.py:current_school_year()` — the single source of truth,
never hand-bumped (2026-27 as of this writing). `NCES_PRIMARY_YEAR` in the same module IS
hand-bumped, on ingest of a new CCD (a data event), verified against `lct_calculations` rows.

### Data Year Strategy

| Data Type | Year | Notes |
|-----------|------|-------|
| Primary dataset | 2024-25 | NCES CCD enrollment/staffing (ingested + LCT-calculated 2026-07) |
| Bell schedules | current → 2023-24 | Post-COVID acceptable, search current first; the REQ-026 blend window (span ≤ 2 start-years) arbitrates per calculation |
| COVID exclusion | 2019-20 through 2022-23 | Never use - abnormal schedules |

**Search Order:** current school year first, then back to 2023-24 (all post-COVID)

---

## Database Quick Reference

```bash
# Bell schedule count (source of truth)
python3 -c "
from infrastructure.database.connection import session_scope
from sqlalchemy import text
with session_scope() as s:
    print(s.execute(text('SELECT COUNT(DISTINCT district_id) FROM bell_schedules')).scalar())
"

# Query enrichment status
python -c "
from infrastructure.database.connection import session_scope
from infrastructure.database.queries import print_enrichment_report
with session_scope() as session:
    print_enrichment_report(session)
"
```

**Key Tables:** `districts`, `bell_schedules`, `state_requirements`, `lct_calculations`, `state_district_crosswalk`

---

## Essential Commands

```bash
# Calculate LCT (recommended)
python3 infrastructure/scripts/analyze/calculate_lct_variants.py

# Run SEA integration tests
pytest tests/test_*_integration.py -v

# VERIFICATION - Run after enrichment!
python3 infrastructure/scripts/verify_enrichment.py --quick
```

### Architecture & code-exploration tools (use these to read/verify the codebase — REQ-098)
These are installed (dev-deps) and are the project's standard way to map dependencies and enforce
layering — reach for them before writing or verifying any "what depends on what" narrative:
```bash
lint-imports                 # enforce the acquisition layering contracts (config: pyproject.toml); expect "5 kept, 0 broken"
python3 -c "import grimp; g=grimp.build_graph('infrastructure'); \
  print(sorted(g.find_modules_directly_imported_by('infrastructure.acquisition.stage1_queue.queue_batch')))"
                             # grimp: query the real import graph (what a module imports / is imported by)
vulture infrastructure/acquisition .vulture_whitelist.py    # dead-code sweep vs the audited baseline
                             # (a finding = NEW since 2026-08-17: prove it reachable + whitelist, or delete it)
cd infrastructure/scraper && npm run lint:deps   # Node (.mjs) side — depcruise over the flat *.mjs (no lib/ dir)
pytest tests/test_arch_manifest.py    # cross-boundary FITNESS functions vs arch-manifest.json (#124)
```
> **Caveat (the recurring lesson):** the import tools see **Python/Node imports only**. They do NOT see the
> *environmental* dependencies that often matter most — NCES CSV files read by path/year, **LCT DB
> tables** accessed via the ORM, `subprocess`/`claude -p` calls, OpenRouter API hosts. After the import
> graph, **read the code** for those edges. (Toolchain rationale: `PIPELINE_GOVERNANCE_AND_STATE.md` §10.)
> **`arch-manifest.json` + `tests/test_arch_manifest.py` (#124) now close part of this gap:** the declared
> ground truth for the cross-boundary edges (external processes, guarded entry points, client↔server rule
> literals, stage receipts), enforced as fitness functions. **When you add such an edge, update the manifest**
> — that edit is the review surface, and the suite fails on an undeclared one.

---

## Key Files

| Task | File |
|------|------|
| **Acquisition pipeline (canonical map)** | `docs/ACQUISITION_PIPELINE.md` |
| **Per-stage present-state design notes** | `docs/technical-notes/acquisition-pipeline-stage-design-notes/STAGE*_DESIGN.md` |
| **Live pipeline code** | `infrastructure/acquisition/` (stage1_queue/ … stage9, process_governance/ console) |
| Extraction leaderboard + costs | `docs/technical-notes/learning-loop-reports/EXTRACTION_BENCHMARK_FINDINGS.md` |
| Council design research | `docs/technical-notes/models-and-council-composition/LLM_COUNCIL_RESEARCH_2026-06.md` |
| Decisions, lessons, project history | `docs/PROJECT_HISTORY.md` |
| Data methodology (incl. SPED, QA dashboard) | `docs/METHODOLOGY.md` |
| Database setup | `docs/DATABASE_SETUP.md` |
| SEA integration guide | `docs/state-integrations/SEA_INTEGRATION_GUIDE.md` |
| LCT calculation | `infrastructure/scripts/analyze/calculate_lct_variants.py` |
| Database migrations + ledger | `infrastructure/database/migrations/` (`migrate.py status`) |
| Database queries | `infrastructure/database/queries.py` |

---

## Load Additional Context When Needed

This is the core briefing. Load the right doc for the task:

| Context Needed | Load File |
|----------------|-----------|
| Decisions, lessons, history | `docs/PROJECT_HISTORY.md` |
| Dev setup, workflow, testing, commands, conventions | `docs/GETTING_STARTED.md` |
| Database setup + schema | `docs/DATABASE_SETUP.md` (schema authority = `infrastructure/database/models.py`) |
| Data sources, SEA integrations, ID crosswalks, complex districts | `docs/DATA_SOURCES.md` · `docs/state-integrations/SEA_INTEGRATION_GUIDE.md` |
| Data methodology (LCT, sampling, exclusions, temporal) | `docs/METHODOLOGY.md` |
| The acquisition pipeline + per-stage design notes | `docs/ACQUISITION_PIPELINE.md` (map) → `docs/technical-notes/acquisition-pipeline-stage-design-notes/STAGE*_DESIGN.md` |
| Governance / state model / gate model / console | `docs/technical-notes/PIPELINE_GOVERNANCE_AND_STATE.md` |

**Token Efficiency:** load only what the task needs.

---

## Critical Rules

Data rules 1-5 are enforced in code (`COVID_EXCLUDED_YEARS`, the WAF one-attempt predicate, the
temporal-span migration check) and restated in `GETTING_STARTED.md` §Critical Rules. The two that are
purely behavioural — and therefore only live here — are 6 and 7.

1. **Docker Required**: `docker-compose up -d` before any DB operation. Never `brew services start postgresql` — `.env` points at Docker's Postgres.
2. **COVID Data Exclusion**: Never use 2019-20 through 2022-23 data
3. **Security Blocks**: ONE-attempt rule for Cloudflare/WAF-protected districts
4. **Temporal Validation**: Data from multiple sources must span ≤3 years
5. **Raw Data**: Never modify files in `data/raw/` (convention — nothing mechanically stops you)
6. **Data Verification**: ALWAYS verify data exists in the database before claiming enrichment counts. Never trust dispatch documentation without database verification.
7. **Research before implementing**: When a task involves a non-trivial design decision, an unfamiliar
   failure mode, or a pattern this codebase hasn't established a convention for (state-machine/invariant
   design, a new library, a class of bug just hit), do a web search *before* writing code — not only
   after a bug or a code-review finding surfaces it. Goal: prevention over correction — spend a small,
   cheap search now to avoid a larger token/time cost fixing it later (a wrong implementation, a review
   round-trip, a CI failure). Cite what you found and how it shaped the approach, the same as any other
   research. This does not replace reading this codebase's own conventions first (CLAUDE.md, the
   `docs/technical-notes/` design notes, existing code in the area) — check those before an external
   search, since a local precedent usually beats a generic pattern.

---

## Technical Reference

- **Crosswalk table**: `state_district_crosswalk` - single source of truth for all state mappings
- **SPED baseline**: the 2024-25 set (IDEA personnel 2023-24 + child count 2024-25, CRDC/CCD 2023-24; 5-21 band; CRDC-own LEA denominator) — `SPED_BASELINE_YEAR`; its component years are windowed by REQ-026 (exemption retired 2026-10-31, #1003). 2017-18 rows stay side by side in the baseline tables
- **Acquisition pipeline**: the stage-based per-school pipeline in `infrastructure/acquisition/` — see `docs/ACQUISITION_PIPELINE.md` (the retired Crawlee+Ollama API/scraper was archived 2026-06-25 to `data/archive/crawlee-ollama-era-superseded-20260625/`)

For detailed reference, load the appropriate appendix above.
