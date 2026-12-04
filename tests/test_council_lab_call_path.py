"""Council Lab (#1132) — the production call-path seams the lab uses, and what they must NOT change.

The lab needs three things from the paid client that Stage 7 does not use: an `extra_body` pass-through
(OpenRouter provider routing + seed), the SERVING provider recorded on every call, and a `_call`
pass-through for both. Stage 7 never passes `extra_body`, so its request body must stay byte-identical;
the serving provider is recorded on `CallResult` only (Stage 7's `_call_record` builds its receipt row
field by field, so receipts do not change). Also pinned: `councils.validate()`'s OPTIONAL provenance
block — shape-checked when present, never required (no shipped config carries one yet)."""
import pytest

import openai_fakes as F
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.stage6_handoff import councils
from infrastructure.acquisition.stage7_extract import openrouter as OR

BODY = {"model": "fake/model", "messages": [{"role": "user", "content": "x"}]}


def _ok_chunks(provider=None):
    last = F.Chunk([F.Choice("hi", "stop")], usage=F.Usage(5, 2, 0.001))
    if provider:
        last.model_extra["provider"] = provider
    return [last]


def test_default_request_body_is_unchanged_by_the_lab_seam(monkeypatch):
    """Stage 7 passes no extra_body: the SDK sees exactly the pre-lab `extra_body` (usage only)."""
    captured = F.patch(monkeypatch, OR, _ok_chunks())
    OR.call(BODY)
    assert captured["extra_body"] == {"usage": {"include": True}}
    assert "seed" not in captured and "provider" not in captured


def test_extra_body_is_merged_and_usage_telemetry_cannot_be_switched_off(monkeypatch):
    captured = F.patch(monkeypatch, OR, _ok_chunks())
    OR.call(BODY, extra_body={"provider": {"order": ["Google"], "allow_fallbacks": False}, "seed": 7,
                              "usage": {"include": False}})
    eb = captured["extra_body"]
    assert eb["provider"] == {"order": ["Google"], "allow_fallbacks": False} and eb["seed"] == 7
    assert eb["usage"] == {"include": True}          # the cost ledger depends on it — never overridable


def test_serving_provider_is_recorded_from_the_stream(monkeypatch):
    F.patch(monkeypatch, OR, _ok_chunks(provider="Google AI Studio"))
    res = OR.call(BODY)
    assert res.ok and res.provider == "Google AI Studio" and res.generation_id == "gen-test-123"


def test_serving_provider_through_the_real_sdk(monkeypatch):
    """The wire field is OpenRouter's top-level `provider` on each chunk; the real SDK keeps unknown
    fields in model_extra — read through the genuine client, not a fake object."""
    ch = F.chunk("ok", finish_reason="stop", usage={"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0001})
    ch["provider"] = "DeepInfra"
    F.patch_real_stream(monkeypatch, OR, [F.sse(ch, "[DONE]")])
    res = OR.call(BODY)
    assert res.ok and res.provider == "DeepInfra"


def test_provider_absent_is_none_not_an_error(monkeypatch):
    F.patch(monkeypatch, OR, _ok_chunks())
    assert OR.call(BODY).provider is None


def test_stage7_call_passes_extra_body_only_when_given(monkeypatch):
    seen = []
    monkeypatch.setattr(OR, "call", lambda body, **kw: seen.append(kw) or OR.CallResult(model="m", ok=True))
    monkeypatch.setattr(R7.R6, "build_request", lambda spec, content: {"model": spec["model"], "messages": []})
    R7._call("m", "stage6.extract.v4", "text", "8:00 - 3:00")
    R7._call("m", "stage6.extract.v4", "text", "8:00 - 3:00", extra_body={"seed": 1})
    assert "extra_body" not in seen[0]                       # production: byte-identical kwargs
    assert seen[1]["extra_body"] == {"seed": 1}


# ------------------------------ councils.validate(): optional provenance ------------------------------
def _cfg(**extra):
    return {"id": "t", "voters": ["google/gemini-2.5-flash-lite", "mistralai/mistral-small-24b-instruct-2501"],
            "judge": "qwen/qwen3-235b-a22b-2507", "input_kinds": ["text"],
            "prompts": {"default": "stage6.extract.v4"}, **extra}


def test_provenance_is_optional():
    councils.validate(_cfg())


def test_well_formed_provenance_passes():
    councils.validate(_cfg(provenance={"lab_run_id": "screen-20261203T000000Z-ab12cd34",
                                       "reference_fingerprint": "0123456789abcdef"}))


@pytest.mark.parametrize("prov", [
    "lab-run-1",                                                        # not an object
    {"reference_fingerprint": "abc"},                                   # no run id
    {"lab_run_id": "r1"},                                               # no fingerprint
    {"lab_run_id": "", "reference_fingerprint": "abc"},                 # empty run id
    {"lab_run_id": "r1", "reference_fingerprint": 12},                  # non-string fingerprint
])
def test_malformed_provenance_is_refused(prov):
    with pytest.raises(councils.ConfigError, match="provenance"):
        councils.validate(_cfg(provenance=prov))


def test_shipped_configs_still_load():
    assert set(councils.load_configs()) >= {"low-cost-text", "image"}
