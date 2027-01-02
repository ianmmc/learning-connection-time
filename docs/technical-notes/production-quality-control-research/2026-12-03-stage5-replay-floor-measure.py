#!/usr/bin/env python3
"""Stage 5 refactor P0 — replay noise floor + the zero-spend components of the label-removal loss.

The refactor (`2026-12-03-stage5-refactor-plan.md`) replaces the human gate@5 label with a model screen.
Its acceptance bar is that replaying the districts written to `bell_schedules` is NON-INFERIOR to a
measured noise floor. This script measures that floor (C1) and the parts of the loss that can be
measured without spend (C2-C5), so thresholds can be set from data.

ZERO SPEND, READ-ONLY. No network, no paid call, no DB write (SELECTs only; the one ORM session used by
C4 is rolled back), no pipeline stage run, no file written. The screen-verdict caches are READ by file
name only (`data/cache/stage5-bakeoff/llm`, `data/cache/stage5-cd-audit/llm`) — never copied or written.

REFERENCE SET (verified truth = cleared gate@8 and written to lct_db): the `bell_schedules` council rows,
each joined to its frozen approval receipt — built by the sibling sampling script's `load()` (imported).

Imports the LIVE production functions (no re-spelling, #879):
  * per-rep consensus replay ...... `process_governance.reaggregate._rebuild_rep` (#716's zero-spend path:
                                    `aggregate.consensus_school_facts` over the receipt's verbatim calls)
  * consensus context ............. `stage7_run.consensus_context_for_district` (labels + Stage-1 roster)
                                    and `stage7_run._rep_consensus_context` (band_grain slice)
  * cross-run merge ............... `aggregate.merge_fact_runs` (+ `benchmark.benchmark_provenance_rec_keys`)
  * the gate@8 band value ......... `closing_argument.build_closing_argument` (overrides via
                                    `_effective_times`, band exclusions, human-added facts, slot
                                    assignments, `district_bands_from_facts` mode)
  * school identity ............... `closing_argument._norm` (= `school_match.norm_school`) and
                                    `school_match.norm_school_strict` (the #245 degenerate test)
  * handoff resolution ............ `closing_argument._load_handoff_by_hash` (`paths.resolve_handoff_file`)
  * screen payload + cache key .... bake-off `build_payload` / `llm_cache_path` (prompt `v1-2026-12-01`)
  * dispatch narrowing ............ `stage6_dispatch.district_release_input` (wrapping, in memory, its
                                    `_hub_priority_holds` / `_sibling_variant_holds`)
  * send pick ..................... `release.best_send`, `release.decide`, `release.load_records_by_key`

THE REPLAY (C1), per written district, as gate@8 assembled it at the moment of the approval Stage 9
wrote from (`raw_import.approval_id`, created_at T):
  1. every `extraction` row with run_kind='production' and created_at <= T (the rows `load_closing_argument`
     could see at T — append-only, so later rows are simply excluded); its central receipt file is found
     by BASENAME under `paths.ACQUISITION/extractions` (stored paths are pre-move absolute; no production
     resolver exists for extraction receipts — handoffs have one, #1113);
  2. each rep re-run through `_rebuild_rep` with the consensus context of `consensus_context_for_district`
     whose labels are the DISPATCH-TIME labels in that run's frozen handoff (what production saw;
     the live-label variant is reported alongside);
  3. rebuilt facts shaped as `persist_run_session` shapes school_fact rows; the stored human override
     (`school_fact.human_determination`, `at` <= T) re-attached by (extraction_id, band, norm school);
  4. `merge_fact_runs` -> `build_closing_argument` with `band_exclusion`, `human_added_fact`,
     `slot_assignment` rows created <= T. band_rosters=None: the band VALUE does not read it (it feeds
     the denominator / slot projection only), and the live CCD roster is not the one gate@8 saw.
  A second replay ("stored") skips step 2 and feeds the STORED school_fact rows of the same runs: the
  gap stored->written isolates DB/human-input effects, the gap rebuilt->stored isolates consensus drift.

Check-map:
  C1  noise floor: rebuilt (labels intact) vs written — exact / +-5 / +-10 / +-15, bands missing,
      districts all-exact; the stored-facts replay; every mismatch listed with diagnosed causes.
  C2  label-masked consensus (`labels_by_rec = {}`): facts accepted->unresolved by reason, band values vs
      C1 and vs written; a deterministic band_grain STAND-IN (rep whose voter rows ALL carry degenerate
      names) vs the human `district_hub_by_band` label, and the band outcome under it.
  C3  screen-reject loss: pair outcome (both keep / both reject / disagree / no verdict) of every record
      that supplied a fact to an approved receipt; bands recomputed with rejected records' reps removed
      under (a) both-reject dropped, (b) both-reject + disagreements dropped, (c) single models.
      Headline restricted to districts whose every supplying record has both verdicts.
  C4  hub / sibling narrowing with labels blanked in memory (all districts with records; the written
      subset reported separately): changed winners, order-dependent winners, send-set differences.
  C5  masked `best_send` on dispatched first-send records: facet-attributable pick changes, by facet.
  C6  caveats (printed).
  Every check prints NOTHING MEASURED on an empty sweep; verdicts are functions of the measured counts.

Findings at the 2026-12-03 run (RE-RUN for current numbers):
  * Stored-facts replay reproduces 160/160 written bands exactly: the gate@8 assembly is fully replayable.
  * Rebuilt consensus reproduces 143/160 exactly (0.894 [0.836, 0.933]); 13 of the 17 misses are the live
    Stage-1 roster's identity resolution (roster-off replay is exact for each), 3 are overrides that no
    longer re-attach because the school key changed, 1 is other consensus drift (5605302 middle).
  * Label masking moves 1 band (0509000 elementary, band_referent -> degenerate_school_name -> band lost).
  * Screen rejects (any policy) move 3 bands in 2 districts (1716950 elementary/middle, 5507770 middle);
    no district is lost entirely.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-03-stage5-replay-floor-measure.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.process_governance import reaggregate as RA
from infrastructure.acquisition.process_governance import stage6_dispatch as S6
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

NOTHING = "NOTHING MEASURED"
HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
TOLS = (0, 5, 10, 15)
BANDS = AGG.BANDS
HUB_BAND = "district_hub_by_band"
EXTRACTIONS_DIR = paths.ACQUISITION / "extractions"
VERDICT_DIRS = (REPO / "data" / "cache" / "stage5-bakeoff" / "llm",
                REPO / "data" / "cache" / "stage5-cd-audit" / "llm")
DSK, GEM = "deepseek/deepseek-v4.1-flash-1017", "google/gemini-3.1-flash-lite"


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE / fname)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


SAMP = _import("school_sampling_rule_measure", "2026-12-02-school-sampling-rule-measure.py")
BO = _import("stage5_classifier_bakeoff", "2026-12-01-stage5-classifier-bakeoff-measure.py")


# ----------------------------- small, non-production helpers -----------------------------
def wilson_s(k, n):
    lo, hi = BO.wilson(k, n)
    return f"{k}/{n} = {k / n:.3f} [{lo:.3f}, {hi:.3f}]" if n else f"0/0 {NOTHING}"


def quiet(fn, *a, **kw):
    """Call fn with its advisory prints captured (the context loaders print on roster failure);
    returns (result, captured_text)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


def ts(x):
    return str(x or "")[:20]


def fkey(band, school):
    return band, CA._norm(school)


# ----------------------------- loading -----------------------------
def load_reference():
    units, issues = SAMP.load()
    with gdb.get_engine().connect() as c:
        appr = {r[0]: (r[1], ts(r[2])) for r in c.execute(text(
            "select approval_id, district_id, created_at from stage8_approval"))}
    by_d = defaultdict(list)
    for u in units:
        u["T"] = appr[u["approval_id"]][1]
        by_d[u["did"]].append(u)
    return units, by_d, issues


class District:
    """Everything a replay of one district needs, read once (SELECT only)."""

    def __init__(self, c, did, T):
        self.did, self.T = did, T
        self.exts = [dict(r._mapping) for r in c.execute(text(
            "select extraction_id, handoff_hash, created_at, created_by, receipt_path from extraction "
            "where district_id=:d and run_kind='production' order by extraction_id"), {"d": did})]
        self.exts_at = [e for e in self.exts if ts(e["created_at"]) <= T]
        self.exts_after = [e for e in self.exts if ts(e["created_at"]) > T]
        eids = [e["extraction_id"] for e in self.exts_at]
        self.stored = [dict(r._mapping) for r in c.execute(text(
            "select f.*, e.handoff_hash from school_fact f join extraction e on e.extraction_id=f.extraction_id "
            "where f.extraction_id = any(:e) order by f.extraction_id, f.fact_id"), {"e": eids})] if eids else []
        # overrides as of T (the override record carries its own `at`; school_fact rows are UPDATEd)
        self.override = {}
        self.overrides_after = 0
        for f in self.stored:
            ov = CA._override(f.get("human_determination"))
            if not ov:
                continue
            if ts(ov.get("at")) and ts(ov.get("at")) > T:
                self.overrides_after += 1
                f["human_determination"] = ""
                continue
            self.override[(f["extraction_id"],) + fkey(f["band"], f["school"])] = f["human_determination"]
        q = lambda sql: [dict(r._mapping) for r in c.execute(text(sql), {"d": did})]  # noqa: E731
        self.excl_all = q("select band, school, norm_school, reason, actor, created_at from band_exclusion "
                          "where district_id=:d order by band, norm_school")
        self.ha_all = q("select band, school, norm_school, start_time, end_time, source_url, reason, actor, "
                        "created_at from human_added_fact where district_id=:d order by band, norm_school")
        self.sa_all = q("select band, roster_school_id, norm_school_fact, school, disposition, reason, actor, "
                        "created_at from slot_assignment where district_id=:d order by band, norm_school_fact")
        self.excl = [x for x in self.excl_all if ts(x["created_at"]) <= T]
        self.ha = [x for x in self.ha_all if ts(x["created_at"]) <= T]
        self.sa = [x for x in self.sa_all if ts(x["created_at"]) <= T]
        meta = c.execute(text(
            "select d.nces_school_count, t.nces_by_level_json, t.schools_by_band_json from district d "
            "left join district_target t on t.district_id=d.district_id where d.district_id=:d"),
            {"d": did}).first()
        self.nces_total = meta[0] if meta else None
        self.nces_by_level = json.loads(meta[1]) if meta and meta[1] else {}
        self.sbb = json.loads(meta[2]) if meta and meta[2] else {}
        self.live_labels = dict(c.execute(text(
            "select l.rec_key, l.primary_label from label l join record r on r.rec_key=l.rec_key "
            "where r.district_id=:d"), {"d": did}).all())
        self.receipts = {}
        for e in self.exts_at:
            self.receipts[e["extraction_id"]] = self._receipt(e)
        self.dispatch_labels = {}
        for e in self.exts_at:
            doc = CA._load_handoff_by_hash(e["handoff_hash"]) if e["handoff_hash"] else None
            labs = {}
            for d in (doc or {}).get("districts", []):
                if d.get("district_id") == did:
                    labs.update({r.get("rec_key"): r.get("label") for r in d.get("records", [])})
            self.dispatch_labels[e["extraction_id"]] = labs if doc else None
        rks = sorted({f["rec_key"] for f in self.stored if f.get("rec_key")})
        with Session(gdb.get_engine()) as s:
            self.injected = BM.benchmark_provenance_rec_keys(s, rks) if rks else set()
            s.rollback()
        base, self.ctx_note = quiet(S7R.consensus_context_for_district, did, {})
        self.ctx_base = base
        self.no_roster = False   # C1 diagnostic: replay without the Stage-1 roster context

    def _receipt(self, e):
        if not e["receipt_path"]:
            return None
        p = EXTRACTIONS_DIR / Path(e["receipt_path"]).name
        if not p.exists():
            return None
        doc = json.loads(p.read_text())
        if "district" in doc:
            return doc["district"] if doc["district"].get("district_id") == self.did else None
        return (doc.get("districts") or {}).get(self.did)

    def ctx(self, labels):
        if self.no_roster:
            return {"labels_by_rec": labels or {}, "roster_by_band": {}, "roster_recs": {}}
        return {**self.ctx_base, "labels_by_rec": labels or {}}


def rebuilt_rows(D, labels_mode, drop=frozenset(), grain_override=None):
    """school_fact-shaped rows from re-running consensus over the stored receipts of D.exts_at.
    labels_mode: 'dispatch' | 'live' | 'masked'. drop: rec_keys whose reps are removed (screen reject).
    grain_override: {rec_key: label} used instead of labels (the C2 stand-in).
    Returns (rows, notes) — notes count receipts missing (then the run's STORED rows are used)."""
    rows, notes = [], Counter()
    for e in D.exts_at:
        eid = e["extraction_id"]
        pd = D.receipts.get(eid)
        if pd is None:
            notes["receipt_missing(stored rows used)"] += 1
            rows.extend({**f} for f in D.stored if f["extraction_id"] == eid
                        and f.get("rec_key") not in drop)
            continue
        if grain_override is not None:
            labels = grain_override
        elif labels_mode == "masked":
            labels = {}
        elif labels_mode == "live":
            labels = D.live_labels
        else:
            labels = D.dispatch_labels.get(eid)
            if labels is None:
                notes["handoff_missing(live labels used)"] += 1
                labels = D.live_labels
        ctx = D.ctx(labels)
        for rep in pd.get("reps") or []:
            if rep.get("rec_key") in drop:
                continue
            rb = RA._rebuild_rep(rep, ctx)
            for f in rb["accepted"]:
                rows.append({
                    "extraction_id": eid, "handoff_hash": e["handoff_hash"], "band": f["band"],
                    "school": f["school"], "status": "accepted", "start_time": f["start"],
                    "end_time": f["end"], "gross_minutes": f["gross"], "method": f["method"],
                    "models_json": json.dumps(f.get("models") or []), "school_year": f.get("school_year"),
                    "applies_to": f.get("applies_to"),
                    "campus_names_json": json.dumps(f["campus_names"]) if f.get("campus_names") else None,
                    "rec_key": f.get("rec_key"), "source_file": f.get("source_file"),
                    "human_determination": D.override.get((eid,) + fkey(f["band"], f["school"]), "")})
            for u in rb["unresolved"]:
                rows.append({"extraction_id": eid, "handoff_hash": e["handoff_hash"],
                             "band": u.get("band", ""), "school": u.get("school", ""),
                             "status": "unresolved", "gross_minutes": u.get("gross"),
                             "method": u.get("reason", "disagree"), "rec_key": u.get("rec_key"),
                             "source_file": u.get("source_file"), "human_determination": ""})
    return rows, notes


def stored_rows(D, drop=frozenset()):
    return [{**f} for f in D.stored if f.get("rec_key") not in drop]


def assemble(D, rows):
    """merge_fact_runs -> build_closing_argument, as load_closing_argument does, inputs as of T."""
    for f in rows:
        f["benchmark_provenance"] = f.get("rec_key") in D.injected
    acc, unr, sup = AGG.merge_fact_runs(rows, with_superseded=True)
    ca = CA.build_closing_argument(
        D.did, merged_accepted=acc, merged_unresolved=unr, nces_total=D.nces_total,
        nces_by_level=D.nces_by_level, schools_by_band=D.sbb, evidence_by_reckey={},
        capture_events=[], roster_names=[], exclusions=D.excl, human_added=D.ha, band_rosters=None,
        merged_superseded=sup, year_conflicts=AGG.detect_year_conflicts(rows), last_receipt=None,
        slot_assignments=D.sa, intent_by_reckey={})
    return ca


def band_values(ca):
    return {b: v.get("gross_minutes") for b, v in (ca.get("bands") or {}).items()}


def band_schools(ca, band):
    return {CA._norm(s["school"]): s.get("gross") for s in (ca.get("bands") or {}).get(band, {}).get("schools", [])
            if not s.get("excluded")}


def compare(units, vals, ref="written"):
    """units: reference units; vals: {(did, band): value|None}. Returns counts dict."""
    n = len(units)
    out = {"n": n, "missing": 0, **{t: 0 for t in TOLS}}
    for u in units:
        v = vals.get((u["did"], u["band"]))
        r = u[ref] if ref == "written" else u[ref]
        if v is None or r is None:
            out["missing"] += 1
            continue
        for t in TOLS:
            out[t] += abs(v - r) <= t
    return out


def print_cmp(label, c):
    if not c["n"]:
        print(f"  {label}: {NOTHING}")
        return
    print(f"  {label}:")
    for t in TOLS:
        print(f"     {'exact' if t == 0 else '+/-' + str(t):>6}: {wilson_s(c[t], c['n'])}")
    print(f"     band missing entirely: {c['missing']}/{c['n']}")


def district_rollup(by_d, vals):
    alle, lost_any, lost_all = 0, 0, 0
    for did, us in by_d.items():
        got = [vals.get((did, u["band"])) for u in us]
        alle += all(g == u["written"] for g, u in zip(got, us))
        lost_any += any(g is None for g in got)
        lost_all += all(g is None for g in got)
    return alle, lost_any, lost_all


# ----------------------------- C1 -----------------------------
def c1(units, by_d, DS):
    print("\n== C1: NOISE FLOOR — replay with human labels intact ==")
    if not units:
        print(f"  {NOTHING} — no reference units")
        return None
    print(f"  reference: {len(units)} written bands in {len(by_d)} districts (n is SMALL — read intervals)")
    nx = [len(D.exts_at) for D in DS.values()]
    print(f"  production extraction runs visible at approval time T: total {sum(nx)}; per district "
          f"1:{sum(x == 1 for x in nx)} 2:{sum(x == 2 for x in nx)} 3+:{sum(x >= 3 for x in nx)} "
          f"0:{sum(x == 0 for x in nx)}; runs created AFTER T (excluded): "
          f"{sum(len(D.exts_after) for D in DS.values())} in "
          f"{sum(1 for D in DS.values() if D.exts_after)} districts")
    print(f"  receipt files found: {sum(1 for D in DS.values() for v in D.receipts.values() if v)}/{sum(nx)}; "
          f"frozen handoff found for dispatch-time labels: "
          f"{sum(1 for D in DS.values() for v in D.dispatch_labels.values() if v is not None)}/{sum(nx)}")
    print(f"  human inputs applied as of T: overrides {sum(len(D.override) for D in DS.values())} "
          f"(later overrides ignored: {sum(D.overrides_after for D in DS.values())}); band exclusions "
          f"{sum(len(D.excl) for D in DS.values())}/{sum(len(D.excl_all) for D in DS.values())}; "
          f"human-added facts {sum(len(D.ha) for D in DS.values())}/{sum(len(D.ha_all) for D in DS.values())}; "
          f"slot assignments {sum(len(D.sa) for D in DS.values())}/{sum(len(D.sa_all) for D in DS.values())} "
          f"(as-of-T / all; slot assignments never move a band value)")
    ctxn = [D.did for D in DS.values() if D.ctx_note.strip()]
    print(f"  consensus-context roster lookups that failed (identity/N=1 resolution disabled): "
          f"{len(ctxn)} {ctxn or ''}")
    res = {"rebuilt": {}, "stored": {}, "live": {}, "noroster": {}, "ca": {}, "ca_stored": {},
           "notes": Counter()}
    for did, D in DS.items():
        rows, notes = rebuilt_rows(D, "dispatch")
        res["notes"].update(notes)
        ca = assemble(D, rows)
        res["ca"][did] = ca
        cas = assemble(D, stored_rows(D))
        res["ca_stored"][did] = cas
        cal = assemble(D, rebuilt_rows(D, "live")[0])
        D.no_roster = True
        can = assemble(D, rebuilt_rows(D, "dispatch")[0])
        D.no_roster = False
        for b in BANDS:
            res["noroster"][(did, b)] = band_values(can).get(b)
            res["rebuilt"][(did, b)] = band_values(ca).get(b)
            res["stored"][(did, b)] = band_values(cas).get(b)
            res["live"][(did, b)] = band_values(cal).get(b)
    if res["notes"]:
        print(f"  replay notes: {dict(res['notes'])}")
    cr = compare(units, res["rebuilt"])
    print_cmp("REBUILT consensus (dispatch-time labels) vs written  <-- the noise floor", cr)
    a, la, ll = district_rollup(by_d, res["rebuilt"])
    print(f"     districts with every band exact: {wilson_s(a, len(by_d))}; losing any band {la}; "
          f"losing all {ll}")
    print_cmp("STORED school_fact rows (no re-consensus) vs written", compare(units, res["stored"]))
    print_cmp("REBUILT with LIVE labels (the #716 replay's own label source) vs written",
              compare(units, res["live"]))
    print_cmp("REBUILT with the Stage-1 roster context REMOVED (diagnostic: #693/#721 identity "
              "resolution off) vs written", compare(units, res["noroster"]))
    extra = sorted(k for k, v in res["rebuilt"].items() if v is not None
                   and not any(u["did"] == k[0] and u["band"] == k[1] for u in units))
    print(f"  bands the replay produces that were NOT written: {len(extra)} {extra[:12]}")
    print("  -- every mismatch (rebuilt != written), with diagnosis --")
    nmis = 0
    causes = Counter()
    for u in units:
        did, b = u["did"], u["band"]
        v, vs = res["rebuilt"][(did, b)], res["stored"][(did, b)]
        if v == u["written"]:
            continue
        nmis += 1
        D = DS[did]
        why = []
        if vs != u["written"]:
            why.append("stored-facts replay ALSO differs -> not a consensus change (DB/human-input/as-of-T)")
        else:
            why.append("stored-facts replay matches -> consensus re-run changed facts (code/context drift)")
        rs = band_schools(res["ca"][did], b)
        ws = {CA._norm(s["school"]): s.get("gross") for s in u["rband"].get("schools", []) if not s.get("excluded")}
        added, removed = sorted(set(rs) - set(ws)), sorted(set(ws) - set(rs))
        changed = sorted(k for k in set(rs) & set(ws) if rs[k] != ws[k])
        if removed:
            why.append(f"schools in receipt but not replay: {removed[:6]}")
        if added:
            why.append(f"schools in replay but not receipt: {added[:6]}")
        if changed:
            why.append(f"gross differs: {[(k, ws[k], rs[k]) for k in changed[:6]]}")
        hum = [s for s in u["rband"].get("schools", []) if s.get("human_added")]
        ovs = [s for s in u["rband"].get("schools", []) if s.get("override_applied")]
        if hum:
            why.append(f"{len(hum)} human-added fact(s) in band")
        lost = []
        if ovs:
            lost = [CA._norm(s["school"]) for s in ovs if rs.get(CA._norm(s["school"])) != s.get("gross")]
            why.append(f"{len(ovs)} override(s) in band" + (f"; NOT reproduced on {lost}" if lost else ""))
        vn = res["noroster"][(did, b)]
        why.append(f"roster-off replay={vn}")
        if len(D.exts_at) > 1:
            why.append(f"{len(D.exts_at)} runs merged (earliest-accepted wins)")
        tag = ("input_not_replayable(stored facts also differ)" if vs != u["written"] else
               "roster_identity_resolution(live roster regroups names; roster-off replay exact)"
               if vn == u["written"] else
               "override_not_reattached(school key changed under replay)" if lost else
               "consensus_code_changed(other)")
        causes[tag] += 1
        print(f"   {did} {b}: written={u['written']} rebuilt={v} stored={vs} receipt={u['rband'].get('gross_minutes')} "
              f"[{tag}] " + " | ".join(why))
    if not nmis:
        print("   none — every written band reproduced exactly")
    print(f"  mismatch causes (primary tag): {dict(causes) or 'none'}")
    return res


# ----------------------------- C2 -----------------------------
def fact_status(rows):
    """{(eid, rec_key, band, norm school): (status, method)} per run (pre-merge)."""
    return {(f["extraction_id"], f.get("rec_key"), f["band"], CA._norm(f["school"])): (f["status"], f["method"])
            for f in rows}


def degenerate_only(rep):
    """Stand-in: every voter row in the rep carries a degenerate school name (#245 test)."""
    names = [r.get("school_name") for c in rep.get("calls") or [] if c.get("role") == "voter"
             for r in (c.get("facts") or []) if r.get("grade_level") in BANDS]
    return bool(names) and not any(SM.norm_school_strict(n) for n in names)


def c2(units, by_d, DS, r1):
    print("\n== C2: LABEL-MASKED consensus (labels_by_rec = {} -> band_grain never set) ==")
    if not r1:
        print(f"  {NOTHING}")
        return
    moved, vals, standin_vals = Counter(), {}, {}
    d_aff = set()
    agree = Counter()
    for did, D in DS.items():
        a_rows, _ = rebuilt_rows(D, "dispatch")
        m_rows, _ = rebuilt_rows(D, "masked")
        sa, sm = fact_status(a_rows), fact_status(m_rows)
        for k, (st, meth) in sa.items():
            if st == "accepted" and sm.get(k, ("missing", None))[0] != "accepted":
                moved[(meth, sm.get(k, ("missing", "absent"))[1])] += 1
                d_aff.add(did)
        ca = assemble(D, m_rows)
        for b in BANDS:
            vals[(did, b)] = band_values(ca).get(b)
        # stand-in: band_grain from rep shape, not the label
        grain = {}
        for eid, pd in D.receipts.items():
            for rep in (pd or {}).get("reps") or []:
                rk = rep.get("rec_key")
                si = degenerate_only(rep)
                if si:
                    grain[rk] = HUB_BAND
                lab = (D.dispatch_labels.get(eid) or {}).get(rk, D.live_labels.get(rk))
                if lab:
                    agree[(lab == HUB_BAND, si)] += 1
        cs = assemble(D, rebuilt_rows(D, "dispatch", grain_override=grain)[0])
        for b in BANDS:
            standin_vals[(did, b)] = band_values(cs).get(b)
    tot = sum(moved.values())
    print(f"  facts accepted with labels -> not accepted when masked: {tot} in {len(d_aff)} districts")
    for (m_from, m_to), n in sorted(moved.items(), key=lambda x: (-x[1], str(x[0]))):
        print(f"     {m_from} -> {m_to}: {n}")
    if not tot:
        print(f"     ({NOTHING} — no accepted fact depended on a label)")
    print_cmp("MASKED vs written", compare(units, vals))
    ch = [(u["did"], u["band"], r1["rebuilt"][(u["did"], u["band"])], vals[(u["did"], u["band"])], u["written"])
          for u in units if vals[(u["did"], u["band"])] != r1["rebuilt"][(u["did"], u["band"])]]
    print(f"  bands whose value changes vs the C1 replay: {len(ch)}/{len(units)}; districts: "
          f"{len({c[0] for c in ch})}")
    for c in ch:
        print(f"     {c[0]} {c[1]}: C1={c[2]} masked={c[3]} written={c[4]}")
    a, la, ll = district_rollup(by_d, vals)
    print(f"  districts every band exact {a}/{len(by_d)}; losing any band {la}; losing all {ll}")
    print("  -- deterministic stand-in: band_grain := every voter row in the rep has a degenerate name --")
    n = sum(agree.values())
    if not n:
        print(f"     {NOTHING} — no labelled rep in the replayed receipts")
    else:
        tp, fp = agree[(True, True)], agree[(False, True)]
        fn, tn = agree[(True, False)], agree[(False, False)]
        print(f"     reps with a label: {n}; label=hub_by_band & stand-in yes {tp}, label=hub_by_band & no {fn}, "
              f"other label & yes {fp}, other label & no {tn}")
        print(f"     agreement {wilson_s(tp + tn, n)}; stand-in recall of hub_by_band "
              f"{wilson_s(tp, tp + fn) if tp + fn else NOTHING}")
    print_cmp("STAND-IN band_grain vs written", compare(units, standin_vals))
    chs = sum(1 for u in units if standin_vals[(u["did"], u["band"])] != r1["rebuilt"][(u["did"], u["band"])])
    print(f"  stand-in bands differing from C1 replay: {chs}/{len(units)}")


# ----------------------------- C3 -----------------------------
def cached_verdict(model, payload):
    name = BO.llm_cache_path(model, payload).name
    for d in VERDICT_DIRS:
        p = d / name
        if p.exists():
            rec = json.loads(p.read_text())
            return rec.get("verdict") if rec.get("parse_ok") else None
    return None


def c3(units, by_d, DS, r1):
    print("\n== C3: SCREEN-REJECT LOSS (cached two-model verdicts, prompt v1-2026-12-01) ==")
    if not r1:
        print(f"  {NOTHING}")
        return
    supp = defaultdict(set)   # did -> rec_keys that supplied a fact to the approved receipt
    for u in units:
        for s in u["rband"].get("schools", []):
            if s.get("rec_key"):
                supp[u["did"]].add(s["rec_key"])
    allk = sorted({k for v in supp.values() for k in v})
    with gdb.session_scope() as s:
        recs = {r["rec_key"]: r for r in REL.load_records_by_key(s, allk)}
    ddirs = S7R.district_dirs(list(by_d))
    outcome = {}
    for did, ks in supp.items():
        for rk in ks:
            r = recs.get(rk)
            if r is None:
                outcome[rk] = ("no verdict: record not canonical/absent", None, None)
                continue
            r["ddir"] = ddirs.get(did)
            payload, note, _tr = BO.build_payload(r)
            if payload is None:
                outcome[rk] = (f"no verdict: {note}", None, None)
                continue
            vd, vg = cached_verdict(DSK, payload), cached_verdict(GEM, payload)
            if vd is None or vg is None:
                outcome[rk] = ("no verdict: uncached", vd, vg)
            else:
                outcome[rk] = ("both keep" if vd and vg else "both reject" if not vd and not vg else "disagree",
                               vd, vg)
    cnt = Counter(o[0] for o in outcome.values())
    print(f"  supplying records: {len(outcome)} in {len(supp)} districts; pair outcome: {dict(sorted(cnt.items()))}")
    full = sorted(d for d, ks in supp.items() if all(not outcome[k][0].startswith("no verdict") for k in ks))
    print(f"  districts with FULL verdict coverage: {len(full)}/{len(by_d)} "
          f"({sum(len(by_d[d]) for d in full)} bands) — the headline population")
    bad = Counter(o[0] for o in outcome.values() if o[0] in ("both reject", "disagree"))
    for rk in sorted(k for k, o in outcome.items() if o[0] in ("both reject", "disagree")):
        o = outcome[rk]
        lab = recs[rk]["label"] if rk in recs else None
        print(f"     {o[0]:<12} {rk} dsk={o[1]} gem={o[2]} human label={lab}")
    if not bad:
        print("     (no supplying record was rejected by either model)")
    pols = {
        "(a) drop both-reject (judge sides keep)": lambda o: o[0] == "both reject",
        "(b) drop both-reject + disagree (pessimistic)": lambda o: o[0] in ("both reject", "disagree"),
        "(c1) deepseek alone": lambda o: o[1] is False,
        "(c2) gemini alone": lambda o: o[2] is False,
    }
    for name, rule in pols.items():
        drop = {rk for rk, o in outcome.items() if rule(o)}
        print(f"\n  -- {name}: records dropped {len(drop)} --")
        for arm, base in (("STORED facts (floor 100% exact)", "stored"), ("REBUILT consensus (C1 floor)", "rebuilt")):
            vals = {}
            for did, D in DS.items():
                dd = frozenset(drop & supp.get(did, set()))
                if not dd:
                    for b in BANDS:
                        vals[(did, b)] = r1[base][(did, b)]
                    continue
                rows = stored_rows(D, drop=dd) if base == "stored" else rebuilt_rows(D, "dispatch", drop=dd)[0]
                ca = assemble(D, rows)
                for b in BANDS:
                    vals[(did, b)] = band_values(ca).get(b)
            us = [u for u in units if u["did"] in full]
            sub = {d: by_d[d] for d in full}
            print_cmp(f"[{arm}] FULL-coverage districts (headline) vs written", compare(us, vals))
            chg = [(u["did"], u["band"], r1[base][(u["did"], u["band"])], vals[(u["did"], u["band"])], u["written"])
                   for u in units if vals[(u["did"], u["band"])] != r1[base][(u["did"], u["band"])]]
            a, la, ll = district_rollup(sub, vals)
            print(f"     bands changed vs its own no-drop replay: {wilson_s(len(chg), len(units))} (all written); "
                  f"FULL-coverage: districts losing any band {la}/{len(sub)}, lost entirely {ll}")
            for c in chg:
                print(f"        {c[0]} {c[1]}: no-drop={c[2]} dropped={c[3]} written={c[4]}")


# ----------------------------- C4 -----------------------------
def c4(written):
    print("\n== C4: HUB / SIBLING narrowing with labels blanked in memory ==")
    log = []
    orig_hub, orig_sib = S6._hub_priority_holds, S6._sibling_variant_holds

    def blank(xs):
        return [{**x, "label": None} for x in xs]

    def norm_hub(r):
        return (r[0], tuple(sorted(r[1])))

    def w_hub(sendables):
        o = orig_hub(sendables)
        m = orig_hub(blank(sendables))
        orders = [list(reversed(sendables)), sorted(sendables, key=lambda x: x["rec_key"], reverse=True)]
        dep = any(norm_hub(orig_hub(p)) != norm_hub(o) for p in orders)
        log.append(("hub", o[0] is not None, norm_hub(o) != norm_hub(m), dep, len(o[1])))
        return o

    def w_sib(sendables):
        o = orig_sib(sendables)
        m = orig_sib(blank(sendables))
        mdep = any(orig_sib(blank(p)) != m for p in (list(reversed(sendables)),
                                                         sorted(sendables, key=lambda x: x["rec_key"], reverse=True)))
        log.append(("sib", bool(o), o != m, mdep, len(o)))
        return o

    with Session(gdb.get_engine()) as s:
        dids = [r[0] for r in s.execute(text("select distinct district_id from record order by 1"))]
        per = {}
        S6._hub_priority_holds, S6._sibling_variant_holds = w_hub, w_sib
        try:
            for did in dids:
                log.clear()
                out = S6.district_release_input(s, did, redo=True)
                if out is None:
                    continue
                per[did] = {"log": list(log),
                            "send": {(r["rec_key"], x.get("file")) for r in out[1] if r["decision"] == "send"
                                     for x in r["send"] or []}}
        finally:
            S6._hub_priority_holds, S6._sibling_variant_holds = orig_hub, orig_sib
        # full mask (today's code, no screen substitute): label + facets blanked before decide()
        orig_load = REL.load_district_records
        REL.load_district_records = lambda sess, d: [{**r, "label": None, "label_status": None, "facets": {}}
                                                      for r in orig_load(sess, d)]
        try:
            for did in per:
                out = S6.district_release_input(s, did, redo=True)
                per[did]["send_masked"] = {(r["rec_key"], x.get("file")) for r in out[1]
                                           if r["decision"] == "send" for x in r["send"] or []}
        finally:
            REL.load_district_records = orig_load
        s.rollback()
    if not per:
        print(f"  {NOTHING}")
        return
    for pop, keys in (("all districts with records", list(per)), ("written districts", [d for d in per if d in written])):
        if not keys:
            print(f"  {pop}: {NOTHING}")
            continue
        hub = [e for d in keys for e in per[d]["log"] if e[0] == "hub"]
        sib = [e for d in keys for e in per[d]["log"] if e[0] == "sib"]
        hub_d = [d for d in keys if any(e[0] == "hub" and e[1] for e in per[d]["log"])]
        sib_d = [d for d in keys if any(e[0] == "sib" and e[1] for e in per[d]["log"])]
        sib_chg = [d for d in keys if any(e[0] == "sib" and e[2] for e in per[d]["log"])]
        sib_dep = [d for d in keys if any(e[0] == "sib" and e[3] for e in per[d]["log"])]
        hub_dep = [d for d in keys if any(e[0] == "hub" and e[3] for e in per[d]["log"])]
        diff = [d for d in keys if per[d]["send"] != per[d]["send_masked"]]
        print(f"  {pop}: {len(keys)}")
        print(f"     hub-priority: districts with a human-labelled hub winner {len(hub_d)} (all hub calls {len(hub)}); "
              f"with labels blanked NO hub exists, so the winner disappears in all {len(hub_d)} and their "
              f"{sum(e[4] for e in hub if e[1])} held sends are released; labelled-run order-dependent: {len(hub_dep)}")
        print(f"     sibling-variant: districts with a family hold {len(sib_d)}; winner changes when labels blanked "
              f"{len(sib_chg)}; blanked ranking order-dependent {len(sib_dep)} {sib_dep[:8]}")
        print(f"     eventual send set (redo=True) differs with label+facets blanked before decide(): "
              f"{len(diff)}/{len(keys)} districts; sends intact {sum(len(per[d]['send']) for d in keys)} -> "
              f"masked {sum(len(per[d]['send_masked']) for d in keys)} (today's rule: unlabelled = tier-A only; "
              f"NO screen substitute applied)")


# ----------------------------- C5 -----------------------------
FACETS = ("_pages_list", "needs_vision", "buried_handbook", "out_of_window")


def pick(bs):
    return tuple(sorted((x.get("file"), x.get("kind"), tuple(x.get("pages") or [])) for x in bs or []))


def c5(written):
    print("\n== C5: MASKED best_send on dispatched first-send records ==")
    sent = {}
    for f in sorted(paths.HANDOFFS_DIR.glob("handoff_*.json")):
        doc = json.loads(f.read_text())
        for d in doc.get("districts", []):
            for r in d.get("records", []):
                rs = r.get("reason") or ""
                if r.get("decision") != "send" or not (rs.startswith("target-label:") or rs.startswith("auto:tier-A")):
                    continue
                sent.setdefault((r["rec_key"], d["district_id"]), (tuple(sorted(
                    (x.get("file"), x.get("kind"), tuple(x.get("pages") or [])) for x in r.get("reps") or [])), rs))
    if not sent:
        print(f"  {NOTHING}")
        return
    with gdb.session_scope() as s:
        recs = {r["rec_key"]: r for r in REL.load_records_by_key(s, sorted({k for k, _ in sent}))}
    tot, absent = Counter(), 0
    by_facet = Counter()
    rows = []
    for (rk, did), (actual, rs) in sorted(sent.items()):
        r = recs.get(rk)
        if r is None:
            absent += 1
            continue
        full = pick(REL.best_send(r["reps"], r["signals"], r["facets"]))
        masked = pick(REL.best_send(r["reps"], r["signals"], {}))
        pop = "written" if did in written else "other"
        tot[(pop, "n")] += 1
        tot[(pop, "full!=actual")] += full != actual
        tot[(pop, "masked!=actual")] += masked != actual
        tot[(pop, "masked!=full")] += masked != full
        if masked != full:
            for fct in FACETS:
                if fct in (r["facets"] or {}):
                    one = pick(REL.best_send(r["reps"], r["signals"], {k: v for k, v in r["facets"].items() if k != fct}))
                    if one != full:
                        by_facet[(pop, fct)] += 1
            rows.append((pop, rk, full, masked))
        if (r["facets"] or {}).get("out_of_window") == "yes":
            by_facet[(pop, "out_of_window=yes on a dispatched record")] += 1
    print(f"  dispatched first-send records (target-label / auto:tier-A) in {len(list(paths.HANDOFFS_DIR.glob('handoff_*.json')))} "
          f"handoffs: {len(sent)}; record no longer canonical/present: {absent}")
    for pop in ("written", "other"):
        n = tot[(pop, "n")]
        if not n:
            print(f"  {pop} districts: {NOTHING}")
            continue
        print(f"  {pop} districts: records {n}")
        print(f"     best_send(live, human facets) != actually sent (drift since dispatch): {wilson_s(tot[(pop, 'full!=actual')], n)}")
        print(f"     best_send(live, NO facets) != best_send(live, facets) (facet-attributable): {wilson_s(tot[(pop, 'masked!=full')], n)}")
        print(f"     best_send(live, NO facets) != actually sent (stored facts NOT reusable as-is): {wilson_s(tot[(pop, 'masked!=actual')], n)}")
        for (p, fct), k in sorted(by_facet.items()):
            if p == pop:
                print(f"        caused by removing {fct}: {k}")
    for pop, rk, full, masked in rows[:20]:
        print(f"     [{pop}] {rk}: with facets {full} -> masked {masked}")


# ----------------------------- C6 -----------------------------
def c6():
    print("\n== C6: caveats ==")
    for t in (
        "SURVIVORSHIP: every written district passed human review at gate@5 AND gate@8. This replay cannot see "
        "wrong-page facts the new rule would ADD (measured separately: false-keep-harm script) — it measures only "
        "what removing labels / rejecting records TAKES AWAY.",
        "Approved values can themselves be wrong; 'reproduces the written value' means agreement with a human-signed "
        "number, not with the true bell schedule.",
        "The replay re-runs ONLY the deterministic half over STORED model outputs. Council re-extraction noise "
        "(measured separately at ~91% fact reproduction) is NOT in C1; a paid re-run's floor is lower.",
        "Consensus context uses TODAY's Stage-1 roster (live CCD) and today's code — the run used the roster and code "
        "of its own day; C1's stored-vs-rebuilt split shows how much that moves.",
        "C3 uses cached verdicts on the payload best_send picks TODAY with human facets removed; a record whose payload "
        "changed since the bake-off has no cached verdict (counted, not guessed). Dropping a record removes its reps "
        "from every run; held/7->6 records the new rule might send instead are not simulated.",
        "C4's 'masked' send set is today's release rule without labels (tier-A auto-send only) — NOT the target "
        "design's screen-driven send set, which does not exist yet.",
        "n is small (160 bands / 57 districts): Wilson 95% intervals are printed; a single band is ~0.6 points.",
    ):
        print(f"  - {t}")


def main():
    units, by_d, issues = load_reference()
    if not units:
        print(f"{NOTHING} — reference set empty ({dict(issues)})")
        return
    if issues:
        print(f"reference-set issues (units skipped): {dict(issues)}")
    with gdb.get_engine().connect() as c:
        DS = {did: District(c, did, us[0]["T"]) for did, us in sorted(by_d.items())}
    r1 = c1(units, by_d, DS)
    c2(units, by_d, DS, r1)
    c3(units, by_d, DS, r1)
    c4(set(by_d))
    c5(set(by_d))
    c6()


if __name__ == "__main__":
    main()
