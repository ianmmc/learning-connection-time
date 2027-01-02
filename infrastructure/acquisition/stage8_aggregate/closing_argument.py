"""Stage 8 — the "closing argument": assemble one district's per-band determination into a
reviewable + freezable evidence package (STAGE8_AGGREGATE_DESIGN §2).

The metaphor (Ian, 2026-07-13): gate@8 is an attorney's closing argument — state the claim, marshal
the evidence, confront the gaps honestly. This module builds that package for one district so a human
(later, an auto-gate) can reconstruct the chain from a published LCT minute all the way back to the
discovered URL and the capture, WITHOUT re-running anything.

Split, mirroring aggregate.py / test_aggregate.py:
  - `build_closing_argument(...)` is PURE — no DB, no disk — so the composition is unit-testable with
    synthetic inputs (tests/test_closing_argument.py);
  - `load_closing_argument(session, district_id)` is the thin I/O wrapper that gathers the ingredients
    (school_fact via the cumulative merge, the immutable Stage-6 handoff for URL/reps, state_event for
    capture time, district_target for the NCES denominator) and calls the pure builder.

Provenance is the IMMUTABLE handoff + state_event (both precious), NOT the regenerable
record->capture join that can dangle after a Stage-5 re-ingest (design note §2a.1).
"""
from __future__ import annotations

import json

from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_sampling as SS
from infrastructure.acquisition.common import slot_spine as SP
from infrastructure.acquisition.common.school_match import norm_school as _norm
from infrastructure.acquisition.common.school_match import resolve_school_identity
from infrastructure.acquisition.common.timeutil import hhmm_to_min
from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

# band -> the single NCES LEVEL key that maps to it (inverse of SS.LEVEL_BAND, 1:1 for the clean
# three). "Other"/"Secondary"/ambiguous levels map to NO band and are surfaced as a caveat, mirroring
# SS.real_bands_for_district's own treatment — so a band denominator is never silently inflated.
_BAND_LEVEL = {band: level for level, band in SS.LEVEL_BAND.items()}


def _models(f):
    """Parse a school_fact row's models_json into a list; tolerant of already-parsed / missing."""
    m = f.get("models") if "models" in f else f.get("models_json")
    if isinstance(m, list):
        return m
    if not m:
        return []
    try:
        return json.loads(m)
    except (TypeError, ValueError):
        return []


def _band_denominator(band, nces_by_level):
    """N_total for a band = the clean-LEVEL NCES count that maps to it (Elementary/Middle/High).
    Conservative and honest: ambiguous levels are not attributed to any band."""
    level = _BAND_LEVEL.get(band)
    if not level:
        return None
    return (nces_by_level or {}).get(level)


def _override(human_determination):
    """Parse a school_fact.human_determination into the recorded human override (§2a.3), or None. Stored
    as a JSON record {start_time, end_time, reason, actor, at} by the gate@8 override endpoint; the
    council's original times are preserved on the fact (never destroyed). Tolerant of the empty-string
    default + any legacy plain-string value (returned under `note`)."""
    if not human_determination:
        return None
    try:
        d = json.loads(human_determination)
        return d if isinstance(d, dict) else {"note": str(human_determination)}
    except (TypeError, ValueError):
        return {"note": str(human_determination)}


def _effective_times(f, ov):
    """The OPERATIVE (start, end, gross) for a merged fact = the human override APPLIED over the council's
    reading. A recorded times-override REPLACES the council value in the displayed determination AND in
    the modal calculation (§2a.3, revised 2026-07-13): the reviewer is correcting the number they are
    about to approve, so the mode must see it — otherwise the override is cosmetic and the human approves
    a value they already corrected away from. The council's original stays on the fact for the receipt.

    Only a times-override recomputes: a fact with no start/end override keeps its stored gross VERBATIM
    (no re-derivation, so a non-overridden fact is byte-identical to before). An override supplying only
    one endpoint keeps the council's other endpoint; the recombined pair goes through the CANONICAL
    `AGG.gross_from_times` — the same parse + REQ-055 PLAUSIBLE gate the council path enforces (15c67c4
    review: the first draft's inline arithmetic bypassed the gate AND silently reverted to the stale
    council gross on an unparseable override while still claiming it applied). An invalid stored override
    is NOT applied: council values stand and `error` names why, so the console shows a visible
    "override invalid" state instead of lying in either direction. The endpoint validates before storing
    (server.py), so this path is defense-in-depth for legacy/hand-written rows.

    `ov` is the caller's already-parsed `_override(...)` result (or None). Returns
    {start, end, gross, error} — error ∈ (None, "override_unparseable", "override_implausible")."""
    ov = ov or {}
    start, end = ov.get("start_time"), ov.get("end_time")
    if start is None and end is None:
        return {"start": f.get("start_time"), "end": f.get("end_time"),
                "gross": f.get("gross_minutes"), "error": None}
    if start is None:
        start = f.get("start_time")
    if end is None:
        end = f.get("end_time")
    gross, err = AGG.gross_from_times(start, end)
    if err:
        return {"start": f.get("start_time"), "end": f.get("end_time"),
                "gross": f.get("gross_minutes"), "error": f"override_{err}"}
    return {"start": start, "end": end, "gross": gross, "error": None}


def _council_evidence(evidence_json):
    """Parse a school_fact.evidence_json ({model: {quote, locus, stated_minutes, ...}}, v2 only) into
    a render-ready summary + the full per-model detail. Returns None for pre-v2 rows (evidence absent),
    so the receipt says so honestly rather than implying a quote we never captured (§2a.6)."""
    if not evidence_json:
        return None
    try:
        by_model = json.loads(evidence_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(by_model, dict) or not by_model:
        return None
    quote = next((e.get("quote") for e in by_model.values() if (e or {}).get("quote")), "")
    locus = next((e.get("locus") for e in by_model.values() if (e or {}).get("locus")), "")
    stated = [e.get("stated_minutes") for e in by_model.values() if (e or {}).get("stated_minutes") is not None]
    return {
        "quote": quote, "locus": locus,
        # path 2 (option b): corroboration only — gross stays canonical. Reported when ANY model read
        # an explicit minutes statement. `agree` is a THREE-state flag (review round, PR #252): True =
        # >=2 models stated the same number (real cross-model corroboration), False = >=2 stated and
        # they differ, None = only one model stated it — single-source, NOT agreement; rendering a lone
        # reading as "models agree" would overstate corroboration, the exact dishonesty §2c.4 forbids.
        "stated_minutes": stated[0] if stated else None,
        "stated_minutes_agree": (len(set(stated)) == 1) if len(stated) >= 2 else None,
        "n_models_stated": len(stated),
        "by_model": by_model,
    }


def live_band_rosters(district_id):
    """Use the same missing-CCD fallback at hand-entry and aggregation."""
    try:
        return SS.band_rosters_for_district(district_id)
    except Exception:
        return None


def school_key_for(band_rosters):
    """#1337: resolve hand-add collisions on the same roster in either arrival order."""
    roster = SS.roster_recs_of(band_rosters)

    def key(band, school):
        return band, resolve_school_identity(school, band, roster)[0]

    return key


def build_closing_argument(district_id, *, merged_accepted, merged_unresolved,
                           nces_total, nces_by_level, schools_by_band,
                           evidence_by_reckey=None, capture_events=None, roster_names=None,
                           exclusions=None, human_added=None, band_rosters=None,
                           merged_superseded=None, year_conflicts=None, last_receipt=None,
                           slot_assignments=None, intent_by_reckey=None):
    """Compose the closing argument for one district from already-gathered ingredients. PURE.

    Inputs:
      merged_accepted / merged_unresolved : the output of AGG.merge_fact_runs over the district's
          production school_fact rows (each dict carries band, school, status, start_time, end_time,
          gross_minutes, method, models_json, rec_key, extraction_id).
      nces_total       : district.nces_school_count (scalar) — for the #237 contamination detector.
      nces_by_level    : {NCES level: count} — the per-band denominator source.
      schools_by_band  : {band: {"schools": [...]}} — the Stage-1 roster (claimed-band + name source).
      evidence_by_reckey : {rec_key: {url, reps, decision, reason, ...}} from the immutable handoff;
          the FALLBACK evidence source. When a merged fact carries `handoff_evidence` (attached by
          load_closing_argument from the fact's OWN handoff — the run that actually produced the
          winning times, review round PR #252), that wins; this map covers facts whose own handoff
          receipt is missing. Missing everywhere -> evidence: None (surfaced honestly).
      capture_events   : district-grain state_event stage-3 capture rows (list of {created_at, outcome}).
      roster_names     : flattened roster names for the contamination detector's keeper hint.
      band_rosters     : #253 — SS.band_rosters_for_district's live ccd_sch fillability roster
          ({band: {total, by_source, schools, slot_recs}, "_unattributed": [...], "_year": ...}), or None when
          the CCD files aren't on disk. When present it is the band DENOMINATOR (a KG-08
          'Elementary' K-8 counts toward middle — the Santa Fe 200%-coverage fix); when None the
          old clean-LEVEL denominator and all-fact sampling stand (matches unknown).
      exclusions       : #257 — the district's standing human band-exclusions, list of
          {band, school, reason, actor, created_at}. An excluded (band, school) is a fact whose
          OBSERVATION is correct but whose band membership is stale (the temporal grade-reconfiguration
          class — Coffee County's Kinston/Zion Chapel). Excluded facts leave the band's mode/count but
          stay VISIBLE (struck-through at render, in the frozen receipt) — a recorded, auditable human
          decision, never a deletion. Matching is on the normalized school name (same axis as the merge),
          scoped per (band, school): a K-12 can be excluded from `elementary` and kept in `high`.
      merged_superseded : #254 — the year-superseded accepted facts merge_fact_runs set aside
          (with_superseded=True): a known, NEWER school_year beat a known older one for the same
          (band, school). Surfaced in negative_space so the reviewer SEES why the stale rows left
          the mode (no-silent-caps); each entry pairs the loser with its superseding winner.
      year_conflicts   : #254 — AGG.detect_year_conflicts over the raw cross-run rows: the
          (band, school) groups mixing known years or known/unknown, each side carrying its
          source_file as a format HINT for the reviewer (never an automatic rule).
      last_receipt     : #499 — the parsed receipt_json of the district's LATEST gate@8 approval
          (or None). The roster-drift baseline: live slots diffed against the last slot list a
          human signed (schools closing/opening/reclassifying over the long horizon). Pre-#499
          receipts carry no slots — drift honestly reports nothing to diff against.
      slot_assignments : #499 REQ-145 — the district's standing SlotAssignment rows (precious):
          human slot dispositions (assign / reject / confirm_extra) applied inside the projection;
          they enter the fingerprint (a disposition moves which slot a vote lands on, #257
          precedent) and are surfaced in negative_space.slot_assignments.
      intent_by_reckey : #499 REQ-145 — {rec_key: [intended school name, ...]} from Stage-2
          discovery (record.intended_schools_json): the ambiguity tie-breaker + extras provenance.
          Weight, never override — intent alone never creates a match.

    Returns the closing-argument dict (see the module/design note); self-contained, JSON-serialisable,
    ready to render at gate@8 and to FREEZE into the immutable approval receipt.
    `negative_space.unsatisfied_bands` is claimed bands absent from the computed band aggregates after
    exclusions, valid human additions and aggregation filters. Stage 9 uses these for statutory
    fallback. For REQ-149 completeness use the per-band satisfaction flag.
    """
    evidence_by_reckey = evidence_by_reckey or {}

    # ONE enrichment pass over the merged facts (15c67c4 review: the earlier shape parsed the override
    # twice and derived "was it overridden" three independent ways) — each fact is paired with its
    # parsed override and its override-EFFECTIVE times, and everything downstream reads this one
    # structure. The (start, end, gross) fed to the MODE are the effective values (§2a.3, revised
    # 2026-07-13): a human correction to a school's times moves the band's mode, not just an annotation.
    # Keep repair targets outside bands: a rejected entry may be its band's only fact.
    invalid_clocks = []
    excl_of = {(e["band"], _norm(e["school"])): e for e in (exclusions or [])}
    enriched = []
    for f in merged_accepted:
        ov = _override(f.get("human_determination"))
        eff = _effective_times(f, ov)
        enriched.append((f, ov, eff))
        if (f["band"], _norm(f["school"])) in excl_of:
            continue
        # Only a successful correction supersedes a malformed council endpoint.
        failed = eff["error"] == "override_unparseable"
        if failed or any(t is not None and hhmm_to_min(t) is None for t in (eff["start"], eff["end"])):
            invalid_clocks.append({
                "kind": "override" if failed else "council", "band": f["band"],
                "school": f["school"], "fact_id": f.get("fact_id"),
                **{k: ov[k] if failed and ov.get(k) is not None else f.get(k)
                   for k in ("start_time", "end_time")}})

    # Reshape to district_bands_from_facts' input shape (the server.py gate@7 twin) — one source of
    # truth for the per-band value, degenerate filter, and contamination flag.
    agg = [{"band": f["band"], "school": f["school"],
            "start": eff["start"], "end": eff["end"], "gross": eff["gross"],
            "models": _models(f), "method": f.get("method"), "rec_key": f.get("rec_key"),
            "applies_to": f.get("applies_to")} for f, ov, eff in enriched]

    # #257: apply the standing human band-exclusions BEFORE the mode — an excluded (band, norm_school)
    # leaves the band's value/count entirely (the human sibling of the automatic exclude-but-surface
    # detectors: degenerate_school_facts #245, contamination #237). Applied exclusions are carried for
    # the receipt/render; a stored exclusion matching no current fact is dormant (kept in the DB, not
    # reported here — it re-applies automatically if a follow-up re-extracts that school).
    applied_exclusions = sorted(
        ({**excl_of[(r["band"], _norm(r["school"]))], "school": r["school"]}
         for r in agg if (r["band"], _norm(r["school"])) in excl_of),
        key=lambda e: (e["band"], _norm(e["school"])))

    # #474: hand-entered schools (the last-resort fallback to #473 re-extraction) VOTE in the mode like
    # any human determination (§2a.3) — the API validated times/plausibility/citation before storing;
    # the defensive re-derivation here mirrors _effective_times' posture (a legacy/hand-written row
    # that no longer parses is dropped from the mode, never silently trusted). An exclusion on the same
    # (band, school) beats the add — a struck school can't be re-injected by a stale hand-entry.
    school_key = school_key_for(band_rosters)
    blocked = {school_key(e["band"], e["school"]) for e in (exclusions or [])}
    by_identity = {}
    for ha in (human_added or []):
        key = school_key(ha["band"], ha["school"])
        if key in blocked:
            continue
        gross, err = AGG.gross_from_times(ha.get("start_time"), ha.get("end_time"))
        if err:
            if err == "unparseable":
                invalid_clocks.append({"kind": "hand-add", "band": ha["band"], "school": ha["school"],
                                       "start_time": ha.get("start_time"), "end_time": ha.get("end_time")})
            continue
        # #474 re-adding replaces, even when older rows predate alias-aware entry.
        previous = by_identity.get(key)
        if not previous or (ha.get("created_at") or "") > (previous[0].get("created_at") or ""):
            by_identity[key] = ha, gross

    # #1337: a later extraction can rediscover a hand-added school under a roster alias.
    # Reuse the nonvoting row marker (also honored by Stage 9), NOT a standing exclusion:
    # removing the hand-add must immediately restore the council vote.
    if by_identity:
        for r in agg:
            key = (r["band"], _norm(r["school"]))
            match = by_identity.get(school_key(r["band"], r["school"]))
            if match and key not in excl_of:
                ha, _ = match
                excl_of[key] = {"reason": f"superseded by human-added {ha['school']}",
                                "actor": ha.get("actor"), "superseded_by": ha["school"]}

    included_agg = [r for r in agg if (r["band"], _norm(r["school"])) not in excl_of]
    human_of = {}
    for ha, gross in by_identity.values():
        human_of[ha["band"], _norm(ha["school"])] = ha
        included_agg.append({"band": ha["band"], "school": ha["school"], "start": ha["start_time"],
                             "end": ha["end_time"], "gross": gross, "models": [],
                             "method": "human_added"})
    bands = AGG.district_bands_from_facts(included_agg)
    degenerate = AGG.degenerate_school_facts(agg)
    # The FULL live roster (Stage-1 roster_names is only the selected subset) — shared by the #237
    # keeper hint (#499 PR-B: contaminants ≡ slot extras, so both see the same roster) and the #253
    # campus resolution below.
    cs_roster = list(roster_names or [])
    for _b, _m in ((band_rosters or {}).items()):
        if isinstance(_m, dict) and _m.get("schools"):
            cs_roster.extend(_m["schools"])
    contamination = AGG.detect_single_school_over_extraction(agg, nces_total, cs_roster)

    # #253 A1: combined-scope extracted names ('k8 schools', 'milagro and ortiz schools') — a group
    # description landing as one pseudo-school row. Detect-and-flag (#237 posture): the flagged fact
    # KEEPS its vote until the reviewer disposes (exclude via #257, or the roster-template
    # slot-projection once built).
    cs_of, combined_scope = {}, []
    for r in agg:
        key = (r["band"], _norm(r["school"]))
        if key in cs_of:
            continue
        # #254: a council applies_to == "multiple" reading merges into this flag surface — the UNION
        # of the deterministic name detector and the page's own stated scope (same render; `source`
        # says which said so). A scope warning is a warning, whichever side raised it.
        m = SS.combined_scope_name(r["school"], cs_roster)
        council_scope = r.get("applies_to") == "multiple"
        if m or council_scope:
            m = {**(m or {"school": r["school"], "kind": "council_scope", "campuses": []}),
                 "source": "name+council" if (m and council_scope) else
                           "council" if council_scope else "name"}
            cs_of[key] = m
            superseded = excl_of.get(key, {}).get("superseded_by")
            combined_scope.append({**m, "band": r["band"], "excluded": key in excl_of and not superseded,
                                   **({"superseded_by": superseded} if superseded else {})})

    # per-(band, normalized-school) lookup off the winning merged fact — the merge already deduped to
    # one winner per (band, norm_school), so this is 1:1 with bands' school entries. The evidence
    # attached here is resolved from the WINNING fact itself: its own handoff's record when the loader
    # supplied it (`handoff_evidence` — the run that actually produced the displayed times), else the
    # rec_key fallback map; `source_file` comes from the same winning fact, never from an unordered
    # sibling row (both were review-round fixes, PR #252: the old rec_key-only join could attach a
    # DIFFERENT run's URL/reader to the times being approved).
    fact_of = {(f["band"], _norm(f["school"])): (f, ov, eff) for f, ov, eff in enriched}

    def _school_evidence(f):
        ev = f.get("handoff_evidence") or (evidence_by_reckey.get(f.get("rec_key")) if f.get("rec_key") else None)
        if ev and f.get("source_file"):
            ev = {**ev, "source_file": f["source_file"]}
        return ev

    # #498 (PR #500 review round): the LIVE roster replaces the carve-out-blind aggregate signal 1
    # inside real_bands_for_district, so a district whose only 'Middle'-tagged schools are
    # intermediates can't claim a phantom middle band here (or in the Stage-7 spend gate, whose
    # callers pass the same roster).
    claimed = SS.real_bands_for_district(nces_by_level, schools_by_band, band_rosters=band_rosters)
    satisfied = set(bands.keys())

    out_bands = {}
    for band, b in bands.items():
        schools = []
        for sc in b["schools"]:
            ha = human_of.get((band, _norm(sc["school"])))
            if ha:
                # #474: a hand-entered school has no council fields — it carries its citation instead,
                # rendered visibly tagged (the mirror of #257's struck-but-visible treatment).
                schools.append({**sc, "rec_key": None, "fact_id": None,
                                "council_start_time": None, "council_end_time": None,
                                "council_gross": None, "evidence": None, "council_evidence": None,
                                "human_override": None, "override_applied": False,
                                "override_error": None,
                                "school_year": None,
                                "human_added": {"source_url": ha.get("source_url"),
                                                "reason": ha.get("reason"), "actor": ha.get("actor"),
                                                "created_at": ha.get("created_at")}})
                continue
            f, ov, eff = fact_of.get((band, _norm(sc["school"])), ({}, None, {}))
            # sc.start_time/end_time/gross are the OVERRIDE-EFFECTIVE values (they came through `agg`);
            # carry the COUNCIL original alongside so the row can show "council read X → override Y".
            # `override_applied`/`override_error` are the SERVER-computed truth (one derivation, here),
            # so the console never re-derives override state from raw fields (15c67c4 review).
            schools.append({**sc, "rec_key": f.get("rec_key"), "fact_id": f.get("fact_id"),
                            "council_start_time": f.get("start_time"), "council_end_time": f.get("end_time"),
                            "council_gross": f.get("gross_minutes"),
                            "evidence": _school_evidence(f),
                            "council_evidence": _council_evidence(f.get("evidence_json")),
                            "human_override": ov,
                            "override_applied": bool(ov) and not eff.get("error")
                                                and bool(ov.get("start_time") or ov.get("end_time")),
                            "override_error": eff.get("error"),
                            # #254: the year the page itself stated (council consensus), or None —
                            # rendered as a muted chip beside the times
                            "school_year": f.get("school_year"),
                            "combined_scope": cs_of.get((band, _norm(sc["school"])))})
        # #257: the band's excluded schools ride along AFTER the included rows — struck-through at
        # render, in the frozen receipt, NOT in the mode/count above (bands was built exclusion-first).
        for (xband, xnorm), e in sorted(excl_of.items()):
            if xband != band:
                continue
            f, ov, eff = fact_of.get((band, xnorm), (None, None, None))
            if f is None:
                continue
            schools.append({"school": f["school"], "start_time": eff["start"], "end_time": eff["end"],
                            "gross": eff["gross"], "models": _models(f), "human_determination": "",
                            "rec_key": f.get("rec_key"), "fact_id": f.get("fact_id"),
                            "council_start_time": f.get("start_time"), "council_end_time": f.get("end_time"),
                            "council_gross": f.get("gross_minutes"),
                            "evidence": _school_evidence(f),
                            "council_evidence": _council_evidence(f.get("evidence_json")),
                            "human_override": ov,
                            "override_applied": bool(ov) and not eff.get("error")
                                                and bool(ov.get("start_time") or ov.get("end_time")),
                            "override_error": eff.get("error"),
                            "school_year": f.get("school_year"),
                            "combined_scope": cs_of.get((band, xnorm)),
                            "excluded": e})
        # #253: the denominator is the LIVE band-SERVING roster when available (a KG-08 'Elementary'
        # K-8 counts toward middle — Santa Fe's middle reads 4-of-9, not 4-of-2), with the old
        # clean-LEVEL count kept alongside for continuity and as the fallback when the CCD files
        # aren't on disk. The receipt carries the denominator's own provenance (design note §2c:
        # "if the denominator is wrong, every sufficiency statistic lies").
        n_total_level = _band_denominator(band, nces_by_level)
        broster = (band_rosters or {}).get(band)
        if broster:
            n_total = broster["total"]
            denom = {"source": "band_roster", "by_source": broster["by_source"],
                     "nces_year": (band_rosters or {}).get("_year")}
        else:
            n_total = n_total_level
            denom = {"source": "nces_level", "by_source": None, "nces_year": None}
        # #696: relation 2 minus relation 1 — how many of this band's denominator schools sit
        # OUTSIDE its Stage-1 pool. Two structural causes, both meaning "never directly TARGETED
        # for this band": anti-dilution placed the school in another band's pool (the
        # K-8-serves-middle case), or the ≤12/band queue-time cap dropped it (Fairbanks
        # elementary: 20 serve, pool capped at 12). NOT a hard coverage cap — a district-wide hub
        # page or a human_added_fact can still fill an outside-pool school's slot (Fairbanks
        # elementary samples 18/20 against its 12-school pool); the number says what discovery +
        # follow-up will never seek, so the reviewer can tell "never sought" from "sought and
        # missed". Server-computed so the console renders, never re-derives. None when either
        # side is unavailable — the pool side is the Stage-1 QUEUE-TIME SNAPSHOT
        # (schools_by_band_json; `{}` when district_target is absent — the load_closing_argument
        # default, so `{}` must read as unknown, not as an empty pool), while the roster side is
        # live ccd_sch: the same snapshot-vs-live vintage mix the `_level_overrides` note below
        # documents, surfaced in the console copy rather than silently blended.
        n_outside_pool = None
        if broster and schools_by_band:
            # ONE spelling of pool membership (SS.stage1_pool_ids), shared with Stage-7's
            # mode-check targeting (#703 review) — band absent from the snapshot reads as an
            # empty pool HERE deliberately: with the snapshot itself non-empty, this band was
            # simply never selected, so its whole roster is genuinely outside (pinned by
            # test_band_absent_from_a_real_pool_reads_all_outside).
            pool_ids = SS.stage1_pool_ids(schools_by_band).get(band) or set()
            n_outside_pool = sum(1 for r in broster.get("slot_recs", [])
                                 if str(r.get("school_id")) not in pool_ids)
        out_bands[band] = {
            "gross_minutes": b["gross_minutes"], "start_time": b["start_time"],
            "end_time": b["end_time"], "method": b["method"],
            "sampling": {
                "n_total": n_total,
                "n_total_level_only": n_total_level,
                "n_outside_pool": n_outside_pool,
                "denominator": denom,
            },
            "schools": schools,
        }

    # #499 (REQ-144): the slot projection — each band's LIVE roster crossed with its INCLUDED facts
    # (mode-voting rows + human adds; an excluded fact doesn't fill a slot — the human struck it from
    # the band). Coverage gaps become identified unfilled slots, not count arithmetic; facts matching
    # no slot are first-class unmatched-extras (the roster is an overlay, never a cage). Slots ride
    # per band in the artifact (and thus the frozen receipt) but stay OUT of fingerprint() — roster
    # drift must not stale an approval (the drift surface below reports it instead).
    roster = SS.roster_recs_of(band_rosters)
    facts_by_band = {}
    for r in included_agg:
        facts_by_band.setdefault(r["band"], []).append(
            {"school": r["school"], "rec_key": r.get("rec_key"),
             "school_id": AGG.fact_school_key(r, roster)[1] if r["method"] != "human_added" else None})

    # #499 REQ-146: the band-grain fact — the band's INCLUDED combined-scope row (a blanket group
    # descriptor / council-stated scope, or a conjunction with resolved campuses). It attaches to
    # the BAND NODE: votes once in the mode (it already does, as one row), never per projected
    # slot; the projection marks the slots it covers. One per band (first by school key —
    # deterministic); additional combined-scope rows keep their per-row flags.
    band_facts_in = {}
    for r in included_agg:
        key = (r["band"], _norm(r["school"]))
        m = cs_of.get(key)
        if not m or key in excl_of or r["band"] in band_facts_in:
            continue
        w = fact_of.get(key)
        # #499 v4 (REQ-148): the council's verbatim campus_names reading UNIONS with the name-side
        # detector's roster-resolved campuses — both feed the deterministic campus fill (a junk or
        # hallucinated name matches no roster slot and does nothing). Tolerates the parsed-list
        # form (pure tests) and the persisted JSON column.
        council_camps = []
        if w:
            cc = w[0].get("campus_names") or w[0].get("campus_names_json")
            if isinstance(cc, str):
                try:
                    cc = json.loads(cc)
                except (TypeError, ValueError):
                    cc = []
            council_camps = [c for c in (cc or []) if str(c).strip()]
        band_facts_in[r["band"]] = {
            "norm_school_fact": _norm(r["school"]), "school_display": r["school"],
            "kind": m.get("kind"), "source": m.get("source"),
            "campuses": sorted(set(m.get("campuses") or []) | set(council_camps)),
            "implied_bands": m.get("implied_bands") or [],
            "gross": r.get("gross"), "start_time": r.get("start"), "end_time": r.get("end"),
            "school_year": (w[0].get("school_year") if w else None)}

    slot_proj = (SP.project_slots(band_rosters, facts_by_band,
                                  assignments=slot_assignments,
                                  intent_by_reckey=intent_by_reckey,
                                  band_facts=band_facts_in)
                 if band_rosters else {})
    mode_stats = {}
    for band, b in bands.items():
        sample = b["schools"]
        if band_rosters is not None:
            # #1222: confirm_extra extends slot coverage, not the CCD sampling denominator.
            matched = {s["match"]["norm_school_fact"]
                       for s in slot_proj.get(band, {}).get("slots", [])
                       if s["slot_state"] == "filled" and s["roster_source"] != "human_confirmed"}
            sample = []
            for sc in b["schools"]:
                key = _norm(sc["school"])
                if key in matched:
                    # A conjunction or duplicate hand-add gets only one vote.
                    matched.remove(key)
                    sample.append(sc)
        # A tie's mean is a fallback value no school has to run, so it keeps the largest group's
        # share (Ian, 2027-01-02 on #1443); a real mode reports the support for that mode.
        tied = b.get("method") == "mean_tiebreak"
        raw_plu = (SP.plurality_share(b["schools"]) if tied
                   else SP.plurality_share(sample, target_gross=b["gross_minutes"]))
        sampling = out_bands[band]["sampling"]
        n_total = sampling["n_total"]
        # #1341: both decisions use the same unrounded support; only the receipt rounds.
        mode_stats[band] = SP.with_all_votes(
            {"n_sampled": len(sample), "plurality_share": raw_plu,
             "gross_minutes": b["gross_minutes"]}, b["schools"])
        sampling.update(n_sampled=len(sample),
                        coverage=round(len(sample) / n_total, 3) if n_total else None,
                        plurality_share=round(raw_plu, 3) if raw_plu is not None else None)

    slot_conflicts = []
    for band, p in slot_proj.items():
        if band in out_bands:
            out_bands[band]["slots"] = p["slots"]
            out_bands[band]["slot_extras"] = p["extras"]
            out_bands[band]["slot_stats"] = p["stats"]
            bf = band_facts_in.get(band)
            if bf:
                out_bands[band]["band_fact"] = {
                    **bf,
                    "projection": {
                        "n_projected": p["stats"].get("n_projected", 0),
                        "slot_keys": [s_["norm_key"] for s_ in p["slots"]
                                      if s_.get("slot_state") == "projected"]}}
                # #499 REQ-146: a directly-observed slot disagreeing with the blanket — resolve by
                # the fixed ladder (sufficiency → hub-exception → vintage). ADVICE only: rendered
                # for the reviewer; both facts keep their votes (nothing auto-rejects).
                if bf.get("gross") is not None:
                    camp_base = {_norm(c) for c in (bf.get("campuses") or [])}
                    for s_ in p["slots"]:
                        mt = s_.get("match")
                        if not mt or mt.get("confidence") != "matched" \
                                or "conjunction" in (mt.get("basis") or []):
                            continue
                        # v4 (REQ-148): a blanket that NAMES its campuses claims only those —
                        # a direct fact for a school outside the stated list is no conflict.
                        # Norm-key matching (page shorthand: live Santa Fe reads "Milagro").
                        if camp_base and s_["norm_key"] not in camp_base:
                            continue
                        key = (band, mt["norm_school_fact"])
                        w = None if key in human_of else fact_of.get(key)
                        d_gross = (w[2].get("gross") if w else None)
                        if d_gross is None:
                            # #474 (epic-#499 review round): a HAND-ADDED fact lives in
                            # included_agg but not fact_of (enriched indexes council winners
                            # only) — a human's direct observation disagreeing with the blanket
                            # is a conflict too, arguably the loudest kind.
                            ig = next((r for r in included_agg if r["band"] == band
                                       and _norm(r["school"]) == mt["norm_school_fact"]), None)
                            d_gross = ig.get("gross") if ig else None
                        if d_gross is None or d_gross == bf["gross"]:
                            continue
                        verdict = SP.resolve_slot_conflict(
                            {"gross": d_gross, "school": s_["roster_school"],
                             "school_year": (w[0].get("school_year") if w else None)},
                            bf, mode_stats[band])
                        slot_conflicts.append({
                            "band": band, "school": mt.get("school_display"),
                            "roster_school": s_["roster_school"],
                            "direct_gross": d_gross, "band_fact_gross": bf["gross"],
                            "band_fact_display": bf["school_display"], **verdict})

    # #258: name-vs-level mismatch flags, both surfaces. The ROSTER side catches the Coffee County
    # signature at its source ('Zion Chapel High School', NCES-tagged Other, placed in elementary by
    # Stage 1); the FACTS side catches a level-token extracted name landing in a contradicting band
    # (extracted names often differ from roster names — Coffee County's came through as 'zion chapel
    # k12', which correctly does NOT flag: a K-12 name serves any band). Detect-and-flag only (#237
    # posture): surfaced for the human, never dropped.
    # Dedup on the NORMALIZED name (same axis as the merge): the roster's 'RIVERSIDE HIGH SCHOOL'
    # and the extracted 'riverside high school' are one school — one note, roster surface wins
    # (it carries the NCES level + grade span the copy explains itself with).
    mismatches, seen_mm = [], set()
    for band, meta in (schools_by_band or {}).items():
        for sc in (meta or {}).get("schools") or []:
            name = sc.get("school") or sc.get("name")
            # #498 (PR #500 review round): the roster surface passes the SPAN, so the predicate
            # checks the EFFECTIVE level and a middle-named intermediate doesn't false-positive
            # against its own correct carve-out placement.
            m = SS.name_level_mismatch(name, sc.get("level"), [band],
                                       gslo=sc.get("gslo"), gshi=sc.get("gshi"))
            if m and (_norm(m["school"]), band) not in seen_mm:
                seen_mm.add((_norm(m["school"]), band))
                # gslo/gshi ride along so the console can EXPLAIN the flag per case (Ian,
                # 2026-07-14: a 7-12 'High' legitimately serves middle — the copy must say the
                # placement can be right, not imply contradiction; the span is what shows it)
                mismatches.append({**m, "surface": "roster", "band": band,
                                   "gslo": sc.get("gslo"), "gshi": sc.get("gshi")})
    for r in agg:
        m = SS.name_level_mismatch(r["school"], None, [r["band"]])
        if m and (_norm(m["school"]), r["band"]) not in seen_mm:
            seen_mm.add((_norm(m["school"]), r["band"]))
            mismatches.append({**m, "surface": "fact", "band": r["band"]})

    # #473 detector: an unsatisfied band whose SIBLING bands hold accepted facts from an
    # already-captured rep — a strong "the data may be in that doc, re-read it" flag (the TUSD
    # signature: the hub artifact that filled middle+high also contains the elementary schedules).
    # A heuristic surfaced for the reviewer, not a certainty — same posture as #258.
    sibling_reps, seen_rk = [], set()
    for f, ov, eff in enriched:
        rk = f.get("rec_key")
        if not rk or rk in seen_rk:
            continue
        seen_rk.add(rk)
        ev = _school_evidence(f) or {}
        sibling_reps.append({"rec_key": rk, "url": ev.get("url"),
                             "source_file": f.get("source_file")})
    recoverable = ([{"band": band, "from_reps": sibling_reps}
                    for band in sorted(claimed - satisfied)] if sibling_reps else [])

    # #254: pair each year-superseded fact with the winner that displaced it — the reviewer must SEE
    # why the stale rows left the mode (no-silent-caps), with both years and both grosses side by side.
    winners = {AGG.fact_school_key(f, roster): f for f in merged_accepted} if merged_superseded else {}
    superseded_out = []
    for f in (merged_superseded or []):
        win = winners.get(AGG.fact_school_key(f, roster), {})
        ov = _override(f.get("human_determination"))
        superseded_out.append({
            "has_human_determination": ov is not None,
            "human_override": {k: ov.get(k) for k in ("start_time", "end_time")} if ov is not None else None,
            "band": f["band"], "school": f["school"],
            "school_year": f.get("school_year"), "gross": f.get("gross_minutes"),
            "start_time": f.get("start_time"), "end_time": f.get("end_time"),
            "source_file": f.get("source_file"),
            "superseded_by": {"school": win.get("school"),
                              "school_year": win.get("school_year"),
                              "gross": win.get("gross_minutes"),
                              "source_file": win.get("source_file")}})

    # drop only unresolved rows whose live roster identity is already accepted in the same band, and
    # keep the count + per-row audit trail in negative_space (and thus the frozen approval receipt).
    unresolved_kept, dropped_unresolved = AGG.drop_already_accepted_unresolved(
        merged_accepted, merged_unresolved, SS.roster_recs_of(band_rosters))

    # The negative space — the honest half of the closing argument (design note §2c.4): what we did
    # NOT resolve, so the picture never reads as "we covered everything."
    negative_space = {
        "unresolved": unresolved_kept,
        "dropped_unresolved_count": len(dropped_unresolved),
        "dropped_unresolved": dropped_unresolved,
        **({"invalid_clocks": invalid_clocks} if invalid_clocks else {}),
        "contamination": contamination,
        "degenerate_school_facts": degenerate,
        # #257: every APPLIED human band-exclusion — the audit surface that survives even when the
        # excluded school's whole band vanished from `bands` (nothing left to render it under).
        "band_exclusions": applied_exclusions,
        # #258: name-vs-NCES-level/band mismatch flags (detect-and-flag, never auto-reject)
        "name_level_mismatches": mismatches,
        # #253: combined-scope extracted names (group descriptions counted as one pseudo-school) —
        # flagged for review; the fact keeps its vote until the reviewer disposes
        "combined_scope_facts": combined_scope,
        # #473: unsatisfied bands with sibling-band facts from an already-captured rep — recover
        # candidates (re-extract the rep at gate@8; #474 hand-add is the fallback)
        "recoverable_bands": recoverable,
        # #254: year-superseded facts (a known NEWER year beat a known older one) — why the stale
        # rows left the mode, with both sides visible; and every (band, school) group mixing year
        # knowledge, each side's source_file riding along as a format HINT for the reviewer
        "superseded_facts": superseded_out,
        "year_conflicts": year_conflicts or [],
        "claimed_bands": sorted(claimed),
        # #1221: see build_closing_argument's docstring — these are bands with no computed band
        # aggregate, NOT the REQ-149 "not satisfied" signal (read per-band `satisfied` for that).
        "unsatisfied_bands": sorted(claimed - satisfied),
        "coverage_gaps": {b: out_bands[b]["sampling"] for b in out_bands
                          if (out_bands[b]["sampling"]["n_total"] or 0)
                          > (out_bands[b]["sampling"]["n_sampled"] or 0)},
        # schools NCES couldn't cleanly band — not attributed to any denominator, stated as a caveat
        "unattributed_level_schools": {lvl: n for lvl, n in (nces_by_level or {}).items()
                                       if lvl not in SS.LEVEL_BAND},
    }

    # #499 REQ-146: slot conflicts — direct observation vs blanket statement, with the ladder's
    # advice. Never a resolution: the reviewer disposes (override / exclude / more data).
    if slot_conflicts:
        negative_space["slot_conflicts"] = slot_conflicts

    # #499 REQ-149: the per-band SATISFIED signal (the #90 pull-in, in slot vocabulary) — computed
    # here so the receipt freezes it WITH its thresholds; consumed by plan_followup as an
    # additional suppressor beside covered_bands (spend stops chasing a confident band).
    for band, ob in out_bands.items():
        st = dict((slot_proj.get(band) or {}).get("stats") or {})
        st.update(mode_stats[band])
        ob["satisfied"] = SP.band_satisfied(
            st, ob.get("band_fact"),
            [c for c in slot_conflicts if c.get("band") == band])

    # #499 REQ-145: the standing slot dispositions — surfaced (audit) and fingerprinted (a
    # disposition is a human determination that moves which slot a vote lands on); orphaned ones
    # (slot gone from the live roster / extra now in the roster) flagged for human retirement.
    if slot_assignments:
        negative_space["slot_assignments"] = sorted(
            ({k: a.get(k) for k in ("band", "roster_school_id", "norm_school_fact", "school",
                                    "disposition", "reason", "actor")}
             for a in slot_assignments), key=lambda a: (a["band"], str(a["norm_school_fact"])))
    orphaned = [dict(o, band=band) for band, p in slot_proj.items()
                for o in p.get("orphaned_dispositions", [])]
    if orphaned:
        negative_space["orphaned_slot_dispositions"] = orphaned

    # #499: slots never heard from, per band — the negative space gains IDENTIFIED gaps (which
    # schools, not just how many), including bands with no accepted facts at all (they have no
    # out_bands entry to carry a slot list, but their whole roster is unheard).
    unheard = {band: p["stats"]["n_unfilled"] for band, p in slot_proj.items()
               if p["stats"]["n_unfilled"]}
    if unheard:
        negative_space["unheard_slots"] = unheard

    # #499: roster DRIFT vs the last approved receipt — the last slot list a human signed is the
    # baseline (the receipt chain is the longitudinal record); school_id-keyed, so renames don't
    # false-positive. None (pre-#499 receipt / no approval) reports nothing — the honest null.
    # Baseline prefers the receipt's slot_projection (ALL bands, incl. zero-fact ones); older
    # receipts carry slots only under bands — the fact-bearing subset — so drift on a band that
    # had no facts at sign-off honestly can't be seen against them.
    if slot_proj and last_receipt:
        rec_sp = last_receipt.get("slot_projection") or last_receipt.get("bands") or {}
        receipt_slots = {b: (m or {}).get("slots") or [] for b, m in rec_sp.items()}
        drift = SP.roster_drift({b: p["slots"] for b, p in slot_proj.items()}, receipt_slots)
        if drift:
            negative_space["roster_drift"] = drift

    # #253: schools the live roster couldn't attribute to ANY band (unparseable span + ambiguous
    # LEVEL) — the roster-side sibling of unattributed_level_schools; surfaced, never dropped.
    if band_rosters and band_rosters.get("_unattributed"):
        negative_space["unattributed_roster_schools"] = band_rosters["_unattributed"]
    # #498: the intermediate carve-out fired — every LEVEL override is a visible, auditable note
    # (detect-and-flag), never a silent reclassification.
    if band_rosters and band_rosters.get("_level_overrides"):
        negative_space["level_overrides"] = band_rosters["_level_overrides"]
        # PR #500 review round: schools_by_band is a Stage-1 SNAPSHOT (persisted at queue time,
        # read verbatim by Stages 2/7/8), so a district queued before #498 landed can still carry
        # a carved-out school under its OLD band there while the live roster above reclassifies
        # it. Surface the disagreement instead of letting the same view silently mix vintages —
        # the reviewer sees WHY (e.g. a stale 'middle' claim) and the re-queue path refreshes it.
        # (#499's roster-template work is the structural home; this is the honest interim.)
        stale = []
        ov_by_norm = {_norm(o["school"]): o for o in band_rosters["_level_overrides"]}
        for sbb_band, meta in (schools_by_band or {}).items():
            for sc in (meta or {}).get("schools") or []:
                name = sc.get("school") or sc.get("name")
                o = ov_by_norm.get(_norm(name))
                if o and sbb_band == o["instead_of"]:
                    stale.append({"school": name, "stage1_band": sbb_band,
                                  "live_band": o["band"], "nces_level": o["nces_level"],
                                  "gslo": o["gslo"], "gshi": o["gshi"]})
        if stale:
            negative_space["stale_roster_bands"] = stale

    return {
        "district_id": district_id,
        "bands": out_bands,
        # #499 (epic review round): the FULL slot projection, every band — bands[b].slots only
        # exists for fact-bearing bands, so a claimed band with ZERO facts (the population most
        # in need of slot-grain pursuit) had no slot list anywhere in the artifact. This is THE
        # one projection consumers read (gate@1 spine endpoint, _unfilled_slots_now); it rides
        # into the receipt (the drift baseline covers zero-fact bands) and stays OUT of
        # fingerprint() — roster churn must never stale a signed decision.
        "slot_projection": slot_proj,
        "negative_space": negative_space,
        "capture_events": capture_events or [],
        "provenance": {
            "nces_total": nces_total, "nces_by_level": nces_by_level or {},
            # #253: the denominator's own provenance (§2c) — source + the criteria disclaimer the
            # console shows beside every coverage stat (Ian, 2026-07-14: the auditor must see what
            # the denominator counts: virtual/alternative/adult campuses are excluded).
            "denominator": {
                "source": "band_roster" if band_rosters else "nces_level",
                "nces_year": (band_rosters or {}).get("_year"),
                "criteria": SS.SCHOOL_CRITERIA_TEXT,
            },
        },
    }


def min_band_coverage(ca):
    """The district's WEAKEST band coverage (schools sampled / NCES total) — the gate@8 confidence proxy
    for the calibration log (§2c.6). None if no band has a denominator. This is the single number that
    most cheaply says 'how thin is the thinnest part of this district's evidence.'"""
    covs = [b["sampling"]["coverage"] for b in ca.get("bands", {}).values()
            if b["sampling"]["coverage"] is not None]
    return min(covs) if covs else None


def school_basis(rows):
    """The signed school fields shared by approval and the supersession delta."""
    def _ov(s):
        ov = s.get("human_override")
        if not ov:
            return None
        return (ov.get("start_time"), ov.get("end_time"), ov.get("reason") or ov.get("note"))

    def _ex(s):
        e = s.get("excluded")
        return (e.get("reason"), e.get("actor")) if e else None

    def _ha(s):
        h = s.get("human_added")
        if not h:
            return None
        citation = (h.get("source_url"), h.get("reason"))
        # Equal-duration shifts change the hand-entered schedule. Preserve untimed receipts (REQ-147).
        times = (s.get("start_time"), s.get("end_time"))
        return citation + times if any(times) else citation

    # String sorting avoids comparing None with tuples on tied school/gross pairs.
    return sorted(((s.get("school"), s.get("gross"), _ov(s), _ex(s), _ha(s))
                   for s in rows), key=str)


def fingerprint(ca):
    """A stable content hash of a closing argument's DETERMINATION — the per-band value, the exact set
    of accepted schools it rests on, each school's human override, AND the applied band-exclusions
    (#257). Frozen into a gate@8 approval (STAGE8 §2b) so any later change to the picture makes the
    approval detectably STALE. Overrides are IN the basis by design (review round, PR #252): an override
    recorded AFTER a district was approved is a new human determination the approval never covered —
    excluding it left `is_stale` False after exactly the kind of change the staleness check exists to
    catch. Exclusions follow the same rule (they move the mode AND are themselves human determinations);
    they enter both per-school (the `excluded` marker) and via negative_space.band_exclusions, which
    covers the fully-excluded-band case where no school row remains to carry the marker. Deliberately
    still excludes volatile provenance (capture timestamps, evidence prose) — those don't change what
    was signed off on."""
    import hashlib

    basis = []
    for band in sorted(ca.get("bands", {})):
        b = ca["bands"][band]
        schools = school_basis(b.get("schools", []))
        basis.append((band, b.get("gross_minutes"), schools))
    exclusions = sorted(((e.get("band"), e.get("school"), e.get("reason"))
                         for e in ca.get("negative_space", {}).get("band_exclusions", [])), key=str)
    basis.append(("__band_exclusions__", exclusions))
    # #499 REQ-145: slot dispositions are human determinations (an assign moves which slot a vote
    # lands on; a confirm_extra moves the denominator) — they stale an approval like an override
    # does. Slot STATS / roster drift stay excluded: NCES churn must never stale a signed decision.
    # Appended ONLY when non-empty (PR-C review of live data): an unconditional append changed the
    # live fingerprint of EVERY pre-#499 approval (TUSD, Coffee County, Santa Fe…) — no-dispositions
    # districts read 'stale — re-review' with nothing for the human to re-review. The empty case
    # must hash exactly as it did before REQ-145 existed.
    assignments = sorted(((a.get("band"), a.get("roster_school_id"), a.get("norm_school_fact"),
                           a.get("disposition"), a.get("reason"))
                          for a in ca.get("negative_space", {}).get("slot_assignments", [])), key=str)
    if assignments:
        basis.append(("__slot_assignments__", assignments))
    # A rejected override can revert to the same gross. Sign the rejection itself,
    # without changing a single clean approval's fingerprint.
    invalid = ca.get("negative_space", {}).get("invalid_clocks")
    if invalid:
        basis.append(("__invalid_clocks__", sorted(json.dumps(r, sort_keys=True) for r in invalid)))
    return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------------------------------
# I/O wrapper — gathers the ingredients and calls the pure builder. Thin by design; all real logic
# (and all the tests) live in build_closing_argument above.
# --------------------------------------------------------------------------------------------------

_HANDOFF_DIR = paths.HANDOFFS_DIR   # ONE spelling (#906) — same constant the #717 delta reads


def _load_handoff_by_hash(handoff_hash):
    """The immutable handoff doc for a content hash (governance §5). Latest file wins if a hash was
    re-emitted; returns None if no file (an older run whose receipt was pruned)."""
    hit = paths.resolve_handoff_file(None, handoff_hash, _HANDOFF_DIR)   # ONE resolver (#1113)
    if hit is None:
        return None
    try:
        with open(hit) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _evidence_from_handoffs(district_id, handoff_hashes):
    """Evidence for a district read from its production handoffs — the frozen 'what we fed the council'
    record, self-contained (URL + rep files inline). Returns TWO maps:
      by_hash_rk : {(handoff_hash, rec_key): ev} — the precise lookup, so a fact's evidence can come
                   from the fact's OWN run's handoff (review round, PR #252: an earlier draft deduped
                   per rec_key over `sorted(handoff_hashes)` — a LEXICOGRAPHIC sort of content hashes,
                   uncorrelated with run order, while merge_fact_runs picks winners by extraction_id —
                   so the displayed URL could belong to a different run than the displayed times);
      by_rk      : {rec_key: ev} — the fallback for a fact whose own handoff receipt is missing,
                   first-seen in the CALLER's hash order (the caller passes run-chronological order).
    """
    by_hash_rk, by_rk = {}, {}
    for h in handoff_hashes:
        doc = _load_handoff_by_hash(h)
        if not doc:
            continue
        for d in doc.get("districts", []):
            if d.get("district_id") != district_id:
                continue
            for rec in d.get("records", []):
                rk = rec.get("rec_key")
                if not rk:
                    continue
                ev = {"url": rec.get("url"), "reps": rec.get("reps", []),
                      "decision": rec.get("decision"), "reason": rec.get("reason"),
                      "handoff_hash": h, "handoff_created_at": doc.get("created_at")}
                by_hash_rk.setdefault((h, rk), ev)
                by_rk.setdefault(rk, ev)
    return by_hash_rk, by_rk


def annotate_provenance(session, facts):
    rec_keys = sorted({f["rec_key"] for f in facts if f.get("rec_key")})
    injected = BM.benchmark_provenance_rec_keys(session, rec_keys) if rec_keys else set()
    for f in facts:
        f["benchmark_provenance"] = f.get("rec_key") in injected


def load_closing_argument(session, district_id, *, record_drift_event=True):
    """Gather one district's ingredients from the gov DB working store + the immutable handoff on
    disk, and build its closing argument. `session` is a governance SQLAlchemy session/connection.

    `record_drift_event=False` makes this a PURE read (review round 2): the roster_drift
    state_event write below belongs to the gate@8 review surface — callers that promise no
    persistence (the gate@1 roster-spine GET, compose's live-read helpers incl. dry-run previews)
    must not commit an audit row as a side effect of being viewed."""
    from sqlalchemy import text

    facts = [dict(r._mapping) for r in session.execute(text("""
        SELECT f.*, e.handoff_hash, e.run_kind
        FROM school_fact f JOIN extraction e ON e.extraction_id = f.extraction_id
        WHERE f.district_id = :d AND e.run_kind = 'production'
        ORDER BY f.extraction_id, f.fact_id
    """), {"d": district_id}).all()]
    # #662: annotate each fact with whether its REPRESENTATION was benchmark-injected, so the merge
    # can let honest production work supersede an injected artifact for the same school. Asked in
    # Python through common/benchmark's one home rather than re-spelled as a correlated EXISTS in the
    # query above — one round trip for the district's whole rec_key set, and no second copy of arm 2.
    # Expected to flag NOTHING in normal operation (the historical harness runs were reclassified out
    # of run_kind='production' by the #662 migration, and gate@6 refuses a production freeze holding
    # an injected rep). It is the merge's own guarantee, independent of that guard holding.
    annotate_provenance(session, facts)
    band_rosters = live_band_rosters(district_id)
    roster = SS.roster_recs_of(band_rosters)
    # #254: with_superseded surfaces the year-superseded facts; the conflict detector runs on the
    # same raw cross-run rows (it needs group-level visibility the merged winners no longer carry).
    accepted, unresolved, superseded = AGG.merge_fact_runs(
        AGG.order_unresolved_facts(facts), with_superseded=True,
        roster_recs=roster, include_drop_candidates=True)
    year_conflicts = AGG.detect_year_conflicts(facts, roster_recs=roster)

    # Handoffs in RUN-chronological order (earliest extraction_id that referenced each hash) — the same
    # axis merge_fact_runs picks winners on, never lexicographic hash order (review round, PR #252).
    first_run = {}
    for f in facts:
        h = f.get("handoff_hash")
        if h and h not in first_run:
            first_run[h] = f["extraction_id"]
    handoff_hashes = sorted(first_run, key=first_run.get)
    by_hash_rk, by_rk = _evidence_from_handoffs(district_id, handoff_hashes)
    # Attach each WINNING fact's evidence from its own run's handoff (falling back to the earliest-run
    # record for its rec_key when that receipt file is missing). source_file rides on the fact itself,
    # so the builder folds the winning fact's reader in — no cross-row setdefault race.
    for f in accepted:
        f["handoff_evidence"] = (by_hash_rk.get((f.get("handoff_hash"), f.get("rec_key")))
                                 or by_rk.get(f.get("rec_key")))

    capture_events = [dict(r._mapping) for r in session.execute(text("""
        SELECT created_at, outcome FROM state_event
        WHERE district_id = :d AND stage = 3 ORDER BY created_at
    """), {"d": district_id}).all()]

    meta = session.execute(text("""
        SELECT d.nces_school_count AS nces_total, t.nces_by_level_json, t.schools_by_band_json
        FROM district d
        LEFT JOIN district_target t ON t.district_id = d.district_id
        WHERE d.district_id = :d
    """), {"d": district_id}).mappings().first() or {}
    nces_by_level = json.loads(meta["nces_by_level_json"]) if meta.get("nces_by_level_json") else {}
    schools_by_band = json.loads(meta["schools_by_band_json"]) if meta.get("schools_by_band_json") else {}
    roster_names = [sc.get("school") for m in (schools_by_band or {}).values()
                    for sc in (m or {}).get("schools", []) if sc.get("school")]

    # #257: the district's standing human band-exclusions (precious band_exclusion table) — matched
    # in the builder on the same norm_school axis the merge dedupes on.
    exclusions = [dict(r._mapping) for r in session.execute(text("""
        SELECT band, school, norm_school, reason, actor, created_at
        FROM band_exclusion WHERE district_id = :d ORDER BY band, norm_school
    """), {"d": district_id}).all()]

    # #474: the district's hand-entered schools (precious human_added_fact table).
    human_added = [dict(r._mapping) for r in session.execute(text("""
        SELECT band, school, norm_school, start_time, end_time, source_url, reason, actor, created_at
        FROM human_added_fact WHERE district_id = :d ORDER BY band, norm_school
    """), {"d": district_id}).all()]

    # #499 REQ-145: the district's standing slot dispositions (precious slot_assignment table) —
    # tolerated absent (table not yet created on a fresh DB).
    try:
        slot_assignments = [dict(r._mapping) for r in session.execute(text("""
            SELECT band, roster_school_id, norm_school_fact, school, disposition, reason, actor,
                   created_at
            FROM slot_assignment WHERE district_id = :d ORDER BY band, norm_school_fact
        """), {"d": district_id}).all()]
    except Exception:
        slot_assignments = []

    # #499 REQ-145: the Stage-2 discovery-intent map — which roster school(s) each captured URL was
    # discovered FOR (record.intended_schools_json, a REGENERABLE signal table: tolerated absent;
    # the projection degrades to name-only matching, never blocks).
    try:
        intent_by_reckey = {}
        for r in session.execute(text(
                "SELECT rec_key, intended_schools_json FROM record "
                "WHERE district_id = :d AND intended_schools_json IS NOT NULL"),
                {"d": district_id}).all():
            names = json.loads(r[1]) if r[1] else []
            if names:
                intent_by_reckey[r[0]] = names
    except Exception:
        intent_by_reckey = {}

    # #253: the LIVE band-serving denominator roster (Ian, 2026-07-14: derive from ccd_sch live,
    # never freeze — the approval receipt snapshots it at sign-off). None (missing CCD files) falls
    # back to the clean-LEVEL denominator inside the builder, marked as such in the provenance.

    # #499: the latest approval's frozen receipt — the roster-drift baseline (the last slot list a
    # human signed). Missing table / no approval / unparseable receipt all mean "no baseline".
    try:
        row = session.execute(text("""
            SELECT receipt_json FROM stage8_approval
            WHERE district_id = :d AND disposition = 'approved'
            ORDER BY approval_id DESC LIMIT 1
        """), {"d": district_id}).first()
        last_receipt = json.loads(row[0]) if row and row[0] else None
    except Exception:
        last_receipt = None

    ca = build_closing_argument(
        district_id, merged_accepted=accepted, merged_unresolved=unresolved,
        nces_total=meta.get("nces_total"), nces_by_level=nces_by_level,
        schools_by_band=schools_by_band, evidence_by_reckey=by_rk,
        capture_events=capture_events, roster_names=roster_names,
        exclusions=exclusions, human_added=human_added, band_rosters=band_rosters,
        merged_superseded=superseded, year_conflicts=year_conflicts,
        last_receipt=last_receipt, slot_assignments=slot_assignments,
        intent_by_reckey=intent_by_reckey)

    # #499 REQ-145: record ONE roster_drift state_event per drift-since-approval — idempotent
    # (skipped if a drift event already exists after the last approval), spend-zero, observable
    # (rides into district_status.json via the sweep), so drift is auditable without the console.
    # Best-effort: a failure here must never break the read path.
    if record_drift_event and ca.get("negative_space", {}).get("roster_drift"):
        try:
            approved_at = session.execute(text(
                "SELECT created_at FROM stage8_approval WHERE district_id = :d "
                "AND disposition = 'approved' ORDER BY approval_id DESC LIMIT 1"),
                {"d": district_id}).scalar()
            already = session.execute(text(
                "SELECT 1 FROM state_event WHERE district_id = :d AND event_type = 'roster_drift' "
                "AND created_at > :t LIMIT 1"), {"d": district_id, "t": approved_at or ""}).first()
            if approved_at and not already:
                from infrastructure.acquisition.common.timeutil import utcnow
                d = ca["negative_space"]["roster_drift"]
                session.execute(text(
                    "INSERT INTO state_event (district_id, stage, stage_name, checkpoint, "
                    "event_type, actor, note, created_at) VALUES (:d, 8, 'aggregate', 'gate@8', "
                    "'roster_drift', 'auto:stage8', :n, :t)"),
                    {"d": district_id, "t": utcnow(),
                     "n": f"live ccd_sch roster drifted since last approval: "
                          f"+{len(d.get('added', []))} added, -{len(d.get('removed', []))} removed, "
                          f"{len(d.get('band_moved', []))} band-moved"})
        except Exception:
            pass
    return ca
