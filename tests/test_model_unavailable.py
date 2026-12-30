"""#1120/#1121/#1122 (phase P1, acceptance property 6): a dead council model is a distinct, unretried
error kind that marks the council, and a handoff naming a model absent from the catalog is refused."""
import ast
import io
import json
import logging
import pathlib
import re
import types
from datetime import date

import openai
import pytest

import openai_fakes as _F
from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.common import model_families as MF
from infrastructure.acquisition.process_governance.stage7_run import council_degraded
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage6_handoff import handoff as HND
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.acquisition.stage7_extract import requests as RQ

_REAL_FETCH = MC.fetch_catalog_ids          # captured at import, before the autouse offline stub
BODY = {"model": "google/gemini-2.5-flash", "messages": [{"role": "user", "content": "x"}]}
NO_ENDPOINTS = "No endpoints found for google/gemini-2.5-flash."
GEM, MIS, QWEN = "google/gemini-2.5-flash", "mistralai/mistral-large-2512", "qwen/qwen3-vl-235b-a22b-instruct"


def _raising_client(monkeypatch, err):
    calls = []

    def _create(**b):
        calls.append(b)
        raise err

    class _C:
        def __init__(self, **kw):
            self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=_create))

    monkeypatch.setattr(openai, "OpenAI", _C)
    monkeypatch.setattr(OR, "resolve_key", lambda explicit=None: "sk-test")
    return calls


# ---------------------------------------------------------------- #1121/#1154 classification
@pytest.mark.parametrize("status,message,kind", [
    (404, NO_ENDPOINTS, "model_unavailable"),
    (404, "anything at all", "model_unavailable"),
    (None, "mid-stream: " + NO_ENDPOINTS, "model_unavailable"),
    (None, "model not found", "model_unavailable"),
    (None, "foo/bar is not a valid model ID", "model_unavailable"),
    (400, "foo/bar is not a valid model ID", "model_unavailable"),      # #1154 (reported shape)
    (400, "maximum context length is 32768", "context"),
    (400, "invalid role in message 3", "transient"),
    (500, NO_ENDPOINTS, "transient"),
    (429, "rate limited", "transient"),
])
def test_classifier_on_the_sdks_real_error_text(status, message, kind):
    if status is None:
        assert OR.classify_error(None, message) == kind
        return
    e = _F.sdk_error(status=status, message=message)
    assert OR.classify_error(e.status_code, str(e)) == kind


def test_404_no_endpoints_is_model_unavailable_and_not_retried(monkeypatch):
    calls = _raising_client(monkeypatch, _F.sdk_error(status=404, message=NO_ENDPOINTS))
    res = OR.call(BODY)
    assert not res.ok and res.error_kind == "model_unavailable"
    assert NO_ENDPOINTS in res.error
    assert len(calls) == 1 and res.transient_retries == 0


def test_503_is_still_retried(monkeypatch):
    calls = _raising_client(monkeypatch, _F.sdk_error(status=503, message="overloaded"))
    res = OR.call(BODY)
    assert res.error_kind == "transient" and len(calls) == 1 + OR.TRANSIENT_RETRIES


# ---------------------------------------------------------------- #1122 degraded marking
def _dead(model, role):
    return {"model": model, "role": role, "ok": False, "error_kind": "model_unavailable",
            "error": NO_ENDPOINTS}


def test_dead_voter_marks_the_council_degraded():
    d = council_degraded([_dead(GEM, "voter"),
                          {"model": MIS, "role": "voter", "ok": True, "n_facts": 4}])
    assert d["models"] == [GEM] and d["kinds"] == {GEM: MF.DEGRADED_UNAVAILABLE}


def test_dead_judge_has_its_own_marker():
    d = council_degraded([{"model": GEM, "role": "voter", "ok": True, "n_facts": 2},
                          _dead(QWEN, "judge")])
    assert d["models"] == [QWEN] and d["kinds"] == {QWEN: MF.DEGRADED_JUDGE_UNAVAILABLE}


def test_transient_voter_is_marked_but_recovered_voter_and_transient_judge_are_not():
    d = council_degraded([
        {"model": MIS, "role": "voter", "ok": False, "error_kind": "transient", "error": "timeout"},
        {"model": GEM, "role": "voter", "ok": True, "transient_retries": 1},
        {"model": QWEN, "role": "judge", "ok": False, "error_kind": "transient", "error": "timeout"},
    ])
    assert d["kinds"] == {MIS: MF.DEGRADED_TRANSIENT}


def test_unavailable_is_the_strongest_kind_and_judge_the_weakest():
    P = MF.DEGRADED_PRECEDENCE
    assert P[0] == MF.DEGRADED_UNAVAILABLE                      # #1158: a dead model outranks overflow
    assert (P.index(MF.DEGRADED_UNAVAILABLE) < P.index(MF.DEGRADED_OVERFLOW) < P.index(MF.DEGRADED_REFUSED)
            < P.index(MF.DEGRADED_TRUNCATED) < P.index(MF.DEGRADED_JUDGE_UNAVAILABLE))
    assert MF.strongest_kind([MF.DEGRADED_OVERFLOW, MF.DEGRADED_UNAVAILABLE]) == MF.DEGRADED_UNAVAILABLE
    assert MF.strongest_kind([MF.DEGRADED_JUDGE_UNAVAILABLE, MF.DEGRADED_UNAVAILABLE]) == MF.DEGRADED_UNAVAILABLE


# ---------------------------------------------------------------- #1155 legacy receipts
@pytest.mark.parametrize("role,model", [("voter", GEM), ("judge", QWEN)])
@pytest.mark.parametrize("ek", ["transient", None])
def test_1155_legacy_404_stored_as_transient_is_marked_on_replay(role, model, ek):
    call = {"model": model, "role": role, "ok": False, "error": NO_ENDPOINTS}
    if ek:
        call["error_kind"] = ek
    want = MF.DEGRADED_UNAVAILABLE if role == "voter" else MF.DEGRADED_JUDGE_UNAVAILABLE
    assert council_degraded([call])["kinds"] == {model: want}


def test_1155_one_predicate_serves_classifier_and_replay():
    assert MF.is_model_unavailable(404, "x") and MF.is_model_unavailable(None, NO_ENDPOINTS)
    assert MF.is_model_unavailable(400, "a/b is not a valid model ID")
    assert not MF.is_model_unavailable(500, NO_ENDPOINTS)
    assert not hasattr(OR, "MODEL_UNAVAILABLE_MARKERS")


# ---------------------------------------------------------------- #1156 no remedy for an unread rep
@pytest.mark.parametrize("calls", [[_dead(GEM, "voter")], [_dead(QWEN, "judge")]])
def test_1156_zero_yield_dead_model_emits_no_remedy_and_is_counted(calls):
    rep = {"rec_key": "D1:x", "file": "a.png", "accepted": [], "council_degraded": council_degraded(calls)}
    result = {"district_id": "D1", "reps": [rep], "accepted": [], "unresolved": [], "bands": {}}
    explain = {}
    reqs = RQ.detect_requests(result, claimed_bands=[], explain=explain,
                              alternates_by_rec={"D1:x": [{"file": "b.txt", "kind": "text", "n_times": 9}]})
    assert reqs == []
    assert explain["suppressed_unavailable_reps"] == 1


def test_1156_other_degraded_kinds_still_route():
    rep = {"rec_key": "D1:x", "file": "a.png", "accepted": [],
           "council_degraded": council_degraded([
               {"model": GEM, "role": "voter", "ok": False, "error_kind": "context", "error": "x"}])}
    reqs = RQ.detect_requests({"district_id": "D1", "reps": [rep], "accepted": [], "unresolved": [],
                               "bands": {}}, claimed_bands=[])
    assert [r["route"] for r in reqs] == ["7->3"]


# ---------------------------------------------------------------- #1120/#1162 catalog liveness
def _cfg(voters=(GEM, MIS), judge=QWEN):
    return {"image": {"id": "image", "voters": list(voters), "judge": judge}}


def test_present_models_pass_and_report_checked():
    assert MC.check_catalog_liveness(_cfg(), fetcher=lambda: {GEM, MIS, QWEN}) == "checked"


def test_1162_routing_suffixes_compare_on_the_base_id_catalog_variants_verbatim():
    def cat():
        return {GEM, MIS, QWEN, "x/y:free"}
    cfg = {"c": {"voters": [GEM + ":nitro", MIS + ":floor:online"], "judge": "x/y:free"}}
    assert MC.check_catalog_liveness(cfg, fetcher=cat) == "checked"
    with pytest.raises(MC.ModelAbsentError):                          # :batch is a CATALOG variant
        MC.check_catalog_liveness({"c": {"voters": [GEM, MIS], "judge": "x/y:batch"}}, fetcher=cat)


def test_absent_voter_is_refused_naming_it():
    with pytest.raises(MC.ModelAbsentError) as ei:
        MC.check_catalog_liveness(_cfg(), fetcher=lambda: {MIS, QWEN, "google/gemini-2.5-flash-lite"})
    assert GEM in str(ei.value) and "image" in str(ei.value)
    assert isinstance(ei.value, ValueError)


def test_absent_judge_is_refused():
    with pytest.raises(MC.ModelAbsentError, match="qwen"):
        MC.check_catalog_liveness(_cfg(), fetcher=lambda: {GEM, MIS})


@pytest.mark.parametrize("fetcher", [lambda: (_ for _ in ()).throw(OSError("down")), lambda: set()])
def test_fetch_failure_or_empty_catalog_fails_open_with_a_warning(fetcher, caplog, monkeypatch):
    monkeypatch.setattr(MC, "check_catalog_retirements", lambda *a, **k: pytest.fail("checked retirement"))
    with caplog.at_level(logging.WARNING, logger=MC.log.name):
        status = MC.check_catalog_liveness(_cfg(), fetcher=fetcher)
    assert status.startswith("skipped:")
    assert any("skipped" in r.message for r in caplog.records)


def test_a_prefetched_catalog_is_used_without_fetching_again(monkeypatch):
    monkeypatch.setattr(MC, "fetch_catalog_ids", lambda: pytest.fail("fetched twice"))
    cat = MC.load_catalog(fetcher=lambda: {MIS, QWEN})
    with pytest.raises(MC.ModelAbsentError):
        MC.check_catalog_liveness(_cfg(), catalog=cat)
    assert MC.check_catalog_liveness({}, catalog=MC.load_catalog(fetcher=lambda: {MIS})) == "checked"


def test_the_real_fetcher_sends_no_identifying_headers_and_reads_ids(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["req"], seen["timeout"] = req, timeout
        return io.BytesIO(json.dumps({"data": [{"id": "a/b", "canonical_slug": "a/b-2026"}]}).encode())

    monkeypatch.setattr(MC, "fetch_catalog_ids", _REAL_FETCH)       # the autouse offline stub must not hide it
    monkeypatch.setattr(MC.urllib.request, "urlopen", fake_urlopen)
    assert MC.fetch_catalog_ids() == {"a/b", "a/b-2026"}
    assert seen["req"] == MC.CATALOG_URL and seen["timeout"] == MC.FETCH_TIMEOUT_S   # bare URL: no headers


# ---------------------------------------------------------------- #1159/#1160 freeze
def _pkg():
    return {"districts": [{"district_id": "d", "records": [
        {"rec_key": "r", "decision": "send",
         "reps": [{"file": "a.png", "kind": "png", "councils": ["image"]}]}]}], "cost": {}}


def test_freeze_itself_never_fetches_and_the_hoisted_check_refuses(monkeypatch):
    """freeze() runs inside an open governance transaction, so it must make no network call; the check
    is the caller's, run BEFORE the session opens."""
    real = C6.load_configs()
    used = real["image"]
    gone = used["voters"][0]
    members = set(used["voters"] + [used["judge"]]) - {gone}
    calls = []
    monkeypatch.setattr(MC, "fetch_catalog_ids", lambda: calls.append(1) or members)
    HND.freeze(_pkg(), real, {})
    assert calls == []
    with pytest.raises(MC.ModelAbsentError, match=re.escape(gone)):
        HND.check_liveness(_pkg(), real)


def test_1159_status_is_stamped_without_touching_the_identity_hash():
    real = C6.load_configs()
    plain = HND.freeze(_pkg(), real, {})
    stamped = HND.freeze(_pkg(), real, {}, catalog_check="checked")
    assert "catalog_check" not in plain and stamped["catalog_check"] == "checked"
    assert plain["handoff_hash"] == stamped["handoff_hash"]
    assert HND.freeze(_pkg(), real, {}, catalog_check="skipped:fetch_failed")["handoff_hash"] \
        == plain["handoff_hash"]


def test_check_liveness_reports_skipped_when_the_catalog_is_unreachable():
    assert HND.check_liveness(_pkg(), C6.load_configs()).startswith("skipped:")


def test_1160_every_freeze_call_site_runs_the_check():
    """A new HND.freeze caller that skips the liveness check fails here, not silently in production."""
    root = pathlib.Path(HND.__file__).parents[1]
    sites = []
    for path in root.rglob("*.py"):
        text = path.read_text()
        for fn in ast.walk(ast.parse(text)):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                direct = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                          and ast.unparse(n.func) == "HND.freeze"]
                inner = [n for f in ast.walk(fn) if f is not fn
                         and isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                         for n in ast.walk(f) if isinstance(n, ast.Call) and ast.unparse(n.func) == "HND.freeze"]
                if len(direct) > len(inner):
                    sites.append((fn.name, "HND.check_liveness(" in ast.get_source_segment(text, fn)))
    assert {n for n, _ in sites} >= {"dispatch_handoff", "_bundle_alternate", "_dispatch_recover_band"}
    assert [s for s in sites if not s[1]] == [], sites


def test_1160_entry_points_prefetch_the_catalog_before_the_session_opens():
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.process_governance import stage7_execute as EX
    src = pathlib.Path(SRV.__file__).read_text()
    for route in ("async def handoff_dispatch", "async def dispatch_freeze"):
        body = src[src.index(route):]
        body = body[:body.index("\n@app.")]
        assert body.index("load_catalog(") < body.index("gdb.session_scope()"), route
    body = pathlib.Path(EX.__file__).read_text()
    body = body[body.index("def _run_bundle_or_own"):]
    body = body[:body.index("\ndef ")]
    assert body.index("load_catalog(") < body.index("gdb.session_scope()")


# ---------------------------------------------------------------- #1161/#1159 stage 7
def _doc(dids):
    return {"councils": _cfg(), "handoff_hash": "h", "districts": [
        {"district_id": d, "records": [{"rec_key": f"{d}:r", "decision": "send", "reps": [
            {"file": "a.png", "kind": "png", "councils": ["image"]}]}]} for d in dids]}


def test_1161_only_reachable_councils_and_the_judge_only_when_used():
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    by_d = {"d1": [{"council_id": "image", "voters": [GEM, MIS]}]}
    councils = _cfg()
    assert S7R._liveness_councils(by_d, set(), councils, True) == \
        {"image": {"voters": [GEM, MIS], "judge": QWEN}}
    assert S7R._liveness_councils(by_d, set(), councils, False)["image"]["judge"] is None
    assert S7R._liveness_councils(by_d, {"d1"}, councils, True) == {}


def test_stage7_start_refuses_a_handoff_naming_a_delisted_model(monkeypatch, no_db):
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    monkeypatch.setattr(MC, "fetch_catalog_ids", lambda: {MIS, QWEN})
    monkeypatch.setattr(OR, "has_key", lambda *a, **k: True)
    with pytest.raises(MC.ModelAbsentError, match="google/gemini-2.5-flash"):
        S7R.run_council_streaming(_doc(["d1"]))


@pytest.fixture
def no_db(monkeypatch):
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    monkeypatch.setattr(S7R, "district_dirs", lambda ids: {})


def _stop(*a, **k):
    raise RuntimeError("stop")


def test_1161_a_dead_judge_does_not_block_a_run_without_the_judge(monkeypatch, no_db):
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    monkeypatch.setattr(MC, "fetch_catalog_ids", lambda: {GEM, MIS})
    monkeypatch.setattr(OR, "has_key", lambda *a, **k: True)
    monkeypatch.setattr(S7R, "_run_district", _stop)
    assert S7R.run_council_streaming(_doc(["d1"]), use_judge=False)["catalog_check"] == "checked"
    with pytest.raises(MC.ModelAbsentError, match="qwen"):
        S7R.run_council_streaming(_doc(["d1"]), use_judge=True)


def test_1159_stage7_summary_and_district_receipt_carry_the_status(monkeypatch, no_db):
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    monkeypatch.setattr(OR, "has_key", lambda *a, **k: True)
    monkeypatch.setattr(S7R, "_run_district", _stop)
    assert S7R.run_council_streaming(_doc(["d1"]))["catalog_check"].startswith("skipped:")
    saved = {}
    monkeypatch.setattr(S7R.paths, "atomic_write_json", lambda path, payload: saved.update(payload))
    monkeypatch.setattr(S7R, "_stage7_capture_receipt", lambda *a, **k: None)
    S7R.write_district_receipt({"district_id": "d1"}, "h", root="/tmp/x-unused", catalog_check="checked")
    assert saved["catalog_check"] == "checked"


# ---------------------------------------------------------------- #1382 retirement
@pytest.mark.parametrize("value, utc_day, blocks", [
    ("2025-12-31", "2025-12-31", True),
    ("2026-01-14", "2026-01-14", True),
    ("2026-01-15T23:59:59", "2026-01-15", True),
    ("2026-01-16", "2026-01-16", False),
    ("2026-01-16T01:00:00+02:00", "2026-01-15", True),
    ("2026-01-15T23:00:00-02:00", "2026-01-16", False),
])
def test_retirement_utc_boundary(value, utc_day, blocks, caplog):
    rows = [{"id": QWEN, "expiration_date": value}]
    if blocks:
        with pytest.raises(MC.ModelRetiringError, match=f"image.*{QWEN}.*{utc_day}"):
            MC.check_catalog_retirements(_cfg(), rows, today=date(2026, 1, 1))
    else:
        warning, = MC.check_catalog_retirements(_cfg(), rows, today=date(2026, 1, 1))
        assert QWEN in warning and utc_day in warning and warning in caplog.text


def test_retirement_only_normalizes_the_configured_id():
    rows = [{"id": GEM + suffix, "canonical_slug": GEM, "expiration_date": "2026-01-01"}
            for suffix in (":batch", ":free", ":online", "-alias")]
    rows.append({"id": GEM, "expiration_date": "2026-02-01"})
    warning, = MC.check_catalog_retirements(_cfg([GEM + ":nitro"]), rows, today=date(2026, 1, 1))
    assert "2026-02-01" in warning
    rows.insert(0, {"id": GEM, "expiration_date": "2026-01-03"})
    with pytest.raises(MC.ModelRetiringError, match="2026-01-03"):
        MC.check_catalog_retirements(_cfg([GEM + ":floor"]), rows, today=date(2026, 1, 1))


def _serve_catalog(monkeypatch, rows):
    monkeypatch.setattr(MC, "fetch_catalog_ids", _REAL_FETCH)
    monkeypatch.setattr(MC.urllib.request, "urlopen",
                        lambda *a, **k: io.BytesIO(json.dumps({"data": rows}).encode()))


def test_malformed_rows_cannot_mask_a_valid_retirement(monkeypatch, caplog):
    rows = [{"id": m, "expiration_date": bad, "context_length": 10**400}
            for m in (GEM, "other/model")
            for bad in (None, [], {}, False, 10**400, "", "not-a-date", "9999-12-31T23:59:59-12:00")]
    rows.extend([{"id": GEM, "expiration_date": "2020-01-02"}, {"id": MIS}, {"id": QWEN}])
    _serve_catalog(monkeypatch, rows)
    cat = MC.load_catalog()
    assert cat["rows"] == rows and cat["ids"] == {GEM, MIS, QWEN, "other/model"}
    assert "invalid expiration_date" in caplog.text
    monkeypatch.setattr(MC, "_retirement_index", lambda *a: pytest.fail("rescanned during freeze"))
    with pytest.raises(MC.ModelRetiringError, match="2020-01-02"):
        HND.check_liveness(_pkg(), _cfg(), cat)
    with pytest.raises(MC.ModelAbsentError):
        HND.check_liveness(_pkg(), _cfg(judge="gone/model"), cat)


def test_retirement_rows_that_are_not_mappings_are_skipped():
    rows = ["not-a-dict", None, 7, {"id": GEM, "expiration_date": "2020-01-02"}]
    with pytest.raises(MC.ModelRetiringError, match="2020-01-02"):
        MC.check_catalog_retirements(_cfg(), rows, today=date(2026, 1, 1))
    assert MC.check_catalog_retirements(_cfg(), ["not-a-dict", None], today=date(2026, 1, 1)) == []


def test_retirement_is_judged_on_the_day_of_the_check_not_the_day_of_the_fetch(monkeypatch):
    """A catalog fetched before UTC midnight and checked after it: 15 days out becomes 14, which blocks."""
    _serve_catalog(monkeypatch, [{"id": GEM, "expiration_date": "2026-01-16"}, {"id": MIS}, {"id": QWEN}])
    cat = MC.load_catalog()
    index = cat["retirements"]
    assert MC.check_catalog_retirements(_cfg(), cat["rows"], today=date(2026, 1, 1), index=index)
    with pytest.raises(MC.ModelRetiringError):
        MC.check_catalog_retirements(_cfg(), cat["rows"], today=date(2026, 1, 2), index=index)


def test_undated_catalog_matches_ids_only_freeze_and_stage7(monkeypatch, no_db):
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    monkeypatch.setattr(OR, "has_key", lambda: True)
    monkeypatch.setattr(S7R, "_run_district", _stop)
    monkeypatch.setattr(S7R, "_early_exit_enabled", lambda *a: False)

    def run():
        return HND.check_liveness(_pkg(), _cfg()), S7R.run_council_streaming(_doc(["d1"]))

    with monkeypatch.context() as old:
        old.setattr(MC, "load_catalog", lambda fetcher: {"ids": {GEM, MIS, QWEN}, "status": "checked"})
        old.setattr(MC, "check_catalog_retirements", lambda *a, **k: [])
        baseline = run()
    assert baseline[0] == baseline[1]["catalog_check"] == "checked"
    rows = [{"id": GEM}, {"id": MIS}, {"id": "alias", "canonical_slug": QWEN}]
    _serve_catalog(monkeypatch, rows)
    assert run() == baseline
    rows.append({"id": QWEN, "expiration_date": "2020-01-01"})
    with pytest.raises(MC.ModelRetiringError, match=QWEN):
        S7R.run_council_streaming(_doc(["d1"]), use_judge=True)
    assert S7R.run_council_streaming(_doc(["d1"]), use_judge=False)["catalog_check"] == "checked"


# ---------------------------------------------------------------- #1157 recover-band
def test_1157_recover_band_maps_a_refused_freeze_to_400(monkeypatch):
    from fastapi.testclient import TestClient
    from infrastructure.acquisition.process_governance import server as SRV

    def boom(*a, **k):
        raise MC.ModelAbsentError("council 'image': ['google/gemini-2.5-flash'] absent")
    monkeypatch.setattr(SRV.EX, "recover_band_dispatch", boom)
    r = TestClient(SRV.app).post("/api/aggregate/recover-band", json={
        "district_id": "D1", "band": "elementary", "rec_key": "D1:hub", "file": "a.png"})
    assert r.status_code == 400 and "absent" in r.json()["detail"]


# ---------------------------------------------------------------- #1164 client mirror
def test_1164_stage7_js_degraded_labels_match_the_precedence_member_for_member():
    from infrastructure.acquisition.process_governance import server as SRV
    js = (pathlib.Path(SRV.__file__).parent / "static" / "stage7.js").read_text()
    block = js[js.index("const DEGRADED_LABEL = {"):]
    block = block[:block.index("};")]
    assert set(re.findall(r"^\s*(\w+):", block, re.M)) == set(MF.DEGRADED_PRECEDENCE)
