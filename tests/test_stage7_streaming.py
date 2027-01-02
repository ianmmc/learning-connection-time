"""Stage 7 streaming/resumable run (REQ-117): the durability harness — process one district at a
time, persist each as it finishes, skip already-done districts on a re-run. DB + network fully
mocked (the DB writes themselves are covered by test_stage7_persist), so this tests the ORCHESTRATION:
per-district persist, resume-skip, and that skipped districts don't come back in this session's result."""
import contextlib
from copy import deepcopy
import json
from unittest.mock import patch

import pytest
from openai_fakes import Chunk, Choice, Usage, patch_sequence, sdk_error

from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.stage6_handoff import requests as R6


DOC = {
    "handoff_hash": "streamtest",
    "councils": {"lc": {"voters": ["m1", "m2"], "judge": "j1", "prompts": {"default": "stage6.extract.v1"}}},
    "districts": [
        {"district_id": "ZZS1", "name": "S1", "records": [
            {"rec_key": "ZZS1:aa", "decision": "send",
             "reps": [{"file": "x.txt", "kind": "text", "councils": ["lc"]}]}]},
        {"district_id": "ZZS2", "name": "S2", "records": [
            {"rec_key": "ZZS2:bb", "decision": "send",
             "reps": [{"file": "y.txt", "kind": "text", "councils": ["lc"]}]}]},
    ],
}


def _fake_pd(did, name, *_a, **_k):
    return {"district_id": did, "name": name, "n_reps": 1, "n_judged": 0,
            "reps": [{"rec_key": f"{did}:aa", "file": "x", "kind": "text", "council_id": "lc",
                      "judged": False, "accepted": [], "unresolved": [],
                      "calls": [{"model": "m1", "role": "voter", "ok": True, "error": None,
                                 "n_facts": 1, "facts": [], "prompt_tokens": 10,
                                 "completion_tokens": 5, "cost_usd": 0.001, "latency_ms": 100}]}],
            "accepted": [{"band": "elementary", "school": "a", "start": "08:00", "end": "14:00",
                          "gross": 360, "models": ["m1"], "method": "council_agree"}],
            "unresolved": [],
            "bands": {"elementary": {"gross_minutes": 360, "start_time": "08:00", "end_time": "14:00",
                                     "n_schools": 1, "method": "modal"}},
            "telemetry": {"calls": 1, "judge_calls": 0, "errors": 0, "prompt_tokens": 10,
                          "completion_tokens": 5, "cost_usd": 0.001}}


def _spend_seed(this_run=None, total=None):
    """Fake `_spend_by_district` (#147): one function serving both governor scopes — `handoff_hash=`
    returns this run's per-district spend (its SUM is the run seed), `district_ids=` the cumulative
    per-district total. Seeds are CONSISTENT by construction: run total = sum of the per-district
    dict, and each district's lifetime total is floored at its this-run spend (a run's rows ARE part
    of the cumulative SUM in real data) — unlike the old independent-mock trio that could set run=0
    while a district read 999."""
    this_run, total = this_run or {}, total or {}
    def _f(*, handoff_hash=None, district_ids=None):
        if district_ids is not None:
            return {d: max(total.get(d, 0.0), this_run.get(d, 0.0))
                    for d in set(total) | set(this_run)}
        return dict(this_run)
    return _f


def _mock_env(monkeypatch, already):
    monkeypatch.setattr(R7, "_run_district", _fake_pd)
    monkeypatch.setattr(R7, "_require_key", lambda: None)
    monkeypatch.setattr(R7, "district_dirs", lambda ids: {})
    monkeypatch.setattr(R7.gdb, "init_precious_schema", lambda: None)
    monkeypatch.setattr(R7.gdb, "session_scope", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(R7, "_already_extracted", lambda hh: set(already))
    # REQ-051 governor seed (DB SUM(cost_usd)) — one query now (#147); the shipped budget.json caps
    # ($25/run, $1/district, $3/district-total) don't trip on this test's $0.001/district, inert here.
    monkeypatch.setattr(R7, "_spend_by_district", _spend_seed())
    monkeypatch.setattr(R7, "write_district_receipt", lambda pd, hh, **k: "/tmp/r.json")
    monkeypatch.setattr(R7.DS, "export_status", lambda s: None)
    # the request-loop detect/persist + #233 withdraw run in the same persist txn — no-op them here
    # (their own tests cover them)
    monkeypatch.setattr(R7, "detect_and_persist_requests", lambda s, pd, hh, **kw: 0)
    monkeypatch.setattr(R7, "withdraw_satisfied_requests", lambda s, did, **kw: [])
    persisted = []
    monkeypatch.setattr(R7, "persist_run_session",
                        lambda s, results, **kw: persisted.append(next(iter(results["districts"]))))
    return persisted


def _scripted_run(monkeypatch, tmp_path, batches):
    run, write, receipt = R7._run_district, R7.write_district_receipt, R7.district_receipt
    persisted = _mock_env(monkeypatch, already=set())
    monkeypatch.setattr(R7, "_run_district", run)
    monkeypatch.setattr(R7, "write_district_receipt", write)
    monkeypatch.setattr(R7, "district_receipt",
                        lambda pd, hh, cc=None, pf=None, root=None, path=None: receipt(pd, hh, cc, pf, root or tmp_path, path))
    monkeypatch.setattr(R7, "_stage7_capture_receipt", lambda *a: None)
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "synthetic page")
    monkeypatch.setattr(R7, "consensus_context_for_district", lambda *a: {})
    monkeypatch.setattr(R7, "_early_exit_enabled", lambda *a: False)
    monkeypatch.setattr(R7.OR, "TRANSIENT_BACKOFF_S", ())
    doc = deepcopy(DOC)
    cfg = doc["councils"]["lc"] = R7.C6.load_configs()["low-cost-text"]
    members = set(cfg["voters"] + [cfg["judge"]])
    monkeypatch.setattr(R7.MC, "load_catalog", lambda _: {"status": "checked", "ids": members, "rows": []})
    return doc, patch_sequence(monkeypatch, R7.OR, batches), persisted


def _empty_read():
    return [Chunk([Choice("[]", "stop")], Usage(10, 2, 0.01))]


def _exhaust(error):
    return [error] * (1 + R7.OR.TRANSIENT_RETRIES)


def test_halted_receipt_is_not_backfilled(monkeypatch, tmp_path):
    _mock_env(monkeypatch, already=set())
    (tmp_path / "extraction_zzhalt_test.json").write_text(json.dumps(
        {"district": {"district_id": "ZZ1308BF", "halted": "Voter failed"}}))
    monkeypatch.setattr(R7, "detect_and_persist_requests", lambda *a, **kw: pytest.fail("detect"))
    monkeypatch.setattr(R7, "withdraw_satisfied_requests", lambda *a, **kw: pytest.fail("withdraw"))
    assert R7.backfill_requests("zzhalt", root=tmp_path) == 0


def test_no_judge_without_a_voter_answer(monkeypatch, tmp_path):
    errors = _exhaust(sdk_error(status=429, message="busy"))
    doc, calls, _ = _scripted_run(monkeypatch, tmp_path, errors * 2 + [_empty_read()])
    doc["districts"].pop()
    result = R7.run_council_streaming(doc)
    assert [c["model"] for c in calls] == [
        voter for voter in doc["councils"]["lc"]["voters"] for _ in errors]
    assert result["districts"]["ZZS1"]["n_judged"] == 0
    assert len(R7.transient_voter_failures(result)) == 2


def test_exhausted_voter_sends_even_empty_read_to_judge(monkeypatch, tmp_path):
    errors = _exhaust(sdk_error(status=429, message="busy"))
    doc, calls, _ = _scripted_run(monkeypatch, tmp_path, errors + [_empty_read(), _empty_read()])
    doc["districts"].pop()
    cfg = doc["councils"]["lc"]
    result = R7.run_council_streaming(doc, persist=True)
    assert [c["model"] for c in calls] == [cfg["voters"][0]] * len(errors) + [cfg["voters"][1], cfg["judge"]]
    pd = result["districts"]["ZZS1"]
    assert pd["n_judged"] == 1 and not pd["accepted"]
    receipt = json.loads(next(tmp_path.glob("*.json")).read_text())
    expected = [{"district_id": "ZZS1", "rec_key": "ZZS1:aa", "file": "x.txt", "kind": "text",
                 "model": cfg["voters"][0], "error_class": "RateLimitError", "error_code": 429,
                 "attempts": len(errors)}]
    assert R7.transient_voter_failures(receipt) == R7.transient_voter_failures(result) == expected
    assert R7.transient_voter_failures({"district": {}}) == []


def test_breaker_counts_pages_per_voter_not_reps_or_judge(monkeypatch, tmp_path):
    errors = _exhaust(sdk_error(timeout=True))
    doc, calls, _ = _scripted_run(monkeypatch, tmp_path,
                                  (errors + [_empty_read()] + errors) * 2 + [_empty_read()] + errors * 2)
    reps = doc["districts"][0]["records"][0]["reps"]
    reps.append(dict(reps[0], file="alternate.txt"))
    result = R7.run_council_streaming(doc)
    assert result["telemetry"]["judge_calls"] == 3
    cases = R7.transient_voter_failures(result)
    assert [c["file"] for c in cases] == ["x.txt", "alternate.txt", "y.txt"]
    assert all(c["error_class"] == "APITimeoutError" and c["error_code"] is None for c in cases)


def test_breaker_stops_before_next_call_and_keeps_receipt(monkeypatch, tmp_path):
    errors = _exhaust(sdk_error(status=503, message="unavailable"))
    page = [_empty_read()] + errors
    doc, calls, persisted = _scripted_run(monkeypatch, tmp_path,
                                          page + [_empty_read()] * 3 + page + [_empty_read()])
    records = doc["districts"][0]["records"]
    records.append(dict(records[0], rec_key="ZZS1:clean"))
    voter = doc["councils"]["lc"]["voters"][1]
    with pytest.raises(SystemExit, match=voter):
        R7.run_council_streaming(doc, persist=True)
    assert len(calls) == 2 * len(page) + 3 and persisted == ["ZZS1", "ZZS2"]
    receipt = json.loads(next(tmp_path.glob("*ZZS2*.json")).read_text())
    assert voter in receipt["district"]["halted"]
    assert receipt["district"]["telemetry"]["cost_usd"] == pytest.approx(0.01)
    assert R7.transient_voter_failures(receipt)[0]["error_code"] == 503


def test_configured_limit_halts_within_district(monkeypatch, tmp_path):
    errors = _exhaust(sdk_error(timeout=True))
    doc, calls, _ = _scripted_run(monkeypatch, tmp_path, errors)
    load = R7.CFG.load
    budget = deepcopy(load("budget"))
    budget["caps"]["stage7_max_transient_pages_per_voter"] = 1
    monkeypatch.setattr(R7.CFG, "load", lambda name: budget if name == "budget" else load(name))
    with pytest.raises(SystemExit, match=doc["councils"]["lc"]["voters"][0]):
        R7.run_council_streaming(doc)
    assert len(calls) == len(errors)


@pytest.mark.govdb
@pytest.mark.integration
def test_partial_run_does_not_advance_prices(price_session, monkeypatch, tmp_path, capsys):
    from sqlalchemy import text
    s = price_session
    write = R7.write_district_receipt
    _mock_env(monkeypatch, already=set())
    monkeypatch.setattr(R7.gdb, "session_scope", lambda: contextlib.nullcontext(s))
    monkeypatch.setattr(R7, "write_district_receipt", write)
    monkeypatch.setattr(R7.paths, "ACQUISITION", tmp_path)
    monkeypatch.setattr(R7.paths, "RAW_CAPTURES", tmp_path / "caps")
    row = {"id": "m1", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}
    R7.CP.record_prices(s, {"m1": row}, ["m1"], "2026-01-01T00:00:00Z")
    row["pricing"]["completion"] = "0.000003"
    catalog = {"ids": {"m1", "m2", "j1"}, "rows": [row], "status": "checked"}
    monkeypatch.setattr(R7.MC, "load_catalog", lambda fetcher=None: catalog)

    def partial(did, *args, **kwargs):
        if did == "ZZS2":
            raise RuntimeError("district failed")
        return _fake_pd(did, *args, **kwargs)

    monkeypatch.setattr(R7, "_run_district", partial)
    failed = R7.run_council_streaming(DOC, persist=True)
    flag, = failed["price_flags"]
    assert flag in capsys.readouterr().out
    assert json.loads(next((tmp_path / "extractions").glob("*.json")).read_text())["price_flags"] == [flag]
    assert s.scalar(text("SELECT count(*) FROM catalog_price_observation")) == 1
    monkeypatch.setattr(R7, "_run_district", _fake_pd)
    assert R7.run_council_streaming(DOC, persist=True)["price_flags"] == [flag]
    assert s.scalar(text("SELECT count(*) FROM catalog_price_observation")) == 2
    assert "price_flags" not in R7.run_council_streaming(DOC, persist=True)


def test_group_reps_by_district():
    by = R7._group_reps_by_district(R6.plan_requests(DOC))
    assert set(by) == {"ZZS1", "ZZS2"}
    assert len(by["ZZS1"]) == 1 and by["ZZS1"][0]["voters"] == ["m1", "m2"]


def test_streaming_persists_each_district(monkeypatch):
    persisted = _mock_env(monkeypatch, already=set())
    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    # both districts persisted, in order, each on its own (durable as it finishes)
    assert persisted == ["ZZS1", "ZZS2"]
    assert set(out["districts"]) == {"ZZS1", "ZZS2"}


def test_resume_skips_already_extracted(monkeypatch):
    persisted = _mock_env(monkeypatch, already={"ZZS1"})   # S1 already done last run
    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    assert persisted == ["ZZS2"]                 # only the unfinished district re-run/persisted
    assert set(out["districts"]) == {"ZZS2"}     # skipped district not re-collected this session


def test_no_resume_reruns_everything(monkeypatch):
    persisted = _mock_env(monkeypatch, already={"ZZS1"})
    R7.run_council_streaming(DOC, persist=True, resume=False)
    assert persisted == ["ZZS1", "ZZS2"]         # resume off → the skip-set is ignored


def test_no_persist_makes_no_db_calls(monkeypatch):
    persisted = _mock_env(monkeypatch, already={"ZZS1", "ZZS2"})
    catalog = {"ids": {"m1", "m2", "j1"}, "status": "checked",
               "rows": [{"id": "m1", "pricing": {"prompt": "1", "completion": "2"}}]}
    monkeypatch.setattr(R7.MC, "load_catalog", lambda fetcher=None: catalog)
    # Mode stability has an independent target lookup even on previews.
    monkeypatch.setattr(R7, "_early_exit_targets", lambda ids: {})
    monkeypatch.setattr(R7.gdb, "session_scope", lambda: pytest.fail("preview opened a DB session"))
    out = R7.run_council_streaming(DOC, persist=False, resume=True)
    assert persisted == []                        # persist=False → nothing written, nothing skipped
    assert set(out["districts"]) == {"ZZS1", "ZZS2"}


def test_probe_run_kind_threaded_to_persist_and_skips_request_loop(monkeypatch):
    """#148 review: the run_kind seam has real coverage — a probe doc's flag must reach EVERY
    per-district persist call (else a '-vision2' probe persists as production and the shadowing bug
    returns), and the request loop must NOT run (a probe's directives would surface as reviewable
    production work in gate@7 and could be swept into a paid follow-up)."""
    _mock_env(monkeypatch, already=set())
    kinds, detected = [], []
    monkeypatch.setattr(R7, "persist_run_session",
                        lambda s, results, **kw: kinds.append(results.get("run_kind")))
    monkeypatch.setattr(R7, "detect_and_persist_requests",
                        lambda s, pd, hh, **kw: detected.append(pd["district_id"]) or 0)
    probe = dict(DOC)
    probe["handoff_hash"] = DOC["handoff_hash"] + "-vision2"
    probe["run_kind"] = "probe"
    out = R7.run_council_streaming(probe, persist=True, resume=True)
    assert kinds == ["probe", "probe"]           # threaded into BOTH per-district persists
    assert detected == []                        # request loop skipped for probes
    assert out["run_kind"] == "probe"


def test_production_run_kind_defaults_and_runs_request_loop(monkeypatch):
    """#148: a doc with NO run_kind persists as production and the request loop runs as before."""
    _mock_env(monkeypatch, already=set())
    kinds, detected = [], []
    monkeypatch.setattr(R7, "persist_run_session",
                        lambda s, results, **kw: kinds.append(results.get("run_kind")))
    monkeypatch.setattr(R7, "detect_and_persist_requests",
                        lambda s, pd, hh, **kw: detected.append(pd["district_id"]) or 0)
    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    assert kinds == ["production", "production"]
    assert detected == ["ZZS1", "ZZS2"]
    assert out["run_kind"] == "production"


def test_budget_run_cap_halts_before_paid_district(monkeypatch):
    """REQ-051: the run halts cleanly at the run cap — the already-spent prior run seeds the governor
    over ceiling, so NO further district is extracted (durability: nothing new persisted)."""
    persisted = _mock_env(monkeypatch, already=set())
    # prior run spend already over the $25 run cap (run seed = sum of this-run per-district spend).
    monkeypatch.setattr(R7, "_spend_by_district", _spend_seed(this_run={"ZZS1": 999.0}))
    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    assert persisted == []                        # halted before the first paid district
    assert out["districts"] == {}


def test_budget_district_cap_skips_but_run_continues(monkeypatch):
    """REQ-051: a per-district (per-run) ceiling skips the over-budget district, continues to the next.
    ZZS1 at $2 clears the $1 per-district cap; the run total ($2) stays under the $25 run cap — the
    consolidated seed (#147) makes run = sum(per-district), so the value must isolate ONE cap."""
    persisted = _mock_env(monkeypatch, already=set())
    monkeypatch.setattr(R7, "_spend_by_district", _spend_seed(this_run={"ZZS1": 2.0}))
    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    assert persisted == ["ZZS2"]                  # ZZS1 skipped (over $1), ZZS2 still runs (run $2 < $25)
    assert set(out["districts"]) == {"ZZS2"}


def test_budget_district_TOTAL_cap_skips_across_handoffs(monkeypatch):
    """REQ-051: the CUMULATIVE per-district cap (all handoffs) skips a district whose lifetime spend is
    over ceiling, even though THIS handoff's per-run spend is 0 — the request-loop runaway guard."""
    persisted = _mock_env(monkeypatch, already=set())
    # this run: nothing yet (run + per-run-district under cap); lifetime ZZS1 $4 > $3 total cap.
    monkeypatch.setattr(R7, "_spend_by_district", _spend_seed(total={"ZZS1": 4.0}))
    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    assert persisted == ["ZZS2"]                  # ZZS1 skipped on the TOTAL cap; ZZS2 still runs
    assert set(out["districts"]) == {"ZZS2"}


def test_one_district_failure_does_not_abort_the_batch(monkeypatch):
    """#173: an unexpected failure computing ONE district is recorded and the run continues to the
    next — the original #122 symptom was a single bad rep stranding districts 16..18. The failed
    district lands in out['failed']; the healthy ones are still processed + persisted."""
    persisted = _mock_env(monkeypatch, already=set())

    def _boom_on_S1(did, name, *a, **k):
        if did == "ZZS1":
            raise FileNotFoundError("captures/…/harvest_slice.txt")   # the Marshall class of failure
        return _fake_pd(did, name)
    monkeypatch.setattr(R7, "_run_district", _boom_on_S1)

    out = R7.run_council_streaming(DOC, persist=True, resume=True)
    assert persisted == ["ZZS2"]                       # the healthy district still ran + persisted
    assert set(out["districts"]) == {"ZZS2"}
    assert [f["district_id"] for f in out["failed"]] == ["ZZS1"]
    assert "FileNotFoundError" in out["failed"][0]["error"]


def test_billing_auth_error_halts_the_whole_run(monkeypatch):
    """#173: BillingAuthError is the ONE per-district exception that must NOT be swallowed — every
    later paid call fails identically (bad key / exhausted balance), so the run halts, not skips."""
    import pytest
    _mock_env(monkeypatch, already=set())

    def _billing(did, name, *a, **k):
        raise R7.OR.BillingAuthError(f"{did}: HTTP 402 — insufficient balance")
    monkeypatch.setattr(R7, "_run_district", _billing)

    with pytest.raises(R7.OR.BillingAuthError):
        R7.run_council_streaming(DOC, persist=True, resume=True)


@pytest.mark.parametrize("school, second_end", [("Birch", None), ("Maple", "14:00")])
def test_judge_skips_only_unchangeable_rows(monkeypatch, school, second_end):
    voters = ["google/gemini-2.5-flash-lite", "mistralai/mistral-small-24b-instruct-2501"]
    judge = "qwen/qwen3-235b"
    councils = {"lc": {"voters": voters, "judge": judge, "prompts": {"default": "p"}}}
    group = {"rec_key": "D:a", "file": "x.txt", "kind": "text", "council_id": "lc",
             "voters": voters, "prompt_ids": dict.fromkeys(voters, "p")}
    ctx = {"roster_recs": {"elementary": [{"name": "Bucks Hill School", "school_id": "B1"}]}}

    def row(name, band="elementary", end="15:00"):
        return {"school_name": name, "grade_level": band, "start_time": "08:00", "end_time": end}

    common = [row("Schools"), row("Bucks Hill PreK"), row("Oak", end="10:00"), row("Cedar")]
    replies = {voters[0]: common + [row("Pine")], voters[1]: common + [row("Pine", "middle")],
               judge: [row(name) for name in ("Schools", "Bucks Hill PreK", "Oak", "Pine", school)]}
    called = []

    def call(model, prompt, kind, content):
        called.append(model)
        return R7.OR.CallResult(model=model, ok=True, content=json.dumps(replies[model]), cost_usd=0.01)

    monkeypatch.setattr(R7, "resolve_content", lambda *a: "fixture")
    monkeypatch.setattr(R7, "_call", call)

    def run():
        called.clear()
        return R7._run_district("D", "Dville", [group], councils, None, use_judge=True, ctx=ctx)

    # Force the old dispatch policy without changing how consensus applies the judge's answer.
    with patch.object(R7, "AGG", wraps=R7.AGG) as agg:
        agg.judge_can_resolve = lambda row: True
        paid = run()
    assert called == voters + [judge]
    assert paid["telemetry"]["judge_calls"] == 1
    assert {u["reason"] for u in paid["unresolved"]} == {
        "degenerate_school_name", "excluded_school_type", "band_disagreement", "implausible"}

    skipped = run()
    assert called == voters
    assert skipped["reps"][0]["judge_skipped"] == "no_judge_resolvable_rows"
    with monkeypatch.context() as m:
        m.setattr(R7, "JUDGE_SKIPPED_NO_RESOLVABLE_ROWS", "changed-marker")
        assert run()["reps"][0]["judge_skipped"] == "changed-marker"
    assert skipped["n_judged"] == skipped["telemetry"]["judge_calls"] == 0
    assert skipped["telemetry"]["cost_usd"] == 0.02
    for key in ("accepted", "unresolved", "bands"):
        assert skipped[key] == paid[key]

    replies[voters[0]].append(row(school))
    if second_end:
        replies[voters[1]].append(row(school, end=second_end))
    mixed = run()
    assert called == voters + [judge]
    assert "judge_skipped" not in mixed["reps"][0]
    assert mixed["unresolved"] == skipped["unresolved"]
    assert [f["school"] for f in mixed["accepted"] if f["method"] == "judge"] == [school.lower()]


def test_run_district_isolates_one_unreadable_rep(monkeypatch):
    """#173 (the deeper half): a single unreadable rep must not lose the DISTRICT — it's recorded as a
    failed rep (no calls, carries the error, counted in telemetry) while the district's OTHER reps
    still extract. This is exactly the Marshall harvest_slice case: one bad rep of several."""
    def _resolve(ddir, rec_key, file, kind):
        if file == "bad.txt":
            raise FileNotFoundError(f"captures/…/{file}")
        return "GOOD CONTENT"
    monkeypatch.setattr(R7, "resolve_content", _resolve)
    monkeypatch.setattr(R7, "_call", lambda m, p, k, c: R7.OR.CallResult(model=m, ok=True, content="[]"))
    monkeypatch.setattr(R7.PARSE, "parse_schedules", lambda content: [{"school": "x"}])
    monkeypatch.setattr(R7.AGG, "consensus_school_facts", lambda rows, judge=None, **kw: (
        [{"band": "high", "school": "x", "start": "08:00", "end": "14:00",
          "gross": 360, "method": "council_agree", "models": ["m1", "m2"]}], []))
    monkeypatch.setattr(R7.AGG, "district_bands_from_facts", lambda facts: {})

    groups = [
        {"rec_key": "D:aa", "file": "bad.txt", "kind": "text", "council_id": "lc",
         "voters": ["m1", "m2"], "prompt_ids": {"m1": "p", "m2": "p"}},
        {"rec_key": "D:bb", "file": "good.txt", "kind": "text", "council_id": "lc",
         "voters": ["m1", "m2"], "prompt_ids": {"m1": "p", "m2": "p"}},
    ]
    councils = {"lc": {"voters": ["m1", "m2"], "prompts": {"default": "p"}}}   # no judge → no judge path

    pd = R7._run_district("D", "Dville", groups, councils, None, use_judge=True)

    assert pd["n_reps"] == 2                                   # both reps attempted
    bad = next(r for r in pd["reps"] if r["file"] == "bad.txt")
    assert bad["calls"] == [] and "FileNotFoundError" in bad["error"] and bad["accepted"] == []
    good = next(r for r in pd["reps"] if r["file"] == "good.txt")
    assert good["accepted"] and not good.get("error")         # the good rep extracted normally
    assert len(pd["accepted"]) == 1                           # the district still has its coverage
    assert pd["telemetry"]["errors"] == 1 and pd["telemetry"]["rep_errors"] == 1


def test_run_district_reraises_billing_from_a_rep(monkeypatch):
    """#173: a BillingAuthError raised while processing a rep propagates out of _run_district (halts),
    it is never caught by the per-rep skip guard."""
    import pytest
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "CONTENT")

    def _billing(*a, **k):
        raise R7.OR.BillingAuthError("HTTP 402")
    monkeypatch.setattr(R7, "_call", _billing)

    groups = [{"rec_key": "D:aa", "file": "x.txt", "kind": "text", "council_id": "lc",
               "voters": ["m1"], "prompt_ids": {"m1": "p"}}]
    with pytest.raises(R7.OR.BillingAuthError):
        R7._run_district("D", "Dville", groups, {"lc": {"voters": ["m1"], "prompts": {}}}, None, False)


def test_run_district_failed_rep_keeps_already_billed_calls(monkeypatch):
    """#184: when a rep fails AFTER one or more voter calls already succeeded (and were billed), those
    calls are preserved in the failure record — their cost must not vanish from telemetry/receipts."""
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "CONTENT")
    monkeypatch.setattr(R7, "_call", lambda m, p, k, c: R7.OR.CallResult(
        model=m, ok=True, content="[]", cost_usd=0.002, prompt_tokens=10, completion_tokens=5))
    monkeypatch.setattr(R7.PARSE, "parse_schedules", lambda content: [])

    def _consensus_boom(rows, judge=None, **kw):
        raise ValueError("consensus blew up AFTER both voters were billed")
    monkeypatch.setattr(R7.AGG, "consensus_school_facts", _consensus_boom)
    monkeypatch.setattr(R7.AGG, "district_bands_from_facts", lambda facts: {})

    groups = [{"rec_key": "D:aa", "file": "x.txt", "kind": "text", "council_id": "lc",
               "voters": ["m1", "m2"], "prompt_ids": {"m1": "p", "m2": "p"}}]
    pd = R7._run_district("D", "Dville", groups, {"lc": {"voters": ["m1", "m2"], "prompts": {}}},
                          None, use_judge=False)
    rep = pd["reps"][0]
    assert "consensus blew up" in rep["error"]
    assert len(rep["calls"]) == 2                          # BOTH billed voter calls preserved (#184)
    assert pd["telemetry"]["cost_usd"] == 0.004            # their $ still counted, not silently lost
    assert pd["telemetry"]["rep_errors"] == 1


def test_run_district_isolates_a_malformed_rep_group(monkeypatch):
    """#185: a rep-group missing a required key is isolated at the REP level (recorded + skipped) — it
    must not raise out of _run_district and strand the district's OTHER reps (the #122 symptom)."""
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "CONTENT")
    monkeypatch.setattr(R7, "_call", lambda m, p, k, c: R7.OR.CallResult(model=m, ok=True, content="[]"))
    monkeypatch.setattr(R7.PARSE, "parse_schedules", lambda c: [])
    monkeypatch.setattr(R7.AGG, "consensus_school_facts", lambda rows, judge=None, **kw: ([], []))
    monkeypatch.setattr(R7.AGG, "district_bands_from_facts", lambda facts: {})

    groups = [
        {"rec_key": "D:aa", "kind": "text", "council_id": "lc", "prompt_ids": {}},   # MISSING file+voters
        {"rec_key": "D:bb", "file": "good.txt", "kind": "text", "council_id": "lc",
         "voters": ["m1"], "prompt_ids": {"m1": "p"}},
    ]
    pd = R7._run_district("D", "Dville", groups, {"lc": {"voters": ["m1"], "prompts": {}}}, None, False)
    assert pd["n_reps"] == 2                               # both attempted, neither stranded the other
    assert "KeyError" in pd["reps"][0]["error"]            # malformed group isolated at rep level, not raised
    assert pd["reps"][1].get("error") is None             # the healthy rep still ran


def test_run_district_bands_failure_preserves_billed_reps(monkeypatch):
    """#183: a bug in post-loop band aggregation must NOT discard the district's already-billed reps —
    the reps + telemetry survive (so the district persists + spend is recorded), bands go empty."""
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "CONTENT")
    monkeypatch.setattr(R7, "_call", lambda m, p, k, c: R7.OR.CallResult(
        model=m, ok=True, content="[]", cost_usd=0.003))
    monkeypatch.setattr(R7.PARSE, "parse_schedules", lambda c: [{"school": "x"}])
    monkeypatch.setattr(R7.AGG, "consensus_school_facts", lambda rows, judge=None, **kw: (
        [{"band": "high", "school": "x", "start": "08:00", "end": "14:00", "gross": 360,
          "method": "council_agree", "models": ["m1"]}], []))

    def _bands_boom(facts):
        raise KeyError("gross_minutes")
    monkeypatch.setattr(R7.AGG, "district_bands_from_facts", _bands_boom)

    groups = [{"rec_key": "D:aa", "file": "x.txt", "kind": "text", "council_id": "lc",
               "voters": ["m1"], "prompt_ids": {"m1": "p"}}]
    pd = R7._run_district("D", "Dville", groups, {"lc": {"voters": ["m1"], "prompts": {}}}, None, False)
    assert pd["bands"] == {} and "district_bands" in pd["error"]   # aggregation failed → empty, not lost
    assert len(pd["reps"]) == 1 and pd["reps"][0]["accepted"]      # the billed rep survives
    assert pd["telemetry"]["cost_usd"] == 0.003                    # its spend is still recorded


def test_print_council_reports_failed_districts(capsys):
    """#188: the CLI summary surfaces out['failed'] — a redirected-to-log run must not read as clean
    when districts were skipped (the console path already alerts; the CLI path lagged)."""
    out = {"telemetry": {"calls": 1, "judge_calls": 0, "errors": 0, "prompt_tokens": 1,
                         "completion_tokens": 1, "cost_usd": 0.0, "truncated": 0},
           "districts": {}, "failed": [{"district_id": "ZZBAD", "error": "KeyError: 'x'"}]}
    R7._print_council(out)
    printed = capsys.readouterr().out
    assert "1 districts FAILED" in printed and "ZZBAD" in printed and "KeyError" in printed


def test_frozen_handoff_with_blind_image_judge_refused(monkeypatch):
    """#138 (the #82-recurrence guard): a frozen handoff EMBEDS its council configs, so a pre-swap
    image handoff still names the dead text-only judge — the run must refuse BEFORE any paid call
    (re-freeze under current configs), not 404 every judge call while paying for voters."""
    import copy
    import pytest
    doc = copy.deepcopy(DOC)
    doc["councils"]["image"] = {"voters": ["google/gemini-2.5-flash", "mistralai/mistral-large-2512"],
                                "judge": "deepseek/deepseek-v3.2",        # text-only — the #82 bug
                                "prompts": {"default": "stage6.extract.vision.v1"}}
    doc["districts"][0]["records"][0]["reps"] = [
        {"file": "raster_p-1.png", "kind": "image", "councils": ["image"]}]
    called = []
    monkeypatch.setattr(R7, "_run_district", lambda *a, **k: called.append(a) or None)
    with pytest.raises(ValueError, match="not vision-capable|404"):
        R7.run_council_streaming(doc, persist=False)
    assert called == []      # refused before any district ran


def test_current_image_council_passes_the_vision_check():
    """The amended (post-#82) image council — Qwen-VL judge — must pass the frozen-doc check."""
    from infrastructure.acquisition.stage6_handoff import councils as C6
    doc = {"councils": {"image": C6.get("image")},
           "districts": [{"district_id": "Z", "records": [
               {"rec_key": "Z:a", "reps": [{"file": "p.png", "kind": "image", "councils": ["image"]}]}]}]}
    R7._check_image_councils(doc)     # must not raise


def test_write_district_receipt_central_atomic_and_capture(tmp_path, monkeypatch):
    """REQ-164 + the atomic fix: write_district_receipt writes the crash-safe central receipt AND a
    per-district capture-dir audit receipt pointing at it."""
    import json
    from pathlib import Path
    from infrastructure.acquisition.common import paths
    from infrastructure.acquisition.common import receipts as RCPT
    monkeypatch.setattr(paths, "RAW_CAPTURES", tmp_path / "caps")

    # globally-unique district id: latest_receipt can never pick up another test's same-second receipt
    # if RAW_CAPTURES isolation falls to the shared pytest quarantine (a paths-module reload elsewhere).
    pd = {"district_id": "7770077", "state": "AR", "telemetry": {"cost_usd": 0.1}}
    rp = R7.write_district_receipt(pd, "hh123", root=tmp_path / "ext")

    assert Path(rp).exists() and Path(rp).name.startswith("extraction_hh123_7770077_")
    assert not list((tmp_path / "ext").glob("*.tmp"))            # atomic — no temp left behind
    cap = RCPT.latest_receipt("7770077", "", "stage7_extract")
    assert cap is not None and ".py-" in cap.name
    d = json.loads(cap.read_text())
    assert d["stage"] == 7 and d["district"]["district_id"] == "7770077"
    assert d["central_receipt"] == Path(rp).name
