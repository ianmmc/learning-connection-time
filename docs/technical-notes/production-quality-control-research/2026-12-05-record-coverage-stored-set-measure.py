#!/usr/bin/env python3
"""#1274: the record-grain coverage fact Stage 5 now stores (`signals_json.roster_coverage`), re-derived for
every representation a production Stage 7 run already received, and scored against what the council extracted.

READ-ONLY, ZERO SPEND. SELECTs only (connections rolled back); no network, no model call, no file written.
Data is resolved through `common/paths.py` (set `LCT_DATA_ROOT` to the main checkout's `data/` from a worktree).

The set is NOT re-spelled here. Each unit's set is computed by the production functions ingest calls:
`school_sampling.band_rosters_for_district` -> `school_sampling.roster_recs_of` (the slot spine, the same
projection `stage7_run.consensus_context_for_district` builds) -> `school_match.spine_key_identities` (keys
through `roster_match_keys`, identities through Stage 7's `resolve_school_identity`) -> `school_match.record_coverage`
over the text Stage 7 was SENT for that representation (`stage7_run.resolve_content`). Units, EXTRACTED identities
and the matched population come from `load_units` / `build_units` / `population` of
`2026-12-04-record-coverage-vs-extracted-measure.py` (imported, not copied).

Check-map (each: what it measures -> what result falsifies it)
  C0  COUNT UNCHANGED: the sibling's S0 self-check of the stored `roster_school_names_hit` against its re-derivation
      on today's basis (discovery sample roster, de-chromed text). Falsified by a systematic mismatch.
  C1  STORED == RE-DERIVED: for every unit whose record already carries `roster_coverage`, the stored entry for the
      sent file equals the re-derived one. Until the user runs a Stage 5 re-ingest no record carries the fact, so
      this prints NOTHING MEASURED for the stored side (that is expected, not a pass).
  C2  BASIS: how many units are "named" vs "whole_district" (zero-key district) vs no spine (fact absent).
  C3  SCHOOL LEVEL on the matched population (incidences): extracted roster schools inside the set; set schools
      with an accepted fact. Falsified if extracted-in-set is far below the SPINE-SENT variant of the sibling.
  C4  BLIND: productive-on-roster matched units whose set names no roster key at all (`schools` AND `unresolved`
      empty). #1274's bar: no worse than the sibling's SPINE-SENT figure (27 of 306 on 2026-12-04), which counted
      a key as naming every spine school sharing it. Also printed: units with no RESOLVED school, where the only
      keys named are ambiguous under Stage 7's resolver (level-collapse pairs such as 'Urbana High' / 'Urbana
      Middle' -> 'urbana'); the stored fact keeps those apart in `unresolved` rather than guessing an identity.
      A whole-district unit is never blind.
  C5  BANDS: set bands ⊇ extracted bands, share of productive matched units.
  VERDICT is a function of the counts; NOTHING MEASURED on an empty population.

Usage:  LCT_DATA_ROOT=<main checkout>/data PYTHONPATH=. python3 \
          docs/technical-notes/production-quality-control-research/2026-12-05-record-coverage-stored-set-measure.py
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
from collections import Counter

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.common import school_sampling as SSAMP
from infrastructure.acquisition.process_governance import stage7_run as S7R

NOTHING = "NOTHING MEASURED"
HERE = pathlib.Path(__file__).resolve()
SPINE_SENT_BAR = (27, 306)    # the sibling's SPINE-SENT blind figure, 2026-12-04 (#1274 acceptance)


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


def spine_of(did, ddir, cache):
    """(roster_recs, key_identities, year) exactly as `build_signals.ingest_district` builds them."""
    if did not in cache:
        br = SSAMP.band_rosters_for_district(did)
        spine = SSAMP.roster_recs_of(br)
        dj = paths.RAW_CAPTURES / ddir / "discovery.json" if ddir else None
        dname = json.loads(dj.read_text()).get("name") if dj and dj.exists() else None
        cache[did] = (spine, SM.spine_key_identities(spine, dname), (br or {}).get("_year"))
    return cache[did]


def derive(units, ddirs):
    cache, out = {}, {}
    for key, u in units.items():
        if u.get("sent_status") != "ok":
            continue
        ddir = ddirs.get(u["did"])
        spine, keys, year = spine_of(u["did"], ddir, cache)
        sent = S7R.resolve_content(ddir, u["rec_key"], u["file"], "text")
        out[key] = SM.record_coverage(spine, keys, {u["file"]: sent}, year)
    return out


def entry(cov, file):
    if cov is None:
        return None
    return cov if cov["basis"] == "whole_district" else (cov.get("by_file") or {}).get(file)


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

    derived = derive(units, ddirs)
    print(f"\n  sent-text read: {dict(sorted(sent_stat.items()))}; units with a re-derived fact computed: {len(derived)}")
    if not derived:
        print(f"  {NOTHING}")
        return

    print("\n== C1 STORED == RE-DERIVED (per unit, the sent file's entry) ==")
    c1 = Counter()
    for (did, rk, f), cov in derived.items():
        s = stored.get(rk)
        if s is None:
            c1["record carries no stored fact (re-ingest pending, or no spine)"] += 1
        elif entry(s, f) == entry(cov, f):
            c1["agree"] += 1
        else:
            c1["MISMATCH"] += 1
    for k, n in sorted(c1.items()):
        print(f"    {k:<70}{n:>6}")
    if not (c1["agree"] + c1["MISMATCH"]):
        print(f"  {NOTHING} on the stored side: no record carries roster_coverage yet")

    print("\n== C2 BASIS ==")
    basis = Counter("absent (no spine)" if c is None else c["basis"] for c in derived.values())
    for k, n in sorted(basis.items()):
        print(f"    {k:<70}{n:>6}")

    ident, named_ids, _ = RC.make_ident({})
    P = RC.build_units(units, rec_hits, ident, named_ids)
    popn = RC.population(P, units, rec_hits, spine_cache, sent_stat)
    # the matched population plus stratum A (zero-key districts), where the set is whole_district by construction
    M = [p for p in popn["M"] + popn["A"] if (p["did"], p["rec_key"], p["file"]) in derived]
    print(f"\n  POPULATION: sibling's matched set {len(popn['M'])} + stratum A {len(popn['A'])}; with a re-derived "
          f"fact: {len(M)}")
    if not M:
        print(f"  {NOTHING}")
        return

    def sids(p):
        e = entry(derived[p["did"], p["rec_key"], p["file"]], p["file"])
        return set((e or {}).get("schools") or {}), set((e or {}).get("bands") or [])

    def names_nothing(p):
        e = entry(derived[p["did"], p["rec_key"], p["file"]], p["file"]) or {}
        return not e.get("schools") and not e.get("unresolved")

    print("\n== C3 SCHOOL LEVEL (unit x school_id incidences) ==")
    e = sum(len(p["e_ids"]) for p in M)
    e_in = sum(len(p["e_ids"] & sids(p)[0]) for p in M)
    n = sum(len(sids(p)[0]) for p in M)
    n_e = sum(len(sids(p)[0] & p["e_ids"]) for p in M)
    print(RC.row("EXTRACTED roster schools inside the stored set", e_in, e) if e else f"    {NOTHING}")
    print(RC.row("set schools with an accepted fact", n_e, n) if n else f"    {NOTHING}")

    print("\n== C4 BLIND: productive-on-roster units whose set names no roster key ==")
    rprod = [p for p in M if p["n_acc"] and p["e_ids"]]
    blind = [p for p in rprod if names_nothing(p)]
    in_a = {(p["rec_key"], p["file"]) for p in popn["A"]}
    rprod_m = [p for p in rprod if (p["rec_key"], p["file"]) not in in_a]
    blind_m = [p for p in rprod_m if names_nothing(p)]
    unres_only = [p for p in rprod_m if not sids(p)[0] and not names_nothing(p)]
    if not rprod:
        print(f"  {NOTHING}")
    else:
        print(RC.row("blind, matched population only (comparable to the bar)", len(blind_m), len(rprod_m)))
        print(RC.row("blind, matched + stratum A", len(blind), len(rprod)))
        print(RC.row("named keys, but none resolves to ONE school (ambiguous only)", len(unres_only), len(rprod_m)))
        print(f"    bar (SPINE-SENT, 2026-12-04): {SPINE_SENT_BAR[0]}/{SPINE_SENT_BAR[1]} "
              f"{pct(*SPINE_SENT_BAR)}; productive units covered by construction (basis whole_district): "
              f"{sum(1 for p in rprod if derived[p['did'], p['rec_key'], p['file']]['basis'] == 'whole_district')} "
              f"of {sum(1 for p in rprod if (p['rec_key'], p['file']) in in_a)} productive stratum-A units "
              f"(stratum A also holds districts whose discovery SAMPLE has no key but whose spine does)")

    print("\n== C5 BANDS: set bands ⊇ extracted bands (productive units) ==")
    xs = [p for p in M if p["e_bands"]]
    print(RC.row("set bands ⊇ extracted bands", sum(p["e_bands"] <= sids(p)[1] for p in xs), len(xs))
          if xs else f"    {NOTHING}")

    print("\n== VERDICT ==")
    if not rprod_m:
        print(f"  {NOTHING}")
        return
    ok = len(blind_m) / len(rprod_m) <= SPINE_SENT_BAR[0] / SPINE_SENT_BAR[1]
    print(f"  blind {len(blind_m)}/{len(rprod_m)} ({pct(len(blind_m), len(rprod_m))}) vs bar "
          f"{SPINE_SENT_BAR[0]}/{SPINE_SENT_BAR[1]} ({pct(*SPINE_SENT_BAR)}): {'PASS' if ok else 'FAIL'}; "
          f"stored-vs-derived: {'not yet checkable (no stored fact)' if not (c1['agree'] + c1['MISMATCH']) else ('PASS' if not c1['MISMATCH'] else 'FAIL')}")


if __name__ == "__main__":
    main()
