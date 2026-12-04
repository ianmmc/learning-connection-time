#!/usr/bin/env python3
"""What do the council's UNRESOLVED school groups cost at the district-band level?

The owner's acceptance measure is "how many districts end with every band they serve complete". Stage 7
leaves many (band, school) groups unresolved (`disagree`, `degenerate_school_name`, `band_disagreement`, ...).
This script asks whether those groups are what keeps bands / districts from completing, or whether the
missing evidence is elsewhere (schools never captured / never extracted).

READ-ONLY. Rerunnable. Deterministic (every ordering is sorted). No pipeline stage run, no DB write (SELECTs
only, every connection rolled back), no network, no paid call, no file written. Imports the LIVE production
functions rather than re-spelling them:

  * the district-band picture ... `closing_argument.load_closing_argument(conn, did, record_drift_event=False)`
                                  — the SAME assembly gate@8 and follow-up compose read (`_load_ca_cached`):
                                  production-only `school_fact` rows -> `aggregate.merge_fact_runs` (the
                                  LATEST state per (band, school) across runs: accepted beats unresolved,
                                  freshest unresolved diagnostic wins) -> `build_closing_argument` (overrides,
                                  exclusions, human-added facts, slot dispositions, live CCD band roster)
  * bands served ................ `negative_space.claimed_bands` = `school_sampling.real_bands_for_district`
                                  (Stage-1 `nces_by_level` + `schools_by_band` + the live band roster)
  * COMPLETE .................... REQ-149 `bands[b].satisfied.satisfied` (`slot_spine.band_satisfied`: slot
                                  coverage >= 0.60 OR (n_sampled >= 3 AND plurality >= 0.60) OR a clean band
                                  fact) — the per-band "confident, stop pursuing" signal compose, the 8->1
                                  send-back and `requests.band_done` read. INCOMPLETE = the band has accepted
                                  facts (a `bands` entry; Stage 9 writes its council value) but is not
                                  satisfied. EMPTY = served but no accepted fact (Stage 9 writes it as
                                  `statutory_fallback`).
  * band value .................. `bands[b].gross_minutes` (`aggregate_band` exact mode inside the builder)
  * time parsing / plausibility . `aggregate._to_min`, `aggregate._normalize_ambiguous_end`, `aggregate.is_plausible`,
                                  `aggregate.TOL`, `aggregate.aggregate_band` (C6)
  * written set ................. LCT `bell_schedules` rows with method `council_extraction` (verified truth).

THE COUNTERFACTUAL (C3/C4), in this script only (production untouched): `aggregate.merge_fact_runs` is wrapped
for the duration of one `load_closing_argument` call; the wrapper calls the real merge and then PROMOTES every
merged unresolved group of the selected classes that carries a plausible (240-510 gross) voter (start, end)
to an accepted fact at that voter's times (first plausible voter in sorted model order; for a
`band_disagreement` row, one fact per band its voter keys `model [band]` name, unless that (band, school)
already holds an accepted fact; a group whose school C7 finds already accepted under another key is never
promoted). Everything downstream (slot projection, satisfied signal, mode) is the
production builder. It TRUSTS A SINGLE VOTER, so it is an UPPER BOUND on what resolving the groups can buy.

Check-map
  C1  band status today (complete / incomplete / empty) per served district-band; districts with ALL served
      bands complete (Wilson 95%); written vs not-yet-written districts reported separately.
  C2  for each incomplete / empty band: the unresolved groups it holds by class (`disagree` split into
      one-voter-only / two-voter / no parseable voter time; `degenerate_school_name`; `band_disagreement`;
      other); incomplete/empty bands with ZERO unresolved groups (nothing for the council to resolve).
  C3  counterfactual upper bound: bands that become complete and districts that become all-complete,
      per class promoted alone and all classes together.
  C4  value sensitivity: bands complete today — does their value move (exact / <=5 / <=15 / >15) when all
      unresolved groups are promoted, and does any LOSE completeness?
  C5  concentration: top 10 districts by unresolved groups, their band status, their share of all groups.
  C6  one-voter-only groups whose voter pair is within TOL (start AND end) of an accepted fact in the same
      district-band, and those whose gross added alone leaves the band's `aggregate_band` value unchanged.
  C7  merged unresolved groups whose school is ALREADY accepted in the same band under another stored key
      (both keys through `school_match.resolve_school_identity` over the live roster) — stale-key leftovers of
      `merge_fact_runs` deduping on `norm_school` only. These are never promoted in C3/C4 (no double count).
  VERDICT: a function of the measured counts; NOTHING MEASURED on an empty population.

Usage:  PYTHONPATH=. python3 docs/technical-notes/production-quality-control-research/2026-12-04-unresolved-group-band-cost-measure.py
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
import re
from collections import Counter, defaultdict

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import school_sampling as SS
from infrastructure.acquisition.common.school_match import resolve_school_identity
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA
from infrastructure.database import connection as LCTDB

NOTHING = "NOTHING MEASURED"
TOL = AGG.TOL
HERE = pathlib.Path(__file__).resolve()
CLASSES = ("disagree:one_voter", "disagree:two_voter", "disagree:no_voter_time",
           "degenerate_school_name", "band_disagreement", "other")
PROMOTABLE = ("disagree:one_voter", "disagree:two_voter", "degenerate_school_name", "band_disagreement", "other")
STATUSES = ("complete", "incomplete", "empty")
_BAND_KEY = re.compile(r"^(.*) \[(%s)\]$" % "|".join(AGG.BANDS))


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.with_name(fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


J23 = _import("judge_two_of_three_measure", "2026-12-03-judge-two-of-three-measure.py")
wilson, pct, vpair = J23.wilson, J23.pct, J23.vpair


# ----------------------------- unresolved groups -----------------------------
def voter_pairs(u):
    """[(model, band_or_None, (s, e) or None)] from the merged unresolved row's detail_json, sorted."""
    d = json.loads(u.get("detail_json") or "{}") or {}
    starts, ends = d.get("starts") or {}, d.get("ends") or {}
    out = []
    for k in sorted(starts):
        m = _BAND_KEY.match(k)
        model, band = (m.group(1), m.group(2)) if m else (k, None)
        out.append((model, band, vpair(starts.get(k), ends.get(k))))
    return out


def classify(u):
    meth = u.get("method") or "disagree"
    if meth == "disagree":
        n = len({m for m, _, p in voter_pairs(u) if p is not None})
        return "disagree:no_voter_time" if n == 0 else ("disagree:one_voter" if n == 1 else "disagree:two_voter")
    if meth in ("degenerate_school_name", "band_disagreement"):
        return meth
    return "other"


def plausible(p):
    return p is not None and AGG.is_plausible(p[1] - p[0])


def group_bands(u):
    """Bands a group belongs to: a band_disagreement row's voter keys name its claimed bands."""
    bs = {b for _, b, _ in voter_pairs(u) if b} if u.get("method") == "band_disagreement" else set()
    return sorted(bs) or [u["band"]]


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def promotions(u):
    """[(band, model, (s, e))] — the accepted fact(s) the counterfactual mints from this group."""
    vp = voter_pairs(u)
    out = []
    for b in group_bands(u):
        cands = [(m, p) for m, vb, p in vp if plausible(p) and (vb is None or vb == b)]
        if cands:
            out.append((b, cands[0][0], cands[0][1]))
    return out


# ----------------------------- the production assembly -----------------------------
@contextlib.contextmanager
def merge_hook(promote, capture, skip=frozenset()):
    """Wrap `merge_fact_runs` for ONE load_closing_argument call: record the real merged output in
    `capture`, then promote unresolved groups whose class is in `promote` (empty -> pure pass-through).
    `skip`: fact_ids never promoted (their school is already accepted under another key — C7)."""
    real = AGG.merge_fact_runs

    def wrapped(facts, *, with_superseded=False):
        out = real(facts, with_superseded=with_superseded)
        acc, un = list(out[0]), list(out[1])
        capture["accepted"], capture["unresolved"] = list(acc), list(un)
        if promote:
            have = {(f["band"], CA._norm(f["school"])) for f in acc}
            keep_un, added = [], []
            for u in un:
                minted = []
                if classify(u) in promote and u["fact_id"] not in skip:
                    for b, model, (s, e) in promotions(u):
                        if (b, CA._norm(u["school"])) in have:
                            continue
                        have.add((b, CA._norm(u["school"])))
                        minted.append({**u, "band": b, "status": "accepted",
                                       "method": "counterfactual_single_voter",
                                       "start_time": hhmm(s), "end_time": hhmm(e), "gross_minutes": e - s,
                                       "models_json": json.dumps([model]), "detail_json": None})
                if minted:
                    added.extend(minted)
                else:
                    keep_un.append(u)
            capture["promoted"] = added
            acc = sorted(acc + added, key=lambda f: (f["band"], f["school"]))
            un = keep_un
        return (acc, un) + tuple(out[2:])

    AGG.merge_fact_runs = wrapped
    try:
        yield
    finally:
        AGG.merge_fact_runs = real


_ROSTERS = {}


@contextlib.contextmanager
def roster_cache():
    """The live CCD band roster is a pure function of the district id; read it once per district."""
    real = SS.band_rosters_for_district

    def cached(did, *a, **kw):
        if (did, a, tuple(sorted(kw.items()))) not in _ROSTERS:
            try:
                _ROSTERS[(did, a, tuple(sorted(kw.items())))] = ("ok", real(did, *a, **kw))
            except Exception as exc:  # noqa: BLE001 — replayed exactly as raised
                _ROSTERS[(did, a, tuple(sorted(kw.items())))] = ("err", exc)
        kind, v = _ROSTERS[(did, a, tuple(sorted(kw.items())))]
        if kind == "err":
            raise v
        return v

    SS.band_rosters_for_district = cached
    try:
        yield
    finally:
        SS.band_rosters_for_district = real


def already_accepted(did, acc, unres):
    """fact_ids of merged unresolved groups whose school is ALREADY accepted in the same band under another
    stored key: both keys resolved through the production grouping resolver
    (`school_match.resolve_school_identity` over the live roster of `consensus_context_for_district`).
    `merge_fact_runs` dedups on `norm_school` only, so a run whose rows predate roster resolution (#693)
    leaves its unresolved row beside a later run's accepted fact for the same school."""
    with contextlib.redirect_stdout(io.StringIO()):
        rr = S7R.consensus_context_for_district(did, {}).get("roster_recs") or {}

    def key(b, name):
        return resolve_school_identity(name, b, rr)[0] if rr else CA._norm(name)
    akeys = {(f["band"], key(f["band"], f["school"])) for f in acc}
    return frozenset(u["fact_id"] for u in unres
                     if any((b, key(b, u["school"])) in akeys for b in group_bands(u)))


def assemble(conn, did, promote=(), skip=frozenset()):
    cap = {}
    with merge_hook(set(promote), cap, skip), contextlib.redirect_stdout(io.StringIO()):
        ca = CA.load_closing_argument(conn, did, record_drift_event=False)
    conn.rollback()
    return ca, cap


def band_status(ca):
    ns = ca.get("negative_space") or {}
    bands = ca.get("bands") or {}
    out = {}
    for b in sorted(ns.get("claimed_bands") or []):
        if b not in bands:
            out[b] = "empty"
        else:
            out[b] = "complete" if ((bands[b].get("satisfied") or {}).get("satisfied")) else "incomplete"
    return out


def band_value(ca, b):
    return ((ca.get("bands") or {}).get(b) or {}).get("gross_minutes")


def all_complete(st):
    return bool(st) and all(v == "complete" for v in st.values())


# ----------------------------- load -----------------------------
def load():
    with gdb.get_engine().connect() as c:
        dids = [r[0] for r in c.execute(text(
            "select distinct f.district_id from school_fact f join extraction e on e.extraction_id = f.extraction_id "
            "where e.run_kind = 'production' order by 1")).all()]
        no_fact = [r[0] for r in c.execute(text(
            "select distinct district_id from extraction where run_kind = 'production' and district_id is not null "
            "and district_id not in (select f.district_id from school_fact f join extraction e "
            "on e.extraction_id = f.extraction_id where e.run_kind = 'production') order by 1")).all()]
        c.rollback()
    with LCTDB.get_engine().connect() as c:
        wrows = {(r[0], r[1]): r[2] for r in c.execute(text(
            "select district_id, grade_level, instructional_minutes from bell_schedules "
            "where method = 'council_extraction' order by 1, 2")).all()}
        written = {d for d, _ in wrows}
        c.rollback()
    D = {}
    variants = [("base", ())] + [(k, (k,)) for k in PROMOTABLE] + [("ALL", PROMOTABLE)]
    with roster_cache(), gdb.get_engine().connect() as c:
        for did in sorted(set(dids) | set(no_fact)):
            row = {"did": did, "written": did in written, "v": {}}
            ca, cap = assemble(c, did)
            row["v"]["base"] = {"ca": ca, "cap": cap, "st": band_status(ca)}
            row["unres"] = cap.get("unresolved") or []
            row["acc"] = cap.get("accepted") or []
            row["dup"] = already_accepted(did, row["acc"], row["unres"])
            for name, prom in variants[1:]:
                ca, cap = assemble(c, did, prom, skip=row["dup"])
                row["v"][name] = {"ca": ca, "cap": cap, "st": band_status(ca)}
            D[did] = row
    for (did, b), m in wrows.items():
        if did in D:
            D[did].setdefault("wvals", {})[b] = m
    return D, written, no_fact


# ----------------------------- checks -----------------------------
def groups_in_band(row, b, with_dup=False):
    """The band's unresolved groups; by default WITHOUT those C7 finds already accepted under another key."""
    return [u for u in row["unres"] if b in group_bands(u) and (with_dup or u["fact_id"] not in row["dup"])]


def pops(D):
    return (("written", [r for _, r in sorted(D.items()) if r["written"]]),
            ("not_written", [r for _, r in sorted(D.items()) if not r["written"]]),
            ("all", [r for _, r in sorted(D.items())]))


def c1(D):
    print("== C1: band status today (REQ-149 satisfied = complete) ==")
    res = {}
    for name, rows in pops(D):
        if not rows:
            print(f"  [{name}] {NOTHING}")
            continue
        st = Counter(s for r in rows for s in r["v"]["base"]["st"].values())
        nb = sum(st.values())
        noclaim = [r["did"] for r in rows if not r["v"]["base"]["st"]]
        allc = sum(all_complete(r["v"]["base"]["st"]) for r in rows)
        res[name] = allc
        print(f"  [{name}] districts={len(rows)} (no served band: {len(noclaim)} {noclaim or ''}); served bands={nb}: "
              + ", ".join(f"{s}={st.get(s, 0)} ({pct(st.get(s, 0), nb)})" for s in STATUSES))
        bb = defaultdict(Counter)
        for r in rows:
            for b, s in r["v"]["base"]["st"].items():
                bb[b][s] += 1
        for b in AGG.BANDS:
            print(f"      {b:<11}" + "  ".join(f"{s}={bb[b].get(s, 0)}" for s in STATUSES))
        basis = Counter(((r["v"]["base"]["ca"]["bands"][b].get("satisfied") or {}).get("basis"))
                        for r in rows for b, s in r["v"]["base"]["st"].items() if s == "complete")
        print(f"      complete by REQ-149 basis: {dict(sorted(basis.items(), key=str))}")
        print(f"      districts with ALL served bands complete: {wilson(allc, len(rows))}")
        if name == "written":
            wu = [(r, b, m) for r in rows for b, m in sorted((r.get("wvals") or {}).items())]
            same = [(r, b, m) for r, b, m in wu if band_value(r["v"]["base"]["ca"], b) == m]
            print(f"      fidelity: written bell_schedules value == today's live band value for {len(same)}/{len(wu)} "
                  f"written bands" + ("" if len(same) == len(wu) else "; differing: " + ", ".join(
                      f"{r['did']} {b} {m}->{band_value(r['v']['base']['ca'], b)}" for r, b, m in wu
                      if band_value(r["v"]["base"]["ca"], b) != m)))
        extra = sum(1 for r in rows for b in (r["v"]["base"]["ca"].get("bands") or {}) if b not in r["v"]["base"]["st"])
        if extra:
            print(f"      bands holding facts but NOT served per the roster (not counted above): {extra}")
    return res


def c2(D):
    print("\n== C2: unresolved groups held by incomplete / empty bands ==")
    out = {}
    for name, rows in pops(D):
        fail = [(r, b, s) for r in rows for b, s in r["v"]["base"]["st"].items() if s != "complete"]
        if not fail:
            print(f"  [{name}] {NOTHING}: no incomplete/empty band")
            continue
        print(f"  [{name}] incomplete/empty bands = {len(fail)}")
        for s in ("incomplete", "empty"):
            fs = [(r, b) for r, b, ss in fail if ss == s]
            cls = Counter(classify(u) for r, b in fs for u in groups_in_band(r, b))
            zero = sum(1 for r, b in fs if not groups_in_band(r, b))
            ndup = sum(len(groups_in_band(r, b, True)) - len(groups_in_band(r, b)) for r, b in fs)
            print(f"    {s:<11} bands={len(fs):>4}; with ZERO unresolved groups={zero} ({pct(zero, len(fs))}); "
                  f"groups held={sum(cls.values())} (+{ndup} already accepted under another key, C7, excluded): "
                  + ", ".join(f"{k}={cls.get(k, 0)}" for k in CLASSES))
            nb = Counter(min(len(groups_in_band(r, b)), 10) for r, b in fs)
            print(f"      bands by #groups held (10 = 10+): {dict(sorted(nb.items()))}")
        out[name] = sum(1 for r, b, _ in fail if not groups_in_band(r, b))
    tot = Counter(classify(u) for r in D.values() for u in r["unres"])
    held = Counter(classify(u) for r in D.values() for u in r["unres"]
                   if any(r["v"]["base"]["st"].get(b) in ("incomplete", "empty") for b in group_bands(u)))
    print(f"  all merged unresolved groups (latest state per (band, school)) = {sum(tot.values())}: "
          + ", ".join(f"{k}={tot.get(k, 0)}" for k in CLASSES))
    print(f"    of which sit in an incomplete/empty served band = {sum(held.values())}; in a complete or unserved band = "
          f"{sum(tot.values()) - sum(held.values())}")
    tv = [u for r in D.values() for u in r["unres"] if classify(u) == "disagree:two_voter"]
    agree = [u for u in tv if all(abs(p[0] - q[0]) <= TOL and abs(p[1] - q[1]) <= TOL
                                  for _, _, p in voter_pairs(u) if p for _, _, q in voter_pairs(u) if q)]
    fams = Counter(len({AGG.family(m) for m, _, p in voter_pairs(u) if p}) for u in agree)
    print(f"    two-voter disagree groups whose voter pairs ALL agree within TOL: {len(agree)} of {len(tv)}; "
          f"by number of model families among those voters (`aggregate.family`): {dict(sorted(fams.items()))}")
    pl = Counter((classify(u), bool(promotions(u))) for r in D.values() for u in r["unres"])
    print("    groups carrying a plausible voter pair (promotable in C3): "
          + ", ".join(f"{k}={pl.get((k, True), 0)}/{pl.get((k, True), 0) + pl.get((k, False), 0)}" for k in CLASSES))
    return out


def c3(D):
    print("\n== C3: counterfactual UPPER BOUND — promote unresolved groups at a single plausible voter's time ==")
    res = {}
    for name, rows in pops(D):
        if not rows:
            print(f"  [{name}] {NOTHING}")
            continue
        base_allc = sum(all_complete(r["v"]["base"]["st"]) for r in rows)
        print(f"  [{name}] districts={len(rows)}; all-complete today={base_allc}")
        print(f"    {'promoted class':<24}{'facts':>6}{'inc->cmp':>9}{'emp->cmp':>9}{'emp->inc':>9}{'cmp->not':>9}"
              f"{'districts all-complete':>24}{'gain':>6}")
        for v in list(PROMOTABLE) + ["ALL"]:
            flips = Counter()
            nf = 0
            for r in rows:
                nf += len(r["v"][v]["cap"].get("promoted") or [])
                for b, s in r["v"]["base"]["st"].items():
                    t = r["v"][v]["st"].get(b)
                    if s != t:
                        flips[(s, t)] += 1
            allc = sum(all_complete(r["v"][v]["st"]) for r in rows)
            print(f"    {v:<24}{nf:>6}{flips[('incomplete', 'complete')]:>9}{flips[('empty', 'complete')]:>9}"
                  f"{flips[('empty', 'incomplete')]:>9}"
                  f"{sum(n for (s, t), n in flips.items() if s == 'complete'):>9}{allc:>24}{allc - base_allc:>6}")
            res[(name, v)] = (allc, allc - base_allc,
                              flips[("incomplete", "complete")] + flips[("empty", "complete")])
        newly = sorted(r["did"] for r in rows if all_complete(r["v"]["ALL"]["st"]) and not all_complete(r["v"]["base"]["st"]))
        lost = sorted(r["did"] for r in rows if all_complete(r["v"]["base"]["st"]) and not all_complete(r["v"]["ALL"]["st"]))
        print(f"    districts newly all-complete under ALL: {newly or 'none'}; no longer all-complete under ALL: "
              f"{lost or 'none'}")
        for r in (rows if name == "all" else []):
            for b, s in r["v"]["base"]["st"].items():
                t = r["v"]["ALL"]["st"].get(b)
                if s != t:
                    cls = Counter(classify(u) for u in groups_in_band(r, b))
                    sat = lambda v: (((r["v"][v]["ca"].get("bands") or {}).get(b) or {}).get("satisfied") or {}).get("basis")  # noqa: E731
                    smp = lambda v: ((((r["v"][v]["ca"].get("bands") or {}).get(b) or {}).get("sampling")) or {})  # noqa: E731
                    print(f"      {r['did']} {b:<11}{s}->{t} (basis {sat('base')}->{sat('ALL')}; n_sampled "
                          f"{smp('base').get('n_sampled')}->{smp('ALL').get('n_sampled')} of n_total "
                          f"{smp('ALL').get('n_total')}; plurality {smp('base').get('plurality_share')}->"
                          f"{smp('ALL').get('plurality_share')}); groups: {dict(sorted(cls.items()))}")
    return res


def c4(D):
    print("\n== C4: value sensitivity of bands ALREADY complete (ALL classes promoted) ==")
    for name, rows in pops(D):
        units = [(r, b) for r in rows for b, s in r["v"]["base"]["st"].items() if s == "complete"]
        if not units:
            print(f"  [{name}] {NOTHING}")
            continue
        touched = [(r, b) for r, b in units
                   if any(f["band"] == b for f in (r["v"]["ALL"]["cap"].get("promoted") or []))]
        d = Counter()
        lost = 0
        changed = []
        for r, b in units:
            a, z = band_value(r["v"]["base"]["ca"], b), band_value(r["v"]["ALL"]["ca"], b)
            if r["v"]["ALL"]["st"].get(b) != "complete":
                lost += 1
            if a is None or z is None:
                d["missing"] += 1
                continue
            dd = abs(z - a)
            d["exact" if dd == 0 else "<=5" if dd <= 5 else "<=15" if dd <= 15 else ">15"] += 1
            if dd:
                changed.append(f"{r['did']} {b} {a}->{z}")
        print(f"  [{name}] complete bands={len(units)}; gaining >=1 promoted fact={len(touched)}; value unchanged={d['exact']}, "
              f"|delta|<=5={d['<=5']}, 5<|delta|<=15={d['<=15']}, |delta|>15={d['>15']}, no value={d['missing']}; "
              f"would LOSE completeness={lost}")
        for s in changed:
            print(f"      changed: {s}")


def c5(D):
    print("\n== C5: concentration of unresolved groups ==")
    tot = sum(len(r["unres"]) for r in D.values())
    if not tot:
        print(f"  {NOTHING}")
        return None
    rows = sorted(D.values(), key=lambda r: (-len(r["unres"]), r["did"]))
    top = rows[:10]
    cum = 0
    print(f"  total merged unresolved groups={tot} across {sum(1 for r in D.values() if r['unres'])} of {len(D)} districts")
    print(f"  {'district':<9}{'wr':>3}{'groups':>7}{'C7dup':>6}{'cum%':>7}  {'classes':<70}band status (today -> ALL)")
    for r in top:
        cum += len(r["unres"])
        cls = Counter(classify(u) for u in r["unres"])
        cs = " ".join(f"{k.replace('disagree:', 'd:')}={cls[k]}" for k in CLASSES if cls.get(k))
        st = " ".join(f"{b[0]}:{s[:3]}->{r['v']['ALL']['st'].get(b, '?')[:3]}" for b, s in r["v"]["base"]["st"].items())
        print(f"  {r['did']:<9}{'Y' if r['written'] else 'n':>3}{len(r['unres']):>7}{len(r['dup']):>6}{100 * cum / tot:>6.1f}%  "
              f"{cs:<70}{st}")
    n5 = sum(len(r["unres"]) for r in rows[:5])
    print(f"  top-5 share={pct(n5, tot)}; top-10 share={pct(cum, tot)}")
    return cum / tot


def c6(D):
    print("\n== C6: one-voter-only groups that are 'unresolved but harmless' ==")
    out = {}
    for name, rows in pops(D):
        g = [(r, u) for r in rows for u in r["unres"] if classify(u) == "disagree:one_voter"]
        if not g:
            print(f"  [{name}] {NOTHING}")
            continue
        same, mode_same, plaus, inband = 0, 0, 0, 0
        for r, u in g:
            p = next(p for _, _, p in voter_pairs(u) if p is not None)
            accs = [vpair(f.get("start_time"), f.get("end_time")) for f in r["acc"] if f["band"] == u["band"]]
            accs = [a for a in accs if a]
            if accs:
                inband += 1
            if any(abs(a[0] - p[0]) <= TOL and abs(a[1] - p[1]) <= TOL for a in accs):
                same += 1
            if plausible(p):
                plaus += 1
                b = (r["v"]["base"]["ca"].get("bands") or {}).get(u["band"])
                if b:
                    sch = [x["gross"] for x in (b.get("schools") or []) if x.get("gross") is not None and not x.get("excluded")]
                    if AGG.aggregate_band(sch + [p[1] - p[0]])[0] == AGG.aggregate_band(sch)[0]:
                        mode_same += 1
        out[name] = (len(g), same, mode_same)
        print(f"  [{name}] one-voter-only groups={len(g)}; in a band that has accepted facts={inband}; voter pair within "
              f"+/-{TOL} (start AND end) of an accepted fact in the same district-band={same} ({pct(same, len(g))}); "
              f"plausible={plaus}; plausible AND band value unchanged when added alone (`aggregate_band`)={mode_same} "
              f"({pct(mode_same, len(g))})")
    return out


def c7(D):
    print("\n== C7: unresolved groups whose school is ALREADY accepted in the band under another key ==")
    out = {}
    for name, rows in pops(D):
        g = [(r, u) for r in rows for u in r["unres"]]
        if not g:
            print(f"  [{name}] {NOTHING}")
            continue
        dup = [(r, u) for r, u in g if u["fact_id"] in r["dup"]]
        cls = Counter(classify(u) for _, u in dup)
        fail = sum(1 for r, u in dup if any(r["v"]["base"]["st"].get(b) in ("incomplete", "empty") for b in group_bands(u)))
        old = Counter("older run than the accepted fact" if u["extraction_id"] < min(
            (f["extraction_id"] for f in r["acc"] if f["band"] == u["band"]), default=u["extraction_id"] + 1)
            else "same or later run" for r, u in dup)
        out[name] = len(dup)
        print(f"  [{name}] merged unresolved groups={len(g)}; school already accepted under another key={len(dup)} "
              f"({pct(len(dup), len(g))}): " + ", ".join(f"{k}={cls.get(k, 0)}" for k in CLASSES))
        print(f"      of which in an incomplete/empty band={fail}; vs the band's earliest accepted fact: {dict(sorted(old.items()))}; "
              f"districts={len({r['did'] for r, _ in dup})} (top: " + ", ".join(
                  f"{d}={n}" for d, n in sorted(Counter(r["did"] for r, _ in dup).items(), key=lambda kv: (-kv[1], kv[0]))[:5]) + ")")
    return out


def main():
    D, written, no_fact = load()
    print(f"production districts={len(D)} (with production extraction but no school_fact: {len(no_fact)} {no_fact or ''}); "
          f"written to lct_db (council_extraction)={len(written)}, of which in this population="
          f"{sum(r['written'] for r in D.values())}; TOL=+/-{TOL}; PLAUSIBLE={AGG.PLAUSIBLE}\n")
    if not D:
        print(NOTHING)
        return
    r1 = c1(D)
    c2(D)
    r3 = c3(D)
    c4(D)
    c5(D)
    c6(D)
    c7(D)
    print("\n== VERDICT ==")
    for name, rows in pops(D):
        if name == "all" or not rows:
            if not rows:
                print(f"  [{name}] {NOTHING}")
            if name != "all":
                continue
        fail_d = [r for r in rows if not all_complete(r["v"]["base"]["st"])]
        fix = sum(all_complete(r["v"]["ALL"]["st"]) for r in fail_d)
        involved = sum(1 for r in fail_d if not all_complete(r["v"]["ALL"]["st"]) and any(
            groups_in_band(r, b) for b, s in r["v"]["base"]["st"].items() if s != "complete"))
        evid = len(fail_d) - fix - involved
        fb = [(r, b) for r in rows for b, s in r["v"]["base"]["st"].items() if s != "complete"]
        fb_fix = sum(1 for r, b in fb if r["v"]["ALL"]["st"].get(b) == "complete")
        fb_inv = sum(1 for r, b in fb if r["v"]["ALL"]["st"].get(b) != "complete" and groups_in_band(r, b))
        print(f"  [{name}] districts={len(rows)}; all-complete today={r1.get(name)}; NOT all-complete={len(fail_d)}: "
              f"council-unblockable (all-complete if every unresolved group took a single voter's time, UPPER bound)={fix}; "
              f"council-involved but still incomplete={involved}; missing evidence only (no failing band holds an "
              f"unresolved group)={evid}")
        print(f"    failing bands={len(fb)}: flip to complete under the upper bound={fb_fix}; hold unresolved groups but "
              f"stay incomplete={fb_inv}; hold no unresolved group={len(fb) - fb_fix - fb_inv}")
        best = sorted(((r3[(name, v)][2], v) for v in PROMOTABLE if (name, v) in r3), reverse=True)
        if best:
            print("    band completions bought by class alone: " + ", ".join(f"{v}={n}" for n, v in best))


if __name__ == "__main__":
    main()
