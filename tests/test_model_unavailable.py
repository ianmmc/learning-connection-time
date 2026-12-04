"""#1120/#1121/#1122 (phase P1, acceptance property 6): a dead council model is a distinct, unretried
error kind that marks the council, and a handoff naming a model absent from the catalog is refused."""
import io
import json
import logging
import types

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

BODY = {"model": "google/gemini-2.5-flash", "messages": [{"role": "user", "content": "x"}]}
NO_ENDPOINTS = "No endpoints found for google/gemini-2.5-flash."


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


# ---------------------------------------------------------------- #1121 classification
@pytest.mark.parametrize("status,message,kind", [
    (404, NO_ENDPOINTS, "model_unavailable"),
    (404, "anything at all", "model_unavailable"),
    (None, "mid-stream: " + NO_ENDPOINTS, "model_unavailable"),
    (None, "model not found", "model_unavailable"),
    (400, "maximum context length is 32768", "context"),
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
GEM, MIS, QWEN = "google/gemini-2.5-flash", "mistralai/mistral-large-2512", "qwen/qwen3-vl-235b-a22b-instruct"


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


def test_other_judge_failures_and_transient_voters_still_do_not_mark():
    assert council_degraded([
        {"model": MIS, "role": "voter", "ok": False, "error_kind": "transient", "error": "timeout"},
        {"model": QWEN, "role": "judge", "ok": False, "error_kind": "transient", "error": "timeout"},
    ]) is None


def test_unavailable_outranks_refusal_and_judge_is_weakest():
    P = MF.DEGRADED_PRECEDENCE
    assert (P.index(MF.DEGRADED_OVERFLOW) < P.index(MF.DEGRADED_UNAVAILABLE) < P.index(MF.DEGRADED_REFUSED)
            < P.index(MF.DEGRADED_TRUNCATED) < P.index(MF.DEGRADED_JUDGE_UNAVAILABLE))
    assert MF.strongest_kind([MF.DEGRADED_JUDGE_UNAVAILABLE, MF.DEGRADED_UNAVAILABLE]) == MF.DEGRADED_UNAVAILABLE


@pytest.mark.parametrize("calls,word", [
    ([_dead(GEM, "voter")], "MODEL IS UNAVAILABLE"),
    ([_dead(QWEN, "judge")], "JUDGE"),
])
def test_zero_yield_dead_model_is_worded_as_the_council_not_the_document(calls, word):
    rep = {"rec_key": "D1:x", "file": "a.png", "accepted": [], "council_degraded": council_degraded(calls)}
    result = {"district_id": "D1", "reps": [rep], "accepted": [], "unresolved": [], "bands": {}}
    reqs = RQ.detect_requests(result, claimed_bands=[])
    texts = " ".join(r["reason"] for r in reqs)
    assert word in texts and "NOT evidence the document is empty" in texts


# ---------------------------------------------------------------- #1120 catalog liveness
def _cfg(voters=(GEM, MIS), judge=QWEN):
    return {"image": {"id": "image", "voters": list(voters), "judge": judge}}


def test_present_models_pass():
    MC.check_catalog_liveness(_cfg(), fetcher=lambda: {GEM, MIS, QWEN})


def test_absent_voter_is_refused_naming_it():
    with pytest.raises(MC.ModelAbsentError) as ei:
        MC.check_catalog_liveness(_cfg(), fetcher=lambda: {MIS, QWEN, "google/gemini-2.5-flash-lite"})
    assert GEM in str(ei.value) and "image" in str(ei.value)
    assert isinstance(ei.value, ValueError)


def test_absent_judge_is_refused():
    with pytest.raises(MC.ModelAbsentError, match="qwen"):
        MC.check_catalog_liveness(_cfg(), fetcher=lambda: {GEM, MIS})


@pytest.mark.parametrize("fetcher", [lambda: (_ for _ in ()).throw(OSError("down")), lambda: set()])
def test_fetch_failure_or_empty_catalog_fails_open_with_a_warning(fetcher, caplog):
    with caplog.at_level(logging.WARNING, logger=MC.log.name):
        MC.check_catalog_liveness(_cfg(), fetcher=fetcher)
    assert any("skipped" in r.message for r in caplog.records)


def test_the_real_fetcher_sends_no_identifying_headers_and_reads_ids(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["req"], seen["timeout"] = req, timeout
        return io.BytesIO(json.dumps({"data": [{"id": "a/b", "canonical_slug": "a/b-2026"}]}).encode())

    monkeypatch.undo()                       # the autouse offline stub must not hide the real function
    monkeypatch.setattr(MC.urllib.request, "urlopen", fake_urlopen)
    assert MC.fetch_catalog_ids() == {"a/b", "a/b-2026"}
    req = seen["req"]
    assert req == MC.CATALOG_URL and seen["timeout"] == MC.FETCH_TIMEOUT_S   # a bare URL: no Request, no headers


def test_freeze_refuses_a_council_naming_a_delisted_model(monkeypatch):
    real = C6.load_configs()
    used = {"image": real["image"]}
    monkeypatch.setattr(MC, "fetch_catalog_ids", lambda: {m for c in used.values()
                                                          for m in c["voters"] + [c["judge"]]} - {GEM})
    package = {"districts": [{"district_id": "d", "records": [
        {"rec_key": "r", "reps": [{"file": "a.png", "kind": "png", "councils": ["image"]}]}]}],
        "cost": {}}
    with pytest.raises(MC.ModelAbsentError, match="google/gemini-2.5-flash"):
        HND.freeze(package, real, {})


def test_stage7_start_refuses_a_handoff_naming_a_delisted_model(monkeypatch):
    from infrastructure.acquisition.process_governance import stage7_run as S7R
    monkeypatch.setattr(MC, "fetch_catalog_ids", lambda: {MIS, QWEN})
    doc = {"councils": _cfg(), "districts": [], "handoff_hash": "h"}
    with pytest.raises(MC.ModelAbsentError, match="google/gemini-2.5-flash"):
        S7R.run_council_streaming(doc)


def test_freeze_proceeds_when_the_catalog_is_unreachable():
    real = C6.load_configs()
    package = {"districts": [{"district_id": "d", "records": [
        {"rec_key": "r", "reps": [{"file": "a.png", "kind": "png", "councils": ["image"]}]}]}],
        "cost": {}}
    assert HND.freeze(package, real, {})["councils"].keys() == {"image"}
