#!/usr/bin/env python3
"""Stop-rule review load — if the human reviewed a district's Stage-5 records in the order the console
presents them, and review stopped as soon as m schools agree EXACTLY on gross minutes per band, how many
RECORDS would a human have to label, and would the band value match what was written?
(The sibling `2026-12-02-school-sampling-rule-measure.py` measured the same stop rule in SCHOOLS with
random order; this one replays it in RECORDS in production order.)

READ-ONLY. Rerunnable. Deterministic (every shuffle is seeded from sha256 of the unit key). No pipeline
stage runs, no DB writes, no network, no paid calls. Imports the LIVE production functions / constants:

  * the band aggregation ............ `aggregate.aggregate_band` (via the sibling's `bval`; EVERY value
                                      at stopping below is computed with it, over ALL schools contributed
                                      so far, not only the agreeing group)
  * the review ordering ............. `release.record_order()` = "tier, sort_score DESC, rec_key" (the ONE
                                      canonical order; the console's per-district list, gate@5, and
                                      Stage-6 dispatch all use it) -> tier A>B>C>D, then score desc.
                                      (The console's DISTRICT-LIST view puts `attention_score` first; that
                                      is a cross-district triage lane, not the within-district order, and is
                                      not used here.)
  * the canonical-record population . `release.CANONICAL_RECORD_WHERE` (non-dup, cluster rep or singleton)
  * the target-label set ............ `release.TARGET_LABELS` (positive = a labeled bell-schedule record)
  * the injected-GT marker .......... `benchmark.BENCHMARK_CAPTURE_SOURCE` + the `gt://` URL scheme
  * the REFERENCE SET ............... the sibling script's `load()` (imported via importlib, not re-spelled):
                                      exactly the `bell_schedules` council rows, per-school facts from the
                                      frozen approval receipt Stage 9 wrote from, `excluded` schools dropped.
                                      The old curated `gt_curation_*` files are NOT used.

RECORD -> SCHOOL LINK: each receipt school entry carries `rec_key` (and `fact_id`) — the record the
accepted fact was extracted from. A rec_key that is not itself a canonical record is resolved through
`duplicate_of` or the cluster's representative; anything else is reported UNRESOLVED (no inference).

Replay: a record "contributes" the receipt schools linked to it (a hub can contribute many schools, in
several bands, at once). After each record, per written band, stop when some gross value has >= m
schools among those contributed so far. A district is done when its LAST band stops.
  oracle     a band that never reaches agreement stops at its last contributing record (peeks ahead —
             a lower bound, NOT achievable)
  whole      a band that never reaches agreement forces review of the WHOLE list
  look-5/10  a band stops after N consecutive records that contribute nothing to it (counted from its
             last contribution; a band with no school yet stays open)

Check-map:
  C1  reference set + linkage quality; records per district; labels per district / labeled share; label
      positive rate by tier; who contributes (label / dispatched / tier). Restricts to fully-resolved
      districts (and says so) — STOPS if fewer than 10 districts are fully resolved.
  C2  baseline workload: records the human actually labeled (label.status != 'unlabeled').
  C3  replay workload: m in {2,3} x variants: records to review (total, per-district median/p90),
      saving vs C2 (count, %), share of bands resolved by agreement vs not.
  C4  accuracy of the value at stopping vs written (exact/+-5/+-10/+-15): overall, by band, by n schools
      in band (n=1,2,3,4-5,6-8,9+), and miss size. n>=3 buckets are the informative ones: a band with
      n<3 cannot reach agreement at m=3 and so is always read to the end (trivially correct).
  C5  where the saving comes from: district-size terciles; hub (a single record supplying >=3 schools
      of a band) vs no-hub districts.
  C6  ordering sensitivity: reverse production order; 500 seeded random orders (mean).
  C7  caveats (printed).
  VERDICT  functions of the measured numbers.

Usage:  python3 docs/technical-notes/production-quality-control-research/2026-12-02-stop-rule-review-load-measure.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import random
import statistics as st
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.stage5_filter import release as REL

NOTHING = "NOTHING MEASURED"
MS = (2, 3)
VARIANTS = (("oracle", None), ("whole", None), ("look", 5), ("look", 10))
TOLS = (0, 5, 10, 15)
N_SHUFFLES = 500
LINK_STOP_SHARE = 0.90
MIN_DISTRICTS = 10
NB = ("1", "2", "3", "4-5", "6-8", "9+")

_spec = importlib.util.spec_from_file_location(
    "school_sampling_rule_measure",
    pathlib.Path(__file__).resolve().with_name("2026-12-02-school-sampling-rule-measure.py"))
SM = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SM)

_BV = {}


def bval(grosses):
    k = tuple(sorted(grosses))
    if k not in _BV:
        _BV[k] = SM.bval(list(k))
    return _BV[k]


def vname(v):
    return v[0] if v[1] is None else f"{v[0]}-{v[1]}"


def seed_of(*parts):
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


def q(vals, p):
    s = sorted(vals)
    return s[int(p * (len(s) - 1))] if s else None


def pct(a, b):
    return "n/a" if not b else f"{100.0 * a / b:.1f}%"


def dstat(vals):
    if not vals:
        return NOTHING
    return f"min={min(vals)} median={st.median(vals):g} p90={q(vals, .9)} max={max(vals)}"


# ----------------------------- load -----------------------------
def load_records(c, did):
    rows = c.execute(text(
        f"""SELECT r.rec_key, r.url, r.tier, r.sort_score, r.duplicate_of, r.cluster_id, r.is_cluster_rep,
                   ({REL.CANONICAL_RECORD_WHERE}) AS canon, l.status, l.primary_label, c.source AS cap_source
            FROM record r LEFT JOIN label l ON l.rec_key = r.rec_key
            LEFT JOIN capture c ON c.district_id = r.district_id AND c.hash = r.hash
            WHERE r.district_id = :d ORDER BY {REL.record_order()}"""), {"d": did}).mappings().all()
    allr = [dict(r) for r in rows]
    for r in allr:
        r["gt"] = (r["cap_source"] == BM.BENCHMARK_CAPTURE_SOURCE) or (r["url"] or "").startswith("gt://")
    return allr


def build():
    units, issues = SM.load()
    if not units:
        return None, None, issues
    dids = sorted({u["did"] for u in units})
    D = {}
    with gdb.get_engine().connect() as c:
        for did in dids:
            allr = load_records(c, did)
            canon = [r for r in allr if r["canon"] and not r["gt"]]
            keys = {r["rec_key"] for r in canon}
            facts = {r[0] for r in c.execute(text("SELECT DISTINCT rec_key FROM school_fact WHERE district_id=:d"),
                                             {"d": did})}
            D[did] = {"all": {r["rec_key"]: r for r in allr}, "list": canon, "keys": keys, "facts": facts,
                      "bands": {}, "obs": []}
    link = Counter()
    for u in units:
        d = D[u["did"]]
        raw = [x for x in (u["rband"].get("schools") or []) if x.get("gross") is not None and not x.get("excluded")]
        assert len(raw) == len(u["schools"]), (u["did"], u["band"])
        ok = True
        contrib = defaultdict(list)
        for x in raw:
            rk = x.get("rec_key")
            how = None
            if not rk:
                how = "unresolved: receipt school has no rec_key"
            elif rk in d["keys"]:
                how = "direct (canonical record)"
                tgt = rk
            elif rk not in d["all"]:
                how = "unresolved: rec_key not in record table"
            else:
                r = d["all"][rk]
                if r["gt"]:
                    how = "unresolved: injected gt:// record"
                elif r["duplicate_of"] and r["duplicate_of"] in d["keys"]:
                    how, tgt = "via duplicate_of -> canonical", r["duplicate_of"]
                else:
                    rep = [k for k, rr in d["all"].items()
                           if rr["canon"] and not rr["gt"] and r["cluster_id"] and rr["cluster_id"] == r["cluster_id"]]
                    if rep:
                        how, tgt = "via cluster representative", rep[0]
                    else:
                        how = "unresolved: not canonical, no duplicate_of/cluster rep"
            link[how] += 1
            if how.startswith("unresolved"):
                ok = False
            else:
                contrib[tgt].append(x["gross"])
        u["linked"] = ok
        u["contrib"] = dict(contrib)
        d["bands"][u["band"]] = u
    return units, D, link


# ----------------------------- replay -----------------------------
def band_replay(contribs, L, m, variant, n):
    """contribs: [(pos, [grosses])] sorted by pos. Returns (value, stop_idx, met_by_agreement)."""
    cum, cnt, prev = [], Counter(), None
    for pos, gs in contribs:
        if variant == "look" and prev is not None and pos - prev - 1 >= n:
            return bval(cum), prev + n, False
        cum += gs
        cnt.update(gs)
        if max(cnt.values()) >= m:
            return bval(cum), pos, True
        prev = pos
    if variant == "oracle":
        idx = prev
    elif variant == "whole":
        idx = L - 1
    else:
        idx = min(prev + n, L - 1)
    return bval(cum), idx, False


def replay(D, dids, m, variant, n, orders):
    """-> (band_results, district_reviewed). orders: {did: [rec_key,...]}"""
    res, rev = [], {}
    for did in dids:
        order = orders[did]
        pos = {k: i for i, k in enumerate(order)}
        L = len(order)
        mx = -1
        for b, u in sorted(D[did]["bands"].items()):
            cs = sorted((pos[k], g) for k, g in u["contrib"].items())
            v, idx, met = band_replay(cs, L, m, variant, n)
            mx = max(mx, idx)
            res.append({"did": did, "band": b, "n": len(u["schools"]), "written": u["written"], "v": v,
                        "met": met, "idx": idx})
        rev[did] = mx + 1
    return res, rev


def acc(res, t):
    return sum(abs(r["v"] - r["written"]) <= t for r in res)


def accline(res):
    if not res:
        return NOTHING
    return "  ".join(f"{('exact' if t == 0 else '+-' + str(t))}={acc(res, t)}/{len(res)}={100.0 * acc(res, t) / len(res):.1f}%"
                     for t in TOLS)


def nb(n):
    return SM.nbucket(n)


def miss_line(res):
    ms = [abs(r["v"] - r["written"]) for r in res if r["v"] != r["written"]]
    return "no misses" if not ms else f"{len(ms)} misses |diff| min: median={st.median(ms):g} p90={q(ms, .9)} max={max(ms)}"


# ----------------------------- checks -----------------------------
def c1(units, D, link):
    print("\n== C1: reference set, linkage quality, records and labels ==")
    if not units:
        print(f"  {NOTHING}")
        return None
    nobs = sum(link.values())
    print(f"  bell_schedules council band-rows={len(units)} in {len(D)} districts; receipt school observations={nobs}")
    print("  record->school link (receipt school entry's own rec_key):")
    for k, v in sorted(link.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"    {k:<52} {v:>4}  {pct(v, nobs)}")
    res_n = sum(v for k, v in link.items() if not k.startswith("unresolved"))
    print(f"  RESOLVED observations: {res_n}/{nobs} = {pct(res_n, nobs)}")
    lb = sum(u["linked"] for u in units)
    print(f"  bands with ALL schools resolved: {lb}/{len(units)} = {pct(lb, len(units))}")
    inc = sorted(d for d in D if all(u["linked"] for u in D[d]["bands"].values()))
    print(f"  districts with ALL written bands fully resolved (replay population): {len(inc)}/{len(D)}")
    if res_n / nobs < LINK_STOP_SHARE:
        print(f"  *** LINKAGE BELOW {LINK_STOP_SHARE:.0%}: resolved share is {pct(res_n, nobs)}. Continuing ONLY on the "
              f"{len(inc)} fully-resolved districts ({sum(len(D[d]['bands']) for d in inc)} bands); every number below is on this reduced n. ***")
    if len(inc) < MIN_DISTRICTS:
        print(f"  STOP: only {len(inc)} fully-resolved districts (< {MIN_DISTRICTS}); {NOTHING} downstream.")
        return None
    if len(inc) < len(D):
        print(f"  excluded districts (unresolved link): {sorted(set(D) - set(inc))}")
    L = [len(D[d]["list"]) for d in inc]
    labeled = [sum(1 for r in D[d]["list"] if r["status"] not in (None, "unlabeled")) for d in inc]
    print(f"  records per district (canonical, non-gt; n={len(inc)}): {dstat(L)}  total={sum(L)}")
    print(f"  labeled records per district: {dstat(labeled)}  total={sum(labeled)}  share labeled={pct(sum(labeled), sum(L))}")
    print("  label positive rate by tier (positive = primary_label in release.TARGET_LABELS; labeled records only):")
    by = defaultdict(lambda: [0, 0, 0])
    for d in inc:
        for r in D[d]["list"]:
            t = by[r["tier"]]
            t[0] += 1
            if r["status"] not in (None, "unlabeled"):
                t[1] += 1
                t[2] += r["primary_label"] in REL.TARGET_LABELS
    for t in sorted(by):
        n, l, p = by[t]
        print(f"    tier {t}: records={n} labeled={l} ({pct(l, n)}) positive={p} ({pct(p, l)} of labeled)")
    print("  who contributes receipt schools (records with >=1 linked school):")
    cs = Counter()
    ncontrib = 0
    for d in inc:
        ck = {k for u in D[d]["bands"].values() for k in u["contrib"]}
        for r in D[d]["list"]:
            if r["rec_key"] in ck:
                ncontrib += 1
                lab = "unlabeled" if r["status"] in (None, "unlabeled") else (
                    "labeled-positive" if r["primary_label"] in REL.TARGET_LABELS else "labeled-negative")
                cs[(r["tier"], lab, "dispatched" if r["rec_key"] in D[d]["facts"] else "no-fact-row")] += 1
    print(f"    contributing records={ncontrib}")
    for k, v in sorted(cs.items()):
        print(f"      tier {k[0]} {k[1]:<17} {k[2]:<12} {v}")
    print(f"  position (0-based) of the FIRST contributing record per district: "
          f"{dstat([min(i for i, r in enumerate(D[d]['list']) if r['rec_key'] in {k for u in D[d]['bands'].values() for k in u['contrib']}) for d in inc])}")
    return inc


def c2(D, inc):
    print("\n== C2: baseline workload (records the human actually labeled; status != 'unlabeled') ==")
    lab = {d: sum(1 for r in D[d]["list"] if r["status"] not in (None, "unlabeled")) for d in inc}
    if not lab:
        print(f"  {NOTHING}")
        return lab
    print(f"  per district: {dstat(list(lab.values()))}; total={sum(lab.values())} over {len(lab)} districts")
    z = [d for d, v in lab.items() if v == 0]
    print(f"  districts with ZERO labeled records (stopping rule can only 'save' against 0): {len(z)} {z}")
    return lab


def print_row(res, rev, base, label):
    tot = sum(rev.values())
    b = sum(base[d] for d in rev)
    met = sum(r["met"] for r in res)
    pr = list(rev.values())
    print(f"    {label:<14} reviewed total={tot:<5} vs labeled={b}: saving={b - tot:+d} ({pct(b - tot, b)})  "
          f"per-district reviewed median={st.median(pr):g} p90={q(pr, .9)}  "
          f"bands by agreement {met}/{len(res)} ({pct(met, len(res))}), not-agreed {len(res) - met}")


def c3_c4(D, inc, base, orders):
    out = {}
    print("\n== C3: replay workload (production order) — records a human must review ==")
    print(f"  all records in these districts: {sum(len(orders[d]) for d in inc)};  C2 baseline labeled: {sum(base.values())}")
    for m in MS:
        print(f"\n  -- m={m} schools agree exactly --")
        for v in VARIANTS:
            res, rev = replay(D, inc, m, v[0], v[1], orders)
            out[(m, v)] = (res, rev)
            print_row(res, rev, base, vname(v))
    print("\n== C4: accuracy of the value at stopping vs the written band value (production order) ==")
    print("  NOTE: bands with n<3 can never reach agreement at m=3 and are read to the end, so the n>=3 buckets are the informative ones.")
    for m in MS:
        for v in VARIANTS:
            res, _ = out[(m, v)]
            print(f"\n  -- m={m} {vname(v)}: overall (bands={len(res)}) {accline(res)}")
            print(f"     misses: {miss_line(res)}")
            for b in SM.BANDS:
                sub = [r for r in res if r["band"] == b]
                if sub:
                    print(f"     band {b:<6} n={len(sub):<3} {accline(sub)}")
            for k in NB:
                sub = [r for r in res if nb(r["n"]) == k]
                print(f"     n={k:<4} bands={len(sub):<3} {accline(sub) if sub else NOTHING}")
    return out


def c5(D, inc, base, orders):
    print("\n== C5: where the saving comes from (production order, m=3) ==")
    sizes = sorted(inc, key=lambda d: (len(orders[d]), d))
    k = len(sizes)
    terc = {"small": sizes[:k // 3], "medium": sizes[k // 3:2 * k // 3], "large": sizes[2 * k // 3:]}
    hub = {d: any(max(len(g) for g in u["contrib"].values()) >= 3 for u in D[d]["bands"].values()) for d in inc}
    groups = [(f"{n} (records {min(len(orders[d]) for d in ds)}-{max(len(orders[d]) for d in ds)})", ds) for n, ds in terc.items()]
    groups += [("hub (a record supplied >=3 schools of a band)", [d for d in inc if hub[d]]),
               ("no hub", [d for d in inc if not hub[d]])]
    for name, ds in groups:
        if not ds:
            print(f"  {name}: {NOTHING}")
            continue
        print(f"  group {name}: districts={len(ds)} records={sum(len(orders[d]) for d in ds)} labeled={sum(base[d] for d in ds)}")
        for v in VARIANTS:
            res, rev = replay(D, ds, 3, v[0], v[1], orders)
            tot, b = sum(rev.values()), sum(base[d] for d in ds)
            r3 = [r for r in res if r["n"] >= 3]
            print(f"      {vname(v):<9} reviewed={tot:<5} saving={b - tot:+d} ({pct(b - tot, b)})  exact={acc(res, 0)}/{len(res)}  "
                  f"+-5={acc(res, 5)}/{len(res)}  | n>=3 bands exact={acc(r3, 0)}/{len(r3)}")


def c6(D, inc, base, out):
    print("\n== C6: ordering sensitivity ==")
    rev_orders = {d: [r["rec_key"] for r in reversed(D[d]["list"])] for d in inc}
    for m in MS:
        print(f"\n  -- m={m}")
        for v in VARIANTS:
            for name, od in (("production", None), ("reverse", rev_orders)):
                if od is None:
                    res, rv = out[(m, v)]
                else:
                    res, rv = replay(D, inc, m, v[0], v[1], od)
                tot, b = sum(rv.values()), sum(base[d] for d in inc)
                print(f"    {vname(v):<9} {name:<11} reviewed={tot:<5} saving={pct(b - tot, b):>7}  exact={pct(acc(res, 0), len(res))}  +-5={pct(acc(res, 5), len(res))}")
            tots, ex, w5, mets = [], [], [], []
            for s in range(N_SHUFFLES):
                od = {}
                for d in inc:
                    ks = [r["rec_key"] for r in D[d]["list"]]
                    random.Random(seed_of(d, "shuf", s)).shuffle(ks)
                    od[d] = ks
                res, rv = replay(D, inc, m, v[0], v[1], od)
                tots.append(sum(rv.values()))
                ex.append(acc(res, 0) / len(res))
                w5.append(acc(res, 5) / len(res))
                mets.append(sum(r["met"] for r in res) / len(res))
            b = sum(base[d] for d in inc)
            print(f"    {vname(v):<9} random x{N_SHUFFLES}  reviewed mean={st.mean(tots):.1f} (sd {st.pstdev(tots):.1f}) "
                  f"saving={100.0 * (b - st.mean(tots)) / b:.1f}%  exact mean={100 * st.mean(ex):.1f}%  +-5 mean={100 * st.mean(w5):.1f}%  by-agreement mean={100 * st.mean(mets):.1f}%")


def verdict(out, base, inc):
    print("\n== VERDICT (functions of the measured numbers; accuracy bar: >=95% exact AND >=95% within +-5) ==")
    if not out:
        print(f"  {NOTHING}")
        return
    b = sum(base[d] for d in inc)
    for m in MS:
        for v in VARIANTS:
            res, rev = out[(m, v)]
            tot = sum(rev.values())
            ex, w5 = acc(res, 0) / len(res), acc(res, 5) / len(res)
            sv = b - tot
            r3 = [r for r in res if r["n"] >= 3]
            ex3 = acc(r3, 0) / len(r3) if r3 else None
            acc_ok = ex >= .95 and w5 >= .95
            print(f"  m={m} {vname(v):<9} saving vs labeled={sv:+d} ({pct(sv, b)}); exact={ex:.3f} within5={w5:.3f}; "
                  f"n>=3 exact={'n/a' if ex3 is None else f'{ex3:.3f}'} -> "
                  f"{'saves' if sv > 0 else 'does NOT save'} review AND {'meets' if acc_ok else 'does NOT meet'} the accuracy bar")


def c7():
    print("\n== C7: caveats ==")
    for t in (
        "The replay credits a record only with schools that SURVIVED to the approved receipt. A record a human kept "
        "but whose facts were rejected/excluded counts as non-contributing, so it still costs a review slot here "
        "(real cost) but its failure to agree is invisible.",
        "The written value is itself a mode over the observed schools (not every school in the district); "
        "'matches written' means matches that mode, not that it is true.",
        "All districts are discovery successes that passed human gate@8 review; hard districts that never reached "
        "approval are absent, which biases both savings and accuracy upward.",
        "A real loop needs extraction results fed back into Stage 5 review; today's flow is one-way 5->6->7, so "
        "'stop reviewing' would require running Stage 6/7 on prefixes of the list, which is not how it runs.",
        "Baseline C2 counts records the human actually labeled (a subset of the list, chosen by the human); the "
        "replay counts a PREFIX of the production-ordered list (every record in it must be looked at). The unit "
        "is the same (records) but the populations differ; the saving can be negative per district.",
        "The value at stopping aggregates ALL schools contributed so far (a hub can add many at once), not just "
        "the m agreeing ones. 'oracle' peeks ahead to know a band is exhausted and is a bound, not a policy.",
    ):
        print(f"  - {t}")


def main():
    units, D, link = build()
    if units is None:
        print(f"== C1 ==\n  {NOTHING} (reference set empty: {dict(link)})")
        verdict(None, None, None)
        c7()
        return
    inc = c1(units, D, link)
    if not inc:
        verdict(None, None, None)
        c7()
        return
    base = c2(D, inc)
    orders = {d: [r["rec_key"] for r in D[d]["list"]] for d in inc}
    out = c3_c4(D, inc, base, orders)
    c5(D, inc, base, orders)
    c6(D, inc, base, out)
    verdict(out, base, inc)
    c7()


if __name__ == "__main__":
    main()
