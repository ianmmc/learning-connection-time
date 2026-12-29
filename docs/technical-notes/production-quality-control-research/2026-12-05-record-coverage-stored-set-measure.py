#!/usr/bin/env python3
"""#1274: the record-grain coverage fact Stage 5 now stores (`signals_json.roster_coverage`), re-derived for
every representation a production Stage 7 run already received, and scored against what the council extracted.

READ-ONLY, ZERO SPEND. SELECTs only (connections rolled back); no network, no model call, no file written.
Data is resolved through `common/paths.py` (set `LCT_DATA_ROOT` to the main checkout's `data/` from a worktree).

The set is NOT re-spelled here. Each unit's fact is computed by the production functions ingest calls:
`build_signals.coverage_context` (the slot spine via `school_sampling.roster_recs_of` at the ingest's pinned
NCES_YEAR, keys + Stage 7 identities via `school_match.spine_key_identities`) -> `build_signals.record_coverage_fact`
over the text Stage 7 was SENT for that representation (`stage7_run.resolve_content`). Units, EXTRACTED identities
and the matched population come from `load_units` / `build_units` / `population` of
`2026-12-04-record-coverage-vs-extracted-measure.py` (imported, not copied).

Check-map (each: what it measures -> what result falsifies it)
  C0  COUNT UNCHANGED: the sibling's S0 self-check of the stored `roster_school_names_hit` against its re-derivation
      on today's basis (discovery sample roster, de-chromed text). Falsified by a systematic mismatch.
  C1  STORED == RE-DERIVED, per unit (the sent file's entry). A district counts as RE-INGESTED since #1274 when any
      of its records carries `roster_coverage` (ingest is per district, and since #1292 every record of a district
      with a spine carries either the fact or a `ccd_unavailable` marker). FAILS on: a mismatch; a record missing the
      fact in a re-ingested district whose spine exists; a stored `ccd_unavailable` where the spine exists now.
      Records of districts not yet re-ingested are counted as pending (NOTHING MEASURED on the stored side if all are).
  C2  BASIS: named / whole_district / whole_district_no_id / no_key / absent (no spine).
  C3  SCHOOL LEVEL on the matched population (incidences): extracted roster schools inside the set; set schools
      with an accepted fact; and the per-unit distribution (median, 90th percentile) of set size vs accepted.
  C4  BLIND: productive-on-roster matched units whose fact names no roster school (no `schools`, no `unresolved`;
      whole_district* is never blind, no_key always is). Printed beside it, as data: the 2026-12-04 bar (27 of 306,
      measured with the old SUBSTRING matcher), the old matcher re-run here on the same keys and texts, and the
      RECONCILIATION of every unit that the whole-token matcher (#1290) leaves blind but the old matcher did not:
        possessive   the name is found once a possessive "'s" is removed (tracked by #1297);
        boundaryless every old hit lacked a word boundary in the old document space (e.g. 'halle' in 'challenge');
        other        anything else.
  C5  BANDS: set bands ⊇ extracted bands, share of productive matched units.
  VERDICT: PASS when C4 'other' is empty and C1 has no failure; FAIL otherwise, listing the units. NOTHING MEASURED
  on an empty population.

Usage:  LCT_DATA_ROOT=<main checkout>/data PYTHONPATH=. python3 \
          docs/technical-notes/production-quality-control-research/2026-12-05-record-coverage-stored-set-measure.py
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import re
from collections import Counter

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import build_signals as BS

NOTHING = "NOTHING MEASURED"
HERE = pathlib.Path(__file__).resolve()
SPINE_SENT_BAR = (27, 306)    # the sibling's SPINE-SENT blind figure, 2026-12-04, SUBSTRING matcher
POSSESSIVE_ISSUE = "#1297"


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.with_name(fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RC = _import("record_coverage_vs_extracted_measure", "2026-12-04-record-coverage-vs-extracted-measure.py")
wilson, pct = RC.wilson, RC.pct


def district_context():
    with gdb.get_engine().connect() as c:
        ddirs = dict(c.execute(text("select district_id, district_dir from district order by 1")).all())
        stored = {r[0]: (json.loads(r[1] or "{}") or {}).get("roster_coverage")
                  for r in c.execute(text("select rec_key, signals_json from record order by 1"))}
        c.rollback()
    return ddirs, stored


def ctx_of(did, ddir, cache):
    """`build_signals.coverage_context`, with the district name ingest passes (discovery.json `name`)."""
    if did not in cache:
        dj = paths.RAW_CAPTURES / ddir / "discovery.json" if ddir else None
        dname = json.loads(dj.read_text()).get("name") if dj and dj.exists() else None
        cache[did] = BS.coverage_context(did, dname)
    return cache[did]


def derive(units, ddirs):
    cache, out, sent_of = {}, {}, {}
    for key, u in units.items():
        if u.get("sent_status") != "ok":
            continue
        ddir = ddirs.get(u["did"])
        sent = S7R.resolve_content(ddir, u["rec_key"], u["file"], "text")
        out[key] = BS.record_coverage_fact(ctx_of(u["did"], ddir, cache), {u["file"]: sent})
        sent_of[key] = sent
    return out, sent_of, cache


def entry(cov, file):
    if cov is None:
        return None
    return (cov.get("by_file") or {}).get(file) if cov["basis"] == "named" else cov


def old_keys(sent, keys):
    """The pre-#1290 matcher (substring in `norm_document`), kept here ONLY to restate the old bar on the
    same keys and texts."""
    nd = SM.norm_document(sent)
    return {k for k in keys if k in nd}


def bounded(k, nd):
    return re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", nd) is not None


def reconcile(sent, keys):
    if SM.named_keys(re.sub(r"['’]s\b", "", sent, flags=re.IGNORECASE), keys):
        return "possessive"
    nd = SM.norm_document(sent)
    if not any(bounded(k, nd) for k in old_keys(sent, keys)):
        return "boundaryless"
    return "other"


def quant(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


def main():
    (units, rec_hits, selfchk, selfinfo, kb_cache, spine_cache, collide, sent_stat, rmiss,
     (nruns, nall)) = RC.load_units()
    print(f"DATA_ROOT={'default' if paths.data_root_is_default() else 'LCT_DATA_ROOT'}; representation units="
          f"{len(units)}; districts={len({u['did'] for u in units.values()})}; production receipts missing={rmiss}")
    if not units:
        print(NOTHING)
        return
    ddirs, stored = district_context()

    print("\n== C0 COUNT UNCHANGED: stored roster_school_names_hit vs re-derivation on today's basis ==")
    for k, n in sorted(selfchk.items()):
        print(f"    {k:<58}{n:>6}")
    chk = sum(selfchk[k] for k in ("agree", "mismatch: derived > stored", "mismatch: derived < stored"))
    print(f"  agreements {selfchk['agree']} of {chk} checkable" if chk else f"  {NOTHING}")

    derived, sent_of, ctxs = derive(units, ddirs)
    print(f"\n  sent-text read: {dict(sorted(sent_stat.items()))}; units with a re-derived fact computed: {len(derived)}")
    if not derived:
        print(f"  {NOTHING}")
        return
    unavailable = sorted({k[0] for k, c in derived.items() if c and c["basis"] == "ccd_unavailable"})
    if unavailable:
        print(f"  {NOTHING}: the CCD could not be read for {len(unavailable)} district(s) in THIS run {unavailable[:5]}")
        return

    print("\n== C1 STORED == RE-DERIVED (per unit, the sent file's entry) ==")
    reingested = {rk.split(":", 1)[0] for rk, s in stored.items() if s is not None}
    c1, c1_fail = Counter(), []
    for (did, rk, f), cov in derived.items():
        s = stored.get(rk)
        if s is None and did not in reingested:
            b = "pending: district not re-ingested since #1274"
        elif s is None and cov is None:
            b = "absent on both sides (district has no spine school)"
        elif s is None:
            b = "FAIL: fact missing on a re-ingested record whose district has a spine"
        elif s["basis"] == "ccd_unavailable" and cov is not None:
            b = "FAIL: stored ccd_unavailable, spine readable now"
        elif cov is not None and entry(s, f) == entry(cov, f):
            b = "agree"
        else:
            b = "FAIL: stored != re-derived"
        c1[b] += 1
        if b.startswith("FAIL"):
            c1_fail.append((b, rk, f))
    for k, n in sorted(c1.items()):
        print(f"    {k:<74}{n:>6}")
    checked = sum(n for k, n in c1.items() if not k.startswith("pending"))
    if not checked:
        print(f"  {NOTHING} on the stored side: no district has been re-ingested since #1274")
    for b, rk, f in c1_fail[:15]:
        print(f"      {b}: {rk} {f}")

    print("\n== C2 BASIS ==")
    basis = Counter("absent (no spine school)" if c is None else c["basis"] for c in derived.values())
    for k, n in sorted(basis.items()):
        print(f"    {k:<74}{n:>6}")

    ident, named_ids, _ = RC.make_ident({})
    P = RC.build_units(units, rec_hits, ident, named_ids)
    popn = RC.population(P, units, rec_hits, spine_cache, sent_stat)
    M = [p for p in popn["M"] + popn["A"] if (p["did"], p["rec_key"], p["file"]) in derived]
    print(f"\n  POPULATION: sibling's matched set {len(popn['M'])} + stratum A {len(popn['A'])}; with a re-derived "
          f"fact: {len(M)}")
    if not M:
        print(f"  {NOTHING}")
        return

    def k_of(p):
        return p["did"], p["rec_key"], p["file"]

    def cov_of(p):
        return derived[k_of(p)]

    def sids(p):
        e = entry(cov_of(p), p["file"]) or {}
        return set(e.get("schools") or {}), set(e.get("bands") or [])

    def names_nothing(p):
        c = cov_of(p)
        if c and c["basis"] in ("whole_district", "whole_district_no_id"):
            return False
        e = entry(c, p["file"]) or {}
        return not e.get("schools") and not e.get("unresolved")

    print("\n== C3 SCHOOL LEVEL (unit x school_id incidences) ==")
    e = sum(len(p["e_ids"]) for p in M)
    e_in = sum(len(p["e_ids"] & sids(p)[0]) for p in M)
    n = sum(len(sids(p)[0]) for p in M)
    n_e = sum(len(sids(p)[0] & p["e_ids"]) for p in M)
    print(RC.row("EXTRACTED roster schools inside the stored set", e_in, e) if e else f"    {NOTHING}")
    print(RC.row("set schools with an accepted fact", n_e, n) if n else f"    {NOTHING}")
    sizes = [len(sids(p)[0]) for p in M]
    accs = [len(sids(p)[0] & p["e_ids"]) for p in M]
    print(f"    per unit (n={len(M)}): schools in set median={quant(sizes, 0.5)} p90={quant(sizes, 0.9)}; "
          f"of them with an accepted fact median={quant(accs, 0.5)} p90={quant(accs, 0.9)}")

    print("\n== C4 BLIND: productive-on-roster units whose fact names no roster school ==")
    rprod = [p for p in M if p["n_acc"] and p["e_ids"]]
    in_a = {(p["rec_key"], p["file"]) for p in popn["A"]}
    rprod_m = [p for p in rprod if (p["rec_key"], p["file"]) not in in_a]
    if not rprod_m:
        print(f"  {NOTHING}")
        print("\n== VERDICT ==\n  " + NOTHING)
        return
    blind_m = [p for p in rprod_m if names_nothing(p)]
    blind = [p for p in rprod if names_nothing(p)]

    def keys_of(p):
        return ctxs[p["did"]]["keys"]
    old_blind = [p for p in rprod_m if cov_of(p) and cov_of(p)["basis"] == "named"
                 and not old_keys(sent_of[k_of(p)], keys_of(p))]
    went_blind = [p for p in blind_m if cov_of(p) and cov_of(p)["basis"] == "named"
                  and old_keys(sent_of[k_of(p)], keys_of(p))]
    rec = {p["rec_key"] + " " + p["file"]: reconcile(sent_of[k_of(p)], keys_of(p)) for p in went_blind}
    unres_only = [p for p in rprod_m if not sids(p)[0] and not names_nothing(p)]
    print(RC.row("blind, matched population (whole-token matcher, #1290)", len(blind_m), len(rprod_m)))
    print(RC.row("blind, same units, OLD substring matcher (same keys, same texts)", len(old_blind), len(rprod_m)))
    print(f"    old bar (SPINE-SENT, 2026-12-04, substring matcher): {SPINE_SENT_BAR[0]}/{SPINE_SENT_BAR[1]}")
    rc = Counter(rec.values())
    print(f"    went blind under #1290 (named before, nothing now): {len(went_blind)}; reconciliation "
          f"boundaryless={rc['boundaryless']} possessive({POSSESSIVE_ISSUE})={rc['possessive']} other={rc['other']}")
    for u, why in sorted(rec.items()):
        print(f"      {why:<12} {u}")
    print(RC.row("blind, matched + stratum A", len(blind), len(rprod)))
    print(RC.row("named keys, but none resolves to ONE school (ambiguous only)", len(unres_only), len(rprod_m)))
    print(f"    productive stratum-A units by basis: "
          f"{dict(sorted(Counter(cov_of(p)['basis'] for p in rprod if (p['rec_key'], p['file']) in in_a).items()))}")

    print("\n== C5 BANDS: set bands ⊇ extracted bands (productive units) ==")
    xs = [p for p in M if p["e_bands"]]
    print(RC.row("set bands ⊇ extracted bands", sum(p["e_bands"] <= sids(p)[1] for p in xs), len(xs))
          if xs else f"    {NOTHING}")

    print("\n== VERDICT ==")
    other = sorted(u for u, why in rec.items() if why == "other")
    ok = not other and not c1_fail
    print(f"  {'PASS' if ok else 'FAIL'}: went blind {len(went_blind)} (boundaryless {rc['boundaryless']}, possessive "
          f"{rc['possessive']} tracked by {POSSESSIVE_ISSUE}, other {len(other)}); C1 failures {len(c1_fail)}"
          + (f"; other: {other}" if other else "")
          + ("" if checked else "; stored side not yet checkable (no district re-ingested)"))


if __name__ == "__main__":
    main()
