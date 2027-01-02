"""Stage 5 ZERO-YIELD escalation — the 5->1 back-edge (#164 PR 3b, governance §11d).

A district can come through discovery+capture+process and land at gate@5 with NOTHING dispatchable —
zero records worth sending to the paid council, no errors to retry, nothing to triage.

This is the APP layer (may import across stages). The composer:

  * PREDICATE (per included district of a ran batch): zero dispatchable Stage-5 records (no record
    whose release decision is `send` — and none `hold` either: a held maybe-target awaiting a human
    label blocks the zero-yield conclusion, spend-conservatively) AND no retryable capture failures
    (`not_attempted*`/`not_recovered*` route to the #116 retry instead) AND no fidelity-flagged
    captures (login_wall/soft_404 route to #518 triage instead).
  * SCOPE = DIAGNOSIS (#719): a district WITH a usable scoping domain (NCES or confirmed
    discovered) rediscovers DOMAIN-scoped with WIDENED vocabulary — its standard-vocabulary pass
    already yielded nothing, so the vocabulary, not the domain, is the live hypothesis. Geo is
    reserved for the Millard class (no usable domain — the job is to DISCOVER one); a geo batch
    blanks the scoping domain, so for a domain-having district it is a guaranteed #229 no-op.
  * LADDER (position DERIVED from ever-approved follow-up batch history, `batch_store.
    followup_rounds` — never a stored counter): domain-having — domain rounds < 3 -> domain +
    widened, >=3 -> exhausted; domain-less — 0 geo rounds -> geo + standard, 1 -> geo + WIDENED,
    >=2 -> exhausted. Exhausted -> manual flag, no compose (BSTORE.ladder_exhausted, the ONE
    predicate shared with the 7->1 composer).
  * OUTPUT: up to TWO scope-pure DRAFT follow-up batches at gate@1 (domain + geo, mirroring the
    7->1 scope split) — the escalation loops are individually gate@1'd (agreed design), so this
    NEVER auto-flows; Ian reviews each draft like any batch.

CLI-first per the ramp-up model; the console endpoint wraps the same function.
"""
from __future__ import annotations

from sqlalchemy import select, text

from infrastructure.acquisition.common import batch_types as BT
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import discovered_domain as DDOM
from infrastructure.acquisition.common import district_status as DS
from infrastructure.acquisition.process_governance.stage7_execute import _flag_escalation_exhausted
from infrastructure.acquisition.stage1_queue import batch_store as BSTORE
from infrastructure.acquisition.stage1_queue import queue_batch as Q1
from infrastructure.acquisition.stage1_queue.models import Batch, BatchDistrict
from infrastructure.acquisition.stage3_capture.headless import RETRYABLE_ERR_PREFIXES
from infrastructure.acquisition.stage5_filter import release as REL

# capture.fidelity_json holds the #518 flag list (login_wall/soft_404); "flagged" = a non-empty one.
_FIDELITY_FLAGGED_SQL = ("fidelity_json IS NOT NULL AND fidelity_json NOT IN ('', '[]', '{}', 'null')")
_ZERO_COMPOSER = "5->1 zero-yield"


def zero_yield_reason(session, district_id: str) -> str | None:
    """None iff the district IS zero-yield (eligible for the 5->1 geo escalation); else the
    human-readable disqualifier. Checked LIVE — never a stored verdict."""
    recs = REL.load_district_records(session, district_id)
    # #718: count what PRODUCTION can actually receive. A `gt://` curation artifact decides `send`
    # — for a BENCHMARK dispatch — and the Stage-9 wall guarantees it can never reach production, so
    # counting it as dispatchable made this composer refuse the very districts it exists for. Live
    # 2026-08-14: West Ada `1602100` and Lincoln `3172840` each held ONE record, `gt://`, and were
    # refused as "1 dispatchable/held record" — leaving them unreachable by the loop entirely (their
    # only route in is discovery, and the only door to discovery is this composer).
    sd = REL.production_sendability(recs)
    if sd["n_production_sendable"]:
        # #861: this message is about EVERY gt:// record the district holds, sent or held, so it
        # sums the two buckets explicitly. It used to read a single `n_benchmark_only` that silently
        # spanned both — right answer, misleading name. The sum is now visible at the call site.
        n_gt = sd["n_benchmark_only"] + sd["n_hold_gt"]
        return (f"{sd['n_production_sendable']} production-sendable/held Stage-5 record(s) — not "
                "zero-yield (a hold awaiting a label blocks escalation, spend-conservatively)"
                + (f"; {n_gt} further gt:// record(s) are benchmark-only and were "
                   "not counted" if n_gt else ""))
    # #575 review: one query with conditional aggregation instead of 3 sequential round trips —
    # priority order (retry > fidelity > security_block) is preserved in the Python checks below,
    # only the I/O is combined.
    retry_where = " OR ".join(f"err LIKE :p{i}" for i in range(len(RETRYABLE_ERR_PREFIXES)))
    params = {"d": district_id, **{f"p{i}": f"{p}%" for i, p in enumerate(RETRYABLE_ERR_PREFIXES)}}
    n_retry, n_fid, n_sec = session.execute(text(
        f"SELECT COUNT(*) FILTER (WHERE {retry_where}), "
        f"COUNT(*) FILTER (WHERE {_FIDELITY_FLAGGED_SQL}), "
        f"COUNT(*) FILTER (WHERE err LIKE 'security_block%') "
        f"FROM capture WHERE district_id = :d"), params).one()
    if n_retry:
        return f"{n_retry} retryable capture failure(s) — run the #116 capture retry first"
    if n_fid:
        return f"{n_fid} fidelity-flagged capture(s) (login_wall/soft_404) — triage those first (#518)"
    # #578: a security-blocked district must NOT geo-escalate — the domain was fine, the WAF said
    # no (Rule 3: one attempt, respected). Geo rediscovery would re-derive the same blocked hosts
    # and re-pressure them. Manual triage is the only honest next step.
    if n_sec:
        return (f"{n_sec} security-blocked capture(s) (WAF challenge, one-attempt rule) — "
                "manual triage, never automatic re-pressure (#578)")
    return None


def pending_districts(s):
    return set(s.scalars(text("""
        SELECT d.district_id FROM batch_district d JOIN batch b USING(batch_id)
        WHERE d.included AND (b.status='draft' OR
            (b.batch_type='follow-up' AND b.status='approved' AND 'queue' = (
                SELECT stage_name FROM state_event WHERE district_id=d.district_id AND batch_id=b.batch_id
                AND stage IS NOT NULL ORDER BY event_id DESC LIMIT 1)))
    """)))


def _candidates(s, did=None):  # Look through 5->1 queue events, including abandoned pre-tag drafts.
    return s.execute(text("""
        SELECT * FROM (
            SELECT DISTINCT ON (district_id) district_id, e.batch_id, stage_name, outcome
            FROM state_event e LEFT JOIN batch b USING(batch_id)
            WHERE stage IS NOT NULL AND (CAST(:did AS text) IS NULL OR district_id=:did)
              AND (stage<>1 OR COALESCE(b.meta_json->>'composed_by' = :composer,
                  b.batch_type='follow-up' AND b.status='abandoned') IS NOT TRUE)
            ORDER BY district_id, event_id DESC
        ) src WHERE stage_name='filter' AND outcome='ingested' ORDER BY district_id
    """), {"did": did, "composer": _ZERO_COMPOSER})


def zero_yield_queue(s):
    inputs = {}
    previews = (compose_zero_yield(r.batch_id, session=s, district_id=r.district_id,
                                   dry_run=True, queue_inputs=inputs) for r in _candidates(s))
    return [row for row in previews if "status" in row]


def can_enter_zero_yield(did):  # A failed pre-edit read must never abort the human label transaction.
    try:
        with gdb.session_scope() as s:
            return _candidates(s, did).first() is not None and zero_yield_reason(s, did) is not None
    except Exception as exc:
        print(f"[warn] 5->1 pre-check failed for {did}: {exc}")
        return False


def _survey(s, b: Batch, district_id=None) -> tuple[list, list]:
    """(eligible BatchDistrict rows, ineligible [{district_id, name, reason}]) for a ran batch."""
    dists = list(s.scalars(select(BatchDistrict).where(
        BatchDistrict.batch_id == b.batch_id, BatchDistrict.included.is_(True))))
    eligible, ineligible = [], []
    pending = pending_districts(s)
    for d in dists:
        if district_id is not None and d.district_id != district_id:
            continue
        reason = zero_yield_reason(s, d.district_id)
        if not reason and d.district_id in pending:
            ineligible.append(dict(district_id=d.district_id, name=d.name, reason="Already queued", pending=True))
            continue
        if reason:
            ineligible.append({"district_id": d.district_id, "name": d.name, "reason": reason})
        else:
            eligible.append(d)
    return eligible, ineligible


def compose_zero_yield(batch_id: str | None, *, actor: str = "ian", session=None, dry_run: bool = False,
                       district_id=None, queue_inputs=None) -> dict:
    """Evaluate the zero-yield predicate over `batch_id`'s included districts and compose the
    eligible ones into ONE geo-scoped DRAFT follow-up batch (gate@1; never auto-flowed), rung-set
    per district by the derived ladder. `session` = the inject-or-own idiom (an injected test
    session does DB work only; receipts/registry never escape a rollback)."""
    def _work(s, batch_id=batch_id) -> dict:
        if not dry_run:  # Both entry points serialize the survey through draft commit.
            s.execute(text("SELECT pg_advisory_xact_lock(917)"))
        if district_id is not None and queue_inputs is None:
            if not (row := _candidates(s, district_id).first()):
                return {"ok": False, "reason": "No longer at gate@5"}
            batch_id = row.batch_id
        b = s.get(Batch, batch_id)
        if b is None:
            return {"ok": False, "reason": f"no such batch {batch_id}"}
        if b.batch_type == "benchmark":
            return {"ok": False, "reason": f"{batch_id} is a benchmark batch (batch_00000) — "
                                           "walled off from escalation composes"}
        if b.first_approved_at is None:
            return {"ok": False, "reason": f"{batch_id} was never approved — it never ran "
                                           "discovery, so zero-yield is undefined for it"}
        eligible, ineligible = _survey(s, b, district_id)
        if district_id is not None and ineligible and ineligible[0].get("pending"):
            return {"district_id": district_id, "name": ineligible[0]["name"], "pending": True, "status": "Queued"}
        if not eligible:
            return {"ok": True, "batch_id": None, "batches": [], "n_districts": 0,
                    "ineligible": ineligible, "flagged": [], "skipped": [], "ladder": {}}

        year = b.nces_year or "2024_25"
        eligible_dids = [d.district_id for d in eligible]
        rounds = BSTORE.followup_rounds(s, eligible_dids)
        # #719: the scope DIAGNOSIS — dual-source, via the ONE shared resolution rule.
        dd = DDOM.all_confirmed(s)
        inputs = Q1.FollowupInputs(year)
        if queue_inputs is not None:
            inputs = queue_inputs.setdefault(year, inputs)
        domains = Q1.usable_scoping_domains(year, eligible_dids, dd, inputs=inputs)
        compose_rows = {"domain": [], "geo": []}
        widen_dids, flagged, ladder = set(), [], {}
        names = {d.district_id: d.name for d in eligible}   # #572: human-readable modal labels
        for d in eligible:
            rr = rounds[d.district_id]
            hd = bool(domains[d.district_id][0])
            # #575 review: exhaustion is the ONE shared predicate (BSTORE.ladder_exhausted) —
            # this composer must never disagree with the 7->1 scope-split composer about the same
            # district's ladder position.
            if BSTORE.ladder_exhausted(rr, has_domain=hd):
                flagged.append({"district_id": d.district_id, "name": d.name,
                                "reason": (f"5->1 ladder exhausted ({'domain' if hd else 'geo'} "
                                           f"ladder): {rr['domain']} domain + {rr['geo']} geo "
                                           "follow-up round(s) already approved — manually flagged")})
                ladder[d.district_id] = "manual_flag"
            elif hd:
                # #719: zero-yield WITH a usable domain = the standard vocabulary already failed
                # on-domain; re-search the SAME domain with widened vocabulary. Geo would blank
                # the scoping domain and #229-refuse everything.
                compose_rows["domain"].append(d)
                widen_dids.add(d.district_id)
                ladder[d.district_id] = "domain+widened"
            elif rr["geo"] == 0:
                compose_rows["geo"].append(d)
                ladder[d.district_id] = "geo+standard"
            else:
                compose_rows["geo"].append(d)
                widen_dids.add(d.district_id)
                ladder[d.district_id] = "geo+widened"
        if queue_inputs is not None:
            return {"district_id": district_id, "name": names[district_id], "pending": False,
                    "status": "Exhausted" if flagged else ""}
        if flagged and not dry_run:
            _flag_escalation_exhausted(s, [f["district_id"] for f in flagged], rounds)
        if not (compose_rows["domain"] or compose_rows["geo"]):
            return {"ok": True, "batch_id": None, "batches": [], "n_districts": 0,
                    "ineligible": ineligible, "flagged": flagged, "skipped": [],
                    "ladder": ladder, "names": names}

        # Up to TWO scope-pure batches (mirroring the 7->1 scope split): numbers reserved
        # consecutively, domain first.
        base_n = BSTORE.next_batch_number(s)
        composed, skipped, targets, batch_districts = [], [], {}, []
        for scope in ("domain", "geo"):
            rows_g = compose_rows[scope]
            if not rows_g:
                continue
            pre_targets = {d.district_id: list(d.lea_claimed_bands or []) for d in rows_g}
            bid = f"batch_{base_n + len(composed):05d}"
            doc, skipped_g = Q1.build_followup_batch(year, bid, pre_targets, scope=scope,
                                                     discovered_domains=dd, inputs=inputs,
                                                     force_widen_dids=(widen_dids & set(pre_targets)))
            skipped.extend(skipped_g)
            if not doc["districts"]:            # every district of this scope was un-buildable
                continue
            # #575 review: `targets` must reflect who actually SURVIVED build_followup_batch, not
            # the pre-build candidate set — a claimed band with no NCES school-level coverage gets
            # silently dropped into `skipped`, and the gate@1 dry-run preview must never show it
            # as composable.
            survived = {d["district_id"] for d in doc["districts"]}
            targets.update({did: bands for did, bands in pre_targets.items() if did in survived})
            composed.append({"batch_id": bid, "scope": scope, "doc": doc,
                             "n_districts": len(doc["districts"])})
            batch_districts.extend({"district_id": d["district_id"], "name": d.get("name", ""),
                                    "state": d.get("state", ""), "batch_id": bid}
                                   for d in doc["districts"])
        if not composed:
            return {"ok": True, "batch_id": None, "batches": [], "n_districts": 0,
                    "ineligible": ineligible, "flagged": flagged, "skipped": skipped,
                    "ladder": ladder, "names": names}
        n_districts = sum(c["n_districts"] for c in composed)
        batches_out = [{"batch_id": c["batch_id"], "scope": c["scope"],
                        "n_districts": c["n_districts"]} for c in composed]
        # `batch_id` stays the first composed batch — the console's post-compose focus target.
        common = {"ok": True, "batch_id": composed[0]["batch_id"], "batches": batches_out,
                  "n_districts": n_districts, "ladder": ladder, "names": names,
                  "ineligible": ineligible, "flagged": flagged, "skipped": skipped,
                  "targets": targets}
        if dry_run:
            return {**common, "dry_run": True}
        for c in composed:
            c["doc"]["composed_by"] = _ZERO_COMPOSER
            BSTORE.create_batch(s, c["doc"], batch_type=BT.FOLLOW_UP, actor=actor,
                                redo_attempted=BT.default_redo_attempted(BT.FOLLOW_UP))
        return {**common, "_batch_districts": batch_districts}

    if session is not None:
        out = _work(session)
        out.pop("_batch_districts", None)
        return out

    if district_id is None:  # Gate@5 already runs inside the initialized console.
        gdb.init_precious_schema()
    with gdb.session_scope() as s:
        out = _work(s)
    batch_districts = out.pop("_batch_districts", None)
    if out.get("batch_id") and batch_districts and not out.get("dry_run"):
        # #765: the ONE shared post-commit receipt+registry refresh (batch_store); each district
        # records against ITS batch of the scope split (#719).
        BSTORE.finalize_composed_batches([c["batch_id"] for c in out.get("batches", [])],
                                         batch_districts)
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser(description="5->1 zero-yield geo escalation (#164 PR 3b)")
    ap.add_argument("batch_id", help="the ran (ever-approved) batch to evaluate")
    ap.add_argument("--actor", default="cli")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    out = compose_zero_yield(a.batch_id, actor=a.actor, dry_run=a.dry_run)
    if not out["ok"]:
        print(f"Refused: {out['reason']}")
        return
    if out.get("batch_id"):
        tag = " (DRY RUN — nothing persisted)" if out.get("dry_run") else ""
        for c in out.get("batches", []):
            print(f"Escalation draft {c['batch_id']} ({c['scope']}-scoped): "
                  f"{c['n_districts']} district(s){tag}. Review at gate@1 (never auto-flowed).")
        for did, rung in out.get("ladder", {}).items():
            print(f"  {did}: {rung}")
    else:
        print("No zero-yield district composes from this batch.")
    for x in out.get("ineligible", []):
        print(f"  ineligible: {x['district_id']} {x['name']} ({x['reason']})")
    for f in out.get("flagged", []):
        print(f"  flagged: {f['district_id']} {f['name']} ({f['reason']})")
    for sk in out.get("skipped", []):
        print(f"  skipped: {sk['district_id']} ({sk['reason']})")


if __name__ == "__main__":
    main()
