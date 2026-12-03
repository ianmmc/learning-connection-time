#!/usr/bin/env python3
"""School-sampling rule — if discovery observed only k schools per band, how often would the district
band value come out the same?  (Drives how many schools discovery must find = the main cost driver.)

READ-ONLY. Rerunnable. Deterministic (every random draw is seeded from sha256 of the unit key). No
pipeline stage runs, no DB writes, no network, no paid calls. Imports the LIVE production functions:

  * the band aggregation ............ `aggregate.aggregate_band` (exact per-band mode; a tie between
                                      distinct values falls back to round(mean) = `mean_tiebreak`).
                                      EVERY k-sample value below is computed with this function.
  * the receipt -> write mapping .... `mapping.plan_writes` (Stage 9's pure mapper; its council writes
                                      are what `bell_schedules` holds — used to cross-check C1)
  * name normalisation .............. `closing_argument._norm` (roster-slot -> school join)
  * the LCT / governance sessions ... `connection.session_scope`, `common.db.get_engine`

REFERENCE SET (project rule — verified truth = cleared gate@8 and written to lct_db): exactly the
`bell_schedules` rows (method='council_extraction'). Per-school facts come from the FROZEN approval
receipt Stage 9 wrote from: `bell_schedules.raw_import.approval_id` -> `stage8_approval.receipt_json`
-> `bands[band].schools[*].gross` (the effective per-school gross, human overrides applied, that
`district_bands_from_facts` aggregated). The row's `CA.fingerprint(receipt)` must equal
`raw_import.facts_fingerprint` (the stored approval-row column is an older-vintage hash for some districts).
Schools carrying an `excluded` marker (gate@8 band exclusions) are dropped, as `district_bands_from_facts` did. The old curated 27-district GT files are NOT used.

Check-map:
  C1  reference set: districts, bands, schools; distribution of n (schools behind each band value);
      recompute the band value from the receipt facts with `aggregate_band` and compare with
      `bell_schedules.instructional_minutes`, with the receipt's own `gross_minutes`, and with a
      `plan_writes(receipt)` dry mapping; fingerprint / latest-approval consistency. STOPS if the
      reproduction fails for more than 10% of units.
  C2  homogeneity: all-equal share; within +/-5/10/15; (max-min) distribution; strict-majority mode.
  C3  fixed-k subsampling (k=1,2,3,5) without replacement, uniform random (exact enumeration when
      C(n,k)<=5000 else 5000 seeded draws) and enrollment-ordered (k largest, deterministic; needs
      every school in the band joined to CCD enrollment): P(exact), P(within 5/10/15) — equal-weighted
      over bands, and weighted by the band's CCD enrollment; overall, by band, by n.
  C4  sequential stopping ("stop when m schools agree", m=2,3; exact and within +/-5), random order
      (enumerated permutations when n!<=2000 else 2000 seeded shuffles) and largest-enrollment-first:
      expected schools consumed, P(value at stop == written / within 5/10/15), share exhausted.
  C5  cost of error: for outcomes where the sampled value != written value, |diff| minutes and as a
      % of the written value (median / p90 / max), probability-weighted, each band weighing equally.
  C6  caveats (printed).

Every check prints an explicit `NOTHING MEASURED` verdict on an empty sweep.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-02-school-sampling-rule-measure.py
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import random
import statistics as st
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA
from infrastructure.acquisition.stage9_incorporate import mapping as MAP
from infrastructure.database.connection import session_scope

NOTHING = "NOTHING MEASURED"
KS = (1, 2, 3, 5)
MS = (2, 3)
TOLS = (0, 5, 10, 15)
ENUM_MAX, MC_DRAWS, PERM_MAX = 5000, 5000, 2000
REPRO_STOP_SHARE = 0.10
BANDS = AGG.BANDS


# ----------------------------- small, non-production helpers -----------------------------
def seed_of(*parts) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


def bval(grosses):
    """The PRODUCTION band value of a school set."""
    return AGG.aggregate_band(list(grosses))[0]


def pquant(items, q):
    """Weighted quantile of [(value, weight)]."""
    items = sorted(items)
    tot = sum(w for _, w in items)
    if not items or tot <= 0:
        return None
    c = 0.0
    for v, w in items:
        c += w
        if c >= q * tot - 1e-12:
            return v
    return items[-1][0]


def ptol(dist, written, tol):
    return sum(p for v, p in dist.items() if v is not None and abs(v - written) <= tol)


def wmean(pairs):
    """pairs [(value, weight)] -> weighted mean or None."""
    tot = sum(w for _, w in pairs)
    return sum(v * w for v, w in pairs) / tot if tot > 0 else None


def fmt(x, nd=3):
    return "n/a" if x is None else f"{x:.{nd}f}"


def nbucket(n):
    return "1" if n == 1 else "2" if n == 2 else "3" if n == 3 else "4-5" if n <= 5 else "6-8" if n <= 8 else "9+"


NB = ("1", "2", "3", "4-5", "6-8", "9+")


# ----------------------------- load the reference set -----------------------------
def load():
    with session_scope() as s:
        rows = s.execute(text(
            "select district_id, grade_level, instructional_minutes, method, raw_import "
            "from bell_schedules order by district_id, grade_level")).fetchall()
    units, issues = [], Counter()
    eng = gdb.get_engine()
    with eng.connect() as c:
        for did, band, minutes, method, raw in rows:
            raw = raw if isinstance(raw, dict) else json.loads(raw)
            if method != "council_extraction":
                issues["non_council_row"] += 1
                continue
            aid, fp = raw.get("approval_id"), raw.get("facts_fingerprint")
            r = c.execute(text("select approval_id, disposition, facts_fingerprint, receipt_json "
                               "from stage8_approval where approval_id=:a"), {"a": aid}).fetchone()
            if r is None:
                issues["approval_missing"] += 1
                continue
            latest = c.execute(text("select approval_id from stage8_approval where district_id=:d "
                                    "and disposition='approved' order by approval_id desc limit 1"),
                               {"d": did}).scalar()
            rec = json.loads(r[3]) if isinstance(r[3], str) else r[3]
            b = (rec.get("bands") or {}).get(band)
            if b is None:
                issues["band_not_in_receipt"] += 1
                continue
            sch = [x for x in (b.get("schools") or []) if x.get("gross") is not None and not x.get("excluded")]
            # roster slot -> CCD school id (filled slots only), keyed on the matched normalised name
            slot_id = {}
            for sl in (b.get("slots") or []):
                m = sl.get("match") or {}
                if m.get("norm_school_fact"):
                    slot_id[m["norm_school_fact"]] = sl["school_id"]
            nces_year = ((b.get("sampling") or {}).get("denominator") or {}).get("nces_year")
            units.append({
                "did": did, "band": band, "written": minutes, "approval_id": aid,
                "fp_ok": (CA.fingerprint(rec) == fp), "fp_row_ok": (r[2] == fp), "approved_ok": (r[1] == "approved"), "is_latest": (latest == aid),
                "receipt": rec, "rband": b, "nces_year": nces_year,
                "schools": [{"name": x["school"], "gross": x["gross"],
                             "sid": slot_id.get(x["school"]) or slot_id.get(CA._norm(x["school"]))}
                            for x in sch]})
    return units, issues


def attach_enrollment(units):
    """CCD enrollment (sum of memb_* columns) per matched school; None when unjoinable."""
    ids = sorted({sc["sid"] for u in units for sc in u["schools"] if sc["sid"]})
    enr = {}
    if ids:
        with session_scope() as s:
            for sid, yr, tot in s.execute(text(
                    "select ncessch, source_year, coalesce(memb_pk,0)+coalesce(memb_kg,0)+coalesce(memb_01,0)"
                    "+coalesce(memb_02,0)+coalesce(memb_03,0)+coalesce(memb_04,0)+coalesce(memb_05,0)"
                    "+coalesce(memb_06,0)+coalesce(memb_07,0)+coalesce(memb_08,0)+coalesce(memb_09,0)"
                    "+coalesce(memb_10,0)+coalesce(memb_11,0)+coalesce(memb_12,0)+coalesce(memb_13,0)"
                    "+coalesce(memb_ug,0) from ccd_school_staffing where ncessch = any(:ids)"),
                    {"ids": ids}).fetchall():
                enr[(sid, yr)] = int(tot)
    for u in units:
        yr = (u["nces_year"] or "2024_25").replace("_", "-")
        for sc in u["schools"]:
            sc["enr"] = enr.get((sc["sid"], yr)) if sc["sid"] else None
            if sc["enr"] == 0:
                sc["enr"] = None
        known = [sc["enr"] for sc in u["schools"] if sc["enr"]]
        u["enr_all_known"] = len(known) == len(u["schools"]) and len(known) > 0
        u["weight"] = sum(known) if known else None


# ----------------------------- distributions of the k-sample value -----------------------------
def dist_fixed_k(u, k, ordered=False):
    g = [sc["gross"] for sc in u["schools"]]
    n = len(g)
    if ordered:
        idx = sorted(range(n), key=lambda i: (-u["schools"][i]["enr"], u["schools"][i]["name"]))[:k]
        return {bval([g[i] for i in idx]): 1.0}
    cnt = Counter()
    if math.comb(n, k) <= ENUM_MAX:
        for comb in itertools.combinations(range(n), k):
            cnt[bval([g[i] for i in comb])] += 1
    else:
        rng = random.Random(seed_of(u["did"], u["band"], k))
        for _ in range(MC_DRAWS):
            cnt[bval([g[i] for i in rng.sample(range(n), k)])] += 1
    t = sum(cnt.values())
    return {v: c / t for v, c in cnt.items()}


def seq_stop(vals, m, tol):
    """Production-aggregated value at the first moment m schools agree (within tol); else exhausted."""
    seen = []
    for i, x in enumerate(vals):
        seen.append(x)
        grp = [y for y in seen if abs(y - x) <= tol]
        if len(grp) >= m:
            return bval(grp), i + 1, False
    return bval(vals), len(vals), True


def dist_seq(u, m, tol, ordered=False):
    g = [sc["gross"] for sc in u["schools"]]
    n = len(g)
    if ordered:
        order = sorted(range(n), key=lambda i: (-u["schools"][i]["enr"], u["schools"][i]["name"]))
        orders = [order]
    elif math.factorial(n) <= PERM_MAX:
        orders = list(itertools.permutations(range(n)))
    else:
        rng = random.Random(seed_of(u["did"], u["band"], "seq", m, tol))
        orders = []
        for _ in range(PERM_MAX):
            o = list(range(n))
            rng.shuffle(o)
            orders.append(o)
    cnt, used, exh = Counter(), 0, 0
    for o in orders:
        v, c, e = seq_stop([g[i] for i in o], m, tol)
        cnt[v] += 1
        used += c
        exh += e
    t = len(orders)
    return {v: c / t for v, c in cnt.items()}, used / t, exh / t


# ----------------------------- aggregation across units -----------------------------
def summarize(res, label):
    """res: list of (unit, dist). Print equal-weighted and enrollment-weighted P(match at each tol)."""
    if not res:
        print(f"    {label}: {NOTHING}")
        return None
    out = {}
    for t in TOLS:
        pu = [(ptol(d, u["written"], t), 1.0) for u, d in res]
        pw = [(ptol(d, u["written"], t), u["weight"]) for u, d in res if u["weight"]]
        out[t] = (wmean(pu), wmean(pw), len(pw))
    row = "  ".join(f"{('exact' if t == 0 else '+/-' + str(t)):>6}={fmt(out[t][0])}"
                    f"/{fmt(out[t][1])}" for t in TOLS)
    print(f"    {label:<24} units={len(res):<4} {row}")
    return out


def breakdowns(res, tag):
    print(f"   -- {tag}: by band (equal-weighted/enrollment-weighted)")
    for b in BANDS:
        summarize([(u, d) for u, d in res if u["band"] == b], b)
    print(f"   -- {tag}: by n (schools observed in the band)")
    for nb in NB:
        summarize([(u, d) for u, d in res if nbucket(len(u["schools"])) == nb], f"n={nb}")


# ----------------------------- checks -----------------------------
def c1(units, issues):
    print("\n== C1: reference set + reproduction of the written band value ==")
    if not units:
        print(f"  {NOTHING} — no council_extraction rows in bell_schedules joined to an approval receipt")
        return False
    ds = {u["did"] for u in units}
    ns = [len(u["schools"]) for u in units]
    print(f"  districts={len(ds)} band-rows(units)={len(units)} school-observations={sum(ns)} "
          f"(skipped/unjoinable: {dict(issues) or 'none'})")
    sn = sorted(ns)
    print(f"  n per band: min={sn[0]} median={st.median(sn)} p90={sn[int(0.9 * (len(sn) - 1))]} max={sn[-1]}  "
          f"n=1:{sum(x == 1 for x in ns)} n=2:{sum(x == 2 for x in ns)} n>=3:{sum(x >= 3 for x in ns)} "
          f"n>=6:{sum(x >= 6 for x in ns)}")
    print("  band counts: " + ", ".join(f"{b}={sum(u['band'] == b for u in units)}" for b in BANDS))
    print(f"  CA.fingerprint(frozen receipt)==bell_schedules raw_import.facts_fingerprint {sum(u['fp_ok'] for u in units)}/{len(units)}; "
          f"(stored stage8_approval.facts_fingerprint column equal: {sum(u['fp_row_ok'] for u in units)}/{len(units)} — "
          f"older-vintage fingerprint column, informational); "
          f"disposition approved {sum(u['approved_ok'] for u in units)}/{len(units)}; "
          f"is the district's latest approved row {sum(u['is_latest'] for u in units)}/{len(units)}")
    bad_db, bad_rc, bad_map = [], [], []
    mapped = {}
    for did in ds:
        u0 = next(u for u in units if u["did"] == did)
        try:
            for w in MAP.plan_writes(u0["receipt"]):
                if w.method == "council_extraction":
                    mapped[(did, w.grade_level)] = w.minutes
        except Exception as e:  # noqa: BLE001 — surfaced, not swallowed
            print(f"  plan_writes failed for {did}: {e!r}")
    for u in units:
        v, meth = AGG.aggregate_band([sc["gross"] for sc in u["schools"]])
        u["recomputed"], u["method"] = v, meth
        if v != u["written"]:
            bad_db.append(u)
        if v != u["rband"].get("gross_minutes"):
            bad_rc.append(u)
        if mapped.get((u["did"], u["band"])) != u["written"]:
            bad_map.append(u)
    print(f"  recomputed aggregate_band(receipt school grosses) vs bell_schedules.instructional_minutes: "
          f"mismatch {len(bad_db)}/{len(units)}")
    print(f"  ... vs the receipt's own gross_minutes: mismatch {len(bad_rc)}/{len(units)};  "
          f"plan_writes(receipt) vs bell_schedules: mismatch {len(bad_map)}/{len(units)}")
    for u in bad_db:
        print(f"    MISMATCH {u['did']} {u['band']}: written={u['written']} recomputed={u['recomputed']} "
              f"receipt={u['rband'].get('gross_minutes')} n={len(u['schools'])} "
              f"receipt n_schools-field={u['rband'].get('sampling', {}).get('n_sampled')}")
    print(f"  methods of the written values: {dict(Counter(u['method'] for u in units))}")
    share = len(bad_db) / len(units)
    if share > REPRO_STOP_SHARE:
        print(f"  STOP: reproduction failed for {share:.1%} of units (> {REPRO_STOP_SHARE:.0%}); the "
              f"reconstruction of per-school facts is not trustworthy — not proceeding.")
        return False
    return True


def c2(units):
    print("\n== C2: homogeneity of the schools within a band ==")
    if not units:
        print(f"  {NOTHING}")
        return
    N = len(units)
    multi = [u for u in units if len(u["schools"]) >= 2]
    print(f"  units={N}; multi-school bands (n>=2)={len(multi)} (n=1 bands are trivially homogeneous)")
    for label, pop in (("all units", units), ("n>=2 only", multi)):
        if not pop:
            print(f"   {label}: {NOTHING}")
            continue
        sp = [max(sc["gross"] for sc in u["schools"]) - min(sc["gross"] for sc in u["schools"]) for u in pop]
        print(f"   {label} (n={len(pop)}): every school equal {fmt(sum(x == 0 for x in sp) / len(sp))}")
        print("      all schools within +/-X of the MODE value (band value as written):")
        for t in (5, 10, 15):
            ok = sum(all(abs(sc["gross"] - u["written"]) <= t for sc in u["schools"]) for u in pop)
            print(f"        +/-{t}: {ok}/{len(pop)} = {fmt(ok / len(pop))}")
        print("      all schools within a total spread (max-min) of: " +
              "  ".join(f"<={t}: {fmt(sum(x <= t for x in sp) / len(sp))}" for t in (5, 10, 15, 30)))
        sps = sorted(sp)
        print(f"      (max-min) distribution: min={sps[0]} median={st.median(sps)} "
              f"p90={sps[int(0.9 * (len(sps) - 1))]} max={sps[-1]}")
        strict = sum(Counter(sc["gross"] for sc in u["schools"]).most_common(1)[0][1] * 2 > len(u["schools"])
                     for u in pop)
        print(f"      mode holds a strict majority of schools: {strict}/{len(pop)} = {fmt(strict / len(pop))}")


def c3(units):
    print("\n== C3: fixed-k subsampling (equal-weighted / enrollment-weighted P(match)) ==")
    enr_units = [u for u in units if u["enr_all_known"]]
    print(f"  enrollment join: {len(enr_units)}/{len(units)} bands have CCD enrollment for ALL their schools "
          f"(enrollment-ordered sampling + band weights need it); "
          f"{sum(1 for u in units if u['weight'])} bands have a (possibly partial) enrollment weight")
    if not units:
        print(f"  {NOTHING}")
        return {}
    store = {}
    for k in KS:
        pool = [u for u in units if len(u["schools"]) > k]
        print(f"\n  -- k={k} RANDOM: bands with n>k = {len(pool)} of {len(units)}")
        res = [(u, dist_fixed_k(u, k)) for u in pool]
        store[("rand", k)] = res
        summarize(res, f"k={k} random (all)")
        breakdowns(res, f"k={k} random")
        pool_e = [u for u in pool if u["enr_all_known"]]
        print(f"  -- k={k} ENROLLMENT-ORDERED (k largest): bands testable = {len(pool_e)}")
        rese = [(u, dist_fixed_k(u, k, ordered=True)) for u in pool_e]
        store[("enr", k)] = rese
        summarize(rese, f"k={k} largest (all)")
        summarize([(u, d) for u, d in res if u["enr_all_known"]], f"k={k} random, same bands")
        if rese:
            breakdowns(rese, f"k={k} largest")
    return store


def c4(units):
    print("\n== C4: sequential stopping 'stop when m schools agree' ==")
    if not units:
        print(f"  {NOTHING}")
        return {}
    store = {}
    pool_e = [u for u in units if u["enr_all_known"]]
    for order in ("random", "largest-first"):
        us = units if order == "random" else pool_e
        for m in MS:
            for tol in (0, 5):
                res, cons, exh = [], [], []
                for u in us:
                    d, c, e = dist_seq(u, m, tol, ordered=(order == "largest-first"))
                    res.append((u, d))
                    cons.append(c)
                    exh.append(e)
                store[(order, m, tol)] = (res, cons, exh)
                tag = f"{order}, m={m}, {'exact' if tol == 0 else 'within +/-5'}"
                print(f"\n  -- {tag}: bands={len(us)}  E[schools consumed]={fmt(st.mean(cons) if cons else None, 2)}"
                      f"  (median band: {fmt(st.median(cons) if cons else None, 2)}, "
                      f"mean n available={fmt(st.mean(len(u['schools']) for u in us) if us else None, 2)})  "
                      f"exhausted-without-agreement share={fmt(st.mean(exh) if exh else None)}")
                summarize(res, "value at stop vs written")
                if order == "random":
                    for b in BANDS:
                        sub = [(u, d) for u, d in res if u["band"] == b]
                        summarize(sub, f"  {b}")
                    for nb in NB:
                        sub = [(u, d) for u, d in res if nbucket(len(u["schools"])) == nb]
                        summarize(sub, f"  n={nb}")
    return store


def c5(c3s, c4s):
    print("\n== C5: what the error costs when the sampled value != written (prob-weighted, each band = 1) ==")
    if not c3s and not c4s:
        print(f"  {NOTHING}")
        return
    srcs = [(f"k={k} {kind}", c3s[(kind, k)]) for k in KS for kind in ("rand", "enr") if (kind, k) in c3s]
    srcs += [(f"stop {o} m={m} tol={t}", c4s[(o, m, t)][0]) for (o, m, t) in c4s]
    for name, res in srcs:
        absd, pctd, mass, tot = [], [], 0.0, 0.0
        for u, d in res:
            tot += 1
            for v, p in d.items():
                if v != u["written"]:
                    absd.append((abs(v - u["written"]), p))
                    pctd.append((100.0 * abs(v - u["written"]) / u["written"], p))
                    mass += p
        if not absd:
            print(f"  {name:<34} {NOTHING} (no differing outcomes; units={len(res)})")
            continue
        print(f"  {name:<34} P(differs)={mass / tot:.3f}  |diff| min: median={pquant(absd, .5)} "
              f"p90={pquant(absd, .9)} max={max(a for a, _ in absd)}   "
              f"% of written: median={pquant(pctd, .5):.2f} p90={pquant(pctd, .9):.2f} "
              f"max={max(a for a, _ in pctd):.2f}")


def verdict(c3s, c4s):
    print("\n== VERDICT (functions of the measured numbers above; bar: >=95% exact and >=95% within +/-5) ==")
    if not c3s and not c4s:
        print(f"  {NOTHING}")
        return
    for name, res in [(f"fixed k={k} {kind}", c3s[(kind, k)]) for k in KS for kind in ("rand", "enr")
                      if (kind, k) in c3s] + [(f"stop {o} m={m} tol={t}", c4s[(o, m, t)][0]) for (o, m, t) in c4s]:
        if not res:
            print(f"  {name:<34} {NOTHING}")
            continue
        ex = wmean([(ptol(d, u["written"], 0), 1.0) for u, d in res])
        w5 = wmean([(ptol(d, u["written"], 5), 1.0) for u, d in res])
        ok = ex >= 0.95 and w5 >= 0.95
        print(f"  {name:<34} units={len(res):<4} exact={ex:.3f} within5={w5:.3f}  -> "
              f"{'MEETS' if ok else 'does NOT meet'} the 95%/95% bar")


def c6():
    print("\n== C6: caveats ==")
    for t in (
        "The receipts hold only the schools the pipeline OBSERVED (<= ~12 per band); 'full'/'written' means "
        "all observed schools, not every school in the district. The written value is itself a sample mode.",
        "Bands with n <= k cannot test k (excluded from that k; counts printed). Bands with n=1 or 2 dominate "
        "if the corpus is small-district-heavy — read the by-n tables, not just the overall line.",
        "Every district here was discovered by the CURRENT discovery; districts it could not find (the hard "
        "long tail) may be less homogeneous. The reference set is also small (districts shown in C1) and was "
        "human-approved, which selects for bands that looked coherent.",
        "A k-sample is drawn from the observed schools, so it is also correlated with how discovery found "
        "them (e.g. one hub page listing many schools); true random school discovery would differ.",
        "Enrollment join uses the roster slot's matched CCD id (filled slots only) and CCD 2024-25 membership "
        "(sum of memb_*); unmatched schools have no enrollment, so enrollment-ordered sampling and the "
        "enrollment weights cover only bands where ALL schools joined (counts printed in C3).",
        "Monte-Carlo cells (C(n,k)>5000 draws / n!>2000 permutations) are seeded; they carry sampling noise "
        "of a few thousandths. The 'agree within +/-5' stop uses the production aggregate of the agreeing group.",
    ):
        print(f"  - {t}")


def main():
    units, issues = load()
    if not c1(units, issues):
        return
    attach_enrollment(units)
    c2(units)
    c3s = c3(units)
    c4s = c4(units)
    c5(c3s, c4s)
    verdict(c3s, c4s)
    c6()


if __name__ == "__main__":
    main()
