#!/usr/bin/env python3
"""Cross-band same-stem confusion — is it a live source of WRONG ACCEPTED VALUES?

THE RISK. `school_match.norm_school` strips level words ("elementary|middle|high|school|jr|sr|...") so
"Central Elementary School", "Central Middle School" and "Central High School" are ONE key, `central`.
Only the BAND keeps them apart, and the band is a model-reported `grade_level` per row (roster
adjudication, #693/#721, can move a claim). A fact for such a stem could be accepted by voter consensus
in the wrong band, or carry another band's times, with nothing flagged. Earlier measurements looked only
at unresolved and judge-decided groups, so they cannot see this.

ZERO SPEND, READ-ONLY. No network, no paid call, no stage run, no file written; SELECTs only (the one ORM
session is rolled back). Roster = the LIVE CCD slot spine (`school_sampling.band_rosters_for_district`),
exactly the input `consensus_context_for_district` hands the consensus code — NOT the roster of the
moment of approval (caveat C6).

POPULATIONS
  A  facts in the gate@8-APPROVED receipts Stage 9 wrote `bell_schedules` from
     (`raw_import.approval_id`, loaded by the sibling sampling script's `load()` — the same selection the
     replay-floor script uses); each receipt school joined to `school_fact` by fact_id for its method and
     identity. Receipt gross/times are override-EFFECTIVE; excluded schools are skipped; human-added
     facts carry method `human_added`.
  B  every ACCEPTED `school_fact` row of a PRODUCTION extraction run (`extraction.run_kind='production'`),
     minus rec_keys the benchmark injected into production (`benchmark.benchmark_provenance_rec_keys`),
     de-duplicated on (district, band, stem, start, end).

PRODUCTION FUNCTIONS IMPORTED (no re-spelling):
  stem ........... `school_match.norm_school` / `norm_school_strict` (degenerate roster names skipped)
  roster+bands ... `school_sampling.band_rosters_for_district` (the serving-band vocabulary, which uses
                   `grade_bands.effective_level_band`/`bands_for` — `primary_bands_for`'s own pieces) and,
                   for the nationwide exposure line, `school_sampling.school_index` (selection placement,
                   built on `primary_bands_for`'s LEVEL-first rule)
  identity ....... `school_match.resolve_school_identity` (what the consensus boundary would say)
  times .......... `aggregate._to_min`, `aggregate.TOL` (the +-15 consensus tolerance)
  band value ..... `aggregate.district_bands_from_facts` (the function `build_closing_argument` calls)

Check-map
  C1  exposure: stems shared across bands, TRUE multi-band single school (one NCES id) vs DISTINCT schools
      sharing a stem (only the latter is the risk); nationwide (school_index), nationwide (serving
      roster), and the districts in A / B.
  C2  for each accepted fact on a risk stem: in-band match / roster has the stem only in OTHER bands
      (suspect: wrong band) / not on roster; by method; the resolver's own verdict beside it.
  C3  cross-band time identity (+-15 on BOTH start and end) for risk stems with accepted facts in 2+ bands;
      EVERY such case listed for a human; no classification beyond that.
  C4  every suspect from C2 that is in A: that band's value recomputed without it (production aggregate);
      before reproduced against the written value first (a non-reproducing band is reported, not
      trusted). Sensitivity: the same for A facts in a C3 identical-times case.
  C5  what the code already does: roster adjudication recorded in `school_fact.identity_json`
      (band_adjudication / claimed_bands), and the resolver verdicts on risk-stem facts.
  C6  caveats.   VERDICT: a function of the counts; NOTHING MEASURED on an empty population.

Usage: python3 docs/technical-notes/production-quality-control-research/2026-12-04-cross-band-same-stem-measure.py
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.common import school_sampling as SS
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

NOTHING = "NOTHING MEASURED"
HERE = Path(__file__).resolve().parent
BANDS = AGG.BANDS
TOL = AGG.TOL
METHOD_ORDER = ["council_agree", "judge", "band_referent", "roster_unique", "human_added", "overridden", "other"]


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE / fname)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


SAMP = _import("school_sampling_rule_measure", "2026-12-02-school-sampling-rule-measure.py")


# ----------------------------- small, non-production helpers -----------------------------
def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(max(0.0, c - h), 3), round(min(1.0, c + h), 3)


def ws(k, n):
    if not n:
        return f"0/0 {NOTHING}"
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {k / n:.3f} [{lo:.3f}, {hi:.3f}]" + ("  (n<30: small-n)" if n < 30 else "")


def stem_of(name):
    return SM.norm_school(name)


def roster_stems(br):
    """{stem: {school_id: set(bands)}} from one district's serving roster (slot_recs carry the NCESSCH).
    Strict-degenerate roster names (all type words) are junk stems and skipped."""
    idx = defaultdict(lambda: defaultdict(set))
    for b in BANDS:
        for sr in ((br or {}).get(b) or {}).get("slot_recs") or []:
            nm = sr.get("name")
            if not SM.norm_school_strict(nm):
                continue
            idx[stem_of(nm)][sr.get("school_id") or f"_noid:{stem_of(nm)}"].add(b)
    return idx


def classify(sids):
    """sids: {school_id: set(bands)} for one stem. Returns the exposure class."""
    allb = set().union(*sids.values()) if sids else set()
    if len(sids) == 1:
        return "single_multiband" if len(allb) > 1 else "single_oneband"
    return "distinct_crossband" if len(allb) > 1 else "distinct_sameband"


def disjoint(sids):
    seen = set()
    for bs in sids.values():
        if seen & bs:
            return False
        seen |= bs
    return True


def minutes(f):
    return AGG._to_min(f["start"]), AGG._to_min(f["end"])


def same_times(a, b):
    sa, ea = minutes(a)
    sb, eb = minutes(b)
    if None in (sa, ea, sb, eb):
        return False
    return abs(sa - sb) <= TOL and abs(ea - eb) <= TOL


# ----------------------------- loading -----------------------------
_ROSTER = {}


def roster(did):
    if did not in _ROSTER:
        _ROSTER[did] = SS.band_rosters_for_district(did)
    return _ROSTER[did]


def load_A():
    units, issues = SAMP.load()
    return units, issues


def load_fact_rows(c, fact_ids):
    if not fact_ids:
        return {}
    return {r["fact_id"]: dict(r) for r in (x._mapping for x in c.execute(text(
        "select fact_id, method, human_determination, identity_json, extraction_id from school_fact "
        "where fact_id = any(:f)"), {"f": sorted(fact_ids)}))}


def method_cat(method, overridden):
    if overridden:
        return "overridden"
    return method if method in METHOD_ORDER else "other"


def facts_A(units, c):
    """One record per receipt school of every written band. {did, band, school, stem, start, end, gross,
    method, cat, rec_key, fact_id, identity, approval_id, excluded}"""
    fids = {s["fact_id"] for u in units for s in (u["rband"].get("schools") or []) if s.get("fact_id")}
    fr = load_fact_rows(c, fids)
    out = []
    for u in units:
        for s in u["rband"].get("schools") or []:
            fx = fr.get(s.get("fact_id")) or {}
            ov = bool(s.get("override_applied"))
            human = bool(s.get("human_added")) or (not s.get("fact_id"))
            method = "human_added" if human else fx.get("method")
            ident = fx.get("identity_json")
            ident = json.loads(ident) if isinstance(ident, str) else ident
            out.append({"did": u["did"], "band": u["band"], "school": s["school"], "stem": stem_of(s["school"]),
                        "start": s.get("start_time"), "end": s.get("end_time"), "gross": s.get("gross"),
                        "method": method, "cat": method_cat(method, ov), "rec_key": s.get("rec_key"),
                        "fact_id": s.get("fact_id"), "identity": ident, "approval_id": u["approval_id"],
                        "excluded": bool(s.get("excluded")), "written": u["written"]})
    return out


def facts_B(c):
    rows = [dict(r._mapping) for r in c.execute(text(
        "select f.fact_id, f.extraction_id, f.district_id as did, f.band, f.school, f.method, f.start_time as start, "
        "f.end_time as \"end\", f.gross_minutes as gross, f.rec_key, f.human_determination, f.identity_json "
        "from school_fact f join extraction e on e.extraction_id=f.extraction_id "
        "where e.run_kind='production' and f.status='accepted' order by f.extraction_id, f.fact_id"))]
    rks = sorted({r["rec_key"] for r in rows if r.get("rec_key")})
    with Session(gdb.get_engine()) as s:
        injected = BM.benchmark_provenance_rec_keys(s, rks) if rks else set()
        s.rollback()
    n_inj = sum(1 for r in rows if r.get("rec_key") in injected)
    rows = [r for r in rows if r.get("rec_key") not in injected]
    seen, out = {}, []
    for r in rows:
        ident = r["identity_json"]
        ident = json.loads(ident) if isinstance(ident, str) else ident
        ov = bool(r.get("human_determination"))
        k = (r["did"], r["band"], stem_of(r["school"]), r["start"], r["end"])
        if k in seen:
            seen[k]["methods"].add(r["method"])
            seen[k]["rec_keys"].add(r["rec_key"])
            seen[k]["n_rows"] += 1
            continue
        f = {"did": r["did"], "band": r["band"], "school": r["school"], "stem": k[2], "start": r["start"],
             "end": r["end"], "gross": r["gross"], "method": r["method"], "cat": method_cat(r["method"], ov),
             "rec_key": r["rec_key"], "fact_id": r["fact_id"], "identity": ident,
             "methods": {r["method"]}, "rec_keys": {r["rec_key"]}, "n_rows": 1}
        seen[k] = f
        out.append(f)
    return out, n_inj, len(rows)


# ----------------------------- C1 -----------------------------
def c1(did_A, did_B):
    print("\n== C1: EXPOSURE — stems shared across bands ==")
    year = SS.latest_nces_year()
    if not year:
        print(f"  {NOTHING} — no CCD year on disk")
        return None
    print(f"  CCD year (live roster): {year}")
    # (1) nationwide, SELECTION placement (school_index: LEVEL-first, the Stage-1 sampling frame)
    idx = SS.school_index(year)
    nat_sel = Counter()
    stems_sel = 0
    dist_sel = set()
    for did, byband in idx.items():
        tmp = defaultdict(lambda: defaultdict(set))
        for b, schools in byband.items():
            for sc in schools:
                if SM.norm_school_strict(sc["name"]):
                    tmp[stem_of(sc["name"])][sc["school_id"] or f"_noid:{sc['name']}"].add(b)
        for stem, sids in tmp.items():
            cl = classify(sids)
            nat_sel[cl] += 1
            if cl == "distinct_crossband":
                stems_sel += 1
                dist_sel.add(did)
    # (2) nationwide, SERVING roster (the vocabulary the consensus resolver actually sees)
    nat_srv, dist_srv, nd, disj = Counter(), set(), 0, 0
    risk = {}
    from infrastructure.acquisition.common.school_sampling import _district_schools
    for did in sorted(_district_schools(year)):
        nd += 1
        br = SS.band_rosters_for_district(did)
        if not br:
            continue
        for stem, sids in roster_stems(br).items():
            cl = classify(sids)
            nat_srv[cl] += 1
            if cl == "distinct_crossband":
                dist_srv.add(did)
                disj += disjoint(sids)
                risk.setdefault(did, {})[stem] = {s: sorted(bs) for s, bs in sids.items()}
    print(f"  nationwide districts with schools: {nd}")
    print(f"  SELECTION placement (school_index; one NCES school sits in one band unless ambiguous):")
    print(f"     stems by class: {dict(nat_sel)}")
    print(f"     DISTINCT schools sharing a stem across bands: {stems_sel} stems in {len(dist_sel)} districts "
          f"= {ws(len(dist_sel), nd)} of districts")
    print(f"  SERVING roster (band_rosters_for_district; a K-8 serves elementary AND middle):")
    print(f"     stems by class: {dict(nat_srv)}")
    print(f"     DISTINCT schools sharing a stem across bands (RISK): {nat_srv['distinct_crossband']} stems in "
          f"{len(dist_srv)} districts = {ws(len(dist_srv), nd)} of districts; band-disjoint (band fully "
          f"discriminates): {disj}/{nat_srv['distinct_crossband']}")
    print(f"     TRUE multi-band single school (NOT a risk): {nat_srv['single_multiband']} stems")
    inA = sorted(d for d in did_A if d in risk)
    inB = sorted(d for d in did_B if d in risk)
    print(f"  population A districts: {len(did_A)}; with >=1 risk stem on the live roster: {ws(len(inA), len(did_A))}"
          f"  {inA}")
    print(f"  population B districts (production runs with accepted facts): {len(did_B)}; with >=1 risk stem: "
          f"{ws(len(inB), len(did_B))}")
    print(f"     risk stems in A districts: {sum(len(risk[d]) for d in inA)}; in B districts: "
          f"{sum(len(risk[d]) for d in inB)}")
    if not nd:
        print(f"  {NOTHING}")
    return risk


# ----------------------------- C2 -----------------------------
def c2(label, facts, risk):
    print(f"\n== C2 [{label}]: accepted facts on a RISK stem vs the roster ==")
    skipped_excl = sum(1 for f in facts if f.get("excluded"))
    live = [f for f in facts if not f.get("excluded")]
    risk_d = {d for d in {f["did"] for f in live} if d in risk}
    on = [f for f in live if f["did"] in risk_d]
    if not live:
        print(f"  {NOTHING} — no facts")
        return {}
    print(f"  facts: {len(live)} (excluded schools skipped: {skipped_excl}); in districts with a risk stem: {len(on)}")
    out = {}
    for f in on:
        sids = risk[f["did"]].get(f["stem"])
        if sids is not None:
            served = {b for bs in sids.values() for b in bs}
            c = "in_band" if f["band"] in served else "other_band_only"
        else:
            c = "not_a_risk_stem"
        f["c2"] = c
    tab = Counter((f["cat"], f["c2"]) for f in on)
    on_stem = [f for f in on if f["c2"] != "not_a_risk_stem"]
    print(f"  facts whose stem IS a risk stem: {len(on_stem)}; other facts in those districts (stem not a risk "
          f"stem): {len(on) - len(on_stem)}")
    if not on_stem:
        print(f"  {NOTHING} — no accepted fact sits on a risk stem")
        return {"on_stem": [], "suspect": []}
    cats = [m for m in METHOD_ORDER if any(f["cat"] == m for f in on_stem)]
    print(f"     {'method':<15}{'in_band':>9}{'other_band_only':>17}{'total':>8}")
    for m in cats:
        a, b_ = tab[(m, "in_band")], tab[(m, "other_band_only")]
        print(f"     {m:<15}{a:>9}{b_:>17}{a + b_:>8}")
    ib = sum(1 for f in on_stem if f["c2"] == "in_band")
    ob = sum(1 for f in on_stem if f["c2"] == "other_band_only")
    print(f"     TOTAL          {ib:>9}{ob:>17}{ib + ob:>8}")
    print(f"  suspect (stem on roster ONLY in other bands) rate: {ws(ob, len(on_stem))}")
    # facts in risk districts whose stem is not on the roster at all
    nr = [f for f in on if f["c2"] == "not_a_risk_stem"]
    nr_off = [f for f in nr if f["stem"] not in roster_stems(roster(f["did"]))]
    print(f"  facts in risk districts on a non-risk name: {len(nr)} {dict(Counter(f['cat'] for f in nr))}; of "
          f"which UNRESOLVED against the roster (stem matches no roster school at all): {len(nr_off)} "
          f"{dict(Counter(f['cat'] for f in nr_off))}")
    suspects = [f for f in on_stem if f["c2"] == "other_band_only"]
    for f in suspects:
        print(f"   SUSPECT {f['did']} band={f['band']} stem={f['stem']!r} school={f['school']!r} "
              f"times={f['start']}-{f['end']} method={f['cat']} rec_key={f['rec_key']} "
              f"roster={risk[f['did']][f['stem']]}")
    return {"on_stem": on_stem, "suspect": suspects}


# ----------------------------- C3 -----------------------------
def c3(label, facts, risk):
    print(f"\n== C3 [{label}]: cross-band time identity on risk stems (+-{TOL} on start AND end) ==")
    g = defaultdict(list)
    for f in facts:
        if f.get("excluded"):
            continue
        if f["did"] in risk and f["stem"] in risk[f["did"]]:
            g[(f["did"], f["stem"])].append(f)
    multi = {k: v for k, v in g.items() if len({f["band"] for f in v}) >= 2}
    print(f"  risk stems with accepted facts: {len(g)}; with facts in 2+ bands: {len(multi)}")
    if not multi:
        print(f"  {NOTHING} — no risk stem has accepted facts in two bands")
        return []
    cases = []
    for (did, stem), v in sorted(multi.items()):
        pairs = []
        for i, a in enumerate(v):
            for b in v[i + 1:]:
                if a["band"] != b["band"] and same_times(a, b):
                    pairs.append((a, b))
        if pairs:
            cases.append(((did, stem), v, pairs))
    print(f"  stems whose cross-band pairs are IDENTICAL within +-{TOL}: {ws(len(cases), len(multi))}")
    for (did, stem), v, pairs in cases:
        idbands = sorted({x["band"] for p in pairs for x in p})
        print(f"   CASE {did} stem={stem!r} identical-in-bands={idbands} roster={risk[did][stem]}")
        for f in sorted(v, key=lambda x: (BANDS.index(x["band"]), str(x["start"]))):
            ms = sorted(f.get("methods") or {f["method"]})
            rks = sorted(x for x in (f.get("rec_keys") or {f["rec_key"]}) if x)
            print(f"        {f['band']:<11}{f['start']}-{f['end']} gross={f['gross']} school={f['school']!r} "
                  f"methods={ms} rec_keys={rks}")
    return cases


# ----------------------------- C4 -----------------------------
def band_val(agg):
    return AGG.district_bands_from_facts(agg)


def to_agg(u, drop=frozenset()):
    out = []
    for s in u["rband"].get("schools") or []:
        if s.get("excluded") or s.get("gross") is None:
            continue
        if s.get("fact_id") in drop and s.get("fact_id") is not None:
            continue
        out.append({"band": u["band"], "school": s["school"], "start": s["start_time"], "end": s["end_time"],
                    "gross": s["gross"], "models": s.get("models") or [], "method": s.get("_method"),
                    "rec_key": s.get("rec_key")})
    return out


def c4(units, facts, suspects, cases):
    print("\n== C4: effect on WRITTEN values ==")
    if not units:
        print(f"  {NOTHING}")
        return None
    fr = {f["fact_id"]: f for f in facts if f.get("fact_id")}
    for u in units:
        for s in u["rband"].get("schools") or []:
            s["_method"] = "human_added" if (s.get("human_added") or not s.get("fact_id")) else \
                (fr.get((s.get("fact_id"))) or {}).get("method")
    bykey = {(u["did"], u["band"]): u for u in units}
    ok = bad = 0
    for u in units:
        v = (band_val(to_agg(u)).get(u["band"]) or {}).get("gross_minutes")
        if v == u["written"]:
            ok += 1
        else:
            bad += 1
            print(f"   NOT REPRODUCED {u['did']} {u['band']}: written={u['written']} recomputed={v}")
    print(f"  production aggregate reproduces the written band value from the receipt schools: {ws(ok, len(units))}")
    changed = []

    def effect(tag, fs):
        byband = defaultdict(list)
        for f in fs:
            byband[(f["did"], f["band"])].append(f)
        rows = []
        for (did, band), v in sorted(byband.items()):
            u = bykey.get((did, band))
            if not u:
                continue
            drop = {f["fact_id"] for f in v if f.get("fact_id")}
            b4 = (band_val(to_agg(u)).get(band) or {}).get("gross_minutes")
            af = (band_val(to_agg(u, drop)).get(band) or {}).get("gross_minutes")
            rows.append((did, band, b4, af, [(f["school"], f["start"], f["end"]) for f in v]))
        return rows

    rows = effect("suspect", [f for f in suspects if f.get("written") is not None])
    print(f"  suspect wrong-band facts in A: {len(suspects)} -> affected written bands: {len(rows)}")
    if not suspects:
        print("   none: there is no suspect fact in the approved population, so no written band value would change.")
    for did, band, b4, af, fs in rows:
        print(f"   {did} {band}: before={b4} after-without-suspect={af} {'CHANGES' if b4 != af else 'unchanged'} {fs}")
        if b4 != af:
            changed.append((did, band))
    # sensitivity: A facts inside a C3 identical-times case
    cf = []
    for (_, _), v, pairs in cases:
        keep = {id(x) for p in pairs for x in p}
        cf.extend(x for x in v if id(x) in keep and x.get("written") is not None)
    srows = effect("c3", cf)
    print(f"  SENSITIVITY (not a verdict): A facts in a C3 identical-times case: {len(cf)} -> bands: {len(srows)}")
    for did, band, b4, af, fs in srows:
        print(f"   {did} {band}: before={b4} after-without-those={af} {'WOULD CHANGE' if b4 != af else 'unchanged'} {fs}")
    return changed, bad


# ----------------------------- C5 -----------------------------
def c5(label, facts, risk, recs_by_did):
    print(f"\n== C5 [{label}]: what the code already does ==")
    on = [f for f in facts if not f.get("excluded") and f["did"] in risk]
    if not on:
        print(f"  {NOTHING} — no facts in districts with a risk stem")
        return
    adj = Counter()
    changed = 0
    for f in on:
        ident = f.get("identity") or {}
        ba = ident.get("band_adjudication")
        if ba:
            adj[ba] += 1
            cb = ident.get("claimed_bands") or []
            if cb and cb != [f["band"]]:
                changed += 1
    nid = sum(1 for f in on if f.get("identity"))
    print(f"  facts in risk districts: {len(on)}; with identity_json recorded: {nid} (pre-v5 rows carry none)")
    print(f"  band_adjudication recorded: {dict(adj) or 'none'}; band CHANGED by adjudication (claimed_bands != "
          f"[kept band]): {changed}")
    rs = Counter()
    for f in on:
        if f["stem"] not in risk[f["did"]]:
            continue
        recs = recs_by_did.get(f["did"])
        if not recs:
            rs["no_roster_recs"] += 1
            continue
        key, info = SM.resolve_school_identity(f["school"], f["band"], recs)
        if info is None:
            rs["resolver: unmatched"] += 1
        elif info.get("rule") == "ambiguous":
            rs["resolver: ambiguous"] += 1
        else:
            rs["resolver: resolved " + ("in-band" if f["band"] in (info.get("rostered_bands") or []) else
                                        "OUT-of-band")] += 1
    print(f"  resolver verdict on risk-stem facts (production `resolve_school_identity`, live roster): "
          f"{dict(rs) or 'no risk-stem facts'}")


def main():
    units, issues = load_A()
    if issues:
        print(f"reference-set issues (units skipped): {dict(issues)}")
    eng = gdb.get_engine()
    with eng.connect() as c:
        A = facts_A(units, c) if units else []
        B, n_inj, n_rows = facts_B(c)
    print(f"population A: {len(units)} written bands in {len({u['did'] for u in units})} districts; "
          f"{len(A)} receipt schools")
    print(f"population B: {len(B)} distinct accepted production facts (from {n_rows} rows after excluding "
          f"{n_inj} benchmark-injected) in {len({f['did'] for f in B})} districts")
    if not units or not B:
        print(f"\nVERDICT: {NOTHING} — an empty population (A={len(units)} bands, B={len(B)} facts)")
        return
    did_A, did_B = {u["did"] for u in units}, {f["did"] for f in B}
    risk = c1(did_A, did_B)
    if risk is None:
        print(f"\nVERDICT: {NOTHING} — no roster")
        return
    recs_by_did = {}
    for d in did_A | did_B:
        br = roster(d)
        if br:
            recs_by_did[d] = {b: [{"name": sr.get("name"), "school_id": sr.get("school_id")}
                                  for sr in (br.get(b) or {}).get("slot_recs") or []] for b in BANDS}
    rA = c2("A: approved receipts", A, risk)
    rB = c2("B: all production accepted", B, risk)
    cA = c3("A", A, risk)
    cB = c3("B", B, risk)
    r4 = c4(units, A, rA.get("suspect", []), cA)
    c5("A", A, risk, recs_by_did)
    c5("B", B, risk, recs_by_did)
    print("\n== C6: caveats ==")
    print("  * The roster is the LIVE CCD slot spine, not the roster at approval/extraction time; a school that"
          " opened/closed/reclassified since can create or hide a risk stem.")
    print("  * A fact is on a stem only by EXACT norm_school equality with a roster name; variant spellings the"
          " resolver would fold (acronym, token-subset) are not counted as on-stem here (C5 shows the resolver).")
    print("  * 'in_band' proves only that SOME school with that stem serves the band; it cannot show the fact"
          " carries the RIGHT school's times (C3 is the only handle on that, and it cannot tell shared from copied).")
    print("  * Cross-band identical times are listed, never classified; a shared district-wide bell schedule is"
          " legitimate.")
    print("  * B counts facts from runs whose district may not be written; B suspects need not reach a written value.")
    # ---------------- verdict ----------------
    sA, sB = len(rA.get("suspect", [])), len(rB.get("suspect", []))
    chg = r4[0] if r4 else []
    bad = r4[1] if r4 else 0
    print("\n== VERDICT ==")
    print(f"  suspect wrong-band accepted facts: A={sA}, B={sB}; written band values that change without them: "
          f"{len(chg)}; identical-times cross-band cases: A={len(cA)}, B={len(cB)}; bands the aggregate could "
          f"not reproduce: {bad}")
    if not rA.get("on_stem") and not rB.get("on_stem"):
        print(f"  {NOTHING}: no accepted fact sits on a cross-band risk stem in either population.")
    elif chg:
        print(f"  LIVE SOURCE OF WRONG ACCEPTED VALUES in written data: {len(chg)} written band value(s) change "
              f"when wrong-band facts are removed {chg}.")
    elif sB or sA:
        print(f"  Wrong-band accepted facts EXIST (A={sA}, B={sB}) but none moves a written band value: a live "
              f"accepted-fact defect, not (yet) a written-value defect.")
    elif cA or cB:
        print(f"  NO wrong-band accepted fact is detectable by roster membership, and no written value depends on "
              f"one; {len(cA)}+{len(cB)} identical-times cross-band cases (A+B) need a human to judge whether the "
              f"times are legitimately shared. Cross-band same-stem confusion is NOT shown to be a source of wrong "
              f"accepted values; it cannot be excluded for the listed cases.")
    else:
        print("  NEITHER: no suspect wrong-band accepted facts and no identical cross-band times on a risk stem.")
    print("  (Unresolved-group effects are out of this script's scope; see C5 for how the roster already routes claims.)")


if __name__ == "__main__":
    main()
