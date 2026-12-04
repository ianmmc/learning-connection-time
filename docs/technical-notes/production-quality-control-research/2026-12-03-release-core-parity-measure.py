"""#1123/#1133/#1150 — the gate@6 candidate SQL must count what `release.decide()` decides. Measure it.

RERUNNABLE, READ-ONLY. Imports the LIVE predicate (`release.HAS_SENDABLE_REP_WHERE`, evaluated by
Postgres with the same `:nonswap` bind the endpoint uses), the LIVE `release.best_send` /
`release.production_sendability`, and the LIVE endpoint function `server.handoff_candidates`.
Nothing is written.

    python3 docs/technical-notes/production-quality-control-research/2026-12-03-release-core-parity-measure.py

C1  the has-sendable-rep twin: over every canonical record, `HAS_SENDABLE_REP_WHERE` vs
    `bool(best_send(...))`. Every disagreement is listed. The known shape (#1150) is a record whose
    only sendable rep is a page slice — best_send reaches it through select_slice, which SQL cannot
    evaluate. A disagreement only moves a count when the record is unlabeled, not held out of window,
    and tier A; those are broken out as C1-decisive.
C2  the counts: per district, the endpoint's n_send / n_hold / n_production_sendable vs
    `production_sendability` (which runs `decide()`) over the same records via the real loader.

Verdict: PASS when C1-decisive and C2 are both zero; FAIL otherwise; NOTHING MEASURED when the sweep
found no canonical records (an empty DB must never read as a green zero).
"""
import sys

from sqlalchemy import text

from infrastructure.acquisition.common.db import session_scope
from infrastructure.acquisition.process_governance import server as SRV
from infrastructure.acquisition.stage5_filter import release as R


def main() -> int:
    with session_scope() as s:
        dids = [r[0] for r in s.execute(text("SELECT DISTINCT district_id FROM record ORDER BY 1"))]
        by_district = R.load_districts_records(s, dids)
        sql_has = {r[0]: r[1] for r in s.execute(text(
            f"SELECT r.rec_key, ({R.HAS_SENDABLE_REP_WHERE}) FROM record r WHERE {R.CANONICAL_RECORD_WHERE}"),
            {"nonswap": sorted(R.NON_SWAPPABLE_SOURCES)})}
    records = [rec for recs in by_district.values() for rec in recs]
    if not records:
        print("VERDICT: NOTHING MEASURED — no canonical records in the governance DB.")
        return 2

    c1, decisive = [], []
    for rec in records:
        py = bool(R.best_send(rec.get("reps") or [], rec.get("signals") or {}, rec.get("facets") or {}))
        if py != sql_has.get(rec["rec_key"]):
            c1.append(rec)
            if (not rec.get("label") and rec.get("tier") == "A"
                    and not R.human_held_out_of_window(rec.get("facets"))):
                decisive.append(rec)
    print(f"C1  canonical records: {len(records)}; HAS_SENDABLE_REP_WHERE vs best_send disagreements: "
          f"{len(c1)} (decisive: {len(decisive)})")
    for rec in c1:
        print(f"      {rec['rec_key']} tier={rec.get('tier')} label={rec.get('label')} "
              f"reps={[(x['source'], x['file_kind'], x['usable']) for x in rec.get('reps') or []]}")

    sql = {r["district_id"]: r for r in SRV.handoff_candidates()}
    keys = ("n_send", "n_hold", "n_production_sendable")
    c2 = []
    for did, recs in by_district.items():
        py = R.production_sendability(recs)
        got = tuple(sql[did][k] for k in keys)
        want = tuple(py[k] for k in keys)
        if got != want:
            c2.append((did, got, want))
    print(f"C2  districts: {len(by_district)}; candidate SQL vs production_sendability mismatches: {len(c2)}")
    for did, got, want in c2:
        print(f"      {did} sql{keys}={got} python={want}")

    ok = not decisive and not c2
    print(f"VERDICT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
