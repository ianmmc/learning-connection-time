"""#1431 read-only sweep. C1: multiple accepted names per (district, band, roster ID).
C2: how many such groups disagree on (start, end), even at equal durations?
Measure name-keyed winners BEFORE roster folding, not repeated runs or the fixed output.
Run with python from an editable checkout. No production findings recorded here.
"""
from itertools import groupby

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb, school_sampling as SS
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG, closing_argument as CA


def report(districts):
    measured = duplicates = disagreements = 0
    for did, facts, roster in districts:
        accepted, _ = AGG.merge_fact_runs(facts)
        groups = {}
        for f in accepted:
            band, sid, _ = AGG.fact_school_key(f, roster)
            if sid:
                groups.setdefault((band, sid), []).append(f)
        measured += len(groups)
        for (band, sid), rows in sorted(groups.items()):
            if len(rows) < 2:
                continue
            duplicates += 1
            differs = len({(r["start_time"], r["end_time"]) for r in rows}) > 1
            disagreements += differs
            print(did, band, sid, "DIFFER" if differs else "same",
                  "; ".join(f"{r['school']} {r['start_time']}-{r['end_time']}" for r in rows))
    if not measured:
        print("C1/C2: NOTHING MEASURED (no uniquely rostered accepted facts)")
    else:
        print(f"C1: {duplicates} of {measured} roster school-band pairs hold multiple accepted names")
        print(f"C2: {disagreements} of {duplicates} disagree on times")


def districts(con):
    rows = con.execute(text("""
        SELECT f.* FROM school_fact f JOIN extraction e ON e.extraction_id = f.extraction_id
        WHERE e.run_kind = 'production' ORDER BY f.district_id, f.extraction_id, f.fact_id
    """)).mappings()
    for did, group in groupby(rows, key=lambda r: r["district_id"]):
        facts = [dict(r) for r in group]
        CA.annotate_provenance(con, facts)
        yield did, facts, SS.roster_recs_of(CA.live_band_rosters(did))


if __name__ == "__main__":
    with gdb.get_engine().connect() as con:
        con.execute(text("SET TRANSACTION READ ONLY"))
        report(districts(con))
        con.rollback()
