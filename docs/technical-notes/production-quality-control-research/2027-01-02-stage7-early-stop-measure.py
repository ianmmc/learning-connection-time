"""#1442 — read-only Stage 7 replay. Run with python3 <this-file> from the checkout.

C1: For each production extraction and observed band, compare the first stable
rep under the original and revised rules, using today's Stage 7 parameters.
C2: Report whether each band was still stable at the recorded early exit.
Stability can be lost while waiting for another band. This is not a reconstruction
of historical targets, benchmark exemptions, or calls never made.

Stage 7 writes accepted facts in arrival order. Test only at whole (rec_key,
source_file) boundaries, not midway through a rep. Reps without accepted facts
cannot change stability; their positions are not stored, so identify the source,
not a guessed ordinal. A stable final rep alone need not imply any spend saved.
Findings: not run on production; see stdout for each sweep.
"""
import sys
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.process_governance import stage7_run as R7


def replay(rows, params, roster_for):
    for (did, eid), run in groupby(rows, itemgetter("district_id", "extraction_id")):
        roster = roster_for(did)
        facts = [dict(f) for f in run]  # slot projection expects dicts, not SQLAlchemy RowMapping
        for band in sorted({f["band"] for f in facts}):
            accepted = []
            old = new = None
            for rep, chunk in groupby(facts, itemgetter("rec_key", "source_file")):
                accepted.extend(f for f in chunk if f["band"] == band)
                if old is None and R7.sample_mode_stable(accepted, params):
                    old = rep
                stable = R7._bands_mode_stable(accepted, {band}, params, roster)
                if new is None and stable:
                    new = rep
            verdict = ("NEITHER" if not old and not new else
                       "SAME" if old == new else "CHANGED")
            at_exit = ("stable" if stable else "continue") if facts[0]["n_reps_skipped"] else "n/a"
            size = len(roster.get(band) or [])
            yield size, verdict, (f"{did} extraction={eid} {band} roster={size} "
                            f"old={old} new={new} {verdict} new_at_recorded_exit={at_exit}")


def report(rows, params, roster_for):
    count = changed = 0
    for size, verdict, line in replay(rows, params, roster_for):
        print(line)
        if not size:
            continue
        count += 1
        changed += verdict == "CHANGED"
    if not count:
        print("NOTHING MEASURED: no accepted production bands with a roster")
    else:
        print(f"Measured {count} extraction-bands; first stable point changed in {changed}")


def main():
    params = R7.load_mode_stability()
    if not {"window", "min_n", "min_share"} <= params.keys():
        raise RuntimeError("Stage 7 stability parameters unavailable")
    with gdb.get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        rows = conn.execute(text("""
            SELECT e.district_id, e.extraction_id, e.n_reps_skipped, f.band, f.school,
                   f.gross_minutes AS gross, f.rec_key, f.source_file, f.school_year, f.method,
                   f.applies_to, f.campus_names_json, f.start_time AS start, f.end_time AS "end"
              FROM extraction e JOIN school_fact f ON f.extraction_id = e.extraction_id
             WHERE e.run_kind = 'production' AND f.status = 'accepted'
             ORDER BY e.extraction_id, f.fact_id
        """)).mappings().all()
    report(rows, params, lambda did: R7.consensus_context_for_district(did, {})["roster_recs"])


if __name__ == "__main__":
    main()
