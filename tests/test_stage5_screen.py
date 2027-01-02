"""P2b (#1134): the Stage-5 screening council runner in SHADOW mode.

DB-free tests drive the real runner (`process_governance/stage5_screen.py`) through the production paid
client (`openrouter.call`) with the OpenAI SDK faked the way the Stage-7 tests fake it (`openai_fakes`:
streamed chunks, and the REAL SDK's error types for failures); the DB seams are replaced by an in-memory
store. The govdb tests at the end use connection-scoped TEMP tables only — nothing is written to a live
governance table, not even inside a rolled-back transaction.
"""
import contextlib
import copy
import io
import json
from pathlib import Path

import pytest
from sqlalchemy import text

import openai_fakes as F
from infrastructure.acquisition.common import budget as BUD
from infrastructure.acquisition.common import config_loader as CFG
from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.process_governance import stage5_screen as S5S
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab import governor as LABGOV
from infrastructure.acquisition.process_governance.council_lab import screen as SCR
from infrastructure.acquisition.process_governance.council_lab.runner import Lab
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage5_filter import screen as S5
from infrastructure.acquisition.stage5_filter.models import ScreenCall, ScreenVerdict
from infrastructure.acquisition.stage7_extract import openrouter as OR

REPO = Path(__file__).resolve().parents[1]
_REAL_ENTRIES = MC.fetch_catalog_entries
DSK, GEM = "deepseek/deepseek-v4.1-flash-1017", "google/gemini-3.1-flash-lite"
ENTRY = {"supported_parameters": ["temperature", "seed", "reasoning", "response_format"],
         "pricing": {"prompt": "0.0000001", "completion": "0.0000004"}}
CATALOG = {DSK: ENTRY, GEM: ENTRY, "openai/gpt-oss-120b": ENTRY}
TEXT_REP = [{"source": "capture:text", "filename": "page.txt", "file_kind": "text", "n_chars": 900,
             "n_times": 4, "usable": 1}]


def ans(v, cost=0.0001):
    content = json.dumps({"contains_bell_schedule": v, "schedule_kind": "bell_table" if v else "none",
                          "evidence_quote": ""})
    return [F.Chunk([F.Choice(content, "stop")], usage=F.Usage(100, 10, cost=cost))]


def junk():
    return [F.Chunk([F.Choice("I cannot tell from this page.", "stop")], usage=F.Usage(100, 10, cost=0.0001))]


def transient_failure():
    """A 500 the real SDK raises, three times: the first attempt and both TRANSIENT_RETRIES."""
    return [F.sdk_error(status=500, message="upstream error")] * (1 + OR.TRANSIENT_RETRIES)


def rec(rk, tier="A", reps=None, label=None):
    return {"rec_key": rk, "url": f"http://x/{rk}", "tier": tier, "sort_score": 1.0, "category": None,
            "signals": {}, "is_emergent": 0, "intended_schools": [], "label": label, "facets": {},
            "reps": TEXT_REP if reps is None else reps}


@pytest.fixture
def env(monkeypatch, tmp_path):
    """The runner with its DB seams in memory: `store` holds the persisted verdict rows, `calls` every
    persisted voter call (screen_call), `texts` the on-disk text each record's best_send resolves to,
    `recs` each district's canonical records."""
    store, texts, calls = {}, {}, []
    recs = {"D1": [rec("D1:a1"), rec("D1:a2"), rec("D1:b", tier="B"), rec("D1:c", tier="C"),
                   rec("D1:img", reps=[{"source": "capture:png", "filename": "p.png", "file_kind": "image",
                                        "n_chars": None, "n_times": None, "usable": 1}])],
            "D2": [rec("D2:a")]}
    for ds in recs.values():
        for r in ds:
            texts[r["rec_key"]] = f"{r['rec_key']} School hours are 8:00 a.m. to 3:10 p.m."

    def existing(_s, rks, cfg):
        return {(k[0], k[3]) for k in store if k[0] in rks and k[1] == cfg["screen_config_id"]
                and k[2] == cfg["prompt_version"]}

    def persist(_s, row):
        store.setdefault((row["rec_key"], row["screen_config_id"], row["prompt_version"], row["send_hash"]), row)

    monkeypatch.setattr(S5S.gdb, "session_scope", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(S5S.gdb, "init_precious_schema", lambda: None)
    monkeypatch.setattr(S5S.REL, "load_district_records", lambda _s, did: copy.deepcopy(recs[did]))
    monkeypatch.setattr(S5S, "existing_verdicts", existing)
    monkeypatch.setattr(S5S, "persist_verdict", persist)

    def completed(_s, rks, cfg):
        out = {}
        for c in calls:                                   # newest wins, as DISTINCT ON ... call_id DESC
            if c["completed"] and c["rec_key"] in rks and c["screen_config_id"] == cfg["screen_config_id"]:
                out.setdefault((c["rec_key"], c["send_hash"]), {})[c["voter"]] = json.loads(c["detail_json"])
        return out
    monkeypatch.setattr(S5S, "completed_calls", completed)
    monkeypatch.setattr(S5S, "persist_call", lambda _s, row: calls.append(row))
    monkeypatch.setattr(S5S.R7, "district_dirs", lambda dids: {d: f"{d}_dir" for d in dids})
    monkeypatch.setattr(S5S.R7, "resolve_content", lambda _dd, rk, _f, _k="text": texts[rk])
    monkeypatch.setattr(S5S.OR, "has_key", lambda: True)
    monkeypatch.setattr(OR, "resolve_key", lambda explicit=None: "sk-test")

    def run(**kw):
        kw.setdefault("spend", True)
        kw.setdefault("fetcher", lambda: CATALOG)
        kw.setdefault("receipt_dir", tmp_path / "receipts")
        kw.setdefault("lock", S5S._no_lock)
        return S5S.run_screen(kw.pop("dids", ["D1", "D2"]), **kw)
    return {"store": store, "calls": calls, "texts": texts, "recs": recs, "run": run, "tmp": tmp_path}


def serve(monkeypatch, batches):
    """Fake SDK serving `batches` in call order; returns the list of request bodies sent. The cached
    client is dropped so a second `serve` in one test is the one answering."""
    OR._client.cache_clear()
    return F.patch_sequence(monkeypatch, OR, batches)


# ------------------------------------------------------------------ the composition (config-as-data)
def test_shipped_config_is_the_authorized_composition():
    cfg = S5S.load_config()
    assert cfg["voters"] == [DSK, GEM]
    assert cfg["pins"] == {DSK: {"order": ["Sail Research"], "allow_fallbacks": False}}
    assert cfg["decision_rule"] == "hold_on_disagreement" and "judge" not in cfg
    assert "untracked" in cfg["provenance"]["measured_sent_params_source"].lower()
    assert cfg["prompt_version"] == S5.PROMPT_VERSION
    assert cfg["provenance"]["lab_run_id"] == "screen-20261204T062503Z-3c18a9a2"
    assert cfg["provenance"]["reference_fingerprint"].startswith("3c18a9a2")
    assert cfg["screen_config_id"].startswith("screen-v1@")


def _cfg(**over):
    c = copy.deepcopy(CFG.load(S5S.KNOB)["entries"][0]["value"])
    c.update(over)
    return c


@pytest.mark.parametrize("over, needle", [
    ({"voters": [DSK]}, "exactly two voter"),
    ({"voters": [DSK, GEM, "openai/gpt-oss-120b"]}, "exactly two voter"),
    ({"voters": [GEM, "google/gemini-2.5-flash-lite"]}, "different families"),
    ({"judge": "openai/gpt-oss-120b"}, "no judge"),
    ({"voters": [DSK, "mistralai/mistral-small-24b-instruct-2501"]}, "no frozen request settings"),
    ({"pins": {"openai/gpt-oss-120b": {"order": ["X"], "allow_fallbacks": False}}}, "not a voter"),
    ({"pins": {DSK: {"order": [], "allow_fallbacks": False}}}, "non-empty 'order'"),
    ({"pins": {DSK: {"order": ["X"]}}}, "boolean 'allow_fallbacks'"),
    ({"prompt_version": "v2"}, "not the prompt the code defines"),
    ({"decision_rule": "judge"}, "decision_rule must be"),
    ({"provenance": {"lab_run_id": "x"}}, "provenance needs"),
    ({"provenance": None}, "provenance needs"),
    ({"id": ""}, "non-empty string 'id'"),
    ({"measured_sent_params": None}, "measured_sent_params"),
    ({"measured_sent_params": {DSK: ["model"]}}, "measured_sent_params"),
    ({"measured_sent_params": {DSK: ["model"], GEM: ["model", "messages"]}}, "measured_sent_params"),
    ({"measured_sent_params": {DSK: ["model"], GEM: []}}, "measured_sent_params"),
])
def test_an_invalid_config_fails_fast(over, needle):
    with pytest.raises(S5S.ScreenConfigError, match=needle):
        S5S.validate_config(_cfg(**over))


def test_load_config_refuses_a_missing_active_entry_and_duplicate_ids():
    doc = copy.deepcopy(CFG.load(S5S.KNOB))
    with pytest.raises(S5S.ScreenConfigError, match="not an entry"):
        S5S.load_config({**doc, "active": "nope"})
    with pytest.raises(S5S.ScreenConfigError, match="duplicate"):
        S5S.load_config({**doc, "entries": doc["entries"] * 2})
    bad = copy.deepcopy(doc)
    bad["entries"].append({**doc["entries"][0], "value": _cfg(id="other", voters=[DSK, DSK])})
    with pytest.raises(S5S.ScreenConfigError, match="different families"):
        S5S.load_config(bad)                           # a broken INACTIVE entry still fails fast


def test_config_id_follows_the_composition_not_its_name_or_provenance():
    base = _cfg()
    assert S5S.config_id(base) == S5S.config_id({**base, "provenance": {"lab_run_id": "a", "reference_fingerprint": "b"}})
    assert S5S.config_id(base) != S5S.config_id({**base, "pins": {}})
    assert S5S.config_id(base) != S5S.config_id({**base, "voters": [GEM, DSK]})


MEASURED = {DSK: ["max_tokens", "model", "provider", "reasoning", "response_format", "seed", "temperature", "usage"],
            GEM: ["max_tokens", "model", "provider", "response_format", "seed", "temperature", "usage"]}


def test_the_recorded_parameter_sets_are_the_measured_ones_and_enter_the_config_id():
    """#1269: the shipped entry carries the bake-off cache tally (one set per voter), and changing a recorded
    set changes the derived id (order inside a set does not)."""
    cfg = S5S.load_config()
    assert cfg["measured_sent_params"] == MEASURED
    assert cfg["screen_config_id"] == "screen-v1@d9e0b1f1"
    base = _cfg()
    fewer = {**MEASURED, DSK: [p for p in MEASURED[DSK] if p != "reasoning"]}
    assert S5S.config_id(base) != S5S.config_id({**base, "measured_sent_params": fewer})
    shuffled = {m: list(reversed(ps)) for m, ps in MEASURED.items()}
    assert S5S.config_id(base) == S5S.config_id({**base, "measured_sent_params": shuffled})


def test_the_comparison_uses_the_labs_function_like_for_like():
    """`provider` is in every measured set because every screen request carries `provider.require_parameters`
    (pinned or not); a pin only adds keys INSIDE `provider`, and `stream` is added later by openrouter.call,
    so neither changes the set. The pinned DeepSeek request and the unpinned one yield the same set."""
    assert SCR.sent_params is S5.sent_params
    pin = S5S.load_config()["pins"][DSK]
    assert S5.sent_params(DSK, "p", ENTRY, pin) == S5.sent_params(DSK, "p", ENTRY, None) == MEASURED[DSK]
    assert S5.sent_params(GEM, "p", ENTRY, None) == MEASURED[GEM]
    assert "stream" not in S5.sent_params(GEM, "p", ENTRY, None)
    assert S5.request_json(GEM, "p", {"supported_parameters": []})["provider"] == {"require_parameters": True}


# realistic catalog entries: the live catalog lists many more parameters than the screen ever sends
REAL_SHAPED = {
    DSK: {"pricing": ENTRY["pricing"], "supported_parameters": [
        "frequency_penalty", "include_reasoning", "logit_bias", "logprobs", "max_tokens", "min_p", "presence_penalty",
        "reasoning", "repetition_penalty", "response_format", "seed", "stop", "structured_outputs", "temperature",
        "tool_choice", "tools", "top_k", "top_logprobs", "top_p"]},
    GEM: {"pricing": ENTRY["pricing"], "supported_parameters": [
        "include_reasoning", "max_tokens", "reasoning", "response_format", "seed", "stop", "structured_outputs",
        "temperature", "tool_choice", "tools", "top_p"]},
}


def test_todays_real_shaped_entries_pass_the_check(env, monkeypatch):
    serve(monkeypatch, [ans(True), ans(True)])
    out = env["run"](dids=["D2"], fetcher=lambda: REAL_SHAPED)
    assert out["districts"]["D2"]["screened"] == 1


def test_the_issue_scenario_an_entry_listing_only_response_format_is_refused_with_zero_calls(env, monkeypatch):
    sent = serve(monkeypatch, [])
    thin = {m: {"pricing": ENTRY["pricing"], "supported_parameters": ["response_format"]} for m in (DSK, GEM)}
    with pytest.raises(S5S.ScreenRefused) as e:
        env["run"](fetcher=lambda: thin, call=lambda *a: pytest.fail("called"))
    msg = str(e.value)
    assert f"{DSK}: would not send ['reasoning', 'seed', 'temperature'], would add []" in msg
    assert f"{GEM}: would not send ['seed', 'temperature'], would add []" in msg
    assert sent == [] and env["store"] == {} and env["calls"] == []
    with pytest.raises(S5S.ScreenRefused):                     # a report-only run is refused too
        env["run"](spend=False, fetcher=lambda: thin)


def test_one_voter_losing_one_measured_parameter_is_refused_and_named(env, monkeypatch):
    sent = serve(monkeypatch, [])
    cat = {DSK: {**REAL_SHAPED[DSK], "supported_parameters": [p for p in REAL_SHAPED[DSK]["supported_parameters"]
                                                                if p != "reasoning"]},
           GEM: REAL_SHAPED[GEM]}
    with pytest.raises(S5S.ScreenRefused, match=r"deepseek-v4\.1-flash-1017: would not send \['reasoning'\]") as e:
        env["run"](fetcher=lambda: cat)
    assert GEM not in str(e.value) and sent == []


def test_a_parameter_the_measured_screen_never_sent_is_refused(env, monkeypatch):
    serve(monkeypatch, [])
    monkeypatch.setitem(S5.MODEL_SETTINGS[GEM]["extra"], "reasoning", {"effort": "low"})
    with pytest.raises(S5S.ScreenRefused, match=r"gemini-3\.1-flash-lite: would not send \[\], would add \['reasoning'\]"):
        env["run"](fetcher=lambda: REAL_SHAPED)


def test_screen_caps_are_their_own_budget_entries():
    sb = BUD.load_screen_budget()
    assert (sb.per_district_usd, sb.per_run_usd) == (0.25, 5.0)
    b = BUD.load_budget()                              # Stage-7 caps untouched
    assert (b.per_district_usd, b.per_district_total_usd, b.per_run_usd, b.max_request_rounds) == (1.0, 3.0, 25.0, 2)


# ------------------------------------------------------------------ one definition, shared with the lab
def test_lab_and_runner_share_the_same_request_parse_and_decide_functions():
    for name in ("PROMPT_VERSION", "SYSTEM_PROMPT", "SCHEMA", "MODEL_SETTINGS", "MAX_CHARS", "SEED_V1",
                 "build_request", "request_json", "sent_params", "parse_content", "decide", "decide_rule",
                 "canonical_rule", "third_needed", "settings_for"):
        assert getattr(SCR, name) is getattr(S5, name), name
    assert SCR.payload_for is S5S.payload_for and SCR.call_voter is S5S.call_voter
    assert CLI.routing is MC.routing and CLI.supports is MC.supports and CLI.prices is MC.prices
    assert CLI.estimate_cost is OR.estimate_call_cost and CLI.estimate_attempt_cost is OR.estimate_attempt_cost
    assert CLI.estimate_prompt_tokens is OR.estimate_payload_tokens
    assert LABGOV.reconcile_cost is OR.reconcile_cost


SYSTEM_PROMPT_SHA256 = "f02da9ed6b807efcc3eb0c375a157eec0ffb44b5e24690481408ca4223c57c5f"   # v1-2026-12-01
RESPONSE_FORMAT = {"type": "json_schema", "json_schema": {"name": "bell_schedule_screen", "strict": True, "schema": {
    "type": "object",
    "properties": {"contains_bell_schedule": {"type": "boolean"},
                   "schedule_kind": {"type": "string", "enum": [
                       "bell_table", "start_end_list", "start_end_prose", "district_hub",
                       "instructional_minutes_statement", "non_regular_day_only", "other_times_not_school_day",
                       "none"]},
                   "evidence_quote": {"type": "string"}},
    "required": ["contains_bell_schedule", "schedule_kind", "evidence_quote"],
    "additionalProperties": False}}}
EXPECTED_WIRE = {
    DSK: {"temperature": 0, "max_tokens": 3000, "model": DSK, "response_format": RESPONSE_FORMAT,
          "provider": {"order": ["Sail Research"], "allow_fallbacks": False, "require_parameters": True},
          "seed": 20261201, "reasoning": {"effort": "low"}, "usage": {"include": True}, "stream": True},
    GEM: {"temperature": 0, "max_tokens": 600, "model": GEM, "response_format": RESPONSE_FORMAT,
          "provider": {"require_parameters": True}, "seed": 20261201, "usage": {"include": True}, "stream": True},
}


@pytest.mark.parametrize("model", [DSK, GEM])
def test_the_wire_request_is_the_measured_request_literal(monkeypatch, tmp_path, model):
    """Anchored to LITERALS, not to the function the runner calls (#1273d): through the REAL SDK, the JSON
    the runner sends for each configured voter (its pin included) is exactly the frozen v1 request; the
    system prompt is pinned by its sha256 and the user message by its exact wrapper. The lab's gated call
    sends the same bytes."""
    from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
    from infrastructure.acquisition.process_governance.council_lab.governor import Governor
    import hashlib
    ok = F.sse(F.chunk('{"contains_bell_schedule": true}', finish_reason="stop",
                       usage={"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0}), "[DONE]")
    payload = "URL: http://x\n\nSchool hours 8:00 to 3:10"
    cfg = S5S.load_config()
    pin = cfg["pins"].get(model)
    OR._client.cache_clear()
    sent = F.patch_real_stream(monkeypatch, OR, [ok])
    assert S5S.call_voter(model, payload, ENTRY, pin).ok
    lab = Lab(governor=Governor(1.0, tmp_path / "l.jsonl", "t", "r"), catalog={model: ENTRY})
    SCR.call_screen(lab, CACHE.ResponseCache(tmp_path / "c", "s"), model, payload, ENTRY, pin)
    assert len(sent) == 2 and sent[0] == sent[1]
    body = dict(sent[0])
    system, user = body.pop("messages")
    assert body == EXPECTED_WIRE[model]
    assert system["role"] == "system" and hashlib.sha256(system["content"].encode()).hexdigest() == SYSTEM_PROMPT_SHA256
    assert user == {"role": "user", "content": "DOCUMENT START\n" + payload + "\nDOCUMENT END"}


def test_payload_and_answer_come_from_the_shared_definition():
    assert S5.answer_of('{"contains_bell_schedule": true, "schedule_kind": "x"}') is True
    assert S5.answer_of('noise {"contains_bell_schedule": false} noise') is False
    assert S5.answer_of('{"contains_bell_schedule": "yes"}') is None and S5.answer_of("") is None


# ------------------------------------------------------------------ send_hash + reuse
def test_send_hash_is_the_exact_payload():
    assert S5S.send_hash("URL: u\n\nabc") == S5S.send_hash("URL: u\n\nabc")
    assert S5S.send_hash("URL: u\n\nabc") != S5S.send_hash("URL: u\n\nabd")
    assert S5S.send_hash("URL: u\n\nabc") != S5S.send_hash("URL: v\n\nabc")


def test_records_without_usable_text_and_tier_c_d_are_not_screened(env, monkeypatch):
    sent = serve(monkeypatch, [ans(True)] * 8)
    out = env["run"](dids=["D1"])
    d = out["districts"]["D1"]
    assert d["candidates"] == 4                        # a1, a2, b, img (tier C excluded)
    assert d["not_screenable"] == {"not_text(best_send=image)": 1}
    assert d["screened"] == 3 and len(sent) == 6
    assert {k[0] for k in env["store"]} == {"D1:a1", "D1:a2", "D1:b"}


def test_a_second_run_on_unchanged_text_makes_zero_calls(env, monkeypatch):
    serve(monkeypatch, [ans(True)] * 8)
    env["run"]()
    sent = serve(monkeypatch, [])
    out = env["run"]()
    assert sent == []
    assert out["districts"]["D1"]["reused"] == 3 and out["districts"]["D1"]["to_screen"] == 0
    assert out["districts"]["D2"]["reused"] == 1 and out["run_spend_usd"] == 0


def test_changed_text_is_re_screened_and_the_old_verdict_kept(env, monkeypatch):
    serve(monkeypatch, [ans(True)] * 8)
    env["run"]()
    env["texts"]["D1:a1"] += " Updated."
    sent = serve(monkeypatch, [ans(False), ans(False)])
    out = env["run"]()
    assert len(sent) == 2 and out["districts"]["D1"]["screened"] == 1
    rows = [r for k, r in env["store"].items() if k[0] == "D1:a1"]
    assert sorted(r["final"] for r in rows) == ["keep", "reject"]     # one per send_hash


def test_report_only_run_makes_no_call_and_writes_nothing(env, monkeypatch):
    monkeypatch.setattr(S5S.gdb, "init_precious_schema", lambda: pytest.fail("report-only must not migrate"))
    sent = serve(monkeypatch, [])
    out = env["run"](spend=False)
    assert sent == [] and env["store"] == {} and "receipt" not in out
    assert out["districts"]["D1"]["to_screen"] == 3 and out["districts"]["D1"]["worst_case_estimate_usd"] > 0
    assert not (env["tmp"] / "receipts").exists()


# ------------------------------------------------------------------ the decision and each hold cause
@pytest.mark.parametrize("a, b, final, cause", [
    (ans(True), ans(True), "keep", None),
    (ans(False), ans(False), "reject", None),
    (ans(True), ans(False), "hold", "disagreement"),
    (ans(False), ans(True), "hold", "disagreement"),
    (ans(True), junk(), "hold", "unparseable"),
    (junk(), junk(), "hold", "unparseable"),
])
def test_each_verdict_and_hold_cause(env, monkeypatch, a, b, final, cause):
    serve(monkeypatch, [a, b])
    out = env["run"](dids=["D2"])
    (row,) = env["store"].values()
    assert (row["final"], row["hold_cause"]) == (final, cause)
    assert row["voter_a"] == DSK and row["voter_b"] == GEM
    assert out["districts"]["D2"]["finals"][final] == 1
    calls = json.loads(row["calls_json"])
    assert [c["model"] for c in calls] == [DSK, GEM]
    assert row["voter_a_generation_id"] == calls[0]["generation_id"]
    assert row["cost_usd"] == pytest.approx(sum(c["booked_cost_usd"] for c in calls))


def test_a_voter_the_provider_no_longer_serves_halts_without_a_verdict(env, monkeypatch):
    serve(monkeypatch, [ans(True), F.sdk_error(status=404, message="No endpoints found for google/gemini-3.1-flash-lite")])
    out = env["run"]()
    assert env["store"] == {}
    assert [(c["voter"], c["completed"]) for c in env["calls"]] == [(DSK, True), (GEM, False)]
    assert out["halted"].startswith("model_unavailable: " + GEM)
    assert list(out["districts"]) == ["D1"]                          # D2 never started
    receipt = json.loads(Path(out["receipt"]).read_text())
    assert receipt["halted"] == out["halted"]


def test_billing_auth_halts_the_run_and_still_writes_the_receipt(env, monkeypatch):
    serve(monkeypatch, [ans(True), ans(True), F.sdk_error(status=402, message="Insufficient credits")])
    with pytest.raises(OR.BillingAuthError):
        env["run"]()
    (rp,) = (env["tmp"] / "receipts").glob("stage5_screen.*.json")
    receipt = json.loads(rp.read_text())
    assert receipt["halted"].startswith("BillingAuthError") and receipt["districts"]["D1"]["screened"] == 1


# ------------------------------------------------------------------ #1268 voter errors, #1271 paid answers kept
def test_a_failed_first_voter_skips_the_second_and_is_screened_again(env, monkeypatch):
    sent = serve(monkeypatch, transient_failure())
    out = env["run"](dids=["D2"])
    assert [b["model"] for b in sent] == [DSK] * (1 + OR.TRANSIENT_RETRIES)        # Gemini never called
    assert env["store"] == {} and out["districts"]["D2"]["voter_errors"] == 1 and out["halted"] is None
    (c,) = env["calls"]
    assert (c["voter"], c["completed"], c["error_kind"]) == (DSK, False, "transient")   # kept for audit
    sent = serve(monkeypatch, [ans(True), ans(True)])
    out = env["run"](dids=["D2"])
    assert len(sent) == 2 and out["districts"]["D2"]["screened"] == 1                 # not reused: re-screened
    (row,) = env["store"].values()
    assert row["final"] == "keep"


def test_a_failed_second_voter_writes_no_verdict_and_keeps_the_first_answer(env, monkeypatch):
    serve(monkeypatch, [ans(True), F.sdk_error(status=400, message="This endpoint's maximum context length is 1 tokens")])
    env["run"](dids=["D2"])
    assert env["store"] == {}
    sent = serve(monkeypatch, [ans(False)])
    out = env["run"](dids=["D2"])
    assert [b["model"] for b in sent] == [GEM] and out["districts"]["D2"]["reused_calls"] == 1
    (row,) = env["store"].values()
    assert (row["final"], row["hold_cause"], row["voter_a_answer"], row["voter_b_answer"]) == \
        ("hold", "disagreement", True, False)


def test_the_error_breaker_halts_after_n_consecutive_voter_errors(env, monkeypatch):
    assert BUD.load_screen_max_consecutive_errors() == 3                            # the shipped default
    sent = serve(monkeypatch, transient_failure() * 3)
    out = env["run"]()
    assert out["halted"].startswith("3 consecutive voter errors (max 3)")
    assert len(sent) == 3 * (1 + OR.TRANSIENT_RETRIES) and list(out["districts"]) == ["D1"]
    assert out["districts"]["D1"]["voter_errors"] == 3 and env["store"] == {}
    assert json.loads(Path(out["receipt"]).read_text())["halted"] == out["halted"]


def test_a_completed_record_resets_the_breaker(env, monkeypatch):
    # error, success, error | error: three errors in the run, never three IN A ROW
    serve(monkeypatch, transient_failure() + [ans(True), ans(True)] + transient_failure() * 2)
    out = env["run"]()
    assert out["halted"] is None
    assert out["districts"]["D1"]["voter_errors"] == 2 and out["districts"]["D2"]["voter_errors"] == 1
    assert out["districts"]["D1"]["screened"] == 1


def test_a_rate_limit_on_the_pinned_voter_halts_at_once_without_fallback(env, monkeypatch):
    sent = serve(monkeypatch, [F.sdk_error(status=429, message="Rate limit exceeded")] * (1 + OR.TRANSIENT_RETRIES))
    out = env["run"]()
    assert out["halted"].startswith(f"rate_limited: {DSK} returned 429")
    assert "pinned to ['Sail Research'] with allow_fallbacks=False" in out["halted"]
    assert all(b["model"] == DSK for b in sent)                                      # Gemini never called
    assert {json.dumps(b["extra_body"]["provider"], sort_keys=True) for b in sent} == \
        {json.dumps({"order": ["Sail Research"], "allow_fallbacks": False, "require_parameters": True}, sort_keys=True)}
    assert env["store"] == {} and [c["completed"] for c in env["calls"]] == [False]


def test_a_paid_first_answer_survives_a_billing_halt_and_is_not_bought_again(env, monkeypatch):
    serve(monkeypatch, [ans(True), F.sdk_error(status=402, message="Insufficient credits")])
    with pytest.raises(OR.BillingAuthError):
        env["run"](dids=["D2"])
    assert env["store"] == {} and [(c["voter"], c["completed"]) for c in env["calls"]] == [(DSK, True)]
    sent = serve(monkeypatch, [ans(True)])
    out = env["run"](dids=["D2"])
    assert [b["model"] for b in sent] == [GEM]
    (row,) = env["store"].values()
    assert row["final"] == "keep" and out["districts"]["D2"]["reused_calls"] == 1


# ------------------------------------------------------------------ #1270 interruption and crashes
def test_an_interruption_mid_call_books_the_estimate_and_the_receipt_says_so(env, monkeypatch):
    def call(model, payload, entry, pin=None):
        if model == GEM:
            raise KeyboardInterrupt
        return OR.CallResult(model=model, ok=True, content='{"contains_bell_schedule": true}', cost_usd=0.001,
                             generation_id="g")
    with pytest.raises(KeyboardInterrupt):
        env["run"](dids=["D2"], call=call)
    (rp,) = (env["tmp"] / "receipts").glob("stage5_screen.*.json")
    r = json.loads(rp.read_text())
    payload = S5S.payload_for({**env["recs"]["D2"][0], "ddir": "D2_dir"})[0]
    gem_est = S5S.call_estimate(GEM, payload, ENTRY)[0]
    assert r["halted"].startswith("KeyboardInterrupt")
    assert r["run_spend_usd"] == pytest.approx(0.001 + gem_est, abs=1e-6)
    assert r["districts"]["D2"]["spend_usd"] == pytest.approx(0.001 + gem_est)
    assert [(c["voter"], c["completed"]) for c in env["calls"]] == [(DSK, True)]


def test_a_crash_while_loading_a_district_writes_a_halted_receipt(env, monkeypatch):
    real = S5S.REL.load_district_records

    def load(s, did):
        if did == "D2":
            raise RuntimeError("db went away")
        return real(s, did)
    monkeypatch.setattr(S5S.REL, "load_district_records", load)
    serve(monkeypatch, [ans(True)] * 6)
    with pytest.raises(RuntimeError):
        env["run"]()
    (rp,) = (env["tmp"] / "receipts").glob("stage5_screen.*.json")
    r = json.loads(rp.read_text())
    assert r["halted"] == "RuntimeError: db went away" and r["districts"]["D1"]["screened"] == 3


# ------------------------------------------------------------------ spend: caps + booking
def _est_record(payload):
    cfg = S5S.load_config()
    return sum(S5S.call_estimate(m, payload, ENTRY, (cfg["pins"] or {}).get(m))[0] for m in cfg["voters"])


def test_district_cap_stops_that_district_and_the_run_moves_on(env, monkeypatch):
    est = _est_record(S5S.payload_for({**env["recs"]["D1"][0], "ddir": "D1_dir"})[0])
    monkeypatch.setattr(S5S.BUD, "load_screen_budget", lambda: BUD.Budget(per_district_usd=2.0 + est - 1e-9,
                                                                          per_run_usd=100.0))
    sent = serve(monkeypatch, [ans(True, cost=1.0)] * 4)
    out = env["run"]()
    d1, d2 = out["districts"]["D1"], out["districts"]["D2"]
    assert d1["screened"] == 1 and d1["district_capped"] and d1["budget_skipped"] == 2
    assert d2["screened"] == 1 and out["halted"] is None
    assert len(sent) == 4 and out["run_spend_usd"] == pytest.approx(4.0)


def test_run_cap_halts_the_whole_run(env, monkeypatch):
    est = _est_record(S5S.payload_for({**env["recs"]["D1"][0], "ddir": "D1_dir"})[0])
    monkeypatch.setattr(S5S.BUD, "load_screen_budget", lambda: BUD.Budget(per_district_usd=100.0,
                                                                          per_run_usd=4.0 + est / 2))
    sent = serve(monkeypatch, [ans(True, cost=1.0)] * 4)
    out = env["run"]()
    assert out["halted"].startswith("run cap") and list(out["districts"]) == ["D1"]
    assert out["districts"]["D1"]["screened"] == 2 and out["districts"]["D1"]["budget_skipped"] == 1
    assert len(sent) == 4
    receipt = json.loads(Path(out["receipt"]).read_text())
    assert receipt["halted"] == out["halted"] and receipt["run_spend_usd"] == pytest.approx(4.0)


def test_spend_is_booked_through_the_stage7_governor(env, monkeypatch):
    """Same BudgetGovernor Stage 7 uses, seeded from the screen's own caps, checked before and recorded
    after every call; an unreported cost on a call that reached the provider books the estimate."""
    seen = []
    real = BUD.BudgetGovernor

    class Spy(real):
        def record(self, did, cost):
            seen.append((did, cost))
            super().record(did, cost)
    monkeypatch.setattr(S5S.BUD, "BudgetGovernor", Spy)
    no_usage = [F.Chunk([F.Choice('{"contains_bell_schedule": true}', "stop")], usage=None)]
    serve(monkeypatch, [ans(True, cost=0.002), no_usage])
    out = env["run"](dids=["D2"])
    payload = S5S.payload_for({**env["recs"]["D2"][0], "ddir": "D2_dir"})[0]
    gem_est = S5S.call_estimate(GEM, payload, ENTRY)[0]
    assert seen == [("D2", 0.002), ("D2", pytest.approx(gem_est))]
    (row,) = env["store"].values()
    assert [c["cost_source"] for c in json.loads(row["calls_json"])] == ["usage", "estimate"]
    assert out["run_spend_usd"] == pytest.approx(0.002 + gem_est, abs=1e-6)


# ------------------------------------------------------------------ liveness, before any call
def test_screen_retirement_keeps_last_entry_for_requests_but_checks_all_dates(env, monkeypatch):
    monkeypatch.setattr(S5S, "fs_stamp", lambda: "fixed")
    monkeypatch.setattr(S5S, "utcnow", lambda: "fixed")
    rows = [{"id": GEM, "pricing": {}}] + [dict(entry, id=m) for m, entry in CATALOG.items()]
    baseline = {row["id"]: row for row in rows}  # 92472cc: last row wins
    monkeypatch.setattr(MC.urllib.request, "urlopen",
                        lambda *a, **k: io.BytesIO(json.dumps({"data": rows}).encode()))
    assert _REAL_ENTRIES() == baseline
    with monkeypatch.context() as old:
        old.setattr(MC, "check_catalog_retirements", lambda *a, **k: [])
        expected = env["run"](spend=False, fetcher=lambda: baseline)
    assert env["run"](spend=False, fetcher=_REAL_ENTRIES) == expected
    rows[0]["expiration_date"] = "2020-01-01"
    with pytest.raises(MC.ModelRetiringError, match=GEM):
        env["run"](fetcher=_REAL_ENTRIES, call=lambda *a: pytest.fail("called"))
    assert not env["store"] and not env["calls"]


def test_a_plain_mapping_catalog_without_inner_ids_still_blocks_a_retiring_voter(env):
    """An injected catalog is keyed by id; its entries need not repeat the id, and one may be None."""
    cat = {DSK: ENTRY, GEM: dict(ENTRY, expiration_date="2020-01-01"), "other/model": None}
    with pytest.raises(MC.ModelRetiringError, match=GEM):
        env["run"](fetcher=lambda: cat, call=lambda *a: pytest.fail("called"))
    assert not env["store"] and not env["calls"]


def test_a_voter_absent_from_the_catalog_refuses_the_run_before_any_call(env, monkeypatch):
    sent = serve(monkeypatch, [])
    with pytest.raises(MC.ModelAbsentError, match=GEM):
        env["run"](fetcher=lambda: {DSK: ENTRY}, call=lambda *a: pytest.fail("called"))
    assert sent == [] and env["store"] == {}


def test_an_unreadable_catalog_refuses_the_run(env, monkeypatch):
    def boom():
        raise OSError("down")
    with pytest.raises(S5S.ScreenRefused, match="catalog unreadable"):
        env["run"](fetcher=boom, call=lambda *a: pytest.fail("called"))
    with pytest.raises(S5S.ScreenRefused, match="no models"):
        env["run"](fetcher=lambda: {}, call=lambda *a: pytest.fail("called"))


def test_no_key_refuses_a_paid_run(env, monkeypatch):
    monkeypatch.setattr(S5S.OR, "has_key", lambda: False)
    with pytest.raises(S5S.ScreenRefused, match="OPENROUTER_API_KEY"):
        env["run"](call=lambda *a: pytest.fail("called"))


def test_cli_reports_without_spend_and_refuses_cleanly(env, monkeypatch, capsys):
    sent = serve(monkeypatch, [])
    monkeypatch.setattr(S5S, "load_catalog", lambda fetcher=None: CATALOG)
    S5S.main(["--district", "D2"])
    out = capsys.readouterr().out
    assert "spend=False" in out and "D2: tierAB=1 reused=0" in out and sent == []
    monkeypatch.setattr(S5S, "load_catalog", lambda fetcher=None: {DSK: ENTRY})
    with pytest.raises(SystemExit, match="refused: .*absent from the OpenRouter catalog"):
        S5S.main(["--district", "D2", "--spend"])
    assert sent == []


# ------------------------------------------------------------------ shadow + storage invariants
def test_every_defaulted_column_has_a_server_default():
    for col in list(ScreenVerdict.__table__.columns) + list(ScreenCall.__table__.columns):
        if col.default is not None and not col.primary_key:
            assert col.server_default is not None, col.name
    t = ScreenVerdict.__table__
    assert [c.name for c in t.primary_key.columns] == ["rec_key", "screen_config_id", "prompt_version", "send_hash"]


def test_the_run_receipt_names_composition_caps_and_counts(env, monkeypatch):
    serve(monkeypatch, [ans(True)] * 8)
    out = env["run"]()
    (rp,) = (env["tmp"] / "receipts").glob("stage5_screen.*.py-*.json")
    r = json.loads(rp.read_text())
    assert r["mode"] == "shadow" and r["voters"] == [DSK, GEM] and r["pins"][DSK]["order"] == ["Sail Research"]
    assert r["caps"] == {"screen_per_district_usd": 0.25, "screen_per_run_usd": 5.0,
                         "screen_max_consecutive_voter_errors": 3}
    assert r["provenance"]["lab_run_id"] and r["catalog_check"] == "checked"
    assert r["districts"]["D1"]["screened"] == 3 and r["run_id"] == out["run_id"]


# ------------------------------------------------------------------ govdb: TEMP tables only
# Every table these tests write is a connection-scoped TEMP table (a TEMP table of the same name shadows the
# real one on that connection), so nothing reaches a live governance table, not even inside a rolled-back
# transaction. Real tables are only read.
def _temp_model(sess, model):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable
    t = model.__table__
    sess.execute(text(str(CreateTable(t).compile(dialect=postgresql.dialect())).replace(
        "CREATE TABLE", "CREATE TEMP TABLE", 1)))
    for ix in t.indexes:
        sess.execute(text(str(CreateIndex(ix).compile(dialect=postgresql.dialect()))))


def _temp_like(sess, *tables):
    for t in tables:
        sess.execute(text(f"CREATE TEMP TABLE {t} (LIKE public.{t} INCLUDING DEFAULTS)"))


def _seed_record(sess, did, rk, tier, label=None, reps=("text",)):
    from infrastructure.acquisition.stage5_filter import build_signals as BS
    shapes = {"text": ("capture:text", "page.txt", "text", 900, 4, 1),
              "image": ("capture:png", "page.png", "image", None, None, 1)}
    if not sess.execute(text("SELECT 1 FROM district WHERE district_id = :d"), {"d": did}).first():
        sess.execute(text("INSERT INTO district (district_id, name, district_dir, labeled_topology, "
                          "nces_school_count, n_records) VALUES (:d, 'T', :dd, 'per_school', 1, 1)"),
                     {"d": did, "dd": f"{did}_dir"})
    sess.execute(BS.INSERT_RECORD, {
        "year_start": None,
        "rec_key": rk, "district_id": did, "district_dir": f"{did}_dir", "url": f"http://x/{rk}", "hash": rk,
        "kind": "html", "final_url": None, "content_hash": rk, "duplicate_of": None, "tier": tier,
        "sort_score": 50.0, "category_hypothesis": "school_bell_table", "signals_json": json.dumps({"n_times": 4}),
        "intended_schools_json": "[]", "candidate_tools_json": "[]", "is_emergent": 0})
    for shape in reps:
        sess.execute(BS.INSERT_REP, BS._rep(rk, *shapes[shape]))
    if label is not None:
        sess.execute(text("INSERT INTO label (rec_key, primary_label, status) VALUES (:rk, :pl, 'labeled')"),
                     {"rk": rk, "pl": label})


def _label_snapshot(sess):
    return tuple(sess.execute(text(
        "SELECT COUNT(*), md5(coalesce(string_agg(rec_key || '|' || coalesce(primary_label, '') || '|' || "
        "coalesce(status, '') || '|' || coalesce(facets_json, ''), ',' ORDER BY rec_key), '')) FROM label")).one())


@pytest.fixture
def govdb_env(gov_session, price_session, monkeypatch, tmp_path):
    """The REAL runner against the governance engine, with every table it touches shadowed by TEMP tables
    on one connection: `run_screen` -> gdb.session_scope yields that session."""
    @contextlib.contextmanager
    def _scope():
        yield gov_session
    _temp_like(gov_session, "district", "district_target", "record", "representation", "label")
    _temp_model(gov_session, ScreenVerdict)
    _temp_model(gov_session, ScreenCall)
    monkeypatch.setattr(S5S.gdb, "session_scope", _scope)
    monkeypatch.setattr(S5S.gdb, "init_precious_schema", lambda: None)   # never DDL on the live DB
    monkeypatch.setattr(S5S.R7, "resolve_content", lambda _dd, rk, _f, _k="text": f"{rk} hours 8:00 to 3:10")
    monkeypatch.setattr(S5S.OR, "has_key", lambda: True)
    yield gov_session
    gov_session.rollback()


@pytest.mark.govdb
@pytest.mark.integration
def test_screen_price_warning_survives_halt(govdb_env, monkeypatch, tmp_path, capsys):
    s = govdb_env
    _seed_record(s, "SV01", "SV01:a", "A")
    S5S.CP.record_prices(s, {DSK: {"pricing": {"prompt": "0", "completion": "0.0000004"}}},
                         [DSK], "2026-01-01T00:00:00Z")

    def run(call):
        return S5S.run_screen(["SV01"], spend=True, fetcher=lambda: CATALOG, receipt_dir=tmp_path, call=call)

    def fail(*args):
        raise OR.BillingAuthError("refused")

    with pytest.raises(OR.BillingAuthError):
        run(fail)
    assert s.scalar(text("SELECT count(*) FROM catalog_price_observation")) == 1
    capsys.readouterr()
    serve(monkeypatch, [ans(True), ans(True)])
    result = run(S5S.call_voter)
    flag, = json.loads(Path(result["receipt"]).read_text())["price_flags"]
    assert DSK in flag and flag in capsys.readouterr().out
    assert s.scalar(text("SELECT count(*) FROM catalog_price_observation")) == 3


@pytest.mark.govdb
@pytest.mark.integration
def test_a_real_run_writes_verdicts_and_calls_and_never_label(govdb_env, monkeypatch, tmp_path):
    """Acceptance property 4, behaviourally (#1273a/b): the REAL runner, through its real DB writes, on a
    district whose records carry human labels — the label table (content hash included) is unchanged, the
    verdicts and every call landed in their own tables, and a second run makes no call."""
    s = govdb_env
    _seed_record(s, "SV01", "SV01:a", "A", label="school_bell_table")
    _seed_record(s, "SV01", "SV01:b", "B", label="target_absent")
    _seed_record(s, "SV01", "SV01:c", "A")
    before = _label_snapshot(s)
    serve(monkeypatch, [ans(True), ans(True), ans(False), ans(False), ans(True), ans(False)])
    out = S5S.run_screen(["SV01"], spend=True, fetcher=lambda: CATALOG, receipt_dir=tmp_path)
    assert _label_snapshot(s) == before
    finals = dict(s.execute(text("SELECT rec_key, final FROM screen_verdict ORDER BY rec_key")).all())
    assert finals == {"SV01:a": "keep", "SV01:b": "hold", "SV01:c": "reject"}        # order: a, c (tier A), b
    assert s.execute(text("SELECT COUNT(*) FROM screen_call WHERE completed")).scalar() == 6
    assert out["districts"]["SV01"]["screened"] == 3
    sent = serve(monkeypatch, [])
    out = S5S.run_screen(["SV01"], spend=True, fetcher=lambda: CATALOG, receipt_dir=tmp_path)
    assert sent == [] and out["districts"]["SV01"]["reused"] == 3 and _label_snapshot(s) == before


@pytest.mark.govdb
@pytest.mark.integration
def test_completed_calls_returns_only_the_newest_completed_call(govdb_env):
    s = govdb_env
    cfg = {"screen_config_id": "screen-v1@x", "prompt_version": S5.PROMPT_VERSION}
    item = {"rec_key": "SV02:a", "send_hash": "h"}

    def put(model, ok, answer):
        detail = {"model": model, "ok": ok, "answer": answer, "error_kind": None if ok else "transient",
                  "provider": None, "generation_id": None, "booked_cost_usd": 0.0}
        S5S.persist_call(s, S5S.call_row(item, "SV02", cfg, "r", detail))
    put(DSK, True, False)
    put(DSK, True, True)
    put(DSK, False, None)                         # a newer FAILED call never displaces a completed one
    put(GEM, False, None)
    got = S5S.completed_calls(s, ["SV02:a"], cfg)
    assert list(got) == [("SV02:a", "h")] and set(got[("SV02:a", "h")]) == {DSK}
    assert got[("SV02:a", "h")][DSK]["answer"] is True


@pytest.mark.govdb
@pytest.mark.integration
def test_the_table_constraints_hold(govdb_env):
    from sqlalchemy.exc import IntegrityError
    s = govdb_env
    s.execute(text("SAVEPOINT a"))
    with pytest.raises(IntegrityError):
        S5S.persist_verdict(s, _row(final="hold", cause=None))
    s.execute(text("ROLLBACK TO SAVEPOINT a"))
    with pytest.raises(IntegrityError):
        S5S.persist_verdict(s, _row(final="maybe", sh="h3"))


def _row(rk="T:x", final="keep", cause=None, sh="h1"):
    return {"rec_key": rk, "screen_config_id": "screen-v1@deadbeef", "prompt_version": S5.PROMPT_VERSION,
            "send_hash": sh, "district_id": rk.split(":")[0], "run_id": "r", "final": final, "hold_cause": cause,
            "voter_a": DSK, "voter_a_answer": True, "voter_a_provider": "Sail Research", "voter_a_generation_id": "g1",
            "voter_b": GEM, "voter_b_answer": final == "keep", "voter_b_provider": "Google", "voter_b_generation_id": "g2",
            "send_file": "page.txt", "payload_chars": 10, "cost_usd": 0.0002, "calls_json": "[]", "created_at": "t"}


@pytest.mark.govdb
@pytest.mark.integration
def test_run_lock_refuses_a_second_run_and_is_released(gov_session):
    """#1273c: the advisory lock is real — a second acquire while held is refused, and it is free again
    once the first run leaves (no lock left behind)."""
    with S5S.run_lock():
        with pytest.raises(S5S.ScreenRefused, match="holds the run lock"):
            with S5S.run_lock():
                pass
    with S5S.run_lock():
        pass
    held = gov_session.execute(text("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = :k"),
                               {"k": S5S.RUN_LOCK_KEY & 0xFFFFFFFF}).scalar()
    assert held == 0


@pytest.mark.govdb
@pytest.mark.integration
def test_batch_districts_expands_a_batch_and_refuses_an_abandoned_one(gov_session, monkeypatch):
    @contextlib.contextmanager
    def _scope():
        yield gov_session
    _temp_like(gov_session, "batch", "batch_district")
    monkeypatch.setattr(S5S.gdb, "session_scope", _scope)
    def insert(table, vals):
        filler = {"integer": 0, "bigint": 0, "boolean": False, "double precision": 0.0, "json": "{}", "jsonb": "{}"}
        for c, typ in gov_session.execute(text(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = 'public' "
                "AND table_name = :t AND is_nullable = 'NO' AND column_default IS NULL"), {"t": table}):
            vals.setdefault(c, filler.get(typ, "x"))
        gov_session.execute(text(f"INSERT INTO {table} ({', '.join(vals)}) VALUES ({', '.join(':' + c for c in vals)})"),
                            vals)
    for b, status in (("bSV1", "approved"), ("bSV2", "abandoned")):
        insert("batch", {"batch_id": b, "status": status, "batch_type": "first-run"})
        for did in ("SV2", "SV1"):
            insert("batch_district", {"batch_id": b, "district_id": did})
    assert S5S.batch_districts("bSV1") == ["SV1", "SV2"]
    with pytest.raises(SystemExit, match="abandoned"):
        S5S.batch_districts("bSV2")
    gov_session.rollback()


@pytest.mark.govdb
@pytest.mark.integration
def test_dispatch_outputs_are_identical_with_and_without_verdicts(govdb_env, monkeypatch):
    """The SHADOW guarantee, behaviourally (#1273b), on seeded records (TEMP-shadowed tables, so it runs on a
    fresh CI database too): `server.handoff_candidates`, `release.decide` and
    `stage6_dispatch.district_release_input` give byte-identical output before and after verdicts AND calls
    that would change every decision if anything read them (a reject for every would-be send, a keep for
    every other record)."""
    from infrastructure.acquisition.process_governance import server as SRV
    from infrastructure.acquisition.process_governance import stage6_dispatch as S6
    s = govdb_env
    monkeypatch.setattr(SRV.gdb, "session_scope", lambda: contextlib.nullcontext(s))
    dids = []
    for i, (tier, label, reps) in enumerate(
            (t, lab, r) for t in ("A", "B", "C", "D") for lab in (None, "school_bell_table", "target_absent")
            for r in (("text",), ("image",))):
        did = f"SVS{i:03d}"
        dids.append(did)
        _seed_record(s, did, f"{did}:r", tier, label=label, reps=reps)

    def snapshot():
        cands = [r for r in SRV.handoff_candidates() if r["district_id"] in dids]
        recs = REL.load_districts_records(s, dids)
        dec = {d: [REL.decide(r) for r in rs] for d, rs in recs.items()}
        rel = {d: S6.district_release_input(s, d) for d in dids}
        return json.dumps([cands, dec, rel], sort_keys=True, default=str), recs

    before, recs = snapshot()
    assert len(recs) == len(dids) == 24
    cfg = S5S.load_config()
    for did, rs in recs.items():
        for r in rs:
            final = "reject" if REL.decide(r)["decision"] == "send" else "keep"
            item = {"rec_key": r["rec_key"], "send_hash": "h"}
            S5S.persist_verdict(s, {**_row(r["rec_key"], final), "district_id": did,
                                    "screen_config_id": cfg["screen_config_id"]})
            for m in cfg["voters"]:
                S5S.persist_call(s, S5S.call_row(item, did, cfg, "r", {
                    "model": m, "ok": True, "answer": final == "keep", "error_kind": None, "provider": None,
                    "generation_id": None, "booked_cost_usd": 0.0}))
    assert s.execute(text("SELECT COUNT(*) FROM screen_verdict")).scalar() == 24
    after, _ = snapshot()
    assert after == before


# ------------------------------------------------------------------ #1272 the acceptance replay's judged set
def _replay():
    import importlib.util
    import sys
    path = REPO / "docs/technical-notes/production-quality-control-research/2026-12-04-screen-shadow-acceptance-replay-measure.py"
    spec = importlib.util.spec_from_file_location("screen_shadow_replay", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["screen_shadow_replay"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_replay_never_judges_a_district_on_zero_verdicts():
    M = _replay()

    def acc(*rks):
        return [{"rec_key": rk} for rk in rks] + [{"rec_key": None}]
    written = [{"did": "J1", "acc": acc("J1:a", "J1:c")},          # a verdict + an out-of-scope record
               {"did": "J2", "acc": acc("J2:c", "J2:x")},          # out of scope + non-canonical: nothing decided
               {"did": "J3", "acc": acc("J3:n")},                  # unscreenable only
               {"did": "J4", "acc": []},                           # human-added facts only (no rec_key)
               {"did": "J5", "acc": acc("J5:a", "J5:u")}]          # one record never screened
    info = {"J1:a": {"screen": "keep"}, "J1:c": {"screen": None}, "J2:c": {"screen": None},
            "J3:n": {"screen": "not_screenable:not_text(best_send=image)"},
            "J5:a": {"screen": "reject"}, "J5:u": {"screen": "unscreened"}}
    judged, partial, unmeasurable, _ = M.judge_districts(written, info)
    assert [r["did"] for r, _ in judged] == ["J1"]
    assert partial == ["J5"] and unmeasurable == ["J2", "J3", "J4"]
