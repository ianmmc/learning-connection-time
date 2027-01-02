"""gate@8 approval record — govdb tests (STAGE8 §2b/§2e). Real governance Postgres via gov_session."""
import json

import pytest

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.stage8_aggregate import approval as APV
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

pytestmark = pytest.mark.govdb


def _ca(district_id="9999001", gross=420):
    """A minimal real closing argument (one accepted elementary school)."""
    acc = [{"band": "elementary", "school": "oak", "status": "accepted", "extraction_id": 1,
            "start_time": "08:00", "end_time": f"{8 + gross//60:02d}:{gross%60:02d}",
            "gross_minutes": gross, "method": "council_agree", "models_json": json.dumps(["m1", "m2"]),
            "rec_key": f"{district_id}:oak"}]
    return CA.build_closing_argument(district_id, merged_accepted=acc, merged_unresolved=[],
                                     nces_total=3, nces_by_level={"Elementary": 3}, schools_by_band={})


def test_gate8_receipt_projects_only_confirmed_shadows():
    ca = _ca()
    kwargs = dict(disposition="approved", approval_id=42, actor="reviewer", fingerprint=CA.fingerprint(ca))
    assert "confirmed_shadow" not in APV.gate8_receipt_payload(ca, reason=None, **kwargs)
    plan = {"rows": [{"id": 7, "year": "2023-24"}]}
    receipt = APV.gate8_receipt_payload({**ca, "confirmed_shadow": plan, "override_bands": ["elementary"]},
                                        reason="Retired", **kwargs)
    assert receipt["override_bands"] == ["elementary"]
    assert receipt["confirmed_shadow"] == plan
    assert (receipt["reason"], receipt["actor"], receipt["approval_id"]) == ("Retired", "reviewer", 42)


@pytest.mark.parametrize("kind", ["override", "hand-add", "council"])
def test_invalid_clock_stales_even_when_gross_did_not_move(gov_session, kind):
    fact = dict(band="high", school="Oak", fact_id=71, start_time="08:00", end_time="15:00",
                gross_minutes=420, method="council_agree")
    hand = []
    if kind == "override":
        fact["human_determination"] = json.dumps({"start_time": "8:00 AM", "reason": "verified"})
    elif kind == "council":
        fact["start_time"] = "8:00 AM"
    else:
        hand.append(dict(band="middle", school="Elm", start_time="8:00 AM", end_time="15:00"))
    live = CA.build_closing_argument("9999001", merged_accepted=[fact], merged_unresolved=[],
                                     nces_total=2, nces_by_level={}, schools_by_band={}, human_added=hand)
    assert list(live["bands"]) == ["high"]
    assert live["bands"]["high"]["gross_minutes"] == 420
    bad, = live["negative_space"]["invalid_clocks"]
    assert bad["kind"] == kind and bad["start_time"] == "8:00 AM"
    if kind != "hand-add":
        assert bad["fact_id"] == 71
    else:
        assert (bad["band"], bad["school"]) == ("middle", "Elm")
    # An old receipt had no rejection marker; all other fingerprint inputs are identical.
    old = json.loads(json.dumps(live))
    del old["negative_space"]["invalid_clocks"]
    APV.record_decision(gov_session, old, disposition="approved")
    status = APV.decision_status(gov_session, "9999001", current_fingerprint=CA.fingerprint(live))
    assert status["is_stale"] and not status["is_approved"]
    with pytest.raises(ValueError, match="Re-enter"):
        APV.record_decision(gov_session, live, disposition="approved")


def test_record_approval_writes_row_and_state_event(gov_session):
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca()
    aid = APV.record_decision(s, ca, disposition="approved", actor="ian", name="Test District", state="AL")
    s.flush()
    assert isinstance(aid, int)
    latest = APV.latest_decision(s, "9999001")
    assert latest["disposition"] == "approved" and latest["actor"] == "ian"
    assert json.loads(APV.latest_decision(s, "9999001", with_receipt=True)["receipt_json"])["override_bands"] == []
    # a gate@8 state_event was recorded alongside
    from sqlalchemy import text
    ev = s.execute(text("SELECT checkpoint, event_type, stage FROM state_event "
                        "WHERE district_id='9999001' AND checkpoint='gate@8' ORDER BY event_id DESC LIMIT 1")).mappings().first()
    assert ev["event_type"] == "approved" and ev["stage"] == 8


def test_decision_status_fresh_vs_stale(gov_session):
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca(district_id="9999002", gross=420)
    APV.record_decision(s, ca, disposition="approved")
    s.flush()
    fp = CA.fingerprint(ca)
    fresh = APV.decision_status(s, "9999002", current_fingerprint=fp)
    assert fresh["is_approved"] is True and fresh["is_stale"] is False
    # a re-extraction that changed the picture -> a different fingerprint -> stale, not authorized
    ca2 = _ca(district_id="9999002", gross=430)
    stale = APV.decision_status(s, "9999002", current_fingerprint=CA.fingerprint(ca2))
    assert stale["is_stale"] is True and stale["is_approved"] is False


def test_sent_back_requires_reason(gov_session):
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca(district_id="9999003")
    with pytest.raises(ValueError):
        APV.record_decision(s, ca, disposition="sent_back")            # no reason
    aid = APV.record_decision(s, ca, disposition="sent_back", reason="high band unsatisfied (1/7) — 8->1")
    s.flush()
    assert APV.latest_decision(s, "9999003")["disposition"] == "sent_back"


def test_latest_decision_is_newest(gov_session):
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca(district_id="9999004")
    APV.record_decision(s, ca, disposition="sent_back", reason="thin coverage")
    APV.record_decision(s, ca, disposition="approved")
    s.flush()
    assert APV.latest_decision(s, "9999004")["disposition"] == "approved"   # append-only, newest wins


def test_staleness_derives_from_receipt_not_the_stored_stamp(gov_session):
    """REQ-147 (the 2026-07-14 incident): a fingerprint-basis evolution between decision time and
    now must NOT fake staleness on an unchanged picture. Simulate a legacy-era approval by
    corrupting the stored stamp — the receipt still hashes equal to the live picture, so the
    decision stays fresh; a real content change still goes stale."""
    from sqlalchemy import text
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca(district_id="9999004", gross=420)
    aid = APV.record_decision(s, ca, disposition="approved")
    s.flush()
    # a hash-function change at decision time == a stamp today's code can't reproduce
    s.execute(text("UPDATE stage8_approval SET facts_fingerprint='legacy-era-hash' "
                   "WHERE approval_id=:a"), {"a": aid})
    fresh = APV.decision_status(s, "9999004", current_fingerprint=CA.fingerprint(ca))
    assert fresh["is_stale"] is False and fresh["is_approved"] is True
    # ...while a REAL content change is still caught
    ca2 = _ca(district_id="9999004", gross=430)
    stale = APV.decision_status(s, "9999004", current_fingerprint=CA.fingerprint(ca2))
    assert stale["is_stale"] is True


def test_staleness_falls_back_to_stamp_when_receipt_unparseable(gov_session):
    from sqlalchemy import text
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca(district_id="9999005", gross=420)
    aid = APV.record_decision(s, ca, disposition="approved")
    s.flush()
    s.execute(text("UPDATE stage8_approval SET receipt_json='not json' WHERE approval_id=:a"),
              {"a": aid})
    fp = CA.fingerprint(ca)
    st = APV.decision_status(s, "9999005", current_fingerprint=fp)
    assert st["is_stale"] is False            # the stamp (made with current code here) still matches
    st2 = APV.decision_status(s, "9999005", current_fingerprint="moved" + fp)
    assert st2["is_stale"] is True


def test_decision_status_never_ships_the_receipt(gov_session):
    gdb.init_precious_schema()
    s = gov_session
    ca = _ca(district_id="9999006")
    APV.record_decision(s, ca, disposition="approved")
    s.flush()
    st = APV.decision_status(s, "9999006", current_fingerprint=CA.fingerprint(ca))
    assert "receipt_json" not in st["latest"]


# ----------------------------- gate@8 capture-dir audit receipt (REQ-164) -----------------------------
def test_gate8_receipt_payload_projection():
    """The per-district gate@8 receipt is a faithful projection (bands -> gross_minutes+method) that
    points at the authoritative frozen record, not a copy of the full closing argument."""
    ca = {"district_id": "9999010",
          "bands": {"elementary": {"gross_minutes": 400, "method": "modal", "schools": [1, 2]},
                    "high": {"gross_minutes": 450, "method": "modal"}}}
    p = APV.gate8_receipt_payload(ca, disposition="approved", reason=None, approval_id=42,
                                  actor="ian", fingerprint="fp-abc")
    assert p["stage"] == 8 and p["checkpoint"] == "gate@8"
    assert p["district_id"] == "9999010" and p["disposition"] == "approved"
    assert p["approval_id"] == 42 and p["facts_fingerprint"] == "fp-abc" and p["actor"] == "ian"
    assert p["authoritative"].startswith("gov_db:stage8_approval")
    assert p["bands"] == {"elementary": {"gross_minutes": 400, "method": "modal"},
                          "high": {"gross_minutes": 450, "method": "modal"}}


def test_gate8_receipt_payload_sent_back_carries_reason():
    """A send-back is an auditable state transition too -- it gets a receipt carrying its reason."""
    p = APV.gate8_receipt_payload({"district_id": "9999011", "bands": {}}, disposition="sent_back",
                                  reason="middle band unresolved", approval_id=7, actor="ian",
                                  fingerprint="fp-x")
    assert p["disposition"] == "sent_back" and p["reason"] == "middle band unresolved"
    assert p["bands"] == {}


def test_dropped_unresolved_does_not_stale_approval_and_freezes_in_receipt(gov_session):
    """#1220 (V1 drop-only): dropping an unresolved row whose roster identity is already accepted
    never moves the fingerprint or stales an existing old-shape approval (with the same roster and
    no new audit keys), and a newly recorded receipt freezes the lossless audit trail."""
    import copy
    gdb.init_precious_schema()
    s = gov_session
    roster = {
        "elementary": {
            "total": 2,
            "schools": ["Founders Memorial School", "Other Elementary"],
            "by_source": {"level_clean": 2},
            "slot_recs": [
                {"school_id": "S1", "name": "Founders Memorial School", "source": "level_clean"},
                {"school_id": "S2", "name": "Other Elementary", "source": "level_clean"},
            ],
        },
        "_year": "2024_25", "_unattributed": [], "_level_overrides": [],
    }
    acc = [{"band": "elementary", "school": "founders memorial", "gross_minutes": 400,
            "start_time": "08:00", "end_time": "14:40", "models_json": "[]", "method": "consensus"}]
    unres = [{"band": "elementary", "school": "fms", "status": "unresolved",
              "method": "disagree", "detail_json": '{"starts": {"m1": "08:00"}}',
              "extraction_id": 1, "fact_id": 10}]
    # Live V1 closing argument drops "fms" and records it in negative_space
    ca_after = CA.build_closing_argument(
        "9999012", merged_accepted=acc, merged_unresolved=unres, nces_total=2,
        nces_by_level={"Elementary": 2}, schools_by_band={}, band_rosters=roster)
    assert ca_after["negative_space"]["dropped_unresolved_count"] == 1
    assert ca_after["negative_space"]["unresolved"] == []

    # Actual pre-V1 receipt shape with the SAME roster: "fms" still in unresolved, no audit keys.
    ca_old_shape = copy.deepcopy(ca_after)
    ca_old_shape["negative_space"]["unresolved"] = list(unres)
    ca_old_shape["negative_space"].pop("dropped_unresolved_count")
    ca_old_shape["negative_space"].pop("dropped_unresolved")
    APV.record_decision(s, ca_old_shape, disposition="approved")
    s.flush()

    st = APV.decision_status(s, "9999012", current_fingerprint=CA.fingerprint(ca_after))
    assert st["is_approved"] is True and st["is_stale"] is False

    # Recording a decision on ca_after freezes the audit count, match rules, and lossless row.
    APV.record_decision(s, ca_after, disposition="approved")
    s.flush()
    latest = APV.latest_decision(s, "9999012", with_receipt=True)
    receipt = json.loads(latest["receipt_json"])
    assert receipt["negative_space"]["unresolved"] == []
    assert receipt["negative_space"]["dropped_unresolved_count"] == 1
    entry = receipt["negative_space"]["dropped_unresolved"][0]
    assert entry["roster_school_id"] == "S1"
    assert entry["unresolved_match_rule"] == "acronym"
    assert entry["accepted_match_rule"] == "exact"
    assert entry["unresolved_row"]["detail_json"] == '{"starts": {"m1": "08:00"}}'


# ----------------------------- #1420: open gate@7 request guard -----------------------------
def test_record_approval_refused_while_open_request_exists(gov_session):
    """#1420: non-HTTP / direct record_decision must refuse approval while an open gate@7 request exists."""
    from sqlalchemy import text
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    s = gov_session
    did = "9999020"
    req = ExtractionRequest(district_id=did, handoff_hash="h1420a", altitude="district",
                            route="7->1", target=did, band="elementary",
                            reason="Missing elementary band", status="pending")
    s.add(req)
    s.flush()

    ca = _ca(district_id=did)
    with pytest.raises(APV.OpenEvidenceRequestError) as exc:
        APV.record_decision(s, ca, disposition="approved")
    msg = str(exc.value)
    assert f"#{req.request_id}" in msg and "7->1" in msg and "pending" in msg and "elementary" in msg
    assert APV.latest_decision(s, did) is None
    ev = s.execute(text("SELECT COUNT(*) FROM state_event WHERE district_id=:d AND checkpoint='gate@8'"),
                   {"d": did}).scalar()
    assert ev == 0

    # 'approved' is the second open status (approved at gate@7, not yet executed) — still blocked
    req.status = "approved"
    s.flush()
    with pytest.raises(APV.OpenEvidenceRequestError) as exc2:
        APV.record_decision(s, ca, disposition="approved")
    assert f"#{req.request_id}" in str(exc2.value) and "approved" in str(exc2.value)
    assert APV.latest_decision(s, did) is None


def test_record_sent_back_allowed_while_open_request_exists(gov_session):
    """#1420: non-approval decisions (sent_back) stay allowed while an open gate@7 request exists."""
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    s = gov_session
    did = "9999021"
    s.add(ExtractionRequest(district_id=did, handoff_hash="h1420b", altitude="district",
                            route="7->1", target=did, band="middle",
                            reason="Missing middle band", status="pending"))
    s.flush()

    ca = _ca(district_id=did)
    aid = APV.record_decision(s, ca, disposition="sent_back", reason="needs more evidence")
    s.flush()
    assert isinstance(aid, int)
    assert APV.latest_decision(s, did)["disposition"] == "sent_back"


def test_record_approval_allowed_once_request_resolved(gov_session):
    """#1420: once gate@7 requests leave OPEN_STATUSES (rejected / executed / withdrawn), approval succeeds."""
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    s = gov_session
    for idx, resolved_status in enumerate(("rejected", "executed", "withdrawn")):
        did = f"999902{2 + idx}"
        req = ExtractionRequest(district_id=did, handoff_hash=f"h1420c{idx}", altitude="district",
                                route="7->2", target=did, band="high",
                                reason="Missing high band", status="pending")
        s.add(req)
        s.flush()
        ca = _ca(district_id=did)
        with pytest.raises(APV.OpenEvidenceRequestError):
            APV.record_decision(s, ca, disposition="approved")
        req.status = resolved_status
        s.flush()
        aid = APV.record_decision(s, ca, disposition="approved")
        s.flush()
        assert isinstance(aid, int)
        assert APV.latest_decision(s, did)["disposition"] == "approved"


def test_http_decision_refused_while_open_and_allowed_once_resolved_govdb(gov_session, monkeypatch):
    """#1420 end-to-end HTTP test on real governance Postgres: 409 while open, 200 for sent_back,
    200 for approval once resolved."""
    import contextlib
    from fastapi.testclient import TestClient
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    s = gov_session
    did = "9999029"
    ca = _ca(district_id=did)
    fp = CA.fingerprint(ca)

    @contextlib.contextmanager
    def _scope():
        yield s

    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)
    monkeypatch.setattr(s, "commit", s.flush)
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, d: ca)
    monkeypatch.setattr(SRV.INC9, "approval_shadow_plan", lambda *_: None)
    monkeypatch.setattr(SRV, "_backup_stage8_approvals", lambda con: 0)
    monkeypatch.setattr(SRV, "_gate8_refresh_twin_and_receipt", lambda *a, **k: None)
    monkeypatch.setattr(SRV.CAL, "record_calibration", lambda con, rec: None)
    inc_calls = []
    monkeypatch.setattr(SRV, "_incorporate_after_approval",
                        lambda *a, **k: inc_calls.append(a) or {"status": "incorporated"})

    req = ExtractionRequest(district_id=did, handoff_hash="h1420http", altitude="district",
                            route="7->1", target=did, band="elementary",
                            reason="Missing band", status="pending")
    s.add(req)
    s.flush()

    client = TestClient(SRV.app)
    # 1. Approval refused while open (409, nothing written, no Stage 9 call)
    r1 = client.post(f"/api/aggregate/decision/{did}",
                     json={"disposition": "approved", "expected_fingerprint": fp, "actor": "ian",
                           "reviewed_bands": ["elementary"]})
    assert r1.status_code == 409
    assert f"#{req.request_id}" in r1.json()["detail"] and "7->1" in r1.json()["detail"]
    assert APV.latest_decision(s, did) is None
    assert inc_calls == []

    # 2. Detail endpoint surfaces the open request
    det = client.get(f"/api/aggregate/district/{did}")
    assert det.status_code == 200
    assert [r["request_id"] for r in det.json()["open_requests"]] == [req.request_id]

    # 3. Send-back allowed while open
    r2 = client.post(f"/api/aggregate/decision/{did}",
                     json={"disposition": "sent_back", "reason": "missing band",
                           "expected_fingerprint": fp, "actor": "ian"})
    assert r2.status_code == 200
    assert APV.latest_decision(s, did)["disposition"] == "sent_back"
    assert inc_calls == []

    # 4. Once resolved, approval succeeds and fires Stage 9
    req.status = "executed"
    s.flush()
    r3 = client.post(f"/api/aggregate/decision/{did}",
                     json={"disposition": "approved", "expected_fingerprint": fp, "actor": "ian",
                           "reviewed_bands": ["elementary"]})
    assert r3.status_code == 200
    frozen = json.loads(APV.latest_decision(s, did, with_receipt=True)["receipt_json"])
    assert frozen["override_bands"] == ["elementary"] and CA.fingerprint(frozen) == fp
    assert APV.latest_decision(s, did)["disposition"] == "approved"
    assert len(inc_calls) == 1


def _fresh_test_district_id(prefix: str = "t1420") -> str:
    """Generate a unique synthetic district_id and verify zero pre-existing rows exist before a
    multi-connection test writes anything (#1420)."""
    import uuid
    from sqlalchemy import text

    did = f"{prefix}_{uuid.uuid4().hex[:10]}"
    with gdb.session_scope() as s:
        for tbl in ("stage8_approval", "extraction_request", "state_event", "extraction", "school_fact"):
            cnt = s.execute(text(f"SELECT COUNT(*) FROM {tbl} WHERE district_id = :d"), {"d": did}).scalar()
            assert cnt == 0, f"unexpected collision for synthetic district {did} in {tbl}"
    return did


def _cleanup_test_district(did: str) -> None:
    """Remove ONLY rows belonging to this test's unique synthetic district_id."""
    from sqlalchemy import text

    with gdb.session_scope() as s:
        s.execute(text("DELETE FROM school_fact WHERE district_id = :d"), {"d": did})
        s.execute(text("DELETE FROM extraction WHERE district_id = :d"), {"d": did})
        s.execute(text("DELETE FROM stage8_approval WHERE district_id = :d"), {"d": did})
        s.execute(text("DELETE FROM extraction_request WHERE district_id = :d"), {"d": did})
        s.execute(text("DELETE FROM state_event WHERE district_id = :d"), {"d": did})


def _wait_for_advisory_block(holder_pid: int, worker_done, *, min_waiters: int = 1,
                             timeout: float = 5.0) -> set[int]:
    """Observe ungranted advisory lock waiter(s) blocked by `holder_pid` via pg_locks +
    pg_blocking_pids. Fails immediately if the worker finishes without blocking."""
    import time
    from sqlalchemy import text

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if worker_done.is_set():
            raise AssertionError("worker completed without blocking on holder's advisory lock")
        with gdb.session_scope() as mon:
            pids = {
                r[0] for r in mon.execute(text(
                    "SELECT l.pid FROM pg_locks l "
                    "WHERE l.locktype = 'advisory' AND NOT l.granted "
                    "AND :holder_pid = ANY(pg_blocking_pids(l.pid))"
                ), {"holder_pid": holder_pid}).all()
            }
            if len(pids) >= min_waiters:
                return pids
        time.sleep(0.02)
    raise AssertionError(
        f"timed out waiting for {min_waiters} waiter(s) blocked on holder_pid={holder_pid} advisory lock"
    )


def test_record_approval_flushes_unflushed_request_in_same_session(gov_session):
    """#1420: gdb.session_scope() uses autoflush=False; a direct caller that adds an open
    ExtractionRequest and calls record_decision without flushing must still be refused.
    Uses the rollback-only gov_session fixture so nothing commits or deletes."""
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    s = gov_session
    s.autoflush = False
    did = "t1420_unflushed_rb"
    ca = _ca(district_id=did)
    s.add(ExtractionRequest(district_id=did, handoff_hash="h1420unflushed",
                            altitude="district", route="7->1", target=did,
                            band="elementary", reason="Unflushed gap", status="pending"))
    # No explicit s.flush() before record_decision
    with pytest.raises(APV.OpenEvidenceRequestError) as exc:
        APV.record_decision(s, ca, disposition="approved")
    assert "7->1" in str(exc.value) and "elementary" in str(exc.value)
    assert APV.latest_decision(s, did) is None


def test_approval_lock_blocks_concurrent_reopen_and_reapprove_between_check_and_insert():
    """#1420 lock ordering 1 (approval acquires lock first): once record_decision passes the
    empty open-request check and reaches INSERT INTO stage8_approval, PostgreSQL pg_locks +
    pg_blocking_pids prove both HTTP reopen (pending) and HTTP re-approve (approved) block on
    approval's advisory lock until commit. Also verifies pre-existing sentinel rows survive."""
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import event, text
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    did = _fresh_test_district_id("t1420_l1")
    sentinel_did = _fresh_test_district_id("t1420_sent")
    ca = _ca(district_id=did)
    try:
        # Seed sentinel rows on an unrelated district to verify our test never touches them
        with gdb.session_scope() as s:
            APV.record_decision(s, _ca(district_id=sentinel_did), disposition="sent_back",
                                reason="sentinel send-back")
            s.add(ExtractionRequest(district_id=sentinel_did, handoff_hash="h_sent",
                                    altitude="district", route="7->1", target=sentinel_did,
                                    band="elementary", reason="Sentinel req", status="rejected"))
            rej_reopen = ExtractionRequest(district_id=did, handoff_hash="h1420l1a",
                                           altitude="district", route="7->1", target=did,
                                           band="elementary", reason="Old gap A", status="rejected")
            rej_reapprove = ExtractionRequest(district_id=did, handoff_hash="h1420l1b",
                                              altitude="district", route="7->1", target=did,
                                              band="middle", reason="Old gap B", status="rejected")
            s.add_all([rej_reopen, rej_reapprove])
            s.flush()
            rej1_id, rej2_id = rej_reopen.request_id, rej_reapprove.request_id

        probe = {"done": False, "blocked_pids": set()}
        any_done = threading.Event()
        errors = []
        resps = {}

        def _worker(key, req_id, new_status):
            try:
                c = TestClient(SRV.app)
                resps[key] = c.post(f"/api/extract/request/{req_id}",
                                    json={"status": new_status, "actor": "ian"})
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                any_done.set()

        t_reopen = threading.Thread(target=_worker, args=("reopen", rej1_id, "pending"), daemon=True)
        t_reapprove = threading.Thread(target=_worker, args=("reapprove", rej2_id, "approved"), daemon=True)
        holder_pid_box = []

        def _before_exec(conn, cursor, statement, parameters, context, executemany):
            if not probe["done"] and "INSERT INTO stage8_approval" in statement and parameters.get("d") == did:
                probe["done"] = True
                t_reopen.start()
                t_reapprove.start()
                probe["blocked_pids"] = _wait_for_advisory_block(
                    holder_pid_box[0], any_done, min_waiters=2, timeout=5.0
                )

        eng = gdb.get_engine()
        event.listen(eng, "before_cursor_execute", _before_exec)
        try:
            with gdb.session_scope() as sa:
                holder_pid_box.append(sa.execute(text("SELECT pg_backend_pid()")).scalar())
                aid = APV.record_decision(sa, ca, disposition="approved")
        finally:
            event.remove(eng, "before_cursor_execute", _before_exec)

        t_reopen.join(timeout=5.0)
        t_reapprove.join(timeout=5.0)
        assert not errors, f"worker error(s): {errors}"
        assert probe["done"] is True
        assert len(probe["blocked_pids"]) >= 2
        assert resps["reopen"].status_code == 200
        assert resps["reapprove"].status_code == 200
        assert isinstance(aid, int)
    finally:
        _cleanup_test_district(did)
        try:
            with gdb.session_scope() as s:
                assert s.execute(text("SELECT COUNT(*) FROM stage8_approval WHERE district_id = :d"),
                                 {"d": sentinel_did}).scalar() == 1
                assert s.execute(text("SELECT COUNT(*) FROM extraction_request WHERE district_id = :d"),
                                 {"d": sentinel_did}).scalar() == 1
                assert s.execute(text("SELECT COUNT(*) FROM state_event WHERE district_id = :d"),
                                 {"d": sentinel_did}).scalar() == 1
        finally:
            _cleanup_test_district(sentinel_did)


def test_concurrent_detect_and_reapprove_block_approval_until_commit_then_refuse(monkeypatch):
    """#1420 lock ordering 2 (real open-producing writers acquire lock first): both real
    detect_and_persist_requests and real HTTP re-approval block approval on pg_locks until
    commit, after which approval sees the open request and raises OpenEvidenceRequestError."""
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import event, text
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.process_governance import stage7_run as R7
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest

    gdb.init_precious_schema()
    did_det = _fresh_test_district_id("t1420_det")
    did_reap = _fresh_test_district_id("t1420_reap")
    try:
        # Case A: real detect_and_persist_requests holds the lock
        monkeypatch.setattr(R7, "_district_request_inputs",
                            lambda sess, res, ca_cache=None: ({"high"}, {}, {}, set(), {"high"}, {}))
        done_a = threading.Event()
        outcome_a = {}
        errors_a = []

        def _approve_a():
            try:
                with gdb.session_scope() as sa:
                    APV.record_decision(sa, _ca(district_id=did_det), disposition="approved")
                outcome_a["result"] = "approved"
            except APV.OpenEvidenceRequestError as e:
                outcome_a["result"] = "refused"
                outcome_a["msg"] = str(e)
            except BaseException as exc:  # noqa: BLE001
                errors_a.append(exc)
            finally:
                done_a.set()

        t_a = threading.Thread(target=_approve_a, daemon=True)
        with gdb.session_scope() as sb:
            holder_pid = sb.execute(text("SELECT pg_backend_pid()")).scalar()
            n_new = R7.detect_and_persist_requests(
                sb, {"district_id": did_det, "schools": [], "reps": []}, f"h_{did_det}"
            )
            assert n_new == 1
            sb.flush()
            t_a.start()
            blocked_a = _wait_for_advisory_block(holder_pid, done_a, timeout=5.0)
            assert len(blocked_a) >= 1

        t_a.join(timeout=5.0)
        assert not errors_a, f"worker error(s): {errors_a}"
        assert done_a.is_set()
        assert outcome_a.get("result") == "refused"
        assert "high" in outcome_a.get("msg", "") and "7->2" in outcome_a.get("msg", "")
        with gdb.session_scope() as sc:
            assert APV.latest_decision(sc, did_det) is None

        # Case B: real HTTP re-approval (rejected -> approved) holds the lock
        with gdb.session_scope() as s:
            rej = ExtractionRequest(district_id=did_reap, handoff_hash=f"h_{did_reap}",
                                    altitude="district", route="7->1", target=did_reap,
                                    band="middle", reason="Old gap", status="rejected")
            s.add(rej)
            s.flush()
            rej_id = rej.request_id

        done_b = threading.Event()
        outcome_b = {}
        errors_b = []

        def _approve_b():
            try:
                with gdb.session_scope() as sa:
                    APV.record_decision(sa, _ca(district_id=did_reap), disposition="approved")
                outcome_b["result"] = "approved"
            except APV.OpenEvidenceRequestError as e:
                outcome_b["result"] = "refused"
                outcome_b["msg"] = str(e)
            except BaseException as exc:  # noqa: BLE001
                errors_b.append(exc)
            finally:
                done_b.set()

        t_b = threading.Thread(target=_approve_b, daemon=True)
        paused_b = {"done": False, "blocked": set()}

        def _after_update(conn, cursor, statement, parameters, context, executemany):
            if (not paused_b["done"]
                    and "UPDATE extraction_request" in statement
                    and isinstance(parameters, dict)
                    and parameters.get("id") == rej_id):
                paused_b["done"] = True
                with conn.connection.cursor() as cur2:
                    cur2.execute("SELECT pg_backend_pid()")
                    reap_pid = cur2.fetchone()[0]
                t_b.start()
                paused_b["blocked"] = _wait_for_advisory_block(reap_pid, done_b, timeout=5.0)

        eng = gdb.get_engine()
        event.listen(eng, "after_cursor_execute", _after_update)
        try:
            c = TestClient(SRV.app)
            resp = c.post(f"/api/extract/request/{rej_id}", json={"status": "approved", "actor": "ian"})
        finally:
            event.remove(eng, "after_cursor_execute", _after_update)

        t_b.join(timeout=5.0)
        assert resp.status_code == 200
        assert not errors_b, f"worker error(s): {errors_b}"
        assert paused_b["done"] is True and len(paused_b["blocked"]) >= 1
        assert outcome_b.get("result") == "refused"
        assert f"#{rej_id}" in outcome_b.get("msg", "") and "approved" in outcome_b.get("msg", "")
        with gdb.session_scope() as sc:
            assert APV.latest_decision(sc, did_reap) is None
    finally:
        _cleanup_test_district(did_det)
        _cleanup_test_district(did_reap)


def test_recover_band_refusal_commits_nothing_and_serializes_with_approval(monkeypatch, tmp_path):
    """#1420: Recover Band must not commit an open ExtractionRequest on refusal, and must
    serialize with gate@8 approval on the common district advisory lock in both orderings while
    preserving executed lineage on success."""
    import threading
    from sqlalchemy import event, text
    from infrastructure.acquisition.process_governance import stage7_execute as EX

    gdb.init_precious_schema()
    did_refuse = _fresh_test_district_id("t1420_rbr")
    did_ord1 = _fresh_test_district_id("t1420_rb1")
    did_ord2 = _fresh_test_district_id("t1420_rb2")

    rep_file = tmp_path / "bell.txt"
    rep_file.write_text("Elementary 08:00-14:30\nHigh 07:45-14:45\n")

    def _meta(s, d):
        return {"district_id": d, "name": "Test District", "state": "PA"}

    def _recs(s, keys):
        return [{
            "rec_key": k, "district_id": k.split(":")[0], "handoff_hash": "h_prev",
            "url": "https://example.invalid/bell", "domain": "example.invalid",
            "reps": [{"filename": "bell.txt", "file_kind": "text", "path": str(rep_file),
                      "size_bytes": rep_file.stat().st_size, "chars": len(rep_file.read_text()),
                      "pages": None, "fidelity_suspect": False}],
        } for k in keys]

    monkeypatch.setattr(EX.MC, "load_catalog", lambda: {})
    monkeypatch.setattr(EX.DS, "export_status", lambda s: None)
    monkeypatch.setattr(EX.BM, "is_benchmark_provenance", lambda s, rec_keys=None: False)
    monkeypatch.setattr(EX.REL, "load_district", _meta)
    monkeypatch.setattr(EX.REL, "load_records_by_key", _recs)
    monkeypatch.setattr(EX.REL, "district_fingerprints", lambda s, d: {"records": {}})
    monkeypatch.setattr(EX.HND, "check_liveness", lambda pkg, councils, cat: {"ok": True, "checked": []})
    monkeypatch.setattr(EX.H6, "record_dispatch", lambda *a, **k: None)

    try:
        # 1. Refusal after package assembly commits ZERO extraction_request rows
        monkeypatch.setattr(EX, "_refuse_benchmark_reps",
                            lambda s, pkg: {"ok": False, "reason": "benchmark provenance refused"})
        out_ref = EX.recover_band_dispatch(did_refuse, "high", f"{did_refuse}:r1", "bell.txt",
                                           root=tmp_path)
        assert out_ref["ok"] is False
        with gdb.session_scope() as s:
            cnt = s.execute(text("SELECT COUNT(*) FROM extraction_request WHERE district_id = :d"),
                            {"d": did_refuse}).scalar()
            assert cnt == 0

        # Restore normal provenance check for lock ordering tests
        monkeypatch.setattr(EX, "_refuse_benchmark_reps", lambda s, pkg: None)

        # 2. Ordering 1: Approval holds lock first; Recover Band blocks until Approval commits
        rb1_done = threading.Event()
        rb1_out = {}
        rb1_errors = []

        def _rb1_worker():
            try:
                rb1_out["out"] = EX.recover_band_dispatch(
                    did_ord1, "high", f"{did_ord1}:r1", "bell.txt", root=tmp_path
                )
            except BaseException as exc:  # noqa: BLE001
                rb1_errors.append(exc)
            finally:
                rb1_done.set()

        t1 = threading.Thread(target=_rb1_worker, daemon=True)
        ord1_probe = {"done": False, "blocked": set()}
        ord1_pid = []

        def _before_apv_insert(conn, cursor, statement, parameters, context, executemany):
            if (not ord1_probe["done"]
                    and "INSERT INTO stage8_approval" in statement
                    and parameters.get("d") == did_ord1):
                ord1_probe["done"] = True
                t1.start()
                ord1_probe["blocked"] = _wait_for_advisory_block(ord1_pid[0], rb1_done, timeout=5.0)

        eng = gdb.get_engine()
        event.listen(eng, "before_cursor_execute", _before_apv_insert)
        try:
            with gdb.session_scope() as sa:
                ord1_pid.append(sa.execute(text("SELECT pg_backend_pid()")).scalar())
                aid1 = APV.record_decision(sa, _ca(district_id=did_ord1), disposition="approved")
        finally:
            event.remove(eng, "before_cursor_execute", _before_apv_insert)

        t1.join(timeout=5.0)
        assert not rb1_errors, f"worker error(s): {rb1_errors}"
        assert ord1_probe["done"] is True and len(ord1_probe["blocked"]) >= 1
        assert isinstance(aid1, int)
        assert rb1_out["out"]["ok"] is True
        with gdb.session_scope() as s:
            row = s.execute(text(
                "SELECT status, executed_ref FROM extraction_request WHERE request_id = :id"
            ), {"id": rb1_out["out"]["request_id"]}).mappings().first()
            assert row["status"] == "executed"
            assert row["executed_ref"] == rb1_out["out"]["handoff_hash"]

        # 3. Ordering 2: Recover Band holds lock first; Approval blocks until Recover Band commits
        apv2_done = threading.Event()
        apv2_out = {}
        apv2_errors = []

        def _apv2_worker():
            try:
                with gdb.session_scope() as sa:
                    apv2_out["aid"] = APV.record_decision(
                        sa, _ca(district_id=did_ord2), disposition="approved"
                    )
            except BaseException as exc:  # noqa: BLE001
                apv2_errors.append(exc)
            finally:
                apv2_done.set()

        t2 = threading.Thread(target=_apv2_worker, daemon=True)
        ord2_probe = {"done": False, "blocked": set()}

        def _before_req_insert(conn, cursor, statement, parameters, context, executemany):
            if (not ord2_probe["done"]
                    and "INSERT INTO extraction_request" in statement
                    and isinstance(parameters, dict)
                    and parameters.get("district_id") == did_ord2):
                ord2_probe["done"] = True
                with conn.connection.cursor() as cur2:
                    cur2.execute("SELECT pg_backend_pid()")
                    rb_pid = cur2.fetchone()[0]
                t2.start()
                ord2_probe["blocked"] = _wait_for_advisory_block(rb_pid, apv2_done, timeout=5.0)

        event.listen(eng, "before_cursor_execute", _before_req_insert)
        try:
            out2 = EX.recover_band_dispatch(did_ord2, "high", f"{did_ord2}:r1", "bell.txt", root=tmp_path)
        finally:
            event.remove(eng, "before_cursor_execute", _before_req_insert)

        t2.join(timeout=5.0)
        assert not apv2_errors, f"worker error(s): {apv2_errors}"
        assert ord2_probe["done"] is True and len(ord2_probe["blocked"]) >= 1
        assert out2["ok"] is True
        assert isinstance(apv2_out.get("aid"), int)
    finally:
        _cleanup_test_district(did_refuse)
        _cleanup_test_district(did_ord1)
        _cleanup_test_district(did_ord2)


def test_http_approval_rechecks_fingerprint_after_waiting_for_lock(monkeypatch):
    """#1420: if a concurrent Stage-7 transaction holds the district lock while committing new
    accepted facts (even with zero new open requests), HTTP approval must wait for the lock
    BEFORE loading the closing argument and checking expected_fingerprint, returning 409."""
    import threading
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from infrastructure.acquisition.common import extraction_requests as ERQ
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage7_extract.models import Extraction, SchoolFact

    gdb.init_precious_schema()
    did = _fresh_test_district_id("t1420_stale")
    monkeypatch.setattr(SRV, "_backup_stage8_approvals", lambda con: 0)
    monkeypatch.setattr(SRV, "_gate8_refresh_twin_and_receipt", lambda *a, **k: None)
    monkeypatch.setattr(SRV.CAL, "record_calibration", lambda con, rec: None)
    inc_calls = []
    monkeypatch.setattr(SRV, "_incorporate_after_approval",
                        lambda *a, **k: inc_calls.append(a) or {"status": "incorporated"})

    try:
        with gdb.session_scope() as s:
            ex = Extraction(handoff_hash=f"h_{did}_1", district_id=did, run_kind="production",
                            n_reps=1, n_accepted=1)
            s.add(ex)
            s.flush()
            s.add(SchoolFact(extraction_id=ex.extraction_id, district_id=did, band="elementary",
                             school="oak elementary", status="accepted",
                             start_time="08:00", end_time="14:30", gross_minutes=390,
                             method="council_agree"))
            s.flush()
            old_ca = CA.load_closing_argument(s, did)
            assert "elementary" in old_ca["bands"]
            old_fp = CA.fingerprint(old_ca)

        done = threading.Event()
        resp_box = {}
        errors = []

        def _approve_worker():
            try:
                c = TestClient(SRV.app)
                resp_box["r"] = c.post(
                    f"/api/aggregate/decision/{did}",
                    json={"disposition": "approved", "expected_fingerprint": old_fp, "actor": "ian"},
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=_approve_worker, daemon=True)
        with gdb.session_scope() as sb:
            holder_pid = sb.execute(text("SELECT pg_backend_pid()")).scalar()
            ex2 = Extraction(handoff_hash=f"h_{did}_2", district_id=did, run_kind="production",
                             n_reps=1, n_accepted=1)
            sb.add(ex2)
            sb.flush()
            sb.add(SchoolFact(extraction_id=ex2.extraction_id, district_id=did, band="high",
                              school="oak high", status="accepted",
                              start_time="07:45", end_time="14:45", gross_minutes=420,
                              method="council_agree"))
            sb.flush()
            # Same lock taken by detect_and_persist_requests in a Stage-7 persist transaction
            ERQ.lock_district_requests(sb, did)
            t.start()
            blocked = _wait_for_advisory_block(holder_pid, done, timeout=5.0)
            assert len(blocked) >= 1

        t.join(timeout=5.0)
        assert not errors, f"worker error(s): {errors}"
        assert resp_box["r"].status_code == 409
        assert "changed after you loaded" in resp_box["r"].json()["detail"]
        assert inc_calls == []
        with gdb.session_scope() as sc:
            assert APV.latest_decision(sc, did) is None
    finally:
        _cleanup_test_district(did)
