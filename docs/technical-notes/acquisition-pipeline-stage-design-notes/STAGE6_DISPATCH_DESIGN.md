# Stage 6 — Dispatch: present state & decision log (REQ-101)

> **Authority:** Stage 6's purpose/boundary, the council config model, routing, cost estimation, the
> immutable dispatch artifact, and the gate@6 console — what the code does today. §0 maps the code (the
> ground truth); §1–§4 hold the design rationale, with items still genuinely open flagged inline (chiefly
> council **composition**, which awaits the measurement lab).
> **Audience:** anyone building on or debugging Stage 6; anyone tracing a dispatch's routing/pricing/identity.
> **Companions:** the Stage-6 **user stories are inline in §4**; `docs/technical-notes/models-and-council-composition/LLM_COUNCIL_RESEARCH_2026-06.md`
> (diversity > count, cross-family consensus, judge > voter, cost cascades); `EXTRACTION_BENCHMARK_FINDINGS.md`
> (model leaderboard + measured costs); `STAGE5_FILTER_DESIGN.md` (upstream); `STAGE7_EXTRACT_DESIGN`
> (downstream); `PIPELINE_GOVERNANCE_AND_STATE.md` §11/§12 (cross-stage architecture authority).
> **Update this when:** Stage 6's code behavior changes. Design turns and superseded approaches belong in
> §6 (Provenance / decision log), not here.

**Status: BUILT to the Stage 6→7 seam.** Stage 6 reads the Stage-5 release decision from the DB, routes
each representation to a council, prices it, freezes an immutable dispatch, records the dispatch, and
assembles the OpenRouter requests — the `stage6_handoff` package itself **stops before the paid call**
(routing/pricing/freeze only; that boundary is real and important — §1). But the **gate@6 console** is
also where a human fires the paid Stage-7 run directly: a "Run extraction ▶" control on the frozen-handoff
detail pane (#152, built pre-2026-07-11) starts Stage 7's council extraction as a background job from the
console itself — see §0's run-extraction row + §0b for the current console architecture (rebuilt
2026-07-13 around a persisted draft dispatch). So "Stage 6 never makes the paid call" is true of the
package, not of the operator experience end-to-end. `gate@6` is live in the console (manual approve; a
preview→freeze identity check closes the staleness gap — §0/§0b).

**`dispatch_type` (production|benchmark) is LANDED (epic #617/#618), and its freeze guard REFUSES, never
coerces — but the CURRENT OPEN BUG is that the selection logic feeding the guard is provenance-blind,
actively blocking the #620 campaign's first production dispatches as of 2026-07-28 (issue #679, open).**
See §0/§0b (`dispatch_type` as a first-class draft/handoff attribute) and §3E-adjacent coverage of the
freeze guard for the mechanism, and the new §679 callout under §3B for the open bug itself.

---

## 0a. Receipt from prior stage / Handoff to next stage

**Receipt from prior stage:** the Stage-5 release decision, read directly from the governance DB
(`record`/`representation`/`label` + `release.decide`) — `filtered.json` is the human-auditable receipt of
that decision, never the transport.

**Handoff to next stage:** the immutable `handoff_<hash>_<timestamp>.json` (the assembled, priced,
routed dispatch package) + the precious `handoff` index row + a `dispatched` state_event are Stage 7's
input. A per-district `stage6_dispatch` audit receipt (REQ-164, 2026-07-22 — always-stamped via
`common/receipts.py::write_receipt`, written right after `HND.write`) also lands in the capture dir,
projecting that district's slice of the dispatch package and pointing at the authoritative handoff
file — audit/recovery only, never read as Stage 7's input. Stage 7's council extraction runs against the frozen package; everything it needs (routed
council per representation, per-model prompts, the capture-fidelity flag, the harvest-slice page range) is
assembled here so Stage 7 never has to re-derive routing decisions. That paid run can be triggered two
ways: Stage 7 running standalone against the frozen handoff, or — the same code path — the gate@6 console's
"Run extraction" control firing it directly (§0's run-extraction-background-job row).

---

## 0. As-built (code is ground truth)

The Stage 6 package is `infrastructure/acquisition/stage6_handoff/` (pure, `common`-only imports — independent
of the other stages, enforced by import-linter) + the app-layer bridge in `process_governance/`. Built
slice-by-slice; **141 tests** across `test_stage6_*.py` (councils 20, package 10, cost 9, routing 9, handoff_api
8, handoff_artifact 8, dispatch 6, requests 9, dispatch_bridge 22 — the last jumped from 4 with the #540/#83
dispatch-hold-pass work and its #543-#547 review-round hardening; plus the console-redesign draft suites
draft_store 22 + draft_api 18, §0b; incl. govdb Postgres) + a live end-to-end dispatch.

| piece | code | what it does |
|---|---|---|
| council registry + validator | `stage6_handoff/councils.py` + `common/config/council_configs.json` | config-as-data councils; a HARD diversity rule (2 voters / 2 families → 3rd-family judge) **and** a prompt-resolution check, validated on load. Seeds: `low-cost-text`, `image`. `FAMILY_ALIAS` normalizes uncatalogued `mistralai/*` model ids to the `mistral` family (fable review issue #36 — an uncatalogued id used to fall back to the raw prefix, letting two Mistral voters pass the cross-family check); `validate()` now hard-refuses any voter/judge not in the family catalog at all |
| routing | `stage6_handoff/routing.py` | per-rep → council(s), **data-driven off each config's `input_kinds`**; the capture-fidelity gate (`visual_text_gap` → vision council, `fidelity_suspect=True`, never auto-accept on agreement — the New Haven lesson) |
| cost estimator | `stage6_handoff/cost.py` + `common/config/council_cost_model.json` | per-council $ = voters + escalation·judge; reads a config-as-data cost model with `provenance`. Ships a labeled **bootstrap** (flat per-call); the token×**live-OpenRouter-price** split is designed (§3C), not yet wired. The bridge now populates `n_schools` (from `intended_schools`) and `n_bytes` for binary reps (issue #55) — the inputs the future measured model needs; bootstrap dollars unchanged |
| package assembly | `stage6_handoff/package.py` | release decision → routed + priced in-memory dispatch package (pure). Carries `pages` (the harvest-slice page range) through to the frozen doc (issue #38 — it used to drop at this step, so Stage 7 would have read the whole handbook PDF instead of the materialized slice). An unknown per-rep council override now **raises**, naming the bad id, instead of silently falling back to auto-routing (issue #54). **Stamps each rep's `overflow` verdict (#822/REQ-175)** — after routing resolves: can the council we just chose actually *emit* this rep's estimated output? Computed pre-flight from the rep's size signals + the council's membership (the weakest member's usable window, voters **and** judge) through the base-layer estimator (`common/model_families.rep_overflow`), feeding it the same inputs the paid call will carry — content **plus the council's system prompt** (`system_prompt_chars`, the max across members), shaped by kind. Tri-state and always present: `True` overflows, `False` fits, `None` un-assessable (a binary/image rep has no countable clock times). Rendered as a per-rep badge at gate@6 with a distinct un-assessable rendering that is not styled as "fits" — the human sees, before spend, that a rep is structurally un-servable by the council it was routed to |
| release→routing bridge | `process_governance/stage6_dispatch.py` | reads the DB release decision (`release.load_district_records`/`decide`), enriches reps with size signals, assembles; the one module that imports **both** stage5 + stage6 (the §12 independence contract). The `district_status.json` backup export now happens only **after** the handoff file write succeeds (issue #39 — it used to export flushed-but-uncommitted events before the file write, so a failed write could leave phantom `dispatched` events in the git-swept backup) |
| immutable artifact | `stage6_handoff/handoff.py` | `handoff_<hash>_<ts>.json` under `data/acquisition/handoffs/`; a **price-independent** content-identity hash (which also folds in the `verified_only` mode and, since #618, `dispatch_type` — `_identity()` calls `common/benchmark.py::effective_dispatch_type(package)`), now **order-insensitive** — districts/records/reps are sorted before hashing, so the same selection made in a different order hashes identically (issue #52). `write()` refuses to overwrite. `package_identity()` exposes the hash publicly for the preview→freeze check below. Folding `dispatch_type` into the same identity function that already backs the #37 preview→freeze staleness check means a type flip between preview and freeze 409s automatically — no new machinery needed (§0's "free win") |
| dispatch-type guard | `process_governance/stage6_dispatch.py::benchmark_reps_in_package` / `assert_dispatch_type_allowed` | epic #617/#618 (landed, `bcb4e26`): `DispatchDraft.dispatch_type` (`stage6_handoff/draft_models.py`) and `Handoff.dispatch_type` (`stage6_handoff/models.py`) are real `NOT NULL DEFAULT 'production'` columns, declared identically in ORM + DDL (the `_PRECIOUS_ALTERS` invariant). **REFUSE, never coerce** (a design correction from an earlier draft that would have force-flipped the whole dispatch's type off a single benchmark-provenance rep — a district could then never again compose a production dispatch, breaking mobility): `to_view` reports `benchmark_reps` on the draft so the console can render a warning naming the offending `rec_key`s (mirrors `missing_from_release`) WITHOUT blocking the draft from being viewed/edited; `assert_dispatch_type_allowed`, called at freeze, REFUSES while `dispatch_type='production'` and any selected rep carries benchmark provenance, naming the offending reps — the human either deselects them or flips the whole draft to `dispatch_type='benchmark'` (`POST /api/dispatch/{draft_id}/edit` op `set_dispatch_type`). Confirmed working live 2026-07-28 against `draft_00004` (correctly reported 9 benchmark-provenance reps blocking freeze, by `rec_key`). **Widened to cover ALL freeze paths (#644, closed):** the guard was originally called at only the normal gate@6 freeze site; the two gate@7 back-edges (`stage7_execute.py::_bundle_alternate`, `::_dispatch_recover_band`) called `HND.freeze(...)` directly and could have minted a production dispatch containing injected `gt://` reps. Fixed via a `_refuse_benchmark_reps` adapter at both sites (`stage7_execute.py`), and a fitness test (`tests/test_benchmark_predicate.py::test_every_freeze_call_site_is_preceded_by_the_provenance_guard`) that walks the AST of every function containing an `HND.freeze` call and asserts the guard precedes it — the durable fix targets the *class* of bug (a missing call site), not just the two found instances. **gt:// reps are BADGED, never filtered from view** (#662 decision 4, confirmed settled 2026-07-28) — auditability requires the reviewer to see what exists; only the DEFAULT SELECTION for a production dispatch should exclude them, never their visibility, and that default-selection exclusion is NOT YET BUILT — see #679 below |
| already-extracted delta | `common/extraction_delta.py::already_extracted_reps` + `stage6_dispatch.district_release_input`/`build_handoff_package` | **#717/REQ-186 (2026-08-23/24).** THE one predicate (REQ-182) for "has this rep already been bought by a prior PRODUCTION run" — grain `(rec_key, file)`, never district (a 7→6 alternate-rep re-dispatch or a #473 recover-band re-send is a DELIBERATE re-buy of a different/named rep, not waste). Rule (measured, not guessed — the simpler "subtract reps from error-free runs" was tested and rejected: `extraction.n_errors` is per-(district,handoff), so one errored rep would re-admit its whole run): a rep counts as already-extracted if it was `send`-decided in a prior production handoff receipt that actually ran, UNLESS that run errored AND the rep left no `school_fact` row — a fact row is per-rep proof and outranks the run-level error flag. Runs **LAST** in `district_release_input`, after prefer-recent/sibling-variant/hub-priority (opposite ordering from the #679 eligibility pass, which runs FIRST because ineligibility is structural — already-extracted is a property of history, so it may only shrink the price of an already-elected send, never change which rep wins). A record with one bought rep and one never-sent rep sends only the unread one (`already_extracted_partial` sidecar, #912, server-computed); a record fully bought holds with reason `already-extracted:prior-production-run`. **`redo` opt-in (#717 base build; console-reachable since the #903-#912 review round):** a per-draft boolean (`dispatch_draft.meta_json["redo"]`, no migration — `draft_redo`/`set_redo` in `stage6_draft_store.py`) that skips this pass entirely for a deliberate re-extraction (a changed council, a distrusted value, the #689 gate@8 8→6 send-back route landing on a cleanly-extracted district). Declared once for the whole draft, never per-district (per-district re-extraction already has two purpose-built homes: the 7→6 bundle and gate@8 recover-band). **`redo` is frozen into the handoff identity hash** (`handoff.py::_identity`, alongside `dispatch_type`/`verified_only`) and the receipt doc, so a redo flip between preview and freeze 409s via the existing #37 staleness check for free, and the frozen receipt alone answers "was this a redo?" Never applies to a benchmark dispatch (which exists to re-extract by design). **The 7→6 bundler consults the same predicate (#904):** `stage7_execute.py::_bundle_alternate` merges `already_extracted_reps` into its own already-failed-file exclusion set before picking an alternate, so it can no longer re-offer a rep an unrelated LATER production run already bought — a directive raised before that run has no other way to see it. Console: `static/stage6.js` renders a dedicated held-row block per reason (no generic fallback — an unpinned reason string is invisible), a redo toggle beside verified-only, and a cost-preview split (new spend vs. `usd` avoided by the delta). Degrades, never fails open-ended: an unreadable/wrong-shaped receipt falls back to the DB's fact evidence rather than 500ing the whole multi-district preview (#907) or stranding a district. |
| dispatch record | `stage6_handoff/models.py` (precious `handoff` table) + `stage6_dispatch.record_dispatch` | the index row + a per-district `dispatched` gate@6 `state_event`, recorded **atomically on one session** (current_state is a view); the file is written **last** so a DB failure rolls back cleanly. An empty effective selection now **refuses** rather than freezing a 0-district handoff (issue #53). **Calibration hook (REQ-121/#210, built 2026-07-10):** the same session also writes a `calibration_event` row per district — the proxy is `n_send` (records that actually dispatched a rep, not merely decision-labeled `send` with none — a #218 review fix), the human decision is accept-only by construction (a district not selected leaves no row). Weak by design (auto is near-tautological here — see `PIPELINE_GOVERNANCE_AND_STATE.md` §11b) but logged for a forward-accruing corpus |
| request assembly (the seam) | `stage6_handoff/prompts.py` + `requests.py` | the ported extraction prompt (reads TIMES only, REQ-054) + a vision variant; `plan_requests` (the first-pass voter calls; judge deferred to Stage 7) + `build_request` (materialize) — the **package** stops here; it never issues the POST. `pages` now flows through to the plan (issue #38) |
| gate@6 console | `process_governance/server.py` (`/api/dispatch*`, `/api/handoffs/{handoff_id}`, plus the retained `/api/handoff/{candidates,councils,preview,dispatch,inspect}` escape hatch) + `process_governance/stage6_draft_store.py` + `static/stage6.js` | **Superseded by the 2026-07-13 redesign — see §0b for the current architecture** (a persisted, reopenable **draft dispatch**: unified left-pane list of drafts + frozen dispatches, an always-populated editable/read-only center pane, server-persisted district selection + council overrides + verified-only mode, a receipt-derived `origin` badge). This row is kept only as history: the original build (2026-06-30 merge) shipped an ephemeral client-side selection — pick send-eligible districts (`n_send`/`n_verified`/`n_hold`) → **Preview** → **Approve & freeze**, with district removal as *client-side-only* preview editing (no server endpoint) and a flat recent-dispatches list. The **preview→freeze staleness check (issue #37)** and the **already-dispatched indicator (#171)** both survive unchanged in the new architecture (§0b) — just relocated onto the persisted draft. `serve_file`/`inspect` still resolve `source=="harvest_slice"` reps via `resolve_harvest_slice()` (new-location-first, legacy fallback). **Run-extraction control (#152):** now lives on the frozen-handoff detail pane (§0b) — see the dedicated row below |
| **run-extraction background job (#152)** | `process_governance/server.py` (`_EXTRACT_JOBS`, `POST /api/extract/{handoff_hash}/run` at `extract_run`, `GET /api/extract/run/{handoff_hash}` at `extract_run_status`) | fires the actual **paid Stage-7 call** (`R7.run_council_streaming`) directly from a dispatched handoff, in a background thread keyed by `handoff_hash` in an in-process dict — "**the gate@6 dispatch approval IS the go-ahead — no separate approval**" (`extract_run`'s docstring). Resumable: districts already extracted for the handoff are skipped, so re-clicking after a partial run only retries what's left. States mirror #173's partial-failure semantics: `running` → `done` (clean) / `partial` (some districts failed, good ones durable) / `halted` (billing/auth or a control failure — e.g. no API key) / `error` (unexpected exception). Streams per-district progress events (accepted/unresolved counts, per-band gross minutes, cost) that the console polls into the handoff row. This is the one place gate@6 crosses the seam it otherwise respects — see §1 for why the routing/pricing/freeze boundary is unaffected |

## 0b. Console redesign — a persisted DRAFT dispatch (2026-07-13)

The gate@6 console UI was rebuilt to fix two UX problems (Ian, direct use): the left pane mixed a
district-candidate checklist with a separate "recent dispatches" list, with no structural separation; and
the center pane played no role until districts were checked and Preview clicked. The fix mirrors gate@1's
`Batch`/`BatchDistrict` pattern: a persisted, reopenable **draft dispatch** you build up (add/remove
districts, per-rep council overrides, verified-only toggle) before freezing, instead of an ephemeral
client-side selection.

**New tables** (`stage6_handoff/draft_models.py`): `dispatch_draft` (lifecycle: `draft` → `dispatched`
[terminal, via freeze — a frozen handoff is immutable, so nothing to reopen] or `draft` → `abandoned`
[terminal, always safe pre-freeze]) + `dispatch_draft_district` (one row per district in the draft,
`included` the soft-remove flag, `overrides_json` the per-representation council overrides scoped to that
district — `{"<rec_key>::<file>": council_id}`, the same shape `package.py`'s `overrides` param already
expects). Representations themselves are NOT persisted — they're re-derived live from the Stage-5 release
decision on every read (`build_handoff_package`), so a draft never shadows that derivation; a stale
override whose rep has since disappeared is simply inert at read time, never an error.

**New store module** (`process_governance/stage6_draft_store.py`, mirrors `stage1_queue/batch_store.py`'s
"Session in, no commit, caller wraps in `session_scope`" contract): `create_draft`, `add_district` /
`remove_district` / `restore_district` (soft), `set_override` / `clear_override`, `set_verified_only`,
`to_view` (the draft-detail payload — lifecycle + all districts with flags + a FRESH
`build_handoff_package`-priced package + a `preview_identity` staleness token, computed live on every
read, replacing the old separate manual-Preview step), `list_dispatch_rows` (the unified left-pane list),
`abandon_draft`, and `freeze_draft` — a **thin wrapper** over the existing, UNCHANGED
`stage6_dispatch.dispatch_handoff()`: it merges the included districts' overrides, calls
`dispatch_handoff` exactly as the old direct-selection flow did, then sets the draft's `status`/
`dispatched_at`/`dispatched_by`/`handoff_hash` in the SAME transaction — the DB side commits atomically
(the draft can never read `dispatched` without the handoff row + state events, or vice versa). The disk
side inherits `dispatch_handoff`'s own #143 commit-ordering (DB statements first, file write last); the
residual crash window — a file write that succeeds just before the outer commit then fails — leaves an
orphaned handoff file that 409s an identical re-freeze via `HND.write`'s `FileExistsError` guard until
deleted by hand. Narrow, detectable (a 409 with no matching `handoff` row), accepted rather than
re-ordered (reordering would just trade this failure mode for the one #143 already fixed). The
preview→freeze staleness gate (issue #37, §0 above) is unchanged in mechanism, just relocated: `to_view`
still returns `package_identity()`, the freeze endpoint still rebuilds and 409s on mismatch.

**Every mutator takes a row lock (`_locked_draft`, PR #256 review, 2026-07-13).** `add_district` /
`remove_district` / `restore_district` / `set_override` / `clear_override` / `set_verified_only` /
`abandon_draft` / `freeze_draft` all load the `dispatch_draft` row via `sess.get(..., with_for_update=True)`
before checking its status — without the lock, two concurrent requests on the same draft (a double-click
before the button disables, two open tabs) could both pass the `status == 'draft'` check before either
commits; worst case, two freezes built two different handoffs from one draft. With the lock, the second
request blocks, then sees the first's committed status flip and fails cleanly as `DraftLocked` (409).
`create_draft`'s own number-allocate-then-insert race (`next_draft_number` then `INSERT`) is serialized by
a `pg_advisory_xact_lock`, auto-released at commit/rollback.

**A district can silently drop out of the priced package (`missing_from_release`, PR #256 review).**
`build_handoff_package` skips any `district_id` whose `district_release_input` returns `None` (e.g. its
Stage-5 release data was removed after it was added to the draft) with no signal — unlike `dispatch_handoff`
at freeze time, which tracks `skipped` explicitly. `to_view` now diffs the draft's own included-district
list against `package.districts` and returns the gap as `missing_from_release`; the console renders a ⚠
warning naming each one, with its own remove control (the district has no package block, so no normal ✕).

**Left pane**: one unified list (`GET /api/dispatch`) — drafts (in-progress, sorted newest-first) then
dispatched handoffs (read-only history). Each dispatched handoff carries a **`origin`** field —
`'draft' | 'stage7' | 'console'` — **DERIVED from receipts on every read, never stored** (`_origin_case`
in `stage6_draft_store.py`; single-row form `classify_origin`). Deriving rather than stamping is a
deliberate commandment-#1 (auditability) choice: origin is a re-derivable function of the record an
outsider can recompute, not a stored assertion that can drift, and it needs no backfill (commandment #4).
The three cases, in precedence order:
- **`draft`** — a `status='dispatched'` `dispatch_draft` row points at this `handoff_hash` (the console
  draft flow). Console badge: none.
- **`stage7`** — some `extraction_request` whose `route` is `stage7_extract.requests.ROUTE_ALT_REP`
  (`'7->6'`) has this handoff's hash as its `executed_ref`: the Stage 7→6 back-edge
  (`process_governance/stage7_execute.py`, which continues to freeze directly and is explicitly OUT of
  scope for this redesign) **recorded that it produced this handoff** — a receipt, not an inference.
  Badge: **"from Stage 7"**. The route comparison reads `RQ7.ROUTE_ALT_REP`, never a re-spelled `'7->6'`
  literal (PR #256 review — the first cut hardcoded the string, exactly the anti-pattern
  `server.py`'s `is_alt_rep` classifier already carries an explicit comment against; fixed so a renamed
  or additional back-edge route classifies correctly with no code change here).
- **`console`** — neither of the above: a genuine first-run / follow-up-batch console dispatch. Badge:
  **"console"** (neutral).

**This replaces the earlier draft-absence heuristic.** An initial version tagged a boolean `from_draft`
by a `LEFT JOIN dispatch_draft` join-absence check and badged every no-draft handoff "from Stage 7". That
made a *positive origin claim from the absence of evidence* — wrong for the ~12 genuine console/first-run
dispatches in history AND for any future use of the retained legacy `/api/handoff/dispatch` route (a
no-draft freeze that isn't 7→6). Widening the view past Stage 6 showed true origin **is** deterministically
recoverable — `extraction_request` records both the origin handoff (`handoff_hash`) and what a dispatch
produced (`executed_ref`) with a `route` label — so history is classified from receipts, not guessed
(verified: 20 stage7 / 12 console across the 32 pre-redesign handoffs, 0 orphans; correctly handles
single-district first-runs a naive "1 district ⇒ 7→6" heuristic would misclassify). No backfill, no
migration quirk.

**Center pane**: always populated on click — an editable district/rep tree for a draft (reusing the exact
rep-row widget: clickable filename → inspect lightbox, council `<select>` override, fidelity-suspect
badge, cost), or a read-only package view for a frozen dispatch (same rendering minus the remove-district
button and council `<select>`, plus the origin badge when applicable and the existing run-extraction
control, #152, relocated here from the old flat list-row).

**Fetch-staleness guard (`isCurrent`, PR #256 review, 2026-07-13).** `openDraft`/`openHandoff`/`draftEdit`
each await a fetch, then render straight into `#s6-detail` with no check that the user hadn't already
clicked a different row while the fetch was in flight — a slower first response could overwrite the pane
after `CURRENT` had moved on. `isCurrent(kind, id)` gates every render (and `DRAFT_VIEW` write) on
`CURRENT` still matching what was requested; a late/stale response is silently dropped instead of
clobbering whatever the user is now looking at.

**The add-district picker is verified-only aware (`effSend`, PR #256 review, 2026-07-13).** The picker's
"has send" filter, its per-row count, and its label always read `n_send` — even when building a
verified-only draft, where an unlabeled "5 send" district contributes **zero** reps (verified-only sends
only the labeled-target subset). The first cut lost this mode-awareness from the old preview flow's
`effSend()`; restored: when the open draft's `verified_only` is true, the picker's filter/count/label all
switch to `n_verified`, so what the picker shows matches what adding the district will actually contribute.

**`usd()` promoted to `window.LCT` (`common.js`, PR #256 review, 2026-07-13).** `stage6.js` carried its
own local 5-decimal cost formatter while `stage7.js` independently carried a 4-decimal one — the same
`est_usd`/`cost_usd` fields rendering at different precision depending on which console view showed them
(4dp truncates a real trailing digit at Stage 6's per-rep cost scale, ~$0.001xx). Moved to
`window.LCT.usd` (5dp) alongside `esc`/`postJSON`/`api`/`statusBadge`/`safeUrl` — both stage views now
share one formatter, closing the exact per-stage-copy drift `common.js`'s own header comment (the `esc()`
double-quote-escape incident) exists to prevent.

**New endpoints** (`server.py`, alongside the existing `/api/handoff/*` set below): `GET /api/dispatch`,
`POST /api/dispatch/create`, `GET /api/dispatch/{draft_id}`, `GET /api/dispatch/{draft_id}/candidates`,
`POST /api/dispatch/{draft_id}/edit`, `POST /api/dispatch/{draft_id}/freeze`,
`POST /api/dispatch/{draft_id}/abandon`, `GET /api/handoffs/{handoff_id}` (new — a frozen dispatch's FULL
district/rep package by id; the old `/api/handoffs` only ever returned list-level summary fields).

**`dispatch_type` is chosen post-hoc, not declared at creation (issue #678, open, epic #96, minor).**
`POST /api/dispatch/create` takes only `actor` and always defaults the new draft to `dispatch_type='production'`;
the type is instead flipped later via the `set_dispatch_type` edit op, unlike Stage 1's batch-type
SELECTOR shown at creation time. The toggle itself is safe — `dispatch_type` is folded into
`package_identity()` (§0), so a preview→freeze type flip still 409s rather than silently substituting —
so this is a presentation/declaration-order gap, not a correctness bug.

**`/api/handoff/preview` and `/api/handoff/dispatch` are KEPT, not retired** — `test_stage6_handoff_api.py`
exercises both directly, and they remain a documented "dispatch without a draft" escape hatch, consistent
with the 7→6 bridge's own precedent of freezing directly.

**Draft-edit audit events fan out to real districts, never to the draft id (`_record_gate6_draft`,
fixed PR #256 review, 2026-07-13).** Every edit op writes a `gate@6` `state_event` alongside the row
mutation, mirroring gate@1's `_record_gate1(district_rows, ...)` shape: the helper takes an iterable of
`(district_id, name, state)` and fans out one event per row. District-scoped ops (`add_district`/
`remove_district`/`restore_district`/`set_override`/`clear_override`) record against that one district,
with its real name/state looked up from the `district` table (never the bare id — `district_status.
record_stage` has no blank-guard and unconditionally overwrites `name`, so passing an id twice would
silently clobber a district's real name in the shared, precious status registry; a lookup miss leaves a
visible `[district not found in signals store]` marker in the audit note rather than a silent bare-id
fallback). **`set_verified_only` is draft-scoped, not district-scoped**, and the first cut got this wrong:
it called `_record_gate6_draft(draft_id, draft_id, "", ...)`, inserting the DRAFT id as a fake "district"
into `state_event` and the git-tracked `district_status.json` backup on every toggle — the exact clobber
bug fixed for the district ops one paragraph up, missed on this sibling branch. Fixed to fan out against
the draft's own *included* districts (mirrors gate@1's batch-level abandon, which also fans out
per-district) — an empty draft records nothing.

Tests: `tests/test_stage6_draft_store.py` (govdb, the store CRUD/lifecycle/freeze/missing-release/origin
classification), `tests/test_stage6_draft_api.py` (DB-free HTTP wiring, govdb round-trips for the
district-scoped audit-event path and the `set_verified_only` fake-district regression, 400-on-malformed
validation). `test_stage6_handoff_api.py` verified untouched.

**The send set (the 5/6 seam — tier-gated, `stage5_filter/release.decide`).** A canonical record is **send** if it
carries a human **TARGET label**, or is unlabeled **tier-A** (`auto:tier-A` — the confident auto-dispatch);
unlabeled **tier-B/C** are **`hold`** (a *third* decision — a maybe-target awaiting a gate@5 label, surfaced as
`n_hold` / "held for label"), and tier-D / labeled-non-target are **reject**. Handbooks send the materialized
**`harvest_slice`** (the high-signal `harvest_pages`, ~1–4 pp — built at Stage-5 ingest), not the whole PDF.
**Verified-only mode** (a gate@6 toggle — §3E) narrows the send set to **labeled targets only**, holding the
speculative tier-A auto-sends, for building a manually-verified, training-grade corpus.
**Two more hold reasons since PR #529 (2026-07-16, school-year currency — §3G):** (a) the **#241 validity
floor** — a record whose `content_school_year` predates 2023-24 (raised from 2017-18 by #1006) holds with a
`stale:pre-2023-24-validity-floor` reason (`release.pre_validity_floor`; overridable);
(b) **prefer-recent** (`stage6_dispatch._prefer_recent_holds`, dispatch-time) — among send-eligible siblings
covering the same school, only the newest school-year's doc sends; stale siblings hold (zero recall cost by
construction — no fresher sibling ⇒ the old doc still sends).
**A third hold reason (#540, 2026-07-18): sibling-variant** (`stage6_dispatch._sibling_variant_holds`,
runs after prefer-recent, before hub-priority) — among send-eligible siblings of ONE Edlio
`/apps/bell_schedules/` app family (the first vendor profile under REQ-153; `cms_hosts` gained
`edlioschool.com` + `edl.io`, Tier-0 recomputed: 53 records now fingerprint as Edlio), the best page
sends and the variant permalinks hold with `sibling-variant:same-app-page-sends:<winner>`.
**Hardened by the #543-#547 max-effort review (same-day):** the family key is **(host ×
intended-school set)** — host-only grouping collapsed genuinely different schools' pages served from
one district host, dropping a school's only send — and the ranking is **LABEL-AWARE** (labeled hub ≻
labeled target ≻ unlabeled, then no-strong-wrong-day ≻ bare app hub ≻ newest ≻ densest): the review
reproduced the label-blind version holding a human-labeled hub before hub-priority ever saw it,
silently defeating REQ-116. A labeled record can now only be held in favor of another labeled record
of its own family (the prefer-recent precedent); pinned end-to-end by
`test_labeled_hub_survives_its_sibling_family_end_to_end`. This is the dispatch answer to the #515
re-measurement's residual (8 of the 18-FP oracle ceiling were DASD variant-only pages). Zero recall
cost: a variant-only family still sends its best.
**A fourth hold reason since 2026-07-18 (#83 / REQ-116): hub-priority** (`stage6_dispatch._hub_priority_holds`,
runs AFTER prefer-recent) — when the surviving send set contains a HUMAN-LABELED district hub
(`district_hub_by_school`/`by_band`), the best hub (newest content year, then rep time-density) is the only
URL the first dispatch sends; every other send holds with `hub-priority:first-dispatch-narrowed-to:<winner>`.
"Covers all bands" is a presumption carried by the hub label — safe because the Stage-7 coverage gates +
request-more-evidence loop pull the held reps back via 7→6 if the hub under-covers (at most one cheap retry
round vs. every redundant per-school send saved on round 1). The REQ's "or A-scoring" arm is structurally
ready but inactive (no detector emits a hub category); REQ-116 → `tested`, AC authored with the build.

**CRITICAL OPEN BUG (issue #679, filed 2026-07-28, epic #617) — the selection logic upstream of the
`dispatch_type` freeze guard is provenance-blind, and it is currently BLOCKING the #620 campaign's first
production dispatch.** `release.best_send` and `_hub_priority_holds` above both pick a "best" rep with no
knowledge that `dispatch_type` exists — `_hub_priority_holds`'s own ranking is
`max(hubs, key=lambda r: (year, n_times))`, with no provenance term at all — so either function can select
a benchmark-provenance (`gt://`) rep as "best," and the freeze guard then (correctly, per its own design)
refuses the very selection the logic just made. This does **not** contradict the badge-never-filter
decision above (#662 decision 4) — that governs DISPLAY; this is about DEFAULT SELECTION, a different axis.

Live measured instance (`draft_00004`, Worcester `2513230` + Bangor `2302820`): Bangor holds exactly two
`district_hub_by_band`-labeled records — one `gt://` (injected, `content_school_year=None`, `n_times=26`)
and one `discovered` (fresh, ALSO `content_school_year=None`, ALSO `n_times=26`) — an exact tie on both of
`_hub_priority_holds`'s ranking terms. `max()` breaks the tie by Python iteration order, and the injected
copy happened to win, HOLDING the fresh, equivalent capture of the very same page. Consequence: Bangor's
send set narrows to ONE rep, and it is the `gt://` one — the district cannot compose a production dispatch
at all right now, since deselecting its only send leaves zero reps. This is worse than Worcester's version
of the same underlying defect (8 of 34 `gt://` reps entered the send set via plain target-labeling, no
hub-priority involved, no fresh evidence lost — just deselect-busywork).

**Not yet built.** The fix is to exclude benchmark-provenance reps from the default send/selection set
while `dispatch_type='production'`, applied BEFORE hub-priority/sibling-variant narrowing runs (so a fresh
hub is never displaced by a benchmark one it happens to tie with) — while keeping `gt://` reps visible,
badged, and explicitly re-selectable (selecting one flips the draft to a benchmark dispatch, per the
`set_dispatch_type` mechanism above).

**Stage-5 v2.1 ripple check (2026-07-01).** The Stage-5 labeling rework (target-shape taxonomy; non-targets →
confounder facets; REQ-114) flows into Stage 6 **cleanly** — `release.decide` and the gate@6 candidates SQL
both read `TARGET_LABELS` **dynamically**, so migrated labels (`school_bell_table`, `district_hub_by_*`, …)
count as targets and `target_absent`/`unusable` reject; candidates / preview / verified-only all verified
against the migrated set (108 verified targets, preview assembles + prices normally). *(The
`server._TARGET_IN` frozen-at-import wrinkle noted here on 2026-07-01 was removed 2026-07-02 — the module
constant was deleted entirely in favor of a bound list param computed per request, issue #62.)* One
remaining wrinkle, ~~not a defect: the human now records the real handbook **page range**
(`facets_json._pages_list`), but the `harvest_slice` still materializes off the *auto* `harvest_pages`~~ —
**CLOSED 2026-07-18 (#109):** the slice basis now PREFERS the human range (`build_signals.labeled_pages_of`,
read at ingest from the precious label rows; `release.best_send` mirrors it for the pages hint), and a human
range alone qualifies a doc the auto `is_handbook` classifier missed (the `buried_handbook` case — verified
live: a record with EMPTY auto harvest_pages got its first-ever slice from the human's `[8]`).

**The seam:** everything needed to POST is assembled here; **Stage 7's code** makes the paid call, runs the
judge-on-disagreement loop, and the "request more evidence" back-edges (§3F) — and the gate@6 console is
one of the places that Stage-7 code gets invoked from (the run-extraction control, §0), not a separate
implementation of it. **Deferred (own tracks):**
the **council lab** (`cost_benchmark` — replaces the bootstrap with measured token rates + live OpenRouter
pricing, and re-benchmarks council **composition** on clean data; §3A/§3C — *designed, not run*); gate@6
**auto** mode + the budget-governor cost-gate (REQ-051) — the console does *manual* approve today; the
cross-config **cascade** lever (§3B); and (Stage 7) the request-more-evidence loop + OpenRouter session
persistence (§3F).

---

## 1. Purpose & boundary

**Stage 6 decides *which representations* go to *which extraction council(s)*, and performs the
release/dispatch.** It is **routing + release** — the gate is `gate@6`. The `stage6_handoff` package itself
does **no extraction** — it routes, prices, and freezes, and never issues the paid OpenRouter call. That
boundary is real at the code level (imports, testing, layering — §12 contract) and is the more important
architectural fact. It is *not*, however, an operator-facing boundary: the gate@6 **console** (the app layer
above the package) is also where a human explicitly fires Stage 7's paid extraction against a dispatched
handoff (the "Run extraction ▶" control, #152 — §0), on the reasoning that the dispatch approval already
*is* the spend go-ahead. So "Stage 6 does no extraction" describes the `stage6_handoff/` package's contract,
not everything reachable from the gate@6 screen.

- **Input (from the DB — the working store):** the Stage-5 `record` / `representation` / `label` tables +
  the release decision (`decision`/`reason`, the best `send` rep per sent record + approved alternate
  target-flagged reps). `filtered.json` is the human-auditable **receipt** of that decision (a regenerable
  projection of the DB, governance §1), **not** the transport — Stage 6 reads the DB and the binaries on
  disk by path.
- **Output:** an immutable **`handoff_<hash>_<timestamp>.json`** (the dispatch record) + the actual paid
  OpenRouter calls that Stage 7 consumes. A `dispatched` `state_event` references the dispatch hash.

**The unit Stage 7 receives is a COUNCIL, not a single model** — in production, representations are dispatched
to councils. *Single-model dispatch exists only as a benchmark/testing mode* (to score models on clean data
and inform council composition — §3A). Stage 6 must therefore hold **multiple swappable council configs**.

**Routing is per-representation, and the representation→council mapping is many-to-many** (Ian's sketch,
`docs/diagrams/STAGE6-routing-pencil-sketch.drawio.svg`, translated to Mermaid in §3B — a district holds
URLs, each URL holds representations, and representations fan out to content-typed councils). All of these
must be expressible:
- one rep → one council; one rep → multiple councils;
- multiple reps of the same URL → one council; *different* reps of the same URL → *different* councils
  (e.g. text → a text council, image → the image council);
- all reps of a URL, or all URLs of a district → one or more councils.

**Unit of work / review:** the **dispatch package** — a set of representations (rolled up *by district/LEA*
for human review, story 61), each routed to its council, dispatched together. Multiple packages can exist
concurrently, each advancing only when approved (story 70) — the same "approve-to-advance" shape as Stage 1.

---

## 2. DECIDED / inherited (the fixed frame)

- **The DB is the input; `filtered.json` is the receipt** (governance §1) — Stage 6 reads the Stage-5
  `record`/`representation`/`label` tables + the release decision from the DB. The decision is event-driven
  and carries the winner **plus** alternate target-flagged reps (REQ-094 follow-up, approved 2026-06-27) so
  `gate@6` can offer representation override.
- **Driving goal: lowest total cost for the most bell schedules.** A higher-yield expensive council can beat
  a cheaper low-yield one — a correct first-pass answer needs no judge escalation, so yield buys cost back.
  Council composition is **continuously re-tested against a growing labeled pool** (hypotheses, not a frozen
  set); Stage 6's config machinery exists to make that testing cheap.
- **Default council template = 2 voters (2 families) → 1 judge on disagreement** (Ian, superseding the
  earlier "cheap-trio vs accuracy-pair" open question). A 3-voter first pass "doesn't add value, just cost
  at scale"; two cross-family voters agree-or-escalate, and a disagreement goes to a single judge that
  re-reads the page (research: judge > extra voter). This *is* the per-council mini-cascade; a separate
  cross-config cascade (cheap council → accuracy council) remains an open lever (§3B).
- **The dispatch artifact is immutable** — freezes each district's chosen reps + assigned config +
  `(config,labels,data)` fingerprints at dispatch time; a new dispatch is a new file (governance §5).
  This is what makes "what did we send on date X" recoverable across the re-extract / request-more loops.
- **`gate@6` is manual/auto** (Settings toggle). Auto = auto-assign config + dispatch **within budget**;
  manual = human reviews/overrides config + representation, approves dispatch. Auto-advance through the
  paid stages (6/7) is **cost-gated by the budget governor (REQ-051)** — full-auto must not run up
  unbounded OpenRouter spend.
- **Cost lives at Stage 6**, not Stage 5 — only here do we know the council config (the model set). The
  `filtered.json` `cost_estimate` is a stub (`n_records`/`n_files`); the real dollar estimate is computed
  here from `config × token-estimate`.
- **The INVARIANT holds (REQ-054):** the council reads **TIMES** and returns per-school
  `{start_time, end_time, grade_level, school_name}` facts only; Python computes `gross = end − start`
  and the per-band mode (Stage 8). Stage 6 never asks a model to compute minutes.
- **Council = OpenRouter, out-of-process** (governance §7a); **consensus is cross-family, on the
  per-school (start,end) pair, ±15 min** (REQ-056) — same-family agreement is not consensus.
- **The loops Stage 6 participates in** (see the flow diagram's back-edges):
  - **7→6** — re-extract existing reps via a *different* council config (story 58); also "select an
    alternate representation" (story 59) → a new dispatch, no new capture.
  - **8→6** — add an existing-rep URL to a new dispatch (story 80).
  - Anything needing **new** capture/discovery (recapture, re-discover, band-gap fill) routes back to
    **Stage 1** as a reviewable follow-up batch — **not** created by Stage 6/7/8 directly.
- **Completion grain = district × BAND.** A district is "satisfied" when every claimed band has confident
  minutes; routing/cost reasoning is ultimately in service of *band* coverage, with schools/reps as the
  raw material.

---

## 2a. Architecture: the runtime dispatch path vs the recurring council lab (Ian, 2026-06-30)

Stage 6 is **two layers**, not one — and conflating them was an early mistake. The cost machinery, the
council seeds, and routing rules are not one-off setup; they are **standing infrastructure re-exercised
over time** as the corpus grows, OpenRouter prices move, and new models/configs arrive.

| layer | pieces | cadence | role |
|---|---|---|---|
| **Runtime dispatch path** | `councils` registry · `routing` · `cost` estimator · `package` · `stage6_dispatch` bridge · dispatch writer · dispatch · gate@6 | **per dispatch** | the **consumer** — routes + prices + freezes + dispatches |
| **The council lab** | the model benchmark (`cost_benchmark`) · the measured **token model** · live **pricing** cache · a fingerprinted **run ledger** · later: accuracy/agreement scoring, routing-hypothesis tests | **periodic / on-demand** | the **producer** — measures, fits, and updates the config-as-data the runtime path reads |

**The producer ("the Council Lab") is now its own concern — see `COUNCIL_LAB_DESIGN.md`.** It
emerged here but is genuinely cross-stage (Stage 4 reader-routing, Stage 6 councils/routing/cost, Stage 7
prompts/judge, the Stage-8-grown GT yardstick), so its design — the cost benchmark (was §3C C.1–C.6, now
that note §3), the composition re-benchmark (§3A "membership open", now that note §4), the prompt A/B, the
judge/vision fix, the run ledger, and the (agreed, later) dedicated console view — lives there. What stays
here is the **runtime consumer**: the council registry + validator (§3A), routing (§3B), the estimator on a
bootstrap cost model (§3C/C.0). **The contract between the layers is the config-as-data artifact + its
`provenance`** — built into the cost model (slice 3), so the runtime path is indifferent to
bootstrap-vs-measured and the Lab improves the numbers underneath it; nothing in the runtime path changes to
enable the Lab.

---

## 3. Design rationale + what remains open

> **Most of this section is now BUILT (see §0).** It's kept as the rationale behind the as-built code;
> the items still genuinely open are flagged inline. Quick status: **§3A** council config = BUILT
> (config-as-data + validator); *composition* OPEN (the lab). **§3B** routing = BUILT (data-driven off
> `input_kinds` + the fidelity gate); the *cross-config cascade* BLOCKED on the Council Lab (#80/#110,
> re-homed from the closed epic #106 2026-07-18 — no stronger text config exists to escalate TO today).
> **§3C** cost = BUILT on a bootstrap; the *measured token×live-price* model DESIGNED. **§3D** dispatch
> schema = BUILT. **§3E** gate@6 = *manual* BUILT (console); *auto* DEFERRED. **§3G** recency preference
> = BUILT (PR #529, 2026-07-16 — see §G). **§3F** request-more-evidence: detection + routing + execution
> are all BUILT (REQ-117/118, Stage 7 — see `STAGE7_EXTRACT_DESIGN` §3F); the OpenRouter
> session-persistence question below remains open research, not a blocker. **`dispatch_type` (§B, the
> hub-priority paragraph) is BUILT and its freeze guard REFUSES correctly (#617/#618, #644 widened its
> coverage to all freeze paths) — but the SELECTION logic feeding that guard is provenance-blind (#679,
> OPEN, actively blocking the #620 campaign as of 2026-07-28).**

### A. What *is* a council configuration? (the heart of Stage 6)
A first-class, registered object (stories 62–66: view/create/assign/override; default assignment). The
**template is decided** (§2: 2 voters / 2 families → 1 judge); what's open is **membership** (which models
fill each slot, settled by re-benchmarking on clean data) and **storage**. Schema:

| field | meaning | status |
|---|---|---|
| `id` / `name` | handle (e.g. `low-cost-text`, `image`) | — |
| `voters[]` | exactly 2 OpenRouter model ids, from **2 different families** | template fixed at 2; **membership open** (clean-data benchmark) |
| `judge` | 1 model (3rd family) that re-reads the page on a voter disagreement | part of every config (research: judge > extra voter) |
| `consensus_rule` | cross-family, per-school (start,end) pair, ±15 min (REQ-056) | fixed pipeline-wide |
| `prompts` | per-model prompt variants — same facts, shaped to each model's particularities | **new requirement** (Ian); see below |
| `escalation` | on no-consensus after the judge: escalate to a stronger config, or flag | ties to §B cascade |

**Seed councils (the two concrete starting configs — Ian; the *image* set covers PNG/scan reps):**

| config | voters (2 families) | judge |
|---|---|---|
| **low-cost text** | Gemini 2.5 Flash-Lite + Mistral Small 24B | Qwen3-235B-2507 |
| **image** | Qwen 3.8 Flash + Gemini 2.5 Flash-Lite (re-composed 2026-12-04, Council Lab; was Gemini 2.5 Flash + Mistral Large 2512) | **GPT-6 Luna** (was Qwen3-VL-235B; before that DeepSeek V3.2) |

These are *starting* configs on the candidate-6 roster, **to be re-validated** — the prior model picks were
made against a heavily-polluted input pool; now that Stages 1–5 deliver clean reps, Stage 7 re-benchmarks
available OpenRouter models per content structure before composition hardens (§3 preamble: the config
machinery exists to enable exactly this). **Amendment (GitHub #82, fixed 2026-07-04):** DeepSeek V3.2 is
text-only and 404'd on every image judge call in the batch_00000 run; the image council's judge was
swapped to `qwen/qwen3-vl-235b-a22b-instruct` (vision-capable, still a third family distinct from the
Google/Mistral voters), and `councils.validate()` now hard-refuses any non-vision-capable model on an
image-input council. Measured result: `COUNCIL_LAB_DESIGN.md` §0.

**Per-model prompt variation (new requirement).** The same facts may need different prompt shaping per
model. `prompts` is therefore per-model within a config, not one shared prompt — design the dispatch so a
config carries a prompt-template per voter/judge.

**Storage — DECIDED: config-as-data JSON** (approved 2026-06-29). A versioned `common/config/council_configs.json`
with per-entry provenance, mirroring the existing Stage-5 knob pattern (`config_loader`) — these are *tunable
config*, not data, so the config-as-data layer is the right home; git-diffable, and the Node half reads the
same file natively. The **assignment + cost + dispatch** are the DB/runtime parts (a config is *referenced
by id* from the immutable dispatch; §3D).

**Diversity is a HARD CONSTRAINT, enforced by the config loader (council research §2/§3/§6).** A config is
*invalid* unless: (1) the **2 voters are different families**; (2) the **judge is a third family** (distinct
from both voters). This is not stylistic — the research is unambiguous: two wrong models agree on the *same*
wrong answer ~60% of the time (vs 33% chance), same-family far worse, and a judge that re-reads beats an
extra voter (−35.9% hallucination vs +32.7% for majority vote). Family buckets for our roster: **Google**
(Flash, Flash-Lite) · **Mistral** (Small 24B, Large 2512) · **DeepSeek** (V3.2) · **Qwen** (235B-2507,
235B-VL-instruct — the latter added 2026-07-04, the #82 image-judge swap). Both seed councils satisfy this
(low-cost: Google+Mistral→Qwen; image: Qwen+Google→OpenAI since 2026-12-04, was Google+Mistral→Qwen-VL). *The first test
in slice 1 is this validator.* (Why 2-and-a-judge, not a standing 3-voter panel: the research's "3>2" result
is for a *fixed parallel* council; ours is a **cascade** — 2 voters on the easy majority, the third-family
judge only on disagreement — which is the research's own preferred cost shape, §4.)

### B. Signals → routing (default assignment) — **the foundational question**

> **OPEN #1 — RESOLVED: routing grain is per-representation.** A hard `hub` rep and an easy single-school
> rep *in the same district* warrant different councils, and *different reps of the same URL* can go to
> different councils (text→text council, image→image council). So assignment is **per-representation**; the
> dispatch is merely *organized by district* for human review (story 61). This closes the per-district /
> per-dispatch / per-representation question in favor of per-rep, and it shapes the artifact + cost model (§3D/§3C).

What drives the council a representation gets (story 66, "default assignment criteria")? The routing key is
**the representation's content type + capture/context signals**, all already in the governance DB. Ian's
sketch enumerates the *candidate* routing dimensions (explicitly **speculative until we have data** — they
are hypotheses to test, not a fixed map):
- **Content format** — school bell-schedule page · district hub table · schedule buried in a long handbook ·
  image-only. (Maps to Stage-5 `topology` / `category_hypothesis` / `visual_text_gap` / `harvest_pages` /
  `n_schools`.) The sketch names content-typed councils for each (*School List*, *District Hub Table Text*,
  *Long Handbook Text*, *Image*) — illustrative, not committed.
- **Capture signals** — e.g. **CMS** (`cms_hint`), where a vendor's layout systematically affects text
  extraction → a *CMS-specific* council.
- **State** — where a state's mandated regulatory boilerplate skews extraction → a *state-specific* council.

**Illustrative routing (Ian's sketch, translated — councils speculative until data).** A district holds
URLs, each URL holds representations, and reps fan out per content type. Note the many-to-many: *different
reps of the same URL* go to *different* councils (text vs. image), reps from *different* URLs converge on
*one* council, and a single rep may go to *more than one* (dashed = a secondary CMS/state council). Source:
`docs/diagrams/STAGE6-routing-pencil-sketch.drawio.svg`.

```mermaid
flowchart LR
  subgraph D["District (LEA)"]
    subgraph U1["URL 1 — school page"]
      R1t([rep: text])
      R1i([rep: image])
    end
    subgraph U2["URL 2 — district hub"]
      R2t([rep: text])
    end
    subgraph U3["URL 3 — handbook"]
      R3t([rep: text / harvest_pages])
      R3i([rep: image])
    end
  end

  SLC{{School List Council}}
  HUB{{District Hub Table Text Council}}
  HBK{{Long Handbook Text Council}}
  IMG{{Image Council}}
  CMS{{CMS-specific Council}}
  ST{{U.S. State-specific Council}}

  R1t --> SLC
  R1i --> IMG
  R2t --> HUB
  R3t --> HBK
  R3i --> IMG
  R2t -.-> CMS
  R1t -.-> ST
```

**The cascade is the open lever (not the grain).** Within a council, the pair+judge *is* a mini-cascade.
The open question is whether to also cascade *across* configs — start a rep on the cheap council, escalate
to a stronger/specialized one only on no-consensus (FrugalGPT/UCCI) — vs. route straight to the right
council by content type. Decided empirically by measured escalation + yield on real captured inputs. (tracked: #110)

**Capture fidelity is a routing/accept signal, not just a content type (council research, the New Haven
refinement).** Cross-family agreement is strong evidence *only when the input is clean*. When a rep is
**known-garbled / low-fidelity** — multi-column scans OCR scrambles, `visual_text_gap`, OCR-sourced text —
even cross-family voters make the *same* mis-read (false consensus from a shared **bad input**, upstream of
the models, which family diversity cannot rescue). Two implications Stage 6 carries:
- **Routing:** a low-fidelity text rep should route to the **image/vision council** (read the rendered PNG),
  not a text council — the fix is a clean input, not more text voters.
- **Accept (Stage 7's rule, but Stage 6 must carry the signal):** a low-fidelity rep must **not auto-accept
  on 2-voter agreement** — force the judge or human-QC. So the dispatch carries each rep's capture-fidelity
  signal alongside its routed council. (Calibrated escalation thresholds — UCCI — are a later refinement;
  the binary "fidelity-suspect → don't auto-accept" gate is the version we build first.)

### C. Cost estimation (story 67–68) — GROUNDED BY MEASUREMENT, not a heuristic (Ian, 2026-06-30)

**Decision: don't guess the estimator and don't reverse-engineer it from old logs — *measure it* against
representations we already have.** A `chars/4` heuristic is wrong per-model (every model tokenizes
differently; vision input tokens depend on image size, not chars) and old OpenRouter logs were produced on
a polluted, pre-Stage-1..5 input mix. Instead, run a small, stratified **cost-measurement benchmark** over
our existing captured/processed reps, record the real token+cost telemetry OpenRouter returns, and fit a
per-model **token model**. The estimator then reads *measured* token rates × *live* prices. **Feeds:** the
dispatch cost summary, the `gate@6` go/no-go, the budget governor (REQ-051).

**C.0 — The estimate decomposes into three inputs, by owner and volatility (Ian, 2026-06-30).** Keep them
separate — conflating them (as slice 3's first cut did) bakes a price snapshot into a measured artifact:

```
cost(rep, council) = Σ_voters  tokens(model, rep) × price(model)  +  escalation_rate × [judge term]
```
| input | owner | source | volatility | home |
|---|---|---|---|---|
| **token consumption** (in/out tokens per model × rep-type) | us | the **council lab**, measured on our reps | stable (changes with content / model set) | a stored **token model** (config-as-data, provenance) |
| **per-token price** ($/Mtok in & out) | OpenRouter/providers | **live OpenRouter `/api/v1/models`** | volatile (their schedule) | a **fetched cache** (`fetched_at`), refreshed on a cadence |
| **escalation rate** | us | the accuracy/agreement benchmark | slow | an assumption until measured |

**Pricing is FETCHED LIVE and cached — never measured, never hardcoded.** OpenRouter's models endpoint is
the authoritative per-token price; we cache it (a cheap metadata GET, *no model calls*) and refresh
periodically, so an estimate is `current tokens × current price`. Consequence: the (expensive) lab re-runs
only when **content or the model roster** changes — a **price** change just refreshes the (free) cache. And
the ledger can attribute a cost move to *us* (tokens) vs *OpenRouter* (price) separately.

> **STATUS: DESIGNED, NOT YET RUN.** This is the test design only (per Ian — design, don't execute yet).
> **Cost and accuracy are DECOUPLED (Ian, 2026-06-30):** cost needs no ground truth — it is tokens × price
> over *any* real representations — so this benchmark runs **cost-only on current clean reps now**. The
> clean-data **accuracy/composition** re-benchmark (§3A, "membership open") is a *separate, later* effort,
> blocked on aligning GT into the current pipeline (see C.6). The harness is built so the same runner can
> later emit an accuracy read-out, but we do **not** wire accuracy now. Single-model calls here = the
> **benchmark/testing mode** of §1 (in production we dispatch to councils, not lone models).

**C.1–C.6 — the cost-benchmark harness design MIGRATED to `COUNCIL_LAB_DESIGN.md` §3** (the
Council Lab is the producer that measures the token model; §2a). In brief, so this section stays
self-contained: `stage6_handoff/cost_benchmark.py` (a script, gated on `OPENROUTER_API_KEY`) issues one
real-extraction-prompt call per (model × rep) over a stratified sample (~40–60 reps across
file_kind/content-type/size/school-count cells), captures native `usage` tokens + per-generation cost, and
fits a per-model **token model** (`council_token_model.json`, config-as-data) that the estimator reads ×
the **live** OpenRouter price cache. **DESIGNED, cost-only, not yet run.** The clean-data
accuracy/composition re-benchmark (§3A) is separate and was unblocked by `batch_00000` (the 27 curated-GT
districts injected `batch_type="benchmark"`, Stage-9-walled) — full detail + the growing-GT-yardstick
consequence in the Council Lab note §3/§4/§5.

### D. The dispatch artifact schema (mostly designed — pin it)
`handoff_<hash>_<timestamp>.json` (immutable), organized by district for review but **assigned per
representation** (§3B): `districts[]` → per district its sent reps, **each rep carrying its routed council
config** (a rep may name more than one council — the many-to-many mapping) + frozen `(config,labels,data)`
fingerprints; the set of council configs used; total cost estimate; created_at; the **`verified_only`** mode
flag (§3E, **part of the identity hash** — a training-grade dispatch is a distinct artifact from a default one
over the same reps). The freeze is what keeps "what we sent on date X" recoverable across the re-extract /
request-more loops, even after the DB's release decision later regenerates.

Each rep also carries its **`overflow` verdict** (#822/REQ-175) — the dispatch-time judgment that its
estimated output does / does not / cannot-be-assessed-to fit the routed council's ceiling. It is
**testimony about this dispatch**, not a live property: both of its inputs (rep size, assigned council)
are fixed here, on the frozen handoff, so the verdict is as historical as the council assignment beside it.
Stage 7 recomputes it once more from the *resolved content* (a second observation, not a read-back — the
two agree only if the bytes in hand match what was signalled), but the #716 replay never re-judges it
against a since-retuned registry: the replay holds both inputs constant by definition, so there is no
moment inside it at which the stored verdict could legitimately differ from a "current" one. A retuned
registry does not stale a frozen handoff's overflow any more than it stales its council assignment;
wanting a fresh verdict means wanting a fresh dispatch — a new handoff, a new verdict, a new `state_event`
— which is remedy routing's territory (epic #80: #823 higher-ceiling routing · #824 partitioning ·
#825 overflow as follow-up routing), not the replay's. Like `est_usd`, the verdict is a size-derived
signal kept **out** of the price-independent identity hash.
- **OPEN:** how to represent the rep→council fan-out compactly when several reps share a config (a config
  table + per-rep references vs. inlined configs).
- **Pre-freeze draft schema now exists (§0b, 2026-07-13):** `dispatch_draft`/`dispatch_draft_district`
  persist the human's in-progress selection + per-rep council overrides BEFORE freezing — this is
  upstream scaffolding, not a change to the frozen artifact schema above, which is unaffected.

### E. `gate@6` manual/auto + re-dispatch semantics
- **manual:** review the package, assigned configs, cost; override config + representation; approve dispatch.
- **auto:** auto-assign (cascade) + dispatch within budget; **auto-with-confidence-escalation** (escalate
  or flag on no-consensus — the same pattern confirmed for Stage 5 and Stage 8), never silent on low confidence.
- **verified-only (training-grade dispatch — BUILT, 2026-06-30):** a manual-mode toggle that dispatches
  **only human-labeled target** reps, downgrading the speculative unlabeled tier-A auto-sends to `hold`
  (traceable, not dropped). For building a **manually-verified corpus** (future accuracy GT / training data —
  ties to §3C C.6's GT-alignment). Filtered in the app-layer bridge (`stage6_dispatch.district_release_input`),
  **not** in `release.decide` — so `filtered.json` is unaffected (a dispatch-time choice, not a change to the
  release rule); the mode is **frozen into the dispatch identity** (`verified_only` in the hash — §3D). The
  candidate list carries **`n_verified`** (the labeled-target subset of `n_send`) so the console shows, per
  district, what a verified-only dispatch would send.
- **re-dispatch (story 58):** a district/URL already extracted, re-sent to a *different* config → a new
  immutable dispatch file; the prior one is untouched (history preserved).
- **Auto-mode's natural home (§0b, 2026-07-13):** `dispatch_draft.meta_json` is where a future auto-mode
  flag / budget-governor setting would live once auto is built — this does NOT resolve this section's
  manual-vs-auto question, which stays open.

### F. The council "request more evidence" loop (plan for it now — Ian)
A council or judge in Stage 7 may decide it needs more than the one rep it was sent, and should be able to
**request** it. Three request kinds, each a back-edge Stage 6 has to route:
- **more text reps** — send additional text representations of the same URL beyond the highest-scoring one
  (already in the DB → a new dispatch, no new capture).
- **the image** — escalate the Playwright-captured PNG to the **image council** (a *different* rep of the
  same URL → a different council; the 7→6 back-edge).
- **more data** — trigger a **new Stage 2 discovery query** for the district (the 7→1 back-edge: new work
  routes through a reviewable follow-up batch, never created by Stage 7 directly — §2 / governance §11d).

**This means Stage 7 can trigger prior-stage scripts**, and Stage 6 must equip the dispatch with what a
follow-up needs to route correctly. **OPEN (research):** the OpenRouter **session/context** question — can
we keep an API session open across the request round-trip, or must we re-pass frozen context (the immutable
dispatch is what makes this recoverable) into a fresh call with an appropriate follow-up prompt? Councils may
or may not persist in the OpenRouter session; the dispatch freeze + per-model prompts (§3A) are the
mechanisms for reconstituting context if they don't.

### G. Recency preference in bell-schedule documentation (BUILT 2026-07-16 — PR #529; was OPEN since 2026-07-02) (#107/#241 CLOSED)

**The problem, from live data (batch_00008):** Marshall WI's tier-gated auto-send set included a
**2021-2022 HS Handbook (COVID-era)** and a **2018-2019 MES Handbook** alongside the current
`Bell Schedule 25-26` PDF — the detectors score content shape, not school year, so stale documents
reach the paid seam looking identical to current ones. The Data Year Strategy (CLAUDE.md) is
explicit: bell schedules **2025-26 → 2024-25 → 2023-24** (search current first), **COVID years
(2019-20..2022-23) never**.

**Ian's lean: this is a DISPATCH decision** — the natural home is Stage 6, where competing
representations for the same district/school are visible side by side, not (only) the Stage-5
per-record gate (REQ-044 scoped recency there; the two are complementary, not duplicates):
- **Prefer-recent selection:** when multiple send-eligible records plausibly cover the same
  school/band, dispatch the most recent school year's document first; the stale sibling is held,
  not spent — it remains available if the recent one fails extraction (a cheaper 7→6 re-dispatch
  than paying for both up front).
- **COVID/stale down-rank or hold:** a record whose only year evidence is COVID-era or ≥3 school
  years old should not auto-send on tier alone — hold for a gate@5 label or require an explicit
  gate@6 override (mirrors the tier-B/C hold posture: the uncertain middle waits for judgment).
- **The signal problem is upstream:** dispatch needs a per-record **content school-year** signal
  to act on (URL/filename year patterns like `25-26`/`2018-2019`, in-text year mentions, capture
  date as a weak floor) — a Stage-5 deterministic signal + candidate Axis-3 facet
  (`content_school_year`), surfaced to the gate@6 preview. Detector/scoring use of it follows the
  measured-pass discipline (§3a of the Stage-5 note; kin to obs. 4's summer-school confounder).
- **UPDATE 2026-07-16 — measured, and the veto framing is refuted (STAGE5_FILTER_DESIGN §3a obs. 6).**
  This section's core lean is **CONFIRMED**: recency is a DISPATCH decision, and prefer-recent must be a
  **ranking, not a gate**. Measurement on the 473 labeled tier-A records killed the competing "stale veto"
  framing: at the recency floor (2023-24+) it removes **1** false-send while vetoing **17** real targets and
  *raises* the false-send rate 24.1%→24.8% — because staleness and target-absence are near-independent (a
  stale handbook usually still *contains* a real schedule). Marshall WI is this section's own case and proves
  the point: the 2025-26, 2021-22, and 2018-19 handbooks are **all** real targets — the recent one makes the
  others *redundant, not wrong*. Prefer-recent costs **zero recall by construction** (no fresher sibling ⇒ the
  old doc still sends), which is exactly why the ranking is safe where a gate is not.
- **DECIDED 2026-07-16 (Ian) — hard-reject vs. hold: HOLD.** And the "stale" floor is **pre-2017-18** (the
  CRDC 2017-18 federal input we already use for LCT — `DATA_SOURCES.md`), not the bell-year window: a
  pre-2017 doc breaks REQ-026's ≤3-year span against CRDC no matter how good its times look. Semantics =
  suppress-to-review + a scoring weight; the human can override. It is a **correctness guarantee that pays
  ~0 money** (measured: 4 tier-A pre-floor records, all real targets, 0 false-sends) — never justify it on
  spend. Hold rather than reject preserves districts whose *only* evidence is old (Brashear's 2012-13 HS
  Timetracker is that district's real bell table). Same risk-asymmetry test as
  `project-auto-act-when-failure-observable`: a hold is reversible and visibly fails; a hard-reject silently
  destroys a district's only evidence. Tracked: **#241** (the floor) — **#107** stays the parent for the
  shared `content_school_year` signal + the prefer-recent ranking.
- **RESOLVED + BUILT (PR #529, 2026-07-16; month-word dates #531 → PR #533).** The split landed exactly as
  the two halves above: the **#241 validity floor** lives in `release.py::pre_validity_floor` (Stage 5's
  release layer — `_VALIDITY_FLOOR_START = start_year(SPED_BASELINE_YEAR)` = 2017; a pre-floor record gets
  `decision: "hold"` with a `stale:pre-2017-18-validity-floor:<SY>` reason, human-overridable), and
  **prefer-recent** lives HERE, in `process_governance/stage6_dispatch.py::_prefer_recent_holds` — among
  send-eligible siblings covering the same school, the newest `content_school_year` sends and stale
  siblings HOLD (zero recall cost by construction: no fresher sibling ⇒ the old doc still sends).
- **The signal is BUILT:** `infrastructure/utilities/school_year.py::content_school_year(*sources)` —
  deterministic, URL-decode-first, source-ordered (a redirect URL can't leak a spurious year past the
  floor), guards for GUIDs/asset-ids (`live_feed_image/17728374` → no phantom year), CMS upload paths
  (`/wp-content/uploads/2021/05/` is not a vintage), calendar dates (`4-20-21-Minutes.pdf` is a date, not
  a SY), non-consecutive pairs (`2020-2023` is a plan span), and month-word dates (`December98` → SY
  1998-99, #531). Full derivation history: STAGE5 §3a obs. 6.
Cross-refs: REQ-044 (recency gate), REQ-007/school_year.py (COVID exclusion), the batch_00008
observation record (issues #60/#61's deferral note explains the measured-pass rule this follows).

---

## 4. Requirements to capture (seed from the Stage 6 user stories — not yet numbered)
- Initiate a dispatch of not-yet-extracted district representations (57); re-dispatch already-extracted reps
  to a different config (58); select an alternate target-flagged representation per URL (59–60).
- Dispatch organized by district/LEA (61); see + override the assigned council config (62–63).
- View available council configs; create new ones from OpenRouter models; see default assignment criteria (64–66).
- Per-dispatch cost estimate, refined with OpenRouter usage (67–68).
- Approve a dispatch for dispatch (69); multiple dispatch packages, approve-to-advance (70).

**Added from the routing commentary (Ian):**
- Council config follows the **2-voters-2-families → judge** template; hold **multiple swappable configs**,
  incl. a **single-model benchmark/testing mode** to re-validate composition on clean data.
- Route **per representation** to content-typed councils (the many-to-many mapping of §1/§3B), keyed on
  content format / capture signals (CMS) / state.
- **Per-model prompt variants** within a config (§3A).
- **Council/judge "request more evidence"** (§3F): more text reps, the image → image council, or a new
  Stage 2 query — i.e. **Stage 7 can trigger prior-stage scripts**, and Stage 6 equips the follow-up
  (incl. the OpenRouter session/context-persistence question).
- **Prioritization of District Hub schedules — BUILT as REQ-116 (#83, 2026-07-18; see the fourth hold-reason above).** If a district has a URL with either a labeled or A-scoring district hub schedule (either by school or by band) that covers all bands, then the best representation of that URL is the only URL that needs to be sent for the district on the first dispatch.

---

## 5. References
- Stage 6 user stories — now inline in §4 (migrated 2026-06-27 from the retired apga doc).
- `PIPELINE_GOVERNANCE_AND_STATE.md` §4/§5 (release/dispatch), §7a (council out-of-process).
- `docs/technical-notes/models-and-council-composition/LLM_COUNCIL_RESEARCH_2026-06.md` — cross-family consensus, judge, cost cascade.
- `EXTRACTION_BENCHMARK_FINDINGS.md` — model leaderboard + measured costs (the config candidates).
- REQ-054 (read-times invariant), REQ-055 (gross metric), REQ-056 (cross-family consensus), REQ-051 (budget governor), REQ-094 (`filtered.json`).

---

## 6. Provenance
Ian's routing commentary + the pencil sketch (`docs/diagrams/STAGE6-routing-pencil-sketch.drawio.svg`) were
**reconciled into §1–§4 on 2026-06-29** — the driving goal (§2), the per-representation many-to-many routing
+ the Mermaid translation (§1/§3B), the 2-voters-2-families → judge template + the two seed councils +
per-model prompts (§3A), and the "request more evidence" loop + session-persistence question (§3F). The
original free-form commentary is preserved in git history (and `docs/scratch-paper/STAGE6-Ian-thoughts-on-routing.md`)
if the raw voice is ever needed. **Reconciliation principle applied:** code is truth, design notes narrate
it, and per `PIPELINE_GOVERNANCE_AND_STATE.md` §1 the DB is the working store / JSON is a receipt —
so this note no longer calls `filtered.json` Stage 6's "input."
**2026-07-02 — six defects closed by adversarial review (fable review issues #36, #37, #38, #39, #52,
#53, #54, #55).** Found by a fresh-eyes review, none by normal use: (1) the council family-diversity
validator's fallback for an uncatalogued model id used the raw provider prefix rather than a normalized
family, so two uncatalogued Mistral models could pass the cross-family check — exactly the false-consensus
risk the check exists to prevent; (2) the gate@6 preview and the actual freeze were computed from the live
DB independently, so labels/splits/follow-ups edited between preview and approve could make the frozen
dispatch differ from what was reviewed, with no warning; (3) the handbook harvest-slice page range
(`pages`) was computed at Stage 5 but silently dropped at Stage-6 package assembly, so Stage 7 would have
read the whole PDF instead of the materialized slice; (4) the district_status.json backup could record
phantom `dispatched` events if the handoff file write failed after the events were exported but before
commit; (5) the dispatch identity hash was order-sensitive, so the same district/rep selection could hash
differently depending on request order, weakening the same-content dedup; (6) an empty effective
selection could still freeze a 0-district handoff, and an unknown per-rep council override silently fell
back to auto-routing instead of surfacing the stale reference. All six fixed; see §0's table for the
present-state description of each fix.

**2026-07-11 — initial rep-selection didn't apply the request loop's yield-ranking (#230, fixed
2026-07-12, PR #240).** Found in the batch_00013 shakedown: Redbank Valley's round-1 dispatch sent a
`harvest_slice.txt` rep (0 detected time-patterns) while the SAME record's `pdftotext.txt` (90 detected
time-patterns) sat unsent as an alternate — Stage 7's request loop caught it and recovered via a `7→6`
retry (§3F), but only after a wasted paid round. `rank_alternates` (STAGE7 §4, #155) already encoded the
correct yield-first ladder for RETRIES; the initial Stage-6 dispatch pick didn't reuse it. `rank_alternates`
itself couldn't be imported directly (stage5_filter/stage7_extract are import-linter-separated siblings —
neither may import the other), so `stage5_filter.release.best_send`'s handbook-slice branch now runs its
OWN yield comparison (the slice sends only when its `n_times` matches or beats the district's best general
text rep), with a dedicated cross-layer test (`test_handbook_yield_rule_matches_rank_alternates_ordering`,
`tests/test_release.py`) pinning the two independent implementations to the same ordering — a live-drift
guard standing in for the reuse the layering forbids. See `STAGE7_EXTRACT_DESIGN.md` §6 for the
full PR #240 decision-log entry (also #233/#234/#235, resolved in the same PR).

**2026-07-13 — gate@6 console redesigned around a persisted draft dispatch (PR #256), then a 10-angle
review found + fixed 12 more defects (PR #256 follow-up commit).** The console's UX had two problems
flagged from direct use: the left pane mixed a district-candidate checklist with a separate flat
dispatch list, and the center pane sat idle until districts were checked and Preview clicked. Rebuilt on
Stage 1's `Batch`/`BatchDistrict` pattern (§0b: `dispatch_draft`/`dispatch_draft_district`, one unified
list, an always-editable/read-only center pane). A first pass badged dispatch origin by `dispatch_draft`
join-absence (`from_draft: bool`), which turned out to make a positive claim from an absence — every
pre-redesign handoff, including ~12 genuine console/first-run dispatches, badged "from Stage 7." Fixed by
deriving a 3-value `origin` from `extraction_request.executed_ref`/`route` receipts instead of an
absence check (§0b) — no backfill, verified against all 32 pre-redesign handoffs (20 stage7 / 12 console,
0 orphans). A subsequent 10-finder-angle max-effort review of the full PR then found **7 confirmed +
5 plausible** issues, all fixed same-session: `set_verified_only` was clobbering the precious
`district_status` registry with the draft id recorded as a fake district (the exact bug class the
origin-derivation fix's sibling district-scoped ops had already avoided, missed on this one op);
`_origin_case` hardcoded the route literal `'7->6'` instead of the existing `RQ.ROUTE_ALT_REP` constant;
a missing `district_id` on an edit reached an unhandled `IntegrityError` (500) instead of a clean 400; a
malformed `set_override` raised `KeyError`, miscaught as 404 instead of 400; the detail pane had no
fetch-staleness guard (a slow response from a stale click could overwrite a newer selection); the
add-district picker showed unlabeled `n_send` counts even in verified-only mode; and `usd()` had drifted
to two different decimal precisions between `stage6.js` and `stage7.js`. The five plausibles (a silent
`to_view`/priced-package district-count mismatch, an unlocked TOCTOU on every draft mutator, the same
TOCTOU shape on draft creation, a docstring overclaiming crash-atomicity, and a silent name-lookup-miss
fallback) were all investigated and confirmed real, then fixed. See §0b for the present-state description
of every fix (the `_locked_draft`/`isCurrent`/`effSend`/`missing_from_release` mechanisms).

**2026-07-25 — `dispatch_type` landed as a rep-grain (not district-grain) attribute (epic #617/#618,
commit `bcb4e26`).** The initial plan read "if any selected DISTRICT is benchmark-provenance, force
benchmark" — the exact district-identity coupling the epic exists to retire, relocated one stage
upstream; it would have permanently walled every `batch_00000` district out of ever composing a
production dispatch again, regardless of how fresh its representations became. Corrected to
representation grain, and to **REFUSE, never coerce**: a dispatch carries one type, so auto-forcing it
off a single benchmark rep would silently wall every OTHER district in that dispatch off from a
Stage-9 write. Landed shape: preview reports (`benchmark_reps` on the draft view, mirroring
`missing_from_release`), freeze refuses (naming the offending reps), an explicit
`dispatch_type='benchmark'` always passes and may knowingly mix provenance (mixing is the point of an
A/B). Folding `dispatch_type` into `handoff._identity` gave the #37 preview→freeze staleness check
coverage of a type flip for free — no new machinery. Full derivation: findings report §10.3.

**2026-07-25 — the freeze guard had two bypass paths, both fixed same day (#644).**
`assert_dispatch_type_allowed` was called at exactly one site (the normal gate@6 freeze); the two
gate@7 back-edges (`stage7_execute.py::_bundle_alternate`, `::_dispatch_recover_band`) called
`HND.freeze(...)` directly and could have minted a production dispatch containing injected `gt://`
reps — it had never fired only because #134's since-retired membership wall kept benchmark districts
away from both paths, a second instance of a district-identity accident propping up a provenance rule.
Fixed via a `_refuse_benchmark_reps` adapter at both sites, plus a fitness test that walks the AST of
every function containing an `HND.freeze` call and asserts the guard precedes it — targeting the
*class* of bug (a missing call site), not just the two found. Full derivation: findings report §10.16.

**2026-07-28 — gt:// visibility vs. selection separated as two different axes (#662 decision 4,
confirmed settled), and the selection axis found still broken (#679, open, blocking).** Benchmark-
provenance reps are deliberately BADGED, never filtered from view, at gate@5/gate@6 — auditability
requires the reviewer to see what exists. But the DEFAULT SELECTION logic (`release.best_send`,
`stage6_dispatch._hub_priority_holds`) has no knowledge that `dispatch_type` exists, so it can (and, on
a live measured draft, did) pick a benchmark-provenance rep as "best" — which the freeze guard then
correctly refuses, leaving the district unable to compose a production dispatch at all. See §B (the
paragraph immediately after the hub-priority/REQ-116 description) for the live Bangor/Worcester
measurement and the not-yet-built fix. Full derivation: task context §10.3/§10.16/§12.3/§13 of the
2026-07-25 findings report (§10.3/§10.16 appended 2026-07-25, §12.3/§13 appended through 2026-07-28).

**2026-08-23/24 — the already-extracted delta shipped (#717/REQ-186), then a 12-finding review round
fixed 9 (3 sev:critical) same-day (#903-#912; #909/#914 deferred with rationale on the issues, #913
closed as a duplicate of #901).** Measured first (`2026-08-23-already-extracted-delta-measure.py`):
`batch_00043` was 53% duplicate — 18 of 34 sendable reps already bought, four districts (Little Rock,
New Haven Unified, Washoe, Sweetwater) composing to ZERO new work — live specimens of gate@6 re-buying
a council read production already had. The measurement overturned the obvious first-draft rule
("subtract reps from error-free runs"): `extraction.n_errors` is per-(district,handoff) not per rep, so
one errored rep would re-admit its whole run (a live case would have gone 7 reps → 0, needlessly
re-buying 32 reps across 11 districts that demonstrably succeeded). Shipped instead: a `school_fact` row
is per-rep proof that rep was read, outranking the run-level error flag — the seventeenth instance of
the house "measure before fixing" pattern. Landed as ONE exported predicate (REQ-182),
`common/extraction_delta.py::already_extracted_reps`, consulted last in `district_release_input`'s
narrowing-pass chain (§0's table has the mechanism). The critical findings from the review round: **#903**
— the delta had no console-reachable override, so the #689 gate@8 8→6 send-back route (which seeds a
draft) could compose a cleanly-extracted district to zero sends with no way out short of a raw API POST;
fixed with a per-draft `redo` boolean in `dispatch_draft.meta_json` + a gate@6 toggle. **#904** — the 7→6
alternate-rep bundler (`stage7_execute.py::_bundle_alternate`) had its own already-failed-file exclusion
set but never consulted the new delta, so it could still re-offer a rep an unrelated LATER production
run had bought; fixed by merging `already_extracted_reps` into that same exclusion set. **#905** —
`redo` wasn't part of the freeze identity, so a redo flip between preview and freeze wouldn't have
409'd and the frozen receipt couldn't answer "was this a redo?"; fixed by folding it into
`handoff.py::_identity` alongside `dispatch_type`/`verified_only`. Six more (non-critical) findings
fixed the same round: a second `_HANDOFF_DIR` spelling in `closing_argument.py` that should have read
`paths.HANDOFFS_DIR` (#906); a wrong-shaped receipt 500ing the whole multi-district preview instead of
degrading to fact evidence (#907); a handoff-hash join fanout doubling `SUM(n_errors)` because
`handoff_hash` isn't unique in the `handoff` table (#908); an eager fact-evidence query paid on every
all-clean preview (#910, now lazy); `redo`/`verified_only` accepting non-boolean JSON silently as truthy
instead of 400ing (#911); and a partially-held record (one rep bought, a sibling not) having no
per-record signal until the `already_extracted_partial` sidecar (#912). `verify_717_console.mjs`'s own
first run caught two live bugs invisible to 2480+ DB-free/govdb tests: `build_handoff_package` never
received the `redo` kwarg threaded into `/api/handoff/preview` (a hard 500 on any redo preview), and a
district the delta emptied rendered "no send-eligible records" directly above the already-extracted
rows explaining why — a self-contradiction fixed with a dedicated "every send-eligible rep here was
already extracted… nothing new to buy" note (the held-record-visibility lesson applied to the
zero-new-work case). Both fixed before the console suite went 17/17, then 21/21 once extended to drive
the new redo toggle end-to-end.
