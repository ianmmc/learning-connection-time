"""REQ-121/REQ-126 / issue #210 — the gate@5/6/7/8 calibration WIRING (console → calibration records).

Pure builder tests (the console→calibration vocab translation, DB-free) + govdb integration tests that
drive each gate's REAL write path and assert a calibration_event row lands with the right proxy/decision/
agreed/slice. gate@8 (approving the whole closing argument) wired 2026-07-14 — see REQ-126; its endpoint
test is DB-free (the fake-session harness from test_stage8_api.py), not govdb, since the closing-argument
assembly itself is monkeypatched exactly as test_stage8_api.py's own decision tests already do."""
import itertools
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import school_sampling as SSAMP
from infrastructure.acquisition.process_governance import gate_calibration as GCAL
from infrastructure.acquisition.process_governance import server as SRV
from infrastructure.acquisition.process_governance import stage6_dispatch as BR
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage6_handoff import cost as COST6
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage6_handoff import handoff as HND
from tests.test_stage7_api import _Con, _Result, _use

_client = TestClient(SRV.app)



# ============================= pure builders (no DB) =============================
def test_gate5_maps_label_vocab_and_computes_the_survivorship_signal():
    # tier-D record (auto would REJECT) that the human labels a target (accept) -> agreed False: the
    # false-negative auto would have made — the exact signal the calibration corpus exists to surface.
    r = GCAL.gate5_label_record(rec_key="d:1", district_id="d", tier="D", sort_score=0.12,
                                primary_label="school_bell_table", status="labeled", state="WI",
                                created_at="t")
    assert r["gate"] == "gate@5" and r["proxy_name"] == "sort_score" and r["proxy_value"] == 0.12
    assert r["human_decision"] == "accept" and r["auto_recommendation"] == "reject" and r["agreed"] is False
    assert r["state"] == "WI"


def test_gate5_tierA_target_agrees_and_BC_escalates_to_none():
    assert GCAL.gate5_label_record(rec_key="d:2", district_id="d", tier="A", sort_score=0.9,
                                   primary_label="school_bell_table", status="labeled",
                                   created_at="t")["agreed"] is True
    # tier B/C: auto would HOLD (escalate) -> agreed None (the human-in-the-loop region, not a
    # unilateral-auto data point)
    assert GCAL.gate5_label_record(rec_key="d:3", district_id="d", tier="B", sort_score=0.5,
                                   primary_label="target_absent", status="labeled",
                                   created_at="t")["agreed"] is None


def test_gate5_tierA_pre_2017_floor_calibrates_as_escalate_not_accept():
    # #241: a tier-A record whose content_school_year is pre-2017-18 is auto-HELD by decide()'s validity
    # floor, so auto = escalate (not accept) — mirror decide() so a correct human label never records a
    # false disagreement. A recent/absent content year is unaffected (still accept).
    stale = GCAL.gate5_label_record(rec_key="d:8", district_id="d", tier="A", sort_score=0.9,
                                    primary_label="school_bell_table", status="labeled",
                                    created_at="t", content_school_year="2012-13")
    assert stale["auto_recommendation"] == "escalate" and stale["agreed"] is None
    recent = GCAL.gate5_label_record(rec_key="d:9", district_id="d", tier="A", sort_score=0.9,
                                     primary_label="school_bell_table", status="labeled",
                                     created_at="t", content_school_year="2024-25")
    assert recent["auto_recommendation"] == "accept" and recent["agreed"] is True
    # unknown/absent year: floor is inert, still accept (the default path, backward compatible)
    assert GCAL.gate5_label_record(rec_key="d:10", district_id="d", tier="A", sort_score=0.9,
                                   primary_label="school_bell_table", status="labeled",
                                   created_at="t")["auto_recommendation"] == "accept"


def test_gate5_tierA_without_sendable_rep_calibrates_as_reject():
    # #1149: release_core rejects a rep-less tier-A record, so a human target_absent label agrees
    # instead of logging a false disagreement.
    no_rep = GCAL.gate5_label_record(rec_key="d:11", district_id="d", tier="A", sort_score=0.9,
                                     primary_label="target_absent", status="labeled",
                                     created_at="t", has_sendable_rep=False)
    assert no_rep["auto_recommendation"] == "reject" and no_rep["agreed"] is True
    # target label on a rep-less tier-A record: auto rejected, human accepted -> disagreement
    target = GCAL.gate5_label_record(rec_key="d:12", district_id="d", tier="A", sort_score=0.9,
                                     primary_label="school_bell_table", status="labeled",
                                     created_at="t", has_sendable_rep=False)
    assert target["auto_recommendation"] == "reject" and target["agreed"] is False
    # rep-less precedes the #241 validity floor in release_core: still reject, not escalate
    stale_no_rep = GCAL.gate5_label_record(rec_key="d:13", district_id="d", tier="A", sort_score=0.9,
                                           primary_label="target_absent", status="labeled",
                                           created_at="t", content_school_year="2012-13",
                                           has_sendable_rep=False)
    assert stale_no_rep["auto_recommendation"] == "reject" and stale_no_rep["agreed"] is True


def test_gate5_missing_and_unknown_tier_stays_no_recommendation():
    # #1149: missing and unrecognized tiers must remain auto_recommendation=None
    # (not release_core's unknown-tier reject).
    for tier in (None, "", "X"):
        for has_rep in (True, False):
            r = GCAL.gate5_label_record(rec_key="d:14", district_id="d", tier=tier, sort_score=0.5,
                                        primary_label="target_absent", status="labeled",
                                        created_at="t", has_sendable_rep=has_rep)
            assert r["auto_recommendation"] is None and r["agreed"] is None


def test_gate5_strict_has_sendable_rep_parsing():
    # #1149: SQL NULL, absent key, and JSON null keep the legacy fallback (None -> accept for tier A);
    # only JSON true/false (Python bool) are valid values; present non-null non-booleans, empty/malformed
    # JSON, non-object JSON, and non-standard JSON constants (NaN/Infinity) raise ValueError so callers
    # skip calibration without discarding the human label.
    assert GCAL.decode_gate5_signals(None) == (None, None)
    assert GCAL.decode_gate5_signals("{}") == (None, None)
    assert GCAL.decode_gate5_signals(json.dumps({"has_sendable_rep": None})) == (None, None)
    assert GCAL.decode_gate5_signals(json.dumps({"has_sendable_rep": True})) == (None, True)
    assert GCAL.decode_gate5_signals(json.dumps({"has_sendable_rep": False})) == (None, False)
    rec_null = GCAL.gate5_label_record(rec_key="d:s", district_id="d", tier="A", sort_score=0.9,
                                       primary_label="target_absent", status="labeled",
                                       created_at="t", has_sendable_rep=None)
    assert rec_null["auto_recommendation"] == "accept" and rec_null["agreed"] is False
    for bad in ("garbage", "false", "true", 0, 1, [], {}):
        with pytest.raises(ValueError):
            GCAL.decode_gate5_signals(json.dumps({"has_sendable_rep": bad}))
        for tier in ("A", "X"):
            with pytest.raises(ValueError):
                GCAL.gate5_label_record(rec_key="d:s", district_id="d", tier=tier, sort_score=0.9,
                                        primary_label="target_absent", status="labeled",
                                        created_at="t", has_sendable_rep=bad)
    for broken in ("", "   ", "{", "[1, 2]", "123", '{"has_sendable_rep": NaN}', '{"score": Infinity}'):
        with pytest.raises(ValueError):
            GCAL.decode_gate5_signals(broken)


def test_gate5_delegates_to_release_core_with_no_second_tier_table(monkeypatch):
    # #1149: no private tier table in gate_calibration; auto recommendation comes from release_core.
    assert not hasattr(GCAL, "_TIER_TO_AUTO")
    seen = []
    real = REL.release_core

    def spy(*args, **kwargs):
        seen.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(GCAL.REL, "release_core", spy)
    to_auto = {"send": "accept", "hold": "escalate", "reject": "reject"}
    expected_calls = []
    for tier, csy, has_rep in itertools.product(("A", "B", "C", "D"), (None, "2012-13", "2024-25"), (True, False)):
        expected_calls.append((None, False, tier, csy, has_rep))
        rec = GCAL.gate5_label_record(rec_key="d:p", district_id="d", tier=tier, sort_score=0.5,
                                      primary_label="target_absent", status="labeled",
                                      created_at="t", content_school_year=csy, has_sendable_rep=has_rep)
        expected = to_auto[real(None, False, tier, csy, has_rep)[0]]
        assert rec["auto_recommendation"] == expected, (tier, csy, has_rep)
    assert seen == expected_calls


def test_ingest_carries_has_sendable_rep_in_signals_json(monkeypatch, tmp_path):
    # #1149: Stage-5 ingest stores has_sendable_rep in signals_json using release.best_send so
    # save_label needs no second DB read.
    monkeypatch.setattr(BS, "ingest_cross_stage_cache", lambda *a, **k: None)
    monkeypatch.setattr(BS, "delete_district_signal_rows", lambda *a, **k: None)
    monkeypatch.setattr(BS, "load_candidates", lambda ddir: {})
    monkeypatch.setattr(BS, "HARVEST_SLICES_DIR", tmp_path / "slices")
    monkeypatch.setattr(SSAMP, "band_rosters_for_district",
                        lambda did, year=None: {b: {"slot_recs": []} for b in ("elementary", "middle", "high")})

    class _FakeRes:
        def fetchall(self):
            return []

    class _FakeSess:
        def __init__(self):
            self.rows = []

        def execute(self, stmt, params=None):
            if str(stmt).startswith("INSERT INTO record"):
                self.rows.append(params)
            return _FakeRes()

    def _run_ingest(name, *, usable_text, chrome_only=False):
        did = "9911490"
        ddir = tmp_path / name / f"{did}_d"
        rdir = ddir / "captures" / "h0"
        rdir.mkdir(parents=True)
        (ddir / "discovery.json").write_text(json.dumps(
            {"district_id": did, "name": "D", "state": "AK", "schools": []}))
        body = "Bell schedule 8:00 AM - 3:00 PM " * 10
        (rdir / "page.txt").write_text(body)
        if chrome_only:
            (rdir / "page.header.txt").write_text(body)
        (ddir / "captures.json").write_text(json.dumps(
            [{"hash": "h0", "url": "http://d.org/a", "ok": True, "kind": "html", "files": {"txt": "page.txt"}}]))
        (ddir / "processed.json").write_text(json.dumps(
            [{"hash": "h0", "url": "http://d.org/a", "usable": usable_text,
              "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": len(body),
                         "n_times": 20, "usable": usable_text}]}]))
        sess = _FakeSess()
        BS.ingest_district(sess, ddir, splits=set(), batches={}, nces={})
        (row,) = sess.rows
        return json.loads(row["signals_json"])

    assert _run_ingest("with_rep", usable_text=True)["has_sendable_rep"] is True
    assert _run_ingest("unusable_only", usable_text=False)["has_sendable_rep"] is False
    assert _run_ingest("chrome_only", usable_text=False, chrome_only=True)["has_sendable_rep"] is False


def test_gate5_returns_none_when_there_is_no_terminal_decision():
    # unlabeled status, missing label, and an off-axis label are all "no calibration data point".
    assert GCAL.gate5_label_record(rec_key="d:4", district_id="d", tier="B", sort_score=0.5,
                                   primary_label=None, status="unlabeled", created_at="t") is None
    assert GCAL.gate5_label_record(rec_key="d:5", district_id="d", tier="A", sort_score=0.5,
                                   primary_label=None, status="labeled", created_at="t") is None
    assert GCAL.gate5_label_record(rec_key="d:6", district_id="d", tier="A", sort_score=0.5,
                                   primary_label="some_new_shape", status="labeled", created_at="t") is None


def test_gate5_unsure_is_a_hedge_never_a_confident_decision():
    # #218 review: the console's "Mark reviewed — unsure" button can POST a STALE primary_label (the
    # radio the human selected before reconsidering stays checked). status is a WHITELIST — only
    # "labeled" is a confident decision; "unsure" (or any future status) must never enter the corpus.
    assert GCAL.gate5_label_record(rec_key="d:7", district_id="d", tier="D", sort_score=0.1,
                                   primary_label="school_bell_table", status="unsure",
                                   created_at="t") is None


def test_gate6_is_accept_only_with_the_n_send_proxy():
    r = GCAL.gate6_dispatch_record(handoff_hash="abc123", district_id="d1", n_send=3, state="CA",
                                   created_at="t")
    assert r["gate"] == "gate@6" and r["item_id"] == "abc123:d1"   # handoff-scoped -> re-dispatches distinct
    assert r["proxy_name"] == "n_send" and r["proxy_value"] == 3.0
    assert r["human_decision"] == "accept" and r["auto_recommendation"] == "accept" and r["agreed"] is True
    # n_send == 0 -> auto would NOT dispatch, but the human did -> disagreement captured
    assert GCAL.gate6_dispatch_record(handoff_hash="abc", district_id="d", n_send=0,
                                      created_at="t")["agreed"] is False


def test_gate7_uses_the_council_agreement_ratio_and_skips_pending():
    r = GCAL.gate7_request_record(request_id=5, district_id="d", status="approved",
                                  n_accepted=4, n_unresolved=1, band="high", state="WI",
                                  run_kind="production", created_at="t")
    assert r["gate"] == "gate@7" and r["item_id"] == "request:5"
    assert r["proxy_name"] == "council_agreement" and r["proxy_value"] == 0.8   # 4/(4+1)
    assert r["human_decision"] == "accept" and r["school_level"] == "high" and r["run_kind"] == "production"
    assert GCAL.gate7_request_record(request_id=6, district_id="d", status="rejected",
                                     n_accepted=1, n_unresolved=1, created_at="t")["human_decision"] == "reject"
    # 'pending' reopen is not a terminal decision; a zero-fact extraction -> None proxy (not a crash)
    assert GCAL.gate7_request_record(request_id=7, district_id="d", status="pending",
                                     n_accepted=0, n_unresolved=0, created_at="t") is None
    assert GCAL.gate7_request_record(request_id=8, district_id="d", status="approved",
                                     n_accepted=0, n_unresolved=0, created_at="t")["proxy_value"] is None


def test_gate8_decision_record_maps_disposition_to_human_decision():
    # REQ-126: auto_recommendation is ALWAYS None (gate@8 has no auto policy yet) — 'agreed' is
    # therefore undefined for every gate@8 row, by design, not an oversight.
    approved = GCAL.gate8_decision_record(district_id="d", disposition="approved", min_coverage=0.44,
                                          state="PA", run_kind="production", created_at="t")
    assert approved["gate"] == "gate@8" and approved["item_id"] == "district:d"
    assert approved["proxy_name"] == "min_band_coverage" and approved["proxy_value"] == 0.44
    assert approved["human_decision"] == "accept" and approved["auto_recommendation"] is None
    assert approved["agreed"] is None and approved["state"] == "PA"
    sent_back = GCAL.gate8_decision_record(district_id="d", disposition="sent_back", min_coverage=0.12,
                                           created_at="t")
    assert sent_back["human_decision"] == "reject"


def test_gate8_decision_record_returns_none_on_a_non_terminal_disposition():
    assert GCAL.gate8_decision_record(district_id="d", disposition="pending", min_coverage=0.5,
                                      created_at="t") is None


# ============================= gate@8 endpoint wiring (DB-free, fake session) =============================
def _decide(monkeypatch, disposition, min_coverage=0.75):
    """Drives the real /api/aggregate/decision/{id} endpoint with a monkeypatched closing-argument
    assembly (test_stage8_api.py's own pattern) and a fake session — proving the endpoint's WIRING
    (gate8_decision_record built + record_calibration called on approve/send-back), not re-testing
    closing_argument's own logic (test_closing_argument.py's job) or approval.record_decision's own
    logic (test_stage8_approval.py's job)."""
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400,
          "satisfied": {"satisfied": True},
          "sampling": {"coverage": min_coverage}, "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV.APV8, "record_decision", lambda *a, **k: 42)
    monkeypatch.setattr(SRV, "_backup_stage8_approvals", lambda con: 0)
    # #682: an approval now FIRES the Stage-9 write. Stub it — this test is about the calibration
    # wiring, and an unstubbed write would reach both real DBs from a DB-free test.
    monkeypatch.setattr(SRV, "_incorporate_after_approval", lambda did, **kw: {"status": "stubbed"})
    monkeypatch.setattr(SRV.INC9, "approval_shadow_plan", lambda *_: None)
    calls = []
    monkeypatch.setattr(SRV.CAL, "record_calibration", lambda con, rec: calls.append(rec))
    # #1420: approval acquires the per-district xact lock before loading facts / reading district meta.
    _use(monkeypatch, _Con(([_Result()] if disposition == "approved" else []) + [_Result(rows=[{"name": "Test District", "state": "PA"}])]))
    live_fp = SRV.CA8.fingerprint(ca)
    r = _client.post(f"/api/aggregate/decision/D1",
                     json={"disposition": disposition, "expected_fingerprint": live_fp,
                           "reason": "thin coverage" if disposition == "sent_back" else None})
    assert r.status_code == 200
    return calls


def test_gate8_approve_writes_calibration_event(monkeypatch):
    calls = _decide(monkeypatch, "approved", min_coverage=0.75)
    assert len(calls) == 1
    rec = calls[0]
    assert rec["gate"] == "gate@8" and rec["item_id"] == "district:D1"
    assert rec["human_decision"] == "accept" and rec["proxy_value"] == 0.75 and rec["state"] == "PA"


def test_gate8_send_back_writes_calibration_event(monkeypatch):
    calls = _decide(monkeypatch, "sent_back", min_coverage=0.20)
    assert len(calls) == 1
    assert calls[0]["human_decision"] == "reject" and calls[0]["proxy_value"] == 0.20


# ============================= govdb integration (real write paths) =============================
ZZ = "ZZCAL"


def _cleanup(con):
    con.execute(text("DELETE FROM calibration_event WHERE district_id LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM representation WHERE rec_key LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM label WHERE rec_key LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM record WHERE district_id LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM district_target WHERE district_id LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM district WHERE district_id LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM extraction_request WHERE district_id LIKE :p"), {"p": f"{ZZ}%"})
    con.execute(text("DELETE FROM extraction WHERE district_id LIKE :p"), {"p": f"{ZZ}%"})


@pytest.fixture
def client(tmp_path, monkeypatch):
    try:
        gdb.get_engine().connect().close()
    except Exception as e:
        pytest.skip(f"governance Postgres unavailable: {type(e).__name__}: {e}")
    from fastapi.testclient import TestClient
    from infrastructure.acquisition.process_governance import server
    from infrastructure.acquisition.stage5_filter import build_signals as BS
    monkeypatch.setattr(server, "LABELS_JSON", tmp_path / "labels.json")
    gdb.init_precious_schema()                 # creates calibration_event too (PR #217)
    with gdb.session_scope() as con:
        BS.ensure_signal_schema(con)
        _cleanup(con)
    try:
        yield TestClient(server.app)
    finally:
        with gdb.session_scope() as con:
            _cleanup(con)


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_label_writes_a_calibration_row(client):
    did, rk = ZZ + "D", ZZ + "D:r"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ',:s)"),
                    {"d": did, "s": "WI"})
        con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score, is_cluster_rep)
            VALUES (:rk,:d,'http://z','D',0.11,1)"""), {"rk": rk, "d": did})
        con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk})
    # human labels the tier-D record a TARGET (accept) — a false negative auto would have made
    r = client.post(f"/api/label/{rk}", json={"primary_label": "school_bell_table", "status": "labeled"})
    assert r.status_code == 200
    with gdb.session_scope() as con:
        row = con.execute(text(
            """SELECT gate, proxy_name, proxy_value, human_decision, auto_recommendation, agreed, state
               FROM calibration_event WHERE item_id = :rk"""), {"rk": rk}).mappings().one()
    assert row["gate"] == "gate@5" and row["proxy_name"] == "sort_score" and row["proxy_value"] == 0.11
    assert row["human_decision"] == "accept" and row["auto_recommendation"] == "reject"
    assert row["agreed"] is False and row["state"] == "WI"


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_label_uses_stored_has_sendable_rep_and_preserves_missing_tier(client):
    # #1149 end-to-end through /api/label/{rec_key}: rep-less tier A logs auto='reject' (agreeing
    # with target_absent), sendable/pre-reingest tier A stays 'accept', and missing tier stays None.
    did = ZZ + "R"
    cases = [
        (f"{did}:no_rep", "A", json.dumps({"has_sendable_rep": False}), "reject", True),
        (f"{did}:has_rep", "A", json.dumps({"has_sendable_rep": True}), "accept", False),
        (f"{did}:legacy", "A", json.dumps({}), "accept", False),
        (f"{did}:no_tier", None, json.dumps({"has_sendable_rep": False}), None, None),
    ]
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','WI')"), {"d": did})
        for rk, tier, sig_json, _, _ in cases:
            con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score,
                signals_json, is_cluster_rep) VALUES (:rk,:d,'http://z',:t,0.9,:sj,1)"""),
                {"rk": rk, "d": did, "t": tier, "sj": sig_json})
            con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk})
    for rk, _, _, exp_auto, exp_agreed in cases:
        r = client.post(f"/api/label/{rk}", json={"primary_label": "target_absent", "status": "labeled"})
        assert r.status_code == 200
        with gdb.session_scope() as con:
            row = con.execute(text(
                "SELECT auto_recommendation, agreed FROM calibration_event WHERE item_id = :rk"),
                {"rk": rk}).mappings().one()
        assert row["auto_recommendation"] == exp_auto and row["agreed"] is exp_agreed, rk


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_label_survives_pure_calibration_exception(client, monkeypatch, capsys):
    # #1149: a failure in the pure calibration-building step must never roll back a new label
    # or an edit to a previously labeled row; omit the event and surface a diagnostic instead.
    did = ZZ + "E"
    rk_new, rk_edit = f"{did}:new", f"{did}:edit"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','WI')"), {"d": did})
        for rk in (rk_new, rk_edit):
            con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score,
                signals_json, is_cluster_rep) VALUES (:rk,:d,'http://z','A',0.9,:sj,1)"""),
                {"rk": rk, "d": did, "sj": json.dumps({"has_sendable_rep": False})})
        con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk_new})
        con.execute(text("""INSERT INTO label (rec_key, primary_label, note, status)
            VALUES (:rk,'school_bell_table','before','labeled')"""), {"rk": rk_edit})

    def _boom(*args, **kwargs):
        raise RuntimeError("cal")

    monkeypatch.setattr(GCAL.REL, "release_core", _boom)
    no_raise_client = TestClient(SRV.app, raise_server_exceptions=False)

    r1 = no_raise_client.post(f"/api/label/{rk_new}",
                              json={"primary_label": "target_absent", "status": "labeled"})
    r2 = no_raise_client.post(f"/api/label/{rk_edit}",
                              json={"primary_label": "target_absent", "note": "after", "status": "labeled"})
    assert r1.status_code == 200 and r2.status_code == 200
    out = capsys.readouterr().out
    assert "[gate5-cal]" in out and rk_new in out and rk_edit in out

    with gdb.session_scope() as con:
        l1 = con.execute(text("SELECT status, primary_label FROM label WHERE rec_key=:rk"),
                         {"rk": rk_new}).fetchone()
        l2 = con.execute(text("SELECT status, primary_label, note FROM label WHERE rec_key=:rk"),
                         {"rk": rk_edit}).fetchone()
        n_cal = con.execute(text("SELECT COUNT(*) FROM calibration_event WHERE district_id=:d"),
                            {"d": did}).scalar()
    assert l1 == ("labeled", "target_absent")
    assert l2 == ("labeled", "target_absent", "after")
    assert n_cal == 0


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_label_handles_malformed_signals_invalid_flag_and_unknown_tier(client, capsys):
    # #1149: malformed/empty signals_json, NaN constants, and present non-null non-bool has_sendable_rep
    # must keep the label, record NO calibration event, and log a diagnostic; SQL NULL, absent key ({}),
    # and JSON null keep the legacy fallback; unknown tier stays unscored.
    did = ZZ + "M"
    skip_rows = [
        (f"{did}:badjson", "A", "{"),
        (f"{did}:empty", "A", ""),
        (f"{did}:nan", "A", '{"has_sendable_rep": NaN}'),
        (f"{did}:garbage", "A", json.dumps({"has_sendable_rep": "garbage"})),
        (f"{did}:strfalse", "A", json.dumps({"has_sendable_rep": "false"})),
        (f"{did}:intzero", "A", json.dumps({"has_sendable_rep": 0})),
    ]
    fallback_rows = [
        (f"{did}:sqlnull", "A", None, "accept", False),
        (f"{did}:legacy", "A", "{}", "accept", False),
        (f"{did}:nullflag", "A", json.dumps({"has_sendable_rep": None}), "accept", False),
        (f"{did}:tierx", "X", "{}", None, None),
    ]
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','WI')"), {"d": did})
        for rk, tier, sj in [(r[0], r[1], r[2]) for r in skip_rows] + [(r[0], r[1], r[2]) for r in fallback_rows]:
            con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score,
                signals_json, is_cluster_rep) VALUES (:rk,:d,'http://z',:t,0.9,:sj,1)"""),
                {"rk": rk, "d": did, "t": tier, "sj": sj})
            con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk})

    no_raise_client = TestClient(SRV.app, raise_server_exceptions=False)
    for rk, _, _ in skip_rows:
        r = no_raise_client.post(f"/api/label/{rk}",
                                 json={"primary_label": "target_absent", "status": "labeled"})
        assert r.status_code == 200, rk
    out = capsys.readouterr().out
    for rk, _, _ in skip_rows:
        assert "[gate5-cal]" in out and rk in out, rk

    for rk, _, _, _, _ in fallback_rows:
        r = no_raise_client.post(f"/api/label/{rk}",
                                 json={"primary_label": "target_absent", "status": "labeled"})
        assert r.status_code == 200, rk

    with gdb.session_scope() as con:
        for rk, _, _ in skip_rows:
            lbl = con.execute(text("SELECT status, primary_label FROM label WHERE rec_key=:rk"),
                              {"rk": rk}).fetchone()
            n_cal = con.execute(text("SELECT COUNT(*) FROM calibration_event WHERE item_id=:rk"),
                                {"rk": rk}).scalar()
            assert lbl == ("labeled", "target_absent") and n_cal == 0, rk
        for rk, _, _, exp_auto, exp_agreed in fallback_rows:
            ev = con.execute(text("SELECT auto_recommendation, agreed FROM calibration_event WHERE item_id=:rk"),
                             {"rk": rk}).mappings().one()
            assert ev["auto_recommendation"] == exp_auto and ev["agreed"] is exp_agreed, rk


@pytest.mark.integration
@pytest.mark.govdb
def test_has_sendable_rep_preserves_release_fingerprint_and_handoff_hash(client, monkeypatch, tmp_path):
    # #1149: adding has_sendable_rep to signals_json must NOT change the release data fingerprint or
    # frozen handoff hash for unchanged input; a real content change must still move both.
    monkeypatch.setattr(BS, "ingest_cross_stage_cache", lambda *a, **k: None)
    monkeypatch.setattr(BS, "load_candidates", lambda ddir: {})
    monkeypatch.setattr(BS, "HARVEST_SLICES_DIR", tmp_path / "slices")
    monkeypatch.setattr(SSAMP, "band_rosters_for_district",
                        lambda did, year=None: {b: {"slot_recs": []} for b in ("elementary", "middle", "high")})

    did = ZZ + "F"
    ddir = tmp_path / f"{did}_d"
    rdir = ddir / "captures" / "h0"
    rdir.mkdir(parents=True)
    (ddir / "discovery.json").write_text(json.dumps(
        {"district_id": did, "name": "ZZ Fingerprint", "state": "AK", "schools": []}))
    body = "Bell schedule 8:00 AM - 3:00 PM " * 10
    (rdir / "page.txt").write_text(body)
    (ddir / "captures.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "ok": True, "kind": "html", "files": {"txt": "page.txt"}}]))
    (ddir / "processed.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "usable": True,
          "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": len(body),
                     "n_times": 20, "usable": True}]}]))

    councils = C6.load_configs()
    cost_model = COST6.load_cost_model()

    # Initial ingest, then strip only has_sendable_rep to simulate a pre-#1149 legacy row.
    with gdb.session_scope() as con:
        BS.ingest_district(con, ddir, splits=set(), batches={}, nces={})
        row = con.execute(text("SELECT rec_key, signals_json FROM record WHERE district_id=:d"),
                          {"d": did}).mappings().one()
        legacy_sig = json.loads(row["signals_json"])
        assert legacy_sig.pop("has_sendable_rep") is True
        con.execute(text("UPDATE record SET signals_json=:sj WHERE rec_key=:rk"),
                    {"sj": json.dumps(legacy_sig), "rk": row["rec_key"]})
        con.execute(text("UPDATE label SET primary_label='school_bell_table', note='keep', status='labeled' "
                         "WHERE rec_key=:rk"), {"rk": row["rec_key"]})
        con.commit()

    def _measure():
        with gdb.session_scope() as con:
            fp = REL.district_fingerprints(con, did)
            bundle = BR.release_bundle(con, [did], councils=councils, cost_model=cost_model)
            frozen = HND.freeze(bundle.package, councils, {did: fp})
            raw_sig = con.execute(text("SELECT signals_json FROM record WHERE district_id=:d"),
                                  {"d": did}).scalar()
        return fp, frozen["handoff_hash"], json.loads(raw_sig)

    fp_legacy, hash_legacy, sig_legacy = _measure()
    assert "has_sendable_rep" not in sig_legacy

    # Re-ingest identical input: has_sendable_rep is now stored, but data fingerprint & handoff hash match.
    with gdb.session_scope() as con:
        BS.ingest_district(con, ddir, splits=set(), batches={}, nces={})
        con.commit()
    fp_reingest, hash_reingest, sig_reingest = _measure()
    assert sig_reingest["has_sendable_rep"] is True
    assert fp_reingest == fp_legacy
    assert hash_reingest == hash_legacy

    # Control: a real content change still moves both the release data fingerprint and frozen handoff hash.
    changed_body = "2025-26 Elementary Bell Schedule 8:15 AM - 2:45 PM " * 12
    (rdir / "page.txt").write_text(changed_body)
    (ddir / "processed.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "usable": True,
          "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": len(changed_body),
                     "n_times": 24, "usable": True}]}]))
    with gdb.session_scope() as con:
        BS.ingest_district(con, ddir, splits=set(), batches={}, nces={})
        con.commit()
    fp_changed, hash_changed, _ = _measure()
    assert fp_changed["data"] != fp_legacy["data"]
    assert hash_changed != hash_legacy


@pytest.mark.integration
@pytest.mark.govdb
def test_ingest_to_loader_has_sendable_rep_parity(client, monkeypatch, tmp_path):
    # #1149: real PostgreSQL ingest -> load_district_records round-trip across unusable -> usable ->
    # unusable re-ingests keeps stored signals_json['has_sendable_rep'] in parity with live best_send.
    monkeypatch.setattr(BS, "ingest_cross_stage_cache", lambda *a, **k: None)
    monkeypatch.setattr(BS, "load_candidates", lambda ddir: {})
    monkeypatch.setattr(BS, "HARVEST_SLICES_DIR", tmp_path / "slices")
    monkeypatch.setattr(SSAMP, "band_rosters_for_district",
                        lambda did, year=None: {b: {"slot_recs": []} for b in ("elementary", "middle", "high")})

    did = ZZ + "I"
    ddir = tmp_path / f"{did}_d"
    rdir = ddir / "captures" / "h0"
    rdir.mkdir(parents=True)
    (ddir / "discovery.json").write_text(json.dumps(
        {"district_id": did, "name": "ZZ Ingest", "state": "AK", "schools": []}))
    body = "Bell schedule 8:00 AM - 3:00 PM " * 10
    (rdir / "page.txt").write_text(body)
    (ddir / "captures.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "ok": True, "kind": "html", "files": {"txt": "page.txt"}}]))

    for expected in (False, True, False):
        (ddir / "processed.json").write_text(json.dumps(
            [{"hash": "h0", "url": "http://d.org/a", "usable": expected,
              "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": len(body),
                         "n_times": 20, "usable": expected}]}]))
        with gdb.session_scope() as con:
            BS.ingest_district(con, ddir, splits=set(), batches={}, nces={})
            con.commit()
        with gdb.session_scope() as con:
            (rec,) = REL.load_district_records(con, did)
        live_sendable = bool(REL.best_send(rec["reps"], rec["signals"], {}))
        assert rec["signals"]["has_sendable_rep"] is expected
        assert live_sendable is expected


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_unlabeled_writes_no_calibration_row(client):
    did, rk = ZZ + "U", ZZ + "U:r"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','CA')"), {"d": did})
        con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score, is_cluster_rep)
            VALUES (:rk,:d,'http://z','B',0.5,1)"""), {"rk": rk, "d": did})
        con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk})
    r = client.post(f"/api/label/{rk}", json={"status": "unlabeled"})   # a no-decision save
    assert r.status_code == 200
    with gdb.session_scope() as con:
        n = con.execute(text("SELECT COUNT(*) FROM calibration_event WHERE item_id=:rk"), {"rk": rk}).scalar()
    assert n == 0


@pytest.mark.integration
@pytest.mark.govdb
def test_gate6_dispatch_writes_a_calibration_row_per_district(gov_session):
    gdb.init_precious_schema()   # ensure state_event + calibration_event exist
    # record shapes mirror package.assemble_record: a real send (non-empty reps), a hold, and the
    # PHANTOM send (#218 review: decision="send" but ";no-usable-rep" -> reps=[] — dispatched NOTHING,
    # must not count toward the n_send proxy).
    doc = {"handoff_hash": "zzhash", "districts": [
        {"district_id": ZZ + "6", "records": [
            {"rec_key": "a", "decision": "send", "reps": [{"file": "x.txt", "councils": ["c1"]}]},
            {"rec_key": "b", "decision": "hold", "reps": []},
            {"rec_key": "c", "decision": "send", "reps": []}]}],   # the phantom
        "fingerprints": {}}
    metas = {ZZ + "6": {"name": "ZZ Six", "state": "TX", "labeled_topology": "per_school"}}
    BR._record_dispatched_events(gov_session, doc, actor="zz-test", metas=metas)
    row = gov_session.execute(text(
        """SELECT gate, proxy_name, proxy_value, human_decision, state FROM calibration_event
           WHERE item_id = :it"""), {"it": f"zzhash:{ZZ}6"}).mappings().one()
    assert row["gate"] == "gate@6" and row["proxy_name"] == "n_send"
    assert row["proxy_value"] == 1.0    # only the record that actually dispatched a rep counts
    assert row["human_decision"] == "accept" and row["state"] == "TX"
    # the existing dispatched state_event is still written alongside (same transaction, not displaced)
    ev = gov_session.execute(text(
        "SELECT COUNT(*) FROM state_event WHERE district_id=:d AND checkpoint='gate@6'"),
        {"d": ZZ + "6"}).scalar()
    assert ev == 1


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_cascade_logs_exactly_one_row_for_the_representative(client):
    # #218 review, DECIDED invariant: a label cascading to cluster members logs ONE calibration row —
    # the representative the human actually looked at. Members are near-duplicates; logging them too
    # would pseudo-replicate one human judgment N times in rule-of-three math that assumes independent
    # trials. This test pins the invariant so a cascade/hook refactor can't silently flip it.
    did, rep, mem = ZZ + "C", ZZ + "C:rep", ZZ + "C:mem"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','MN')"), {"d": did})
        con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score,
            cluster_id, is_cluster_rep) VALUES (:rk,:d,'http://z/rep','A',0.9,'zzclu',1)"""),
            {"rk": rep, "d": did})
        con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score,
            cluster_id, is_cluster_rep) VALUES (:rk,:d,'http://z/mem','D',0.1,'zzclu',0)"""),
            {"rk": mem, "d": did})
        for rk in (rep, mem):
            con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk})
    r = client.post(f"/api/label/{rep}", json={"primary_label": "school_bell_table", "status": "labeled"})
    assert r.status_code == 200 and r.json()["cascaded"] == 1          # the member got the label...
    with gdb.session_scope() as con:
        rows = con.execute(text(
            "SELECT item_id FROM calibration_event WHERE district_id = :d"), {"d": did}).scalars().all()
        mem_label = con.execute(text(
            "SELECT primary_label FROM label WHERE rec_key = :rk"), {"rk": mem}).scalar()
    assert mem_label == "school_bell_table"
    assert rows == [rep]                                               # ...but only the rep is calibrated


@pytest.mark.integration
@pytest.mark.govdb
def test_gate5_unsure_with_stale_label_writes_no_calibration_row(client):
    # #218 review: the console's unsure button can POST {primary_label: <stale>, status: "unsure"} —
    # driven end-to-end here to pin that the hedge never reaches the corpus.
    did, rk = ZZ + "S", ZZ + "S:r"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','OR')"), {"d": did})
        con.execute(text("""INSERT INTO record (rec_key, district_id, url, tier, sort_score, is_cluster_rep)
            VALUES (:rk,:d,'http://z','D',0.2,1)"""), {"rk": rk, "d": did})
        con.execute(text("INSERT INTO label (rec_key, status) VALUES (:rk,'unlabeled')"), {"rk": rk})
    r = client.post(f"/api/label/{rk}", json={"primary_label": "school_bell_table", "status": "unsure"})
    assert r.status_code == 200
    with gdb.session_scope() as con:
        n = con.execute(text("SELECT COUNT(*) FROM calibration_event WHERE item_id=:rk"), {"rk": rk}).scalar()
    assert n == 0


@pytest.mark.integration
@pytest.mark.govdb
def test_gate7_review_with_no_extraction_row_logs_a_null_proxy(client):
    # #218 review: an open request with NO matching extraction row (stale/manually-seeded) must still
    # log the human decision — with proxy_value NULL — driven through the real endpoint end-to-end.
    from infrastructure.acquisition.stage7_extract.models import ExtractionRequest
    did = ZZ + "N"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','VT')"), {"d": did})
        req = ExtractionRequest(district_id=did, handoff_hash="zznone", altitude="representation",
                                route="7->6", target="a", band="middle", reason="stale", status="pending")
        con.add(req)
        con.flush()
        rid = req.request_id
    r = client.post(f"/api/extract/request/{rid}", json={"status": "rejected", "actor": "zz-test"})
    assert r.status_code == 200
    with gdb.session_scope() as con:
        row = con.execute(text(
            """SELECT proxy_value, human_decision, run_kind FROM calibration_event
               WHERE item_id = :it"""), {"it": f"request:{rid}"}).mappings().one()
    assert row["proxy_value"] is None and row["human_decision"] == "reject" and row["run_kind"] is None


@pytest.mark.integration
@pytest.mark.govdb
def test_gate7_request_review_writes_a_calibration_row(client):
    from infrastructure.acquisition.stage7_extract.models import Extraction, ExtractionRequest
    did = ZZ + "7"
    with gdb.session_scope() as con:
        con.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','NY')"), {"d": did})
        con.add(Extraction(handoff_hash="zz7hash", district_id=did, run_kind="production",
                           n_accepted=3, n_unresolved=1))                      # ORM defaults fill the NOT NULLs
        # a NEWER probe run against the same handoff (#218 review: #148 — its stats must NOT displace
        # the production run's in the calibration proxy, despite the higher extraction_id)
        con.add(Extraction(handoff_hash="zz7hash", district_id=did, run_kind="probe",
                           n_accepted=0, n_unresolved=9))
        req = ExtractionRequest(district_id=did, handoff_hash="zz7hash", altitude="representation",
                                route="7->6", target="a", band="high", reason="need alt rep", status="pending")
        con.add(req)
        con.flush()
        rid = req.request_id
    r = client.post(f"/api/extract/request/{rid}", json={"status": "approved", "actor": "zz-test"})
    assert r.status_code == 200
    with gdb.session_scope() as con:
        row = con.execute(text(
            """SELECT gate, proxy_name, proxy_value, human_decision, school_level, run_kind, state
               FROM calibration_event WHERE item_id = :it"""), {"it": f"request:{rid}"}).mappings().one()
    assert row["gate"] == "gate@7" and row["proxy_name"] == "council_agreement"
    assert row["proxy_value"] == 0.75 and row["human_decision"] == "accept"   # 3/(3+1)
    assert row["school_level"] == "high" and row["run_kind"] == "production" and row["state"] == "NY"
