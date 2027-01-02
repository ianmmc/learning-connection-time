"""Stage 7 governance persistence (REQ-117, slice 3): extraction + school_fact rows + the stage=7
state_event, written on a caller session so the rollback fixture isolates it. No paid calls — a
synthetic run dict stands in for `run_council`'s output. govdb-marked (needs the governance DB)."""
import json

import pytest

pytestmark = pytest.mark.govdb

from sqlalchemy import text  # noqa: E402
from infrastructure.acquisition.common import db as gdb  # noqa: E402
from infrastructure.acquisition.process_governance import stage7_run as R7  # noqa: E402


def _synthetic_run():
    return {
        "handoff_hash": "testhash7",
        "districts": {
            "ZZTEST01": {
                "district_id": "ZZTEST01", "name": "Testville", "state": "IA", "n_reps": 1, "n_judged": 1,
                "telemetry": {"calls": 3, "judge_calls": 1, "errors": 0,
                              "prompt_tokens": 100, "completion_tokens": 40, "cost_usd": 0.0012},
                "accepted": [
                    {"band": "elementary", "school": "brick mill", "start": "09:10", "end": "15:50",
                     "gross": 400, "models": ["google/gemini-2.5-flash-lite",
                                              "mistralai/mistral-small-24b-instruct-2501"],
                     "method": "council_agree", "rec_key": "ZZTEST01:abc123", "source_file": "pdftotext.txt"},
                ],
                "unresolved": [
                    {"band": "high", "school": "special program", "reason": "disagree",
                     "starts": {"m1": "08:00", "m2": "08:20"}, "ends": {"m1": "15:00", "m2": "14:40"},
                     "rec_key": "ZZTEST01:abc123", "source_file": "pdftotext.txt"},
                ],
            }
        },
        "telemetry": {"calls": 3, "judge_calls": 1, "errors": 0,
                      "prompt_tokens": 100, "completion_tokens": 40, "cost_usd": 0.0012},
    }


def test_persist_writes_extraction_facts_and_event(gov_session):
    gdb.init_precious_schema()   # ensure extraction/school_fact exist (committed DDL, harmless)
    s = gov_session

    summ = R7.persist_run_session(s, _synthetic_run(), created_by="zz-test", receipt_path="/tmp/r.json")
    s.flush()

    assert summ["n_facts"] == 2
    eid = summ["districts"][0]["extraction_id"]

    ex = s.execute(text("SELECT district_id, n_accepted, n_unresolved, cost_usd, receipt_path, "
                        "created_by, run_kind FROM extraction WHERE extraction_id = :e"), {"e": eid}).one()
    assert ex.district_id == "ZZTEST01"
    assert ex.n_accepted == 1 and ex.n_unresolved == 1
    assert abs(ex.cost_usd - 0.0012) < 1e-9 and ex.created_by == "zz-test"
    assert ex.run_kind == "production"    # #148: a run with no run_kind persists as production

    facts = s.execute(text("SELECT band, school, status, gross_minutes, method, models_json, "
                           "detail_json FROM school_fact WHERE extraction_id = :e ORDER BY status"),
                      {"e": eid}).all()
    assert len(facts) == 2
    accepted = [f for f in facts if f.status == "accepted"][0]
    assert accepted.band == "elementary" and accepted.gross_minutes == 400
    assert accepted.method == "council_agree"
    assert "gemini" in accepted.models_json
    unresolved = [f for f in facts if f.status == "unresolved"][0]
    assert unresolved.school == "special program" and unresolved.method == "disagree"
    assert json.loads(unresolved.detail_json)["starts"]["m2"] == "08:20"

    ev = s.execute(text("SELECT stage, stage_name, event_type, note, state FROM state_event "
                        "WHERE district_id = 'ZZTEST01' AND event_type = 'extracted'")).one()
    assert ev.stage == 7 and ev.stage_name == "extract" and ev.note == "testhash7"
    assert ev.state == "IA"    # #165: the extract event must carry the district state


def test_persist_records_mode_stability_skip_count(gov_session):
    """#120: an early-exited district's skipped-rep count lands on the extraction row (the console's
    skip note reads it — a band's n must not read as 'capture only found n'). No skips ⇒ 0."""
    gdb.init_precious_schema()
    s = gov_session
    run = _synthetic_run()
    pd = run["districts"]["ZZTEST01"]
    pd["skipped_reps"] = [{"rec_key": "ZZTEST01:s1", "file": "a.txt", "kind": "text",
                           "council_id": "lc", "reason": "mode_stable"},
                          {"rec_key": "ZZTEST01:s2", "file": "b.txt", "kind": "text",
                           "council_id": "lc", "reason": "mode_stable"}]
    pd["early_exit"] = {"reason": "mode_stable", "after_rep": 1, "n_reps_skipped": 2,
                        "stable_bands": ["elementary"]}
    summ = R7.persist_run_session(s, run, created_by="zz-test")
    s.flush()
    eid = summ["districts"][0]["extraction_id"]
    assert s.execute(text("SELECT n_reps_skipped FROM extraction WHERE extraction_id = :e"),
                     {"e": eid}).scalar() == 2
    b = R7.persist_run_session(s, _synthetic_run(), created_by="zz-test")   # no skips ⇒ 0
    s.flush()
    assert s.execute(text("SELECT n_reps_skipped FROM extraction WHERE extraction_id = :e"),
                     {"e": b["districts"][0]["extraction_id"]}).scalar() == 0


def test_persist_appends_new_extraction_on_rerun(gov_session):
    gdb.init_precious_schema()
    s = gov_session
    a = R7.persist_run_session(s, _synthetic_run(), created_by="zz-test")
    s.flush()
    b = R7.persist_run_session(s, _synthetic_run(), created_by="zz-test")
    s.flush()
    # append-only: two distinct extraction rows for the same (handoff, district)
    assert a["districts"][0]["extraction_id"] != b["districts"][0]["extraction_id"]
    n = s.execute(text("SELECT COUNT(*) FROM extraction WHERE district_id='ZZTEST01' "
                       "AND handoff_hash='testhash7'")).scalar()
    assert n >= 2


def test_persist_records_probe_run_kind(gov_session):
    """#148: a probe run (run_kind='probe' in the results dict, e.g. image_handoff_variant's output)
    persists that on the extraction row so the console can exclude it."""
    gdb.init_precious_schema()
    s = gov_session
    run = _synthetic_run()
    run["handoff_hash"] = "testhash7-image"
    run["run_kind"] = "probe"
    summ = R7.persist_run_session(s, run, created_by="zz-test")
    s.flush()
    eid = summ["districts"][0]["extraction_id"]
    rk = s.execute(text("SELECT run_kind FROM extraction WHERE extraction_id = :e"), {"e": eid}).scalar()
    assert rk == "probe"


def test_console_query_excludes_probe_runs_including_non_image_suffix(gov_session):
    """#148 core fix: the gate@7 left-pane query (latest production extraction per district) must
    exclude probe runs — INCLUDING a non-'-image' variant suffix (`-vision2`) that the old
    `handoff_hash NOT LIKE '%-image'` filter silently let through, shadowing the production run."""
    gdb.init_precious_schema()
    s = gov_session
    prod = _synthetic_run(); prod["district_id"] = "ZZSHADOW"
    prod["districts"]["ZZSHADOW"] = prod["districts"].pop("ZZTEST01")
    prod["districts"]["ZZSHADOW"]["district_id"] = "ZZSHADOW"
    R7.persist_run_session(s, prod, created_by="zz-prod")
    # a LATER probe with a brand-new council suffix — higher extraction_id, would win a naive MAX()
    probe = dict(prod); probe["handoff_hash"] = "testhash7-vision2"; probe["run_kind"] = "probe"
    R7.persist_run_session(s, probe, created_by="zz-probe")
    s.flush()
    # the exact left-pane selector: latest PRODUCTION extraction per district
    row = s.execute(text(
        "SELECT e.handoff_hash, e.created_by FROM extraction e "
        "JOIN (SELECT district_id, MAX(extraction_id) mx FROM extraction "
        "      WHERE run_kind = 'production' GROUP BY district_id) L ON L.mx = e.extraction_id "
        "WHERE e.district_id = 'ZZSHADOW'")).one()
    assert row.created_by == "zz-prod" and row.handoff_hash == "testhash7"   # NOT the probe


def _run_for(district_id: str, handoff_hash: str) -> dict:
    r = _synthetic_run()
    r["handoff_hash"] = handoff_hash
    pd = r["districts"].pop("ZZTEST01")
    pd["district_id"] = district_id
    r["districts"] = {district_id: pd}
    return r


def test_run_kind_backfill_flips_legacy_image_rows(gov_session):
    """#148 migration: the idempotent backfill flips a pre-migration `-image` extraction (which the
    ADD COLUMN default stamped 'production') to 'probe', and leaves a real production row alone."""
    gdb.init_precious_schema()
    s = gov_session
    # simulate two PRE-migration rows: written with no run_kind → both default to 'production'
    # (persist fills every NOT NULL column; the raw-INSERT shortcut would trip created_at NOT NULL).
    R7.persist_run_session(s, _run_for("ZZBF", "bf0011223344"), created_by="zz")
    R7.persist_run_session(s, _run_for("ZZBF", "bf0011223344-image"), created_by="zz")
    s.flush()
    # the backfill statement from db._PRECIOUS_ALTERS (guarded → idempotent)
    for _ in range(2):   # run twice — proves the guard makes it a no-op on re-run
        s.execute(text("UPDATE extraction SET run_kind = 'probe' "
                       "WHERE handoff_hash LIKE '%-image' AND run_kind = 'production'"))
    s.flush()
    kinds = dict(s.execute(text("SELECT handoff_hash, run_kind FROM extraction WHERE district_id='ZZBF'")).all())
    assert kinds["bf0011223344"] == "production"        # real production run untouched
    assert kinds["bf0011223344-image"] == "probe"       # legacy vision probe flipped


def test_detect_and_persist_requests_dedups(gov_session, monkeypatch):
    """The request-loop persist path: NEW requests inserted, re-detect is idempotent (natural-key
    dedup), human review status preserved. DB inputs mocked so no district_target/representation setup."""
    gdb.init_precious_schema()
    s = gov_session
    # claimed elementary+high; high has no facts -> one district 7->2 request. No alternates. Both
    # bands are real (real_bands={elementary,high}), so the #175 phantom gate doesn't suppress high.
    monkeypatch.setattr(R7, "_district_request_inputs",
                        lambda sess, res, **kw: (["elementary", "high"], {"high": ["A High"]}, {}, set(),
                                           {"elementary", "high"}, None))   # 6-tuple since #694
    result = {"district_id": "ZZREQ1", "reps": [],
              "accepted": [{"band": "elementary", "school": "e"}], "unresolved": []}

    n1 = R7.detect_and_persist_requests(s, result, "hhreqtest")
    s.flush()
    assert n1 == 1
    row = s.execute(text("SELECT altitude, route, band, status FROM extraction_request "
                         "WHERE handoff_hash = 'hhreqtest'")).one()
    assert row.altitude == "district" and row.route == "7->2" and row.band == "high"
    assert row.status == "pending"

    # a human reviews it -> approved; a re-detect must NOT clobber that or duplicate
    s.execute(text("UPDATE extraction_request SET status='approved', reviewed_by='zz' "
                   "WHERE handoff_hash='hhreqtest'"))
    s.flush()
    n2 = R7.detect_and_persist_requests(s, result, "hhreqtest")
    s.flush()
    assert n2 == 0
    still = s.execute(text("SELECT status, COUNT(*) c FROM extraction_request "
                           "WHERE handoff_hash='hhreqtest' GROUP BY status")).all()
    assert len(still) == 1 and still[0].status == "approved" and still[0].c == 1


# --------------------------- #231: history-aware alternate exclusion ---------------------------
def test_request_inputs_exclude_reps_sent_in_prior_rounds(gov_session):
    """#231: the 7->6 alternate list must subtract every rep the record's request lineage names as
    sent in ANY prior round — not just this dispatch's reps. Live counterexample: Union Hill round 2
    re-offered round-1's failed tesseract_raster.txt as the TOP alternate (#3624)."""
    gdb.init_precious_schema()
    s = gov_session
    rk = "ZZTEST31:r1"
    # the record's captured, dispatchable inventory: 4 usable reps
    for fn, kind, nt in (("a.txt", "text", 30), ("b.txt", "text", 20),
                         ("c.png", "image", None), ("d.txt", "text", 10)):
        s.execute(text("INSERT INTO representation (rec_key, source, filename, file_kind, n_chars, "
                       "n_times, usable) VALUES (:k, 'test', :f, :kd, 100, :nt, 1)"),
                  {"k": rk, "f": fn, "kd": kind, "nt": nt})
    # round 1's lineage: a request naming a.txt as sent (single legacy sent_file — the fallback path)
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, params_json, reason, status, created_at) VALUES "
                   "('ZZTEST31', 'h1', 'representation', '7->6', :t, :p, 'r', 'executed', 't1')"),
              {"t": rk, "p": json.dumps({"sent_file": "a.txt"})})
    # round 2's lineage: a request naming BOTH files of a multi-rep send (the sent_files list path)
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, params_json, reason, status, created_at) VALUES "
                   "('ZZTEST31', 'h2', 'representation', '7->6', :t, :p, 'r', 'pending', 't2')"),
              {"t": rk, "p": json.dumps({"sent_file": "b.txt", "sent_files": ["b.txt", "d.txt"]})})
    # the current (round 3) result sent c.png, barren
    result = {"district_id": "ZZTEST31", "reps": [{"rec_key": rk, "file": "c.png", "accepted": []}]}
    _, _, alts, _, _, _ = R7._district_request_inputs(s, result)
    # a.txt (round 1), b.txt + d.txt (round 2), c.png (current) are ALL excluded -> nothing remains
    assert rk not in alts or [a["file"] for a in alts[rk]] == []


def test_request_inputs_status_does_not_matter_for_history_exclusion(gov_session):
    """#231: emission itself proves the send — a REJECTED request's sent rep was still dispatched
    and barren, so it must stay excluded (a human 'no' on the retry doesn't un-send the original)."""
    gdb.init_precious_schema()
    s = gov_session
    rk = "ZZTEST32:r1"
    for fn, kind, nt in (("a.txt", "text", 30), ("b.png", "image", None)):
        s.execute(text("INSERT INTO representation (rec_key, source, filename, file_kind, n_chars, "
                       "n_times, usable) VALUES (:k, 'test', :f, :kd, 100, :nt, 1)"),
                  {"k": rk, "f": fn, "kd": kind, "nt": nt})
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, params_json, reason, status, created_at) VALUES "
                   "('ZZTEST32', 'h1', 'representation', '7->6', :t, :p, 'r', 'rejected', 't1')"),
              {"t": rk, "p": json.dumps({"sent_file": "a.txt"})})
    result = {"district_id": "ZZTEST32", "reps": [{"rec_key": rk, "file": "zz.txt", "accepted": []}]}
    _, _, alts, _, _, _ = R7._district_request_inputs(s, result)
    assert [a["file"] for a in alts.get(rk, [])] == ["b.png"]   # only the untried image remains


def _run_for(did, hh, accepted=(), unresolved=(), run_kind=None):
    """A minimal persistable run dict: accepted/unresolved as (band, school) pairs."""
    tel = {"calls": 1, "judge_calls": 0, "errors": 0,
           "prompt_tokens": 10, "completion_tokens": 5, "cost_usd": 0.0001}
    d = {"district_id": did, "name": "Testville", "state": "IA", "n_reps": 1, "n_judged": 1,
         "telemetry": tel,
         "accepted": [{"band": b, "school": sc, "start": "08:00", "end": "15:00", "gross": 420,
                       "models": ["m1"], "method": "council_agree", "rec_key": f"{did}:x",
                       "source_file": "f"} for b, sc in accepted],
         "unresolved": [{"band": b, "school": sc, "reason": "disagree", "starts": {}, "ends": {},
                         "rec_key": f"{did}:x", "source_file": "f"} for b, sc in unresolved]}
    run = {"handoff_hash": hh, "districts": {did: d}, "telemetry": tel}
    if run_kind:
        run["run_kind"] = run_kind
    return run


def test_covered_bands_ignore_probe_run_facts(gov_session):
    """PR #221 review: a probe's accepted fact is a measurement, never coverage — it must neither
    suppress remedy detection (_district_request_inputs) nor let compose auto-reject an approved
    directive (_covered_bands_now). Only a PRODUCTION run's accepted fact covers a band."""
    from infrastructure.acquisition.process_governance import stage7_execute as EX
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZTEST33"
    R7.persist_run_session(s, _run_for(did, "h-probe", accepted=[("elementary", "brick mill")],
                                       run_kind="probe"), created_by="zz-test")
    s.flush()
    _, _, _, covered, _, _ = R7._district_request_inputs(s, {"district_id": did, "reps": []})
    assert covered == set()                        # the probe's accepted fact is not coverage
    assert EX._covered_bands_now(s, [did]) == {}   # the compose twin agrees
    R7.persist_run_session(s, _run_for(did, "h-prod", accepted=[("middle", "jones middle")]),
                           created_by="zz-test")
    s.flush()
    _, _, _, covered, _, _ = R7._district_request_inputs(s, {"district_id": did, "reps": []})
    assert covered == {"middle"}                   # production coverage counts; probe's still doesn't
    assert EX._covered_bands_now(s, [did]) == {did: {"middle"}}


def test_sent_files_by_rec_includes_recapture_route_history(gov_session):
    """PR #221 review: the EXECUTION-side exclusion (_sent_files_by_rec, feeding _bundle_alternate)
    must read 7->3 lineage too, matching the detection side (#231) — a file recorded only on a
    RECAPTURE request was still sent and barren (F4), so it must never be re-dispatched."""
    from infrastructure.acquisition.process_governance import stage7_execute as EX
    gdb.init_precious_schema()
    s = gov_session
    rk = "ZZTEST34:r1"
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, params_json, reason, status, created_at) VALUES "
                   "('ZZTEST34', 'h1', 'url', :r3, :t, :p, 'r', 'executed', 't1')"),
              {"r3": EX.RQ.ROUTE_RECAPTURE, "t": rk, "p": json.dumps({"sent_file": "a.txt"})})
    assert EX._sent_files_by_rec(s, "ZZTEST34") == {rk: {"a.txt"}}


def test_858_the_one_params_json_reader_serves_all_three_sites_and_skips_a_malformed_row(gov_session):
    """#858 (PR #850 review): three hand-rolled `SELECT target, params_json` loops (sent-files on
    the detect side, sent-files on the compose side, #710's prior-nameless) with three error
    postures — two raised on a malformed row. ONE reader now, ONE posture: a malformed row is
    skipped as {} (it is evidence of nothing), never raised. Seeds a good 7->6, a good 7->3, a
    nameless-tagged 7->6, and a MALFORMED row on the same district, and asserts every reader
    answers — identically where they read the same thing."""
    from infrastructure.acquisition.process_governance import stage7_execute as EX
    gdb.init_precious_schema()
    s = gov_session
    did, rk, rk2 = "ZZTEST858", "ZZTEST858:r1", "ZZTEST858:r2"
    ins = text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
               "target, params_json, reason, status, created_at) VALUES "
               "(:d, 'h', :alt, :rt, :t, :p, 'r', 'executed', 't1')")
    s.execute(ins, {"d": did, "alt": "representation", "rt": R7.RQ.ROUTE_ALT_REP, "t": rk,
                    "p": json.dumps({"sent_file": "a.txt", "sent_files": ["a.txt", "b.txt"]})})
    s.execute(ins, {"d": did, "alt": "url", "rt": R7.RQ.ROUTE_RECAPTURE, "t": rk,
                    "p": json.dumps({"sent_file": "c.txt"})})
    s.execute(ins, {"d": did, "alt": "representation", "rt": R7.RQ.ROUTE_ALT_REP, "t": rk2,
                    "p": json.dumps({"sent_file": "n.txt", "nameless_yield": True})})
    s.execute(ins, {"d": did, "alt": "representation", "rt": R7.RQ.ROUTE_ALT_REP, "t": rk2,
                    "p": "{not json"})                                        # the malformed row
    # the compose-side and detect-side sent-file readers are the SAME function now
    assert EX._sent_files_by_rec(s, did) == R7.sent_files_by_target(s, did) \
        == {rk: {"a.txt", "b.txt", "c.txt"}, rk2: {"n.txt"}}
    # the prior-nameless reader (altitude filter) sees the tag and survives the malformed sibling
    rows = R7.request_params_by_target(s, did, altitude="representation")
    assert {t for t, p in rows if p.get("nameless_yield")} == {rk2}
    assert len(rows) == 3 and ({} in [p for _, p in rows])                    # skipped as {}, not raised
    # route filter is a real filter
    assert {t for t, _ in R7.request_params_by_target(s, did, routes=[R7.RQ.ROUTE_RECAPTURE])} == {rk}
    # and no other spelling of the loop survives at the three sites
    import inspect
    for fn in (R7._district_request_inputs, R7.detect_and_persist_requests, EX._sent_files_by_rec):
        assert "SELECT target, params_json" not in inspect.getsource(fn), fn.__name__


def test_cumulative_counts_keep_collision_siblings(gov_session, monkeypatch):
    from infrastructure.acquisition.process_governance import server as SRV
    gdb.init_precious_schema()
    did = "ZZTEST46"
    pair = ("middle", "brookwood")
    run = _run_for(did, "split", accepted=[("elementary", "founders memorial"),
                                           ("elementary", "fms")], unresolved=[pair, pair])
    names = ["Brookwood Middle School", "Brookwood Jr High School"]
    roster = {"middle": {"slot_recs": [{"name": n, "school_id": f"M{i}"} for i, n in enumerate(names)]},
              "elementary": {"slot_recs": [{"name": "Founders Memorial School", "school_id": "E1"}]}}
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: roster)
    for row, name in zip(run["districts"][did]["unresolved"], names):
        row.update(reason="ambiguous_school_name", identity={"raw_name": name})
    for batch, expected in [(run, (1, 2)), (_run_for(did, "later", unresolved=[pair]), (1, 1)),
                            (_run_for(did, "resolved", accepted=[pair]), (2, 0))]:
        R7.persist_run_session(gov_session, batch, created_by="zz")
        gov_session.flush()
        assert SRV._cumulative_fact_counts(gov_session, [did])[did] == expected


def test_list_view_sql_matches_merge_fact_runs(gov_session, monkeypatch):
    """Cross-check the Python replacement for the SQL twin on aliases and a probe."""
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZTEST35"
    R7.persist_run_session(s, _run_for(did, "h1", accepted=[("elementary", "brick mill")],
                                       unresolved=[("high", "special program")]), created_by="zz")
    R7.persist_run_session(s, _run_for(did, "h2", accepted=[("middle", "jones middle")],
                                       unresolved=[("elementary", "brick mill")]), created_by="zz")
    R7.persist_run_session(s, _run_for(did, "h3", accepted=[("high", "special program")],
                                       run_kind="probe"), created_by="zz")
    s.flush()
    R7.persist_run_session(s, _run_for(did, "h4", accepted=[("elementary", "bms")]), created_by="zz")
    s.flush()
    roster = {"elementary": {"slot_recs": [{"name": "Brick Mill School", "school_id": "S1"}]}}
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: roster)
    assert SRV._cumulative_fact_counts(s, [did])[did] == (2, 1)
    facts = s.execute(text(
        "SELECT f.extraction_id, e.handoff_hash, f.band, f.school, f.status, f.start_time, "
        "f.end_time, f.gross_minutes, f.method, f.models_json, f.detail_json, f.rec_key, "
        "f.source_file FROM school_fact f JOIN extraction e ON e.extraction_id = f.extraction_id "
        "WHERE f.district_id = :d AND e.run_kind = 'production'"), {"d": did}).mappings().all()
    accepted, unresolved = AGG.merge_fact_runs([dict(f) for f in facts],
                                              roster_recs=SRV.SS_SAMPLING.roster_recs_of(roster))
    # accepted: run1's elementary + run2's middle; unresolved: high (its only accept was the probe's)
    assert (len(accepted), len(unresolved)) == (2, 1)
    assert SRV._cumulative_fact_counts(s, [did])[did] == (len(accepted), len(unresolved))


# --------------------------- #234: cross-handoff open-request dedup ---------------------------
def test_detect_dedups_against_an_open_request_from_another_handoff(gov_session, monkeypatch):
    """#234: actioning ONE request spins a new handoff for the district; the re-detection under that
    handoff must not duplicate a sibling directive still OPEN from an earlier round (the live
    batch_00013 symptom: 0602559's high-band 7->2 pending twice, 4220130's across FOUR handoffs)."""
    gdb.init_precious_schema()
    s = gov_session
    monkeypatch.setattr(R7, "_district_request_inputs",
                        lambda sess, res, **kw: (["elementary", "high"], {"high": ["A High"]}, {}, set(),
                                           {"elementary", "high"}, None))   # 6-tuple since #694
    result = {"district_id": "ZZREQ2", "reps": [],
              "accepted": [{"band": "elementary", "school": "e"}], "unresolved": []}
    assert R7.detect_and_persist_requests(s, result, "hh-round1") == 1   # round 1 emits the 7->2 high
    s.flush()
    assert R7.detect_and_persist_requests(s, result, "hh-round2") == 0   # round 2: still open -> no dup
    s.flush()
    n = s.execute(text("SELECT COUNT(*) FROM extraction_request WHERE district_id='ZZREQ2'")).scalar()
    assert n == 1


def test_detect_reemits_after_a_prior_round_was_actioned(gov_session, monkeypatch):
    """#234's counterweight: an EXECUTED (or otherwise closed) prior round does NOT block a new
    round's identical ask -- bounding repeat rounds is the depth guard's job, never dedup's."""
    gdb.init_precious_schema()
    s = gov_session
    monkeypatch.setattr(R7, "_district_request_inputs",
                        lambda sess, res, **kw: (["elementary", "high"], {"high": ["A High"]}, {}, set(),
                                           {"elementary", "high"}, None))   # 6-tuple since #694
    result = {"district_id": "ZZREQ3", "reps": [],
              "accepted": [{"band": "elementary", "school": "e"}], "unresolved": []}
    assert R7.detect_and_persist_requests(s, result, "hh-r1") == 1
    s.flush()   # the ORM add must hit the DB before the raw UPDATE can see it
    s.execute(text("UPDATE extraction_request SET status='executed', executed_ref='batch_x' "
                   "WHERE district_id='ZZREQ3'"))
    s.flush()
    assert R7.detect_and_persist_requests(s, result, "hh-r2") == 1       # the gap persists -> new ask
    s.flush()
    n = s.execute(text("SELECT COUNT(*) FROM extraction_request WHERE district_id='ZZREQ3'")).scalar()
    assert n == 2


# --------------------------- #233: auto-withdraw satisfied directives ---------------------------
def _seed_requests(s, did, claimed):
    # every claimed band is backed by a real school — under #240's detect-consistent semantics an
    # unbacked claimed band is PHANTOM (unfillable), which is its own test case below, not this one
    sbb = {b: {"schools": [{"name": f"{b} school", "low": "KG", "high": "12"}]} for b in claimed}
    s.execute(text("INSERT INTO district_target (district_id, lea_claimed_bands_json, "
                   "schools_by_band_json) VALUES (:d, :c, :s)"),
              {"d": did, "c": json.dumps(claimed), "s": json.dumps(sbb)})
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, target, "
                   "band, params_json, reason, status, created_at) VALUES "
                   "(:d, 'h1', 'district', '7->2', :d, 'high', '{}', 'r', 'pending', 't1'), "
                   "(:d, 'h1', 'representation', '7->6', :t, NULL, '{}', 'r', 'approved', 't1')"),
              {"d": did, "t": f"{did}:rec1"})


def test_withdraw_band_scoped_when_covered_record_scoped_only_when_no_gap_left(gov_session):
    """#233: a 7->2 for band B withdraws once B has a cumulative accepted fact; a band-NULL 7->6
    withdraws only when NO claimed band remains uncovered (it might fill any remaining gap)."""
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZWDR1"
    _seed_requests(s, did, ["elementary", "high"])
    R7.persist_run_session(s, _run_for(did, "hw1", accepted=[("high", "hs")]), created_by="zz")
    s.flush()
    wd = R7.withdraw_satisfied_requests(s, did)
    assert len(wd) == 1                                            # only the band-scoped 7->2
    rows = {r.route: r for r in s.execute(text(
        "SELECT route, status, reviewed_by, review_note FROM extraction_request "
        "WHERE district_id=:d"), {"d": did}).all()}
    assert rows["7->2"].status == "withdrawn"
    assert rows["7->2"].reviewed_by == "auto:premise-satisfied"
    assert "band 'high'" in rows["7->2"].review_note
    assert rows["7->6"].status == "approved"                       # elementary still uncovered
    R7.persist_run_session(s, _run_for(did, "hw2", accepted=[("elementary", "es")]), created_by="zz")
    s.flush()
    wd2 = R7.withdraw_satisfied_requests(s, did)
    assert len(wd2) == 1                                           # now the record-scoped 7->6 too
    r76 = s.execute(text("SELECT status, review_note FROM extraction_request "
                         "WHERE district_id=:d AND route='7->6'"), {"d": did}).one()
    assert r76.status == "withdrawn" and "no fillable gap remains" in r76.review_note


def test_withdraw_shares_the_slot_grain_done_predicate(gov_session, monkeypatch):
    """#694: withdrawal reads the SAME `RQ.band_done` as emission — a band covered (≥1 fact) but
    NOT done at slot grain keeps its open directive (else: emit → withdraw → re-emit churn every
    round); once the slot view reads done, it withdraws with the slot-grain note."""
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZWDR9"
    _seed_requests(s, did, ["elementary", "high"])
    R7.persist_run_session(s, _run_for(did, "hw9", accepted=[("high", "hs")]), created_by="zz")
    s.flush()
    monkeypatch.setattr(R7, "_slot_gaps_for_district", lambda sess, d, sbb, **kw: {
        "high": {"satisfied": False, "n_slots": 2, "n_filled": 1, "n_rejected": 0,
                 "unfilled": [{"school_id": "x", "name": "X High", "in_pool": True}]}})
    assert R7.withdraw_satisfied_requests(s, did) == []      # covered but open gap -> stays
    monkeypatch.setattr(R7, "_slot_gaps_for_district",
                        lambda sess, d, sbb, **kw: {"high": {"satisfied": True, "unfilled": []}})
    wd = R7.withdraw_satisfied_requests(s, did)
    assert len(wd) == 1 and "done at slot grain" in wd[0][1]


def test_withdraw_ignores_probe_facts_and_actioned_rows(gov_session):
    """#233: a probe's accepted fact is a measurement, never a premise-satisfier; and rows a human
    (or compose) already actioned are untouched -- only OPEN rows are eligible."""
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZWDR2"
    _seed_requests(s, did, ["elementary", "high"])
    s.execute(text("UPDATE extraction_request SET status='rejected' "
                   "WHERE district_id=:d AND route='7->6'"), {"d": did})
    R7.persist_run_session(s, _run_for(did, "hwp", accepted=[("high", "hs")], run_kind="probe"),
                           created_by="zz")
    s.flush()
    assert R7.withdraw_satisfied_requests(s, did) == []            # probe coverage counts for nothing
    R7.persist_run_session(s, _run_for(did, "hwq", accepted=[("high", "hs")]), created_by="zz")
    s.flush()
    wd = R7.withdraw_satisfied_requests(s, did)
    assert len(wd) == 1 and "band 'high'" in wd[0][1]              # only the pending 7->2 withdraws
    rej = s.execute(text("SELECT status FROM extraction_request WHERE district_id=:d AND route='7->6'"),
                    {"d": did}).scalar()
    assert rej == "rejected"                                       # the actioned row stays actioned


def test_withdrawn_does_not_block_reemission(gov_session, monkeypatch):
    """#233 x #234: 'withdrawn' is not an OPEN status -- if the gap ever re-opens, a fresh
    re-detection re-emits a new pending directive instead of being deduped into silence."""
    gdb.init_precious_schema()
    s = gov_session
    monkeypatch.setattr(R7, "_district_request_inputs",
                        lambda sess, res, **kw: (["elementary", "high"], {"high": ["A High"]}, {}, set(),
                                           {"elementary", "high"}, None))   # 6-tuple since #694
    result = {"district_id": "ZZWDR3", "reps": [],
              "accepted": [{"band": "elementary", "school": "e"}], "unresolved": []}
    assert R7.detect_and_persist_requests(s, result, "hh-w1") == 1
    s.flush()   # the ORM add must hit the DB before the raw UPDATE can see it
    s.execute(text("UPDATE extraction_request SET status='withdrawn' WHERE district_id='ZZWDR3'"))
    s.flush()
    assert R7.detect_and_persist_requests(s, result, "hh-w2") == 1   # re-emitted, not deduped


def test_withdraw_no_gap_left_uses_fillable_not_raw_claimed_bands(gov_session):
    """#233 review: a PHANTOM claimed band (no real school serves it) can never be covered, so the
    no-gap-left check must run on claimed ∩ real (detect's #175 predicate) — raw `claimed` would
    leave record-scoped directives un-withdrawable forever for exactly those districts."""
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZWDR4"
    # claimed: elementary + middle, but the schools data serves ONLY elementary (middle = phantom)
    sbb = {"elementary": {"schools": [{"name": "Real ES", "low": "KG", "high": "05"}]}}
    s.execute(text("INSERT INTO district_target (district_id, lea_claimed_bands_json, "
                   "schools_by_band_json, nces_by_level_json) VALUES (:d, :c, :s, :n)"),
              {"d": did, "c": json.dumps(["elementary", "middle"]), "s": json.dumps(sbb),
               "n": json.dumps({})})
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, band, params_json, reason, status, created_at) VALUES "
                   "(:d, 'h1', 'representation', '7->6', :t, NULL, '{}', 'r', 'pending', 't1')"),
              {"d": did, "t": f"{did}:rec1"})
    R7.persist_run_session(s, _run_for(did, "hw4", accepted=[("elementary", "real es")]),
                           created_by="zz")
    s.flush()
    wd = R7.withdraw_satisfied_requests(s, did)
    assert len(wd) == 1 and "no fillable gap remains" in wd[0][1]


def test_withdraw_all_phantom_district_is_vacuously_satisfied(gov_session):
    """#240 review: when NOTHING claimed is fillable (all claimed bands phantom — detect has
    permanently suppressed the district), a record retry can never fill anything, so the
    record-scoped directive withdraws VACUOUSLY — mirroring detect's own `target_bands <= have`."""
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZWDR6"
    # row PRESENT, claimed populated, but no real-school data at all -> every claimed band phantom
    s.execute(text("INSERT INTO district_target (district_id, lea_claimed_bands_json) VALUES (:d, :c)"),
              {"d": did, "c": json.dumps(["elementary", "middle"])})
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, band, params_json, reason, status, created_at) VALUES "
                   "(:d, 'h1', 'representation', '7->6', :t, NULL, '{}', 'r', 'pending', 't1')"),
              {"d": did, "t": f"{did}:rec1"})
    wd = R7.withdraw_satisfied_requests(s, did)
    assert len(wd) == 1 and "no fillable band exists" in wd[0][1]


def test_withdraw_never_fires_when_district_target_row_is_missing(gov_session):
    """#240 review: a MISSING district_target row means the target data is UNKNOWN — unknown is
    never 'satisfied', so record-scoped directives stay open (the one asymmetry vs detect)."""
    gdb.init_precious_schema()
    s = gov_session
    did = "ZZWDR7"
    s.execute(text("INSERT INTO extraction_request (district_id, handoff_hash, altitude, route, "
                   "target, band, params_json, reason, status, created_at) VALUES "
                   "(:d, 'h1', 'representation', '7->6', :t, NULL, '{}', 'r', 'pending', 't1')"),
              {"d": did, "t": f"{did}:rec1"})
    R7.persist_run_session(s, _run_for(did, "hw7", accepted=[("high", "hs")]), created_by="zz")
    assert R7.withdraw_satisfied_requests(s, did) == []
    st = s.execute(text("SELECT status FROM extraction_request WHERE district_id=:d"), {"d": did}).scalar()
    assert st == "pending"


def test_withdraw_sees_this_rounds_facts_under_production_session_semantics():
    """#240 review (the HIGH finding): production sessions run autoflush=False (db.py), and the old
    code left this round's SchoolFact adds unflushed when detect/withdraw ran — so #233's primary
    case ('this round's facts satisfied an earlier directive') silently never fired in production
    while every test passed on an autoflush=True fixture. This test runs the REAL session config
    with NO test-side flush: persist_run_session's own flush must make the facts visible."""
    from sqlalchemy.orm import Session
    gdb.init_precious_schema()
    try:
        conn = gdb.get_engine().connect()
        conn.execute(text("SELECT 1"))
    except Exception as e:  # pragma: no cover
        pytest.skip(f"governance Postgres unavailable: {type(e).__name__}: {e}")
    s = Session(bind=conn, autoflush=False)   # PRODUCTION parity — do not add flushes here
    try:
        did = "ZZWDR8"
        _seed_requests(s, did, ["high"])
        R7.persist_run_session(s, _run_for(did, "hw8", accepted=[("high", "hs")]), created_by="zz")
        wd = R7.withdraw_satisfied_requests(s, did)   # same txn, no flush between — the real call shape
        assert any("band 'high'" in note for _, note in wd), \
            "withdraw must see the facts persist_run_session just added in this same transaction"
    finally:
        s.rollback()
        s.close()
        conn.close()


def test_persist_stores_a_data_root_relative_receipt_path(gov_session, tmp_path, monkeypatch):
    """#1114: a receipt under DATA_ROOT is stored relative, so the row survives a repo/drive move."""
    gdb.init_precious_schema()
    monkeypatch.setattr(R7.paths, "DATA_ROOT", tmp_path)   # the writer's OWN paths module object
    summ = R7.persist_run_session(gov_session, _synthetic_run(), created_by="zz-test",
                                  receipt_path=str(tmp_path / "acquisition" / "extractions" / "r.json"))
    eid = summ["districts"][0]["extraction_id"]
    rp = gov_session.execute(text("SELECT receipt_path FROM extraction WHERE extraction_id = :e"),
                             {"e": eid}).scalar()
    assert rp == "acquisition/extractions/r.json"


def test_gate7_and_gate8_queues_match_details_after_unresolved_drop(gov_session, monkeypatch):
    """#1220: gate@7 and gate@8 queues (`extract_districts`, `aggregate_districts`) must use the
    same merge + roster-identity unresolved drop as both detail views (`extract_district`,
    `load_closing_argument`), sort on the corrected counts, and preserve the DB `fact_id` in
    gate@7's audit entry without changing public accepted/unresolved row shapes."""
    import contextlib
    from infrastructure.acquisition.common import school_sampling as SS
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

    gdb.init_precious_schema()
    s = gov_session
    did_a, did_b = "ZZ1220A", "ZZ1220B"
    # ZZ1220A: 1 accepted + 1 alias unresolved ("fms" -> S1, dropped) + 1 genuine unresolved ("other")
    # Raw SQL counts 2 unresolved; corrected counts 1.
    R7.persist_run_session(s, _run_for(did_a, "h1220a1", accepted=[("elementary", "founders memorial")],
                                       unresolved=[("elementary", "other")]), created_by="zz")
    R7.persist_run_session(s, _run_for(did_a, "h1220a2", accepted=[],
                                       unresolved=[("elementary", "fms")]), created_by="zz")
    # ZZ1220B: 1 accepted + 2 genuine unresolved -> corrected counts 2 (must outrank ZZ1220A).
    R7.persist_run_session(s, _run_for(did_b, "h1220b1", accepted=[("elementary", "founders memorial")],
                                       unresolved=[("elementary", "other"), ("high", "central high")]),
                           created_by="zz")
    s.flush()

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
    monkeypatch.setattr(SS, "band_rosters_for_district",
                        lambda d, *a, **k: roster if d in (did_a, did_b) else None)

    @contextlib.contextmanager
    def _scope():
        yield s

    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)

    q7 = SRV.extract_districts()
    q7_by = {r["district_id"]: r for r in q7 if r["district_id"] in (did_a, did_b)}
    assert (q7_by[did_a]["n_accepted"], q7_by[did_a]["n_unresolved"]) == (1, 1)
    assert (q7_by[did_b]["n_accepted"], q7_by[did_b]["n_unresolved"]) == (1, 2)
    q7_order = [r["district_id"] for r in q7 if r["district_id"] in (did_a, did_b)]
    assert q7_order == [did_b, did_a]

    q8 = SRV.aggregate_districts()
    q8_by = {r["district_id"]: r for r in q8 if r["district_id"] in (did_a, did_b)}
    assert (q8_by[did_a]["n_accepted"], q8_by[did_a]["n_unresolved"]) == (1, 1)
    assert (q8_by[did_b]["n_accepted"], q8_by[did_b]["n_unresolved"]) == (1, 2)
    q8_order = [r["district_id"] for r in q8 if r["district_id"] in (did_a, did_b)]
    assert q8_order == [did_b, did_a]

    # Detail views agree with both queues and carry the same DB fact_id in dropped_unresolved.
    d7 = SRV.extract_district(did_a)
    ca8 = CA.load_closing_argument(s, did_a, record_drift_event=False)
    assert (d7["extraction"]["n_accepted"], d7["extraction"]["n_unresolved"]) == (1, 1)
    assert len(d7["unresolved"]) == 1 and len(ca8["negative_space"]["unresolved"]) == 1
    assert d7["dropped_unresolved_count"] == 1
    assert ca8["negative_space"]["dropped_unresolved_count"] == 1
    drop7 = d7["dropped_unresolved"][0]
    drop8 = ca8["negative_space"]["dropped_unresolved"][0]
    assert isinstance(drop7["fact_id"], int) and drop7["fact_id"] == drop8["fact_id"]
    assert drop7["roster_school_id"] == drop8["roster_school_id"] == "S1"
    assert drop7["unresolved_match_rule"] == drop8["unresolved_match_rule"] == "acronym"
    # Public accepted/unresolved rows in gate@7 keep their original shape (no internal columns).
    for col in ("fact_id", "identity_json", "school_year"):
        assert col not in d7["accepted"][0]
        assert col not in d7["unresolved"][0]


@pytest.mark.parametrize("other_year", ["2024-25", None])
def test_alias_years_visible_in_supersession(gov_session, monkeypatch, other_year):
    from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

    did = "ZZ1431Y"
    roster = {"elementary": {"total": 1, "schools": ["Founders Memorial School"],
                             "by_source": {"level_clean": 1}, "slot_recs": [
                                 {"school_id": "E1", "name": "Founders Memorial School",
                                  "source": "level_clean"}]}}
    monkeypatch.setattr(CA, "live_band_rosters", lambda d: roster)
    for school, year, src in [("founders memorial", "2025-26", "a.html"), ("fms", other_year, "b.pdf")]:
        run = _run_for(did, f"h1431-{src}", accepted=[("elementary", school)])
        run["districts"][did]["accepted"][0].update(school_year=year, source_file=src)
        R7.persist_run_session(gov_session, run, created_by="zz")
    gov_session.flush()
    ns = CA.load_closing_argument(gov_session, did, record_drift_event=False)["negative_space"]
    loser, = ns["superseded_facts"]
    assert (loser["school"], loser["school_year"], loser["source_file"]) == ("fms", other_year, "b.pdf")
    assert loser["superseded_by"]["school_year"] == "2025-26"
    assert loser["superseded_by"]["source_file"] == "a.html"
    conflict, = ns["year_conflicts"]
    assert conflict["resolved"] is (other_year is not None)
    assert conflict["mixes_unknown"] is (other_year is None)
    assert [s["source_file"] for s in conflict["sides"]] == ["a.html", "b.pdf"]


def test_alias_fold_agrees_across_gates_and_stales_old_receipt(gov_session, monkeypatch):
    from contextlib import nullcontext
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage8_aggregate import approval as AP, closing_argument as CA
    from infrastructure.acquisition.stage9_incorporate import incorporate as INC

    s, did = gov_session, "ZZ1431X"
    monkeypatch.setattr(SRV.gdb, "session_scope", lambda: nullcontext(s))
    roster = {"elementary": {"total": 1, "schools": ["Founders Memorial School"],
                             "by_source": {"level_clean": 1}, "slot_recs": [
                                 {"school_id": "S1", "name": "Founders Memorial School",
                                  "source": "level_clean"}]}}
    run = _run_for(did, "h1431", accepted=[("elementary", "founders memorial"), ("elementary", "fms")])
    run["districts"][did]["accepted"][1]["rec_key"] = f"{did}:y"
    run["districts"][did]["accepted"][1].update(gross=400, end="14:40")
    R7.persist_run_session(s, run, created_by="zz")
    s.flush()
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: None)
    before = CA.load_closing_argument(s, did, record_drift_event=False)
    AP.record_decision(s, before, disposition="approved")
    s.flush()
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: roster if d == did else None)
    monkeypatch.setattr(INC, "lct_session_scope", lambda: pytest.fail("stale approval reached LCT"))
    assert INC.incorporate_district(did, dry_run=True).reason == "stale"
    for queue in (SRV.extract_districts, SRV.aggregate_districts):
        assert next(r for r in queue() if r["district_id"] == did)["n_accepted"] == 1
    detail = SRV.extract_district(did)
    assert [r["school"] for r in detail["accepted"]] == ["founders memorial"]
    live = CA.load_closing_argument(s, did, record_drift_event=False)
    loser, = live["negative_space"]["superseded_facts"]
    assert loser["school"] == "fms" and loser["superseded_by"]["school"] == "founders memorial"
    assert live["bands"]["elementary"]["gross_minutes"] == detail["bands"]["elementary"]["gross_minutes"] == 420
    status = AP.decision_status(s, did, current_fingerprint=CA.fingerprint(live))
    assert status["is_stale"] and not status["is_approved"]
    # With the first representation injected, the later row wins at both gates.
    monkeypatch.setattr(CA.BM, "benchmark_provenance_rec_keys", lambda session, keys: {f"{did}:x"})
    assert SRV.extract_district(did)["accepted"][0]["school"] == "fms"
    live = CA.load_closing_argument(s, did, record_drift_event=False)
    assert live["bands"]["elementary"]["gross_minutes"] == 400
    assert live["bands"]["elementary"]["sampling"]["n_sampled"] == 1
    assert live["bands"]["elementary"]["satisfied"]["satisfied"]


def test_gate7_preserves_accepted_winner_across_known_years(gov_session, monkeypatch):
    """#1431: both gates use year precedence, with or without a #1220 audit entry."""
    import contextlib
    from infrastructure.acquisition.common import school_sampling as SS
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

    gdb.init_precious_schema()
    s = gov_session

    def _run(did, h, acc_rows, unres_rows):
        return {
            "handoff_hash": h,
            "districts": {did: {
                "district_id": did, "name": "T", "state": "IA", "n_reps": 1, "n_judged": 0,
                "telemetry": {"calls": 2, "judge_calls": 0, "errors": 0,
                              "prompt_tokens": 10, "completion_tokens": 10, "cost_usd": 0.0},
                "accepted": acc_rows,
                "unresolved": unres_rows,
            }},
            "telemetry": {"calls": 2, "judge_calls": 0, "errors": 0,
                          "prompt_tokens": 10, "completion_tokens": 10, "cost_usd": 0.0},
        }

    roster = {
        "elementary": {
            "total": 1, "schools": ["Founders Memorial School"], "by_source": {"level_clean": 1},
            "slot_recs": [{"school_id": "S1", "name": "Founders Memorial School", "source": "level_clean"}],
        },
        "_year": "2024_25", "_unattributed": [], "_level_overrides": [],
    }
    did_clean, did_drop = "ZZ1220Y1", "ZZ1220Y2"
    for did, tag, unres in [(did_clean, "c", []),
                            (did_drop, "d", [{"band": "elementary", "school": "fms", "reason": "disagree",
                                              "starts": {"m1": "08:00"}, "ends": {"m1": "15:00"}}])]:
        R7.persist_run_session(s, _run(did, f"h1220{tag}1", [
            {"band": "elementary", "school": "founders memorial", "start": "08:00", "end": "14:40",
             "gross": 400, "method": "council_agree", "models": ["m1", "m2"], "school_year": "2024-25"},
        ], []), created_by="zz")
        R7.persist_run_session(s, _run(did, f"h1220{tag}2", [
            {"band": "elementary", "school": "founders memorial", "start": "08:00", "end": "15:00",
             "gross": 420, "method": "council_agree", "models": ["m1", "m2"], "school_year": "2025-26"},
        ], unres), created_by="zz")
    s.flush()

    @contextlib.contextmanager
    def _scope():
        yield s

    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)
    monkeypatch.setattr(SS, "band_rosters_for_district",
                        lambda d, *a, **k: roster if d in (did_clean, did_drop) else None)

    for did, exp_dropped in [(did_clean, 0), (did_drop, 1)]:
        d7 = SRV.extract_district(did)
        assert len(d7["accepted"]) == 1
        assert d7["accepted"][0]["gross_minutes"] == 420
        assert d7["accepted"][0]["end_time"] == "15:00"
        assert d7["bands"]["elementary"]["gross_minutes"] == 420
        assert d7["unresolved"] == []
        assert d7["dropped_unresolved_count"] == exp_dropped
        # Gate@8 keeps year precedence (2025-26 -> 420)
        ca8 = CA.load_closing_argument(s, did, record_drift_event=False)
        assert ca8["bands"]["elementary"]["gross_minutes"] == 420


def test_gate7_and_queues_agree_on_same_run_unresolved_collision_and_withheld(gov_session, monkeypatch):
    """#1220: same-run unresolved rows that normalize to the same key must resolve to the same
    winning diagnostic (lowest fact_id in the latest extraction) across gate@7 detail, gate@8
    detail, both queues, and the withheld route — in both insertion orders."""
    import contextlib
    from infrastructure.acquisition.common import school_sampling as SS
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.stage8_aggregate import closing_argument as CA

    gdb.init_precious_schema()
    s = gov_session

    roster = {
        "elementary": {
            "total": 1, "schools": ["Founders Memorial School"], "by_source": {"level_clean": 1},
            "slot_recs": [{"school_id": "S1", "name": "Founders Memorial School", "source": "level_clean"}],
        },
        "middle": {
            "total": 1, "schools": ["Founders Memorial School"], "by_source": {"level_clean": 1},
            "slot_recs": [{"school_id": "S1", "name": "Founders Memorial School", "source": "level_clean"}],
        },
        "_year": "2024_25", "_unattributed": [], "_level_overrides": [],
    }
    u_bd = {
        "band": "elementary", "school": "fms school", "reason": "band_disagreement",
        "starts": {"x [elementary]": "08:00", "y [middle]": "08:30"},
        "ends": {"x [elementary]": "15:00", "y [middle]": "15:30"},
    }
    u_ord = {
        "band": "elementary", "school": "fms", "reason": "disagree",
        "starts": {"m1": "08:00"}, "ends": {"m1": "15:00"},
    }

    def _persist(did, h, unres_list):
        run = {
            "handoff_hash": h,
            "districts": {did: {
                "district_id": did, "name": "T", "state": "IA", "n_reps": 1, "n_judged": 0,
                "telemetry": {"calls": 2, "judge_calls": 0, "errors": 0,
                              "prompt_tokens": 10, "completion_tokens": 10, "cost_usd": 0.0},
                "accepted": [{"band": "middle", "school": "founders memorial", "start": "08:30",
                              "end": "15:30", "gross": 420, "method": "council_agree",
                              "models": ["m1", "m2"]}],
                "unresolved": unres_list,
            }},
            "telemetry": {"calls": 2, "judge_calls": 0, "errors": 0,
                          "prompt_tokens": 10, "completion_tokens": 10, "cost_usd": 0.0},
        }
        R7.persist_run_session(s, run, created_by="zz")

    from tests import benchmark_seed as BS
    did_fwd, did_rev, did_wh = "ZZ1220C1", "ZZ1220C2", "ZZ1220C3"
    _persist(did_fwd, "h1220c1", [u_bd, u_ord])
    _persist(did_rev, "h1220c2", [u_ord, u_bd])
    _persist(did_wh, "h1220c3", [u_bd, u_ord])
    BS.seed_handoff(s, "h1220c3", dispatch_type="benchmark", district_ids=[did_wh])
    s.flush()

    def _first_unres_id(did):
        return s.execute(text(
            "SELECT MIN(fact_id) FROM school_fact "
            "WHERE district_id = :d AND status = 'unresolved'"), {"d": did}).scalar()

    fwd_first = _first_unres_id(did_fwd)
    rev_first = _first_unres_id(did_rev)
    wh_first = _first_unres_id(did_wh)

    @contextlib.contextmanager
    def _scope():
        yield s

    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)
    monkeypatch.setattr(SS, "band_rosters_for_district",
                        lambda d, *a, **k: roster if d in (did_fwd, did_rev, did_wh) else None)

    q7 = {r["district_id"]: r for r in SRV.extract_districts()}
    q8 = {r["district_id"]: r for r in SRV.aggregate_districts()}
    wh = {r["district_id"]: r for r in SRV.aggregate_withheld()}

    # Forward order: band_disagreement has lower fact_id -> dropped everywhere -> (1, 0)
    assert (q7[did_fwd]["n_accepted"], q7[did_fwd]["n_unresolved"]) == (1, 0)
    assert (q8[did_fwd]["n_accepted"], q8[did_fwd]["n_unresolved"]) == (1, 0)
    d7_fwd = SRV.extract_district(did_fwd)
    ca8_fwd = CA.load_closing_argument(s, did_fwd, record_drift_event=False)
    assert (d7_fwd["extraction"]["n_accepted"], d7_fwd["extraction"]["n_unresolved"]) == (1, 0)
    assert d7_fwd["unresolved"] == [] and ca8_fwd["negative_space"]["unresolved"] == []
    assert d7_fwd["dropped_unresolved"][0]["fact_id"] == fwd_first
    assert ca8_fwd["negative_space"]["dropped_unresolved"][0]["fact_id"] == fwd_first

    # Reversed order: ordinary disagree has lower fact_id -> kept everywhere -> (1, 1)
    assert (q7[did_rev]["n_accepted"], q7[did_rev]["n_unresolved"]) == (1, 1)
    assert (q8[did_rev]["n_accepted"], q8[did_rev]["n_unresolved"]) == (1, 1)
    d7_rev = SRV.extract_district(did_rev)
    ca8_rev = CA.load_closing_argument(s, did_rev, record_drift_event=False)
    assert (d7_rev["extraction"]["n_accepted"], d7_rev["extraction"]["n_unresolved"]) == (1, 1)
    assert d7_rev["dropped_unresolved_count"] == 0
    assert ca8_rev["negative_space"]["dropped_unresolved_count"] == 0
    assert d7_rev["unresolved"][0]["school"] == "fms"
    assert ca8_rev["negative_space"]["unresolved"][0]["fact_id"] == rev_first

    # Withheld route: same forward collision agrees with both detail views -> (1, 0)
    assert did_wh not in q8 and did_wh in wh
    assert (wh[did_wh]["n_accepted"], wh[did_wh]["n_unresolved"]) == (1, 0)
    d7_wh = SRV.extract_district(did_wh)
    ca8_wh = CA.load_closing_argument(s, did_wh, record_drift_event=False)
    assert (d7_wh["extraction"]["n_accepted"], d7_wh["extraction"]["n_unresolved"]) == (1, 0)
    assert d7_wh["dropped_unresolved"][0]["fact_id"] == wh_first
    assert ca8_wh["negative_space"]["dropped_unresolved"][0]["fact_id"] == wh_first
