"""gate@8 approval — record + query the human's per-district decision (STAGE8 §2b/§2e).

The one WRITE the standalone Stage 8 adds. `record_decision` freezes the closing argument a reviewer
acted on into a precious `stage8_approval` row + a `state_event` (checkpoint='gate@8'), append-only.
`decision_status` tells the console (and, later, Stage 9) whether a district is currently approved AND
whether that approval is still fresh vs the live facts.

DB I/O over the governance session (the closing-argument assembly + fingerprint are pure — in
`closing_argument`). Manual-first: `actor` is the human today; the same rows carry `auto:...` when a
future confidence-escalating gate@8 is licensed (§2d), no schema change.
"""
from __future__ import annotations

import json

from sqlalchemy import text

from infrastructure.acquisition.common import district_status as DS
from infrastructure.acquisition.common import extraction_requests as ERQ
from infrastructure.acquisition.common.timeutil import utcnow
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA
# Register the precious Stage8Approval model on gdb.Base as a side effect of importing THIS module —
# every writer/reader of stage8_approval goes through here, so init_precious_schema() sees the table
# no matter which entry point (server, test file, script) imports first. Without this, a process that
# never imported server.py hit `relation "stage8_approval" does not exist` on the first INSERT — the
# same #217 bug class calibration_event hit (review round, PR #252; reproduced via an isolated pytest).
from infrastructure.acquisition.stage8_aggregate import models as _M8  # noqa: F401

DISPOSITIONS = ("approved", "sent_back")


def unsatisfied_served_bands(receipt):
    """REQ-191: read frozen real_bands_for_district and band_satisfied outputs, not live advice."""
    ns = receipt.get("negative_space") or {}
    bands = receipt.get("bands") or {}
    served = ns.get("claimed_bands")
    if served is None:  # older pictures: aggregates plus claimed bands without aggregates
        served = set(bands).union(ns.get("unsatisfied_bands") or [])
    return sorted(b for b in served
                  if ((bands.get(b) or {}).get("satisfied") or {}).get("satisfied") is not True)


def human_reviewer(actor):
    """Stage8Approval.actor reserves auto:... for automated decisions."""
    return isinstance(actor, str) and bool(actor.strip()) and actor.strip().lower().split(":")[0] != "auto"


def incorporation_refusal(receipt, actor):
    missing = unsatisfied_served_bands(receipt)
    # Only pre-REQ-191 approvals lack the key. A new empty list is NOT a legacy override.
    if missing and not (human_reviewer(actor) and receipt.get("override_bands", missing) == missing):
        return f"Unsatisfied served bands require a human override: {', '.join(missing)}"


class OpenEvidenceRequestError(RuntimeError):
    """Raised when a gate@8 approval is attempted while gate@7 still has open evidence requests (#1420)."""
    def __init__(self, district_id: str, open_requests: list[dict]):
        super().__init__(ERQ.format_open_requests_message(district_id, open_requests))


def record_decision(con, closing_argument, *, disposition, actor="ian", reason=None,
                    name="", state=None):
    """Record a gate@8 decision on a whole district (§2e per-district grain). Freezes `closing_argument`
    as the receipt + its fingerprint. `disposition` ∈ DISPOSITIONS; a 'sent_back' REQUIRES a reason (why
    the picture isn't publishable — the reason IS the routing instruction the human then executes 8→1
    or 8→6 at the gate, #689). Refuses 'approved' while gate@7 has open evidence requests (#1420);
    'sent_back' stays allowed. Writes the precious row + a state_event.
    Returns the new approval_id. The caller commits (and backs up the tracked JSON), matching gate_mode."""
    if disposition not in DISPOSITIONS:
        raise ValueError(f"disposition must be one of {DISPOSITIONS} (got {disposition!r})")
    if disposition == "sent_back" and not (reason or "").strip():
        raise ValueError("a 'sent_back' decision requires a reason (why the district isn't publishable)")
    if disposition == "approved" and closing_argument.get("negative_space", {}).get("invalid_clocks"):
        raise ValueError("Re-enter invalid clocks before approving this district")

    did = closing_argument["district_id"]
    if disposition == "approved":
        closing_argument = {"override_bands": [], **closing_argument}
        # Serialize with concurrent request-opening writers (detection, gate@7 reopen/re-approve)
        # so an open request cannot commit between this check and the INSERT below (#1420). Flush
        # pending ORM work under the lock so autoflush=False callers cannot approve over their own
        # queued ExtractionRequest insert.
        ERQ.lock_district_requests(con, did)
        if hasattr(con, "flush"):
            con.flush()
        open_reqs = ERQ.open_requests_for_district(con, did)
        if open_reqs:
            raise OpenEvidenceRequestError(did, open_reqs)
    fp = CA.fingerprint(closing_argument)
    now = utcnow()
    approval_id = con.execute(text(
        "INSERT INTO stage8_approval "
        "(district_id, disposition, actor, reason, facts_fingerprint, receipt_json, created_at) "
        "VALUES (:d, :disp, :actor, :reason, :fp, :receipt, :t) RETURNING approval_id"),
        {"d": did, "disp": disposition, "actor": actor, "reason": reason, "fp": fp,
         "receipt": json.dumps(closing_argument), "t": now}).scalar()

    con.execute(DS.INSERT_STATE_EVENT, {
        "district_id": did, "name": name, "state": state, "stage": 8, "stage_name": "aggregate",
        "checkpoint": "gate@8", "event_type": disposition, "outcome": None, "topology": None,
        "batch_id": None, "fingerprints_json": json.dumps({"facts": fp}), "actor": actor,
        "note": reason, "created_at": now})
    return approval_id


def latest_decision(con, district_id, *, with_receipt=False):
    """The newest gate@8 decision for a district, or None if never decided. dict-shaped.
    `with_receipt=True` adds the frozen receipt_json (large — callers that only badge skip it)."""
    cols = "approval_id, district_id, disposition, actor, reason, facts_fingerprint, created_at"
    if with_receipt:
        cols += ", receipt_json"
    row = con.execute(text(
        f"SELECT {cols} FROM stage8_approval WHERE district_id=:d "
        "ORDER BY approval_id DESC LIMIT 1"), {"d": district_id}).mappings().first()
    return dict(row) if row else None


def decision_status(con, district_id, *, current_fingerprint=None):
    """The console/Stage-9 view of a district's gate@8 state: {decided, disposition, is_approved,
    is_stale, ...}. `is_stale` is True when the picture CHANGED after the decision — a re-extraction,
    override, exclusion or disposition moved the determination, so the approval no longer authorizes
    a write until re-reviewed (§2b re-write boundary).

    DERIVED FROM THE RECEIPT (REQ-147, the 2026-07-14 staleness incident): staleness re-hashes the
    FROZEN receipt under the CURRENT fingerprint() and compares that to the live hash — both sides
    the same code vintage, so a fingerprint-basis evolution (#257's _ex, #474's _ha, REQ-145's
    dispositions) can never fake staleness on an unchanged picture. The stored facts_fingerprint is
    the historical audit stamp of what the code said at decision time — kept, surfaced, but NOT the
    staleness comparator. An unparseable/absent receipt falls back to the stamp comparison (honest:
    with no signed content to re-derive, the stamp is all there is)."""
    latest = latest_decision(con, district_id, with_receipt=True)
    if not latest:
        return {"decided": False, "disposition": None, "is_approved": False, "is_stale": False,
                "latest": None}
    receipt_fp = None
    try:
        receipt = json.loads(latest.get("receipt_json") or "")
        if isinstance(receipt, dict) and receipt.get("bands") is not None:
            receipt_fp = CA.fingerprint(receipt)
    except (TypeError, ValueError):
        receipt_fp = None
    baseline = receipt_fp or latest["facts_fingerprint"]
    is_stale = bool(current_fingerprint) and current_fingerprint != baseline
    latest.pop("receipt_json", None)   # never ship the multi-KB receipt in a status badge
    return {"decided": True, "disposition": latest["disposition"],
            "is_approved": latest["disposition"] == "approved" and not is_stale,
            "is_stale": is_stale, "latest": latest}


def gate8_receipt_payload(closing_argument, *, disposition, reason, approval_id, actor, fingerprint):
    """Faithful per-district projection of a gate@8 decision for the capture-dir audit receipt (REQ-164).
    PURE. The AUTHORITATIVE frozen record is the ``stage8_approval.receipt_json`` row + its JSON twin
    (``status/stage8_approvals.json``); this is an audit projection pointing at those, NEVER a
    transmission vehicle read back by the pipeline (Decision-2 / governance §1). Both dispositions get a
    receipt -- a send-back is an auditable state transition too."""
    bands = closing_argument.get("bands") or {}
    return {
        "stage": 8, "stage_name": "aggregate", "checkpoint": "gate@8",
        "district_id": closing_argument.get("district_id"),
        "disposition": disposition, "reason": reason, "approval_id": approval_id,
        **({"override_bands": closing_argument["override_bands"]}
           if "override_bands" in closing_argument else {}),
        **({"confirmed_shadow": closing_argument["confirmed_shadow"]}
           if "confirmed_shadow" in closing_argument else {}),
        "facts_fingerprint": fingerprint, "actor": actor,
        "authoritative": "gov_db:stage8_approval.receipt_json + status/stage8_approvals.json",
        "bands": {b: {"gross_minutes": (v or {}).get("gross_minutes"), "method": (v or {}).get("method")}
                  for b, v in bands.items()},
    }
