"""#1220 — what would change if `merge_fact_runs` deduplicated on ROSTER IDENTITY instead of `norm_school`?

Read-only. Rerunnable. Imports the live functions; writes nothing (every connection is rolled back).

#1220 found merged unresolved groups whose school is already accepted in the same band under another stored
name, and asked for the blast radius on stored approvals before any change. Two candidate fixes are replayed
here over every production district, each through the real `load_closing_argument`:

  V1  drop-only   : keep today's merge, then drop an unresolved group whose roster identity is already
                    accepted (the population #1220's check C7 counts, by C7's own rule: accepted in ANY
                    band one of the group's voters named, not only the stored band; with no roster the
                    identity falls back to the normalized name, so V1 can still drop a row there).
  V2  re-key      : group by (band, roster identity) wherever the name resolves on the live roster, by
                    `norm_school` otherwise, and let the PRODUCTION winner rule pick inside each group.
                    Unlike V1 this can also fold two ACCEPTED facts for one roster school into one.

Checks
  M1  unresolved groups removed, accepted facts folded, per variant
  M2  districts whose closing-argument fingerprint moves (the fingerprint is what an approval is signed on)
  M3  approvals that are current today and would read STALE (production `decision_status`; the decision
      row is read ONCE per district and reused for all three variants, so a decision recorded while the
      script runs cannot be mistaken for a variant's effect)
  M4  bands whose value (gross minutes) or completeness moves: completeness of the CLAIMED bands, plus
      the satisfied flag of every band the closing argument emits (a band outside the roster's claim
      can lose its sample too)
  M5  fingerprint basis: does `fingerprint()` read unresolved rows at all? (asserted on real output, not on
      the source text: V1 changes ONLY unresolved rows, so any V1 fingerprint move answers yes)

Identity is `school_match.resolve_school_identity` over the roster `consensus_context_for_district` returns,
the same resolver and roster the 2026-12-04 measure used for C7 (imported from it, not re-spelled).
A district with no roster keeps today's key in V2.

Outside the replay: V2 changes only the merge grouping. The year-conflict detector and the superseded-fact
linkage still group by `norm_school`, so their diagnostics for a folded fact are not what a real re-key
would show. Neither enters the fingerprint, a band value or completeness.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import pathlib
from collections import Counter

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common.school_match import resolve_school_identity
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.acquisition.stage8_aggregate import approval as AP
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

HERE = pathlib.Path(__file__).resolve()
NOTHING = "NOTHING MEASURED"


def _import(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE.with_name(fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


UG = _import("unresolved_group_band_cost_measure", "2026-12-04-unresolved-group-band-cost-measure.py")


def roster_recs(did):
    with contextlib.redirect_stdout(io.StringIO()):
        return S7R.consensus_context_for_district(did, {}).get("roster_recs") or {}


@contextlib.contextmanager
def merge_variant(variant, did, cap):
    """Swap `merge_fact_runs` for ONE load_closing_argument call. `cap` records the real output and the
    variant's, so the counts in M1 come from the same call the fingerprint is computed on."""
    real = AGG.merge_fact_runs
    real_norm = AGG._norm_school

    def base(facts, *, with_superseded=False):
        out = real(facts, with_superseded=with_superseded)
        cap["acc"], cap["un"] = list(out[0]), list(out[1])
        return out

    def drop_only(facts, *, with_superseded=False):
        out = real(facts, with_superseded=with_superseded)
        acc, un = list(out[0]), list(out[1])
        dup = UG.already_accepted(did, acc, un)
        cap["acc"], cap["un"] = acc, [u for u in un if u["fact_id"] not in dup]
        return (acc, cap["un"]) + tuple(out[2:])

    def rekey(facts, *, with_superseded=False):
        rr = roster_recs(did)
        if not rr:
            return base(facts, with_superseded=with_superseded)
        groups = {}
        for f in facts:
            ident = resolve_school_identity(f["school"], f["band"], rr)[0]
            groups.setdefault((f["band"], ident), []).append(f)
        acc, un, sup = [], [], []
        # One call per identity group with the group key forced constant: the winner inside a group is
        # then picked by the production rule itself (provenance, year, earliest accepted, latest
        # unresolved), never by a copy of it.
        AGG._norm_school = lambda s: ""
        try:
            for rows in groups.values():
                a, u, s = real(rows, with_superseded=True)
                acc += a
                un += u
                sup += s
        finally:
            AGG._norm_school = real_norm
        acc.sort(key=lambda f: (f["band"], f["school"]))
        un.sort(key=lambda f: (f["band"], f["school"]))
        sup.sort(key=lambda f: (f["band"], f["school"], f["extraction_id"]))
        cap["acc"], cap["un"] = acc, un
        return (acc, un, sup) if with_superseded else (acc, un)

    AGG.merge_fact_runs = {"base": base, "V1": drop_only, "V2": rekey}[variant]
    try:
        yield
    finally:
        AGG.merge_fact_runs = real
        AGG._norm_school = real_norm


def assemble(conn, did, variant):
    cap = {}
    with merge_variant(variant, did, cap), contextlib.redirect_stdout(io.StringIO()):
        ca = CA.load_closing_argument(conn, did, record_drift_event=False)
    conn.rollback()
    return ca, cap


@contextlib.contextmanager
def one_decision_read():
    """`decision_status` re-reads the newest decision on every call. Hold the first read for the district
    so all three variants are judged against the SAME decision; the comparison stays production's."""
    real = AP.latest_decision
    held = {}

    def cached(con, district_id, *, with_receipt=False):
        k = (district_id, with_receipt)
        if k not in held:
            held[k] = real(con, district_id, with_receipt=with_receipt)
        return dict(held[k]) if held[k] else None

    AP.latest_decision = cached
    try:
        yield
    finally:
        AP.latest_decision = real


def _row(ca, cap, st):
    return {"fp": CA.fingerprint(ca), "n_acc": len(cap.get("acc", [])), "n_un": len(cap.get("un", [])),
            "status": UG.band_status(ca), "sat": satisfied(ca),
            "vals": {b: UG.band_value(ca, b) for b in (ca.get("bands") or {})},
            "approved_current": st["is_approved"], "decided": st["decided"], "stale": st["is_stale"]}


def satisfied(ca):
    return {b: bool((v.get("satisfied") or {}).get("satisfied")) for b, v in (ca.get("bands") or {}).items()}


def main():
    with gdb.get_engine().connect() as c:
        dids = [r[0] for r in c.execute(text(
            "select distinct f.district_id from school_fact f join extraction e on e.extraction_id = f.extraction_id "
            "where e.run_kind = 'production' order by 1")).all()]
        c.rollback()
    if not dids:
        print(NOTHING)
        return
    rows = {}
    with UG.roster_cache(), gdb.get_engine().connect() as c:
        for did in dids:
            r = {}
            with one_decision_read():
                for v in ("base", "V1", "V2"):
                    ca, cap = assemble(c, did, v)
                    st = AP.decision_status(c, did, current_fingerprint=CA.fingerprint(ca))
                    c.rollback()
                    r[v] = _row(ca, cap, st)
            rows[did] = r

    n = len(rows)
    appr = [d for d, r in rows.items() if r["base"]["approved_current"]]
    print(f"production districts with facts={n}; approved and current today={len(appr)}; "
          f"decided={sum(r['base']['decided'] for r in rows.values())}; stale today={sum(r['base']['stale'] for r in rows.values())}")
    tot_un = sum(r["base"]["n_un"] for r in rows.values())
    tot_acc = sum(r["base"]["n_acc"] for r in rows.values())
    print(f"today: merged unresolved groups={tot_un}; merged accepted facts={tot_acc}")
    if not tot_un and not tot_acc:
        print(f"M1-M5: {NOTHING} (no merged row exists, so neither variant can differ)")
        return
    verdict = {}
    for v in ("V1", "V2"):
        d_un = sum(r["base"]["n_un"] - r[v]["n_un"] for r in rows.values())
        d_acc = sum(r["base"]["n_acc"] - r[v]["n_acc"] for r in rows.values())
        moved = sorted(d for d, r in rows.items() if r[v]["fp"] != r["base"]["fp"])
        newly_stale = sorted(d for d in appr if rows[d][v]["stale"])
        val = sorted((d, b, r["base"]["vals"].get(b), r[v]["vals"].get(b)) for d, r in rows.items()
                     for b in set(r["base"]["vals"]) | set(r[v]["vals"]) if r["base"]["vals"].get(b) != r[v]["vals"].get(b))
        stc = Counter((r["base"]["status"].get(b), r[v]["status"].get(b)) for r in rows.values()
                      for b in set(r["base"]["status"]) | set(r[v]["status"])
                      if r["base"]["status"].get(b) != r[v]["status"].get(b))
        sat = Counter((r["base"]["sat"].get(b), r[v]["sat"].get(b)) for r in rows.values()
                      for b in set(r["base"]["sat"]) | set(r[v]["sat"]) if r["base"]["sat"].get(b) != r[v]["sat"].get(b))
        touched = sorted(d for d, r in rows.items() if (r["base"]["n_un"], r["base"]["n_acc"]) != (r[v]["n_un"], r[v]["n_acc"]))
        print(f"\n== {v} ==")
        print(f"  M1 unresolved groups removed={d_un} of {tot_un}; accepted facts folded={d_acc} of {tot_acc}; "
              f"districts touched={len(touched)} (top: " + ", ".join(
                  f"{d}={rows[d]['base']['n_un'] - rows[d][v]['n_un']}+{rows[d]['base']['n_acc'] - rows[d][v]['n_acc']}"
                  for d in sorted(touched, key=lambda d: -(rows[d]['base']['n_un'] - rows[d][v]['n_un']))[:5]) + ")")
        print(f"  M2 districts whose fingerprint moves={len(moved)} of {n} {moved if moved else ''}")
        print(f"  M3 approvals current today that would read STALE=" + (
            f"{len(newly_stale)} of {len(appr)} {newly_stale if newly_stale else ''}" if appr
            else f"{NOTHING} (no approval is current today)"))
        print(f"  M4 bands whose value moves={len(val)} {val if val else ''}; claimed-band completeness moves="
              f"{dict(stc) if stc else 0}; satisfied flag moves over every emitted band={dict(sat) if sat else 0}")
        verdict[v] = (d_un, d_acc, len(moved), len(newly_stale) if appr else None, len(val), sum(stc.values()) + sum(sat.values()))
    v1 = verdict["V1"]
    print("\n== M5 ==")
    if v1[0] == 0:
        print(f"  {NOTHING}: V1 removed no unresolved group, so it cannot show whether the fingerprint reads them")
    else:
        print(f"  V1 removed {v1[0]} unresolved groups and moved {v1[2]} fingerprints: "
              + ("the fingerprint does NOT read unresolved rows" if v1[2] == 0 else "the fingerprint DOES move with unresolved rows"))
    print("\n== VERDICT ==")
    for v, (d_un, d_acc, moved, stale, val, stc) in verdict.items():
        if d_un == 0 and d_acc == 0:
            print(f"  {v}: {NOTHING} (the variant changed no merged row)")
        else:
            st_txt = NOTHING if stale is None else stale
            if moved == 0 and val == 0 and stc == 0:
                concl = "no fingerprint, band value or completeness moves" + (
                    "" if stale is None else "; no current approval is staled")
            else:
                concl = "MOVES the closing argument" + (
                    f" and stales {stale} current approval(s)" if stale else "")
            print(f"  {v}: removes {d_un} unresolved, folds {d_acc} accepted; fingerprints moved={moved}, approvals staled={st_txt}, "
                  f"band values moved={val}, completeness/satisfied moves={stc} -> {concl}")


if __name__ == "__main__":
    main()
