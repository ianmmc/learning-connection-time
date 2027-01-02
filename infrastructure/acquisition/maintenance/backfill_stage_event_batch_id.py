"""#577: one-time backfill of `state_event.batch_id` on historical Stage 2/3/4 outcomes.

A NULL row is stamped only when exactly ONE batch could have produced it: the district is an included
member of exactly one approved batch when the event was written. Any other row stays NULL
and is listed as ambiguous. The receipt lists the stamps after commit.

Dry run by default; `--apply` is the only way to write.

Usage: ``python3 -m infrastructure.acquisition.maintenance.backfill_stage_event_batch_id [--apply]``
"""
import argparse
from collections import Counter
from pathlib import Path

from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import district_status as DS
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import timeutil as TU


def plan(session) -> tuple[list, list]:
    """(stamps, ambiguous): every NULL-batch Stage 2/3/4 outcome, each row with its `candidates`;
    a stamp also carries the `batch_id` it would get. Read-only."""
    # Only the current approval locks today's roster. For older approvals, queue_approve,
    # autoflow and queue_reopen identify the batch in the included district's gate@1 note.
    rows = session.execute(text(
        """SELECT e.event_id, e.district_id, e.stage, e.outcome, e.created_at,
                  (SELECT json_object_agg(b.batch_id, CASE
                     WHEN b.status = 'approved' AND b.approved_at <= e.created_at THEN bd.included
                     ELSE (SELECT g.event_type = 'approved' FROM state_event g
                            WHERE g.district_id = e.district_id AND g.checkpoint = 'gate@1'
                              AND g.event_type IN ('approved', 'reopened')
                              AND g.note IN ('gate@1 approved ' || b.batch_id,
                                             'gate@1 auto-approved (follow-up autoflow) ' || b.batch_id,
                                             'gate@1 reopened ' || b.batch_id)
                              AND (g.created_at, g.event_id) < (e.created_at, e.event_id)
                            ORDER BY g.created_at DESC, g.event_id DESC LIMIT 1)
                   END ORDER BY b.batch_id)
                   FROM batch_district bd JOIN batch b USING (batch_id)
                   WHERE bd.district_id = e.district_id AND b.status <> 'abandoned'
                     AND b.first_approved_at <= e.created_at) AS membership
             FROM state_event e
            WHERE e.stage IN (2, 3, 4) AND e.batch_id IS NULL
            ORDER BY e.event_id""")).mappings()
    stamps, ambiguous = [], []
    for row in rows:
        r = dict(row)
        membership = r.pop("membership") or {}
        r["candidates"] = [b for b, included in membership.items() if included]
        r["unknown"] = [b for b, included in membership.items() if included is None]
        if len(r["candidates"]) == 1 and not r["unknown"]:
            stamps.append({**r, "batch_id": r["candidates"][0]})
        else:
            ambiguous.append(r)
    return stamps, ambiguous


def apply(session, stamps: list, ambiguous: list, receipt: Path) -> None:
    """Stamp and commit before publishing the receipt. Roll back if a row is no longer NULL."""
    receipt.parent.mkdir(parents=True, exist_ok=True)
    for r in stamps:
        n = session.execute(text("UPDATE state_event SET batch_id = :b "
                                 "WHERE event_id = :e AND batch_id IS NULL"),
                            {"b": r["batch_id"], "e": r["event_id"]}).rowcount
        if n != 1:
            session.rollback()
            raise RuntimeError(f"event {r['event_id']} changed since it was planned; nothing stamped")
    session.commit()
    paths.atomic_write_json(receipt, {"issue": 577, "database": session.get_bind().engine.url.database,
                                      "created_at": TU.utcnow(),
                                      "stamped": stamps, "ambiguous": ambiguous})


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the plan, write nothing (default)")
    mode.add_argument("--apply", action="store_true", help="stamp the unambiguous rows")
    ap.add_argument("--receipt", type=Path, help="receipt path (default: under the status directory)")
    a = ap.parse_args(argv)
    with gdb.session_scope() as s:
        if not a.apply:
            s.execute(text("SET TRANSACTION READ ONLY"))
        stamps, ambiguous = plan(s)
        for r in stamps:
            print(f"  stamp     event {r['event_id']} {r['district_id']} stage {r['stage']} "
                  f"{r['outcome']} -> {r['batch_id']}")
        for r in ambiguous:
            print(f"  ambiguous event {r['event_id']} {r['district_id']} stage {r['stage']} "
                  f"{r['outcome']}: {', '.join(r['candidates']) or 'no confirmed batch'}"
                  + (f"; unknown: {', '.join(r['unknown'])}" if r["unknown"] else ""))
        for label, rows in (("stamp", stamps), ("leave NULL", ambiguous)):
            print(f"{label}: {len(rows)} {dict(sorted(Counter(r['stage'] for r in rows).items()))}")
        if not a.apply:
            print("DRY RUN: nothing written. Re-run with --apply to stamp.")
            return
        if not stamps:
            print("nothing to stamp")
            return
        receipt = a.receipt or paths.STATUS_DIR / f"stage_event_batch_id_backfill.{TU.fs_stamp()}.json"
        apply(s, stamps, ambiguous, receipt)
    print(f"APPLIED: {len(stamps)} stamped; receipt {receipt}")
    DS.export()   # the tracked JSON twin carries current_state.batch_id


if __name__ == "__main__":
    main()
