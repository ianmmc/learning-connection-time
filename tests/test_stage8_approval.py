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
