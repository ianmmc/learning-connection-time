"""Council Lab — the PR #1183 review findings (#1184-#1201), one or more tests per issue.

DB-free and network-free: the catalog is faked, every paid call is a fake `CallResult`."""
import argparse
import importlib.util
import json
import threading
from pathlib import Path

import pytest

from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.process_governance.council_lab import judge_replay as JR
from infrastructure.acquisition.process_governance.council_lab import screen as SCR
from infrastructure.acquisition.process_governance.council_lab.governor import Governor, reconcile_cost
from infrastructure.acquisition.process_governance.council_lab.runner import Lab
from infrastructure.acquisition.stage6_handoff import councils
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG

REPO = Path(__file__).resolve().parents[1]
BAKEOFF = REPO / "docs/technical-notes/production-quality-control-research/2026-12-01-stage5-classifier-bakeoff-measure.py"
ALL_PARAMS = {"supported_parameters": ["temperature", "seed", "reasoning", "logprobs", "top_logprobs",
                                       "response_format"]}


@pytest.fixture(autouse=True)
def _no_network_catalog(monkeypatch):
    monkeypatch.setattr(CLI, "fetch_catalog", lambda: {})


def _bakeoff():
    spec = importlib.util.spec_from_file_location("bakeoff_for_review", BAKEOFF)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ------------------------------------------------------------------ #1184 / #1190 / #1198 / #1199: truth
def _receipt(entry):
    return {"bands": {"elementary": {"schools": [entry]}}}


def test_1184_truth_takes_the_receipts_override_effective_times_not_school_fact():
    entry = {"fact_id": 7, "school": "Lincoln", "start_time": "07:55", "end_time": "15:00",
             "rec_key": "D1:a", "council_end_time": "14:50", "override_applied": True}
    sf = {7: {"rec_key": "D1:a", "source_file": "page.txt", "school": "lincoln", "start_time": "07:55",
              "end_time": "14:50"}}
    t = XI._facts_by_record({"D1": _receipt(entry)}, sf)["D1:a"][0]
    assert (t["start"], t["end"], t["school"], t["source_file"]) == ("07:55", "15:00", "Lincoln", "page.txt")


def test_1198_a_fact_with_no_rec_key_is_skipped_not_a_crash():
    entry = {"fact_id": 7, "school": "X", "start_time": "08:00", "end_time": "15:00", "rec_key": None}
    sf = {7: {"rec_key": None, "source_file": None}}
    assert XI._facts_by_record({"D1": _receipt(entry)}, sf) == {}


def test_1190_the_newest_row_decides_and_must_be_approved_and_incorporated():
    rows = [("D1", 1, "approved", "2026-07-01", "r1"), ("D1", 2, "sent_back", "2026-07-02", "r2"),
            ("D2", 3, "approved", "2026-07-01", "r3"), ("D2", 4, "approved", "2026-07-03", "r4"),
            ("D3", 5, "approved", "2026-07-01", "r5")]
    incorporated = {("D2", 4), ("D1", 1)}                 # D3's approval was never written
    live = XI.live_approvals(rows, incorporated)
    assert live == {"D2": (4, "r4")}                      # D1 withdrawn (newest sent_back), D3 unwritten


def test_1199_representation_query_is_ordered():
    assert "ORDER BY rec_key, filename" in XI.REPRESENTATION_SQL


# ------------------------------------------------------------------ #1191: one normalisation for solo + council
def test_1191_normalize_row_is_the_consensus_gate():
    assert AGG.normalize_row({"grade_level": "elementary", "start_time": "8:00", "end_time": "3:30"}) == \
        ("elementary", 480, 930)                          # 12-hour END echo -> 15:30 (#716)
    assert AGG.normalize_row({"grade_level": "nursery", "start_time": "8:00", "end_time": "3:30"}) is None
    assert AGG.normalize_row({"grade_level": "high", "start_time": "x", "end_time": "15:00"}) is None


def test_1191_solo_rows_are_scored_after_the_same_normalisation():
    truth = [{"school": "A", "start": "08:00", "end": "15:30"}]
    raw = [{"school_name": "A", "grade_level": "elementary", "start_time": "8:00", "end_time": "3:30"},
           {"school_name": "B", "grade_level": "not-a-band", "start_time": "8:00", "end_time": "15:30"}]
    facts = XI.solo_facts(raw)
    assert len(facts) == 1 and facts[0]["end"] == "15:30"
    assert XI.match(truth, facts)["per_truth"] == ["named"]


# ------------------------------------------------------------------ #1185 / #1194: the request, one definition
@pytest.mark.parametrize("entry", [ALL_PARAMS, {"supported_parameters": []}])
def test_1194_lab_request_bytes_equal_the_bakeoff_request(entry):
    """The lab is the single live definition; the dated bake-off script is pinned as historical — the
    JSON the lab sends (minus `stream`) must equal the bake-off's request for every frozen model."""
    bk = _bakeoff()
    payload = "URL: u\n\nSchool hours 8:00 to 3:10"
    for m in bk.MODELS:
        assert SCR.request_json(m, payload, entry) == bk.build_body(m, payload, {m: entry}), m


@pytest.mark.parametrize("model", ["openai/gpt-oss-120b", "anthropic/claude-haiku-5.5"])
def test_1194_the_wire_request_is_request_json(monkeypatch, model):
    """What the real SDK sends through `openrouter.call` is exactly `request_json` plus `stream`."""
    import openai_fakes as F
    ok = F.sse(F.chunk('{"contains_bell_schedule": true}', finish_reason="stop",
                       usage={"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0}), "[DONE]")
    sent = F.patch_real_stream(monkeypatch, OR, [ok])
    body, extra, mt, temp = SCR.build_request(model, "URL: u\n\nx", ALL_PARAMS)
    assert OR.call(body, max_tokens=mt, temperature=temp, extra_body=extra).ok
    assert sent[0] == {**SCR.request_json(model, "URL: u\n\nx", ALL_PARAMS), "stream": True}


def test_1185_temperature_follows_the_frozen_setting_and_support():
    body, extra, mt, temp = SCR.build_request("anthropic/claude-haiku-5.5", "p", ALL_PARAMS)
    assert temp is None                                   # frozen setting: temperature not sent
    _, _, _, temp = SCR.build_request("google/gemini-3.1-flash-lite", "p", {"supported_parameters": []})
    assert temp is None                                   # not supported: not sent
    _, _, _, temp = SCR.build_request("google/gemini-3.1-flash-lite", "p", ALL_PARAMS)
    assert temp == 0


def test_1185_openrouter_omits_temperature_when_none(monkeypatch):
    import openai_fakes as F
    ok = [F.Chunk([F.Choice("x", "stop")], usage=F.Usage(1, 1, 0.0))]
    bodies = F.patch_sequence(monkeypatch, OR, [ok, ok])
    OR.call({"model": "m", "messages": []}, temperature=None)
    OR.call({"model": "m", "messages": []})
    assert "temperature" not in bodies[0]
    assert bodies[1]["temperature"] == OR.DEFAULT_TEMPERATURE   # production default unchanged


def test_1185_a_cached_response_from_a_different_parameter_set_is_not_reused(tmp_path):
    payload, m = "URL: u\n\nx", "google/gemini-3.1-flash-lite"
    key = CACHE.screen_key(m, SCR.PROMPT_VERSION, payload)
    cache = CACHE.ResponseCache(tmp_path, "screen")
    cache.put(key, {"source": "lab", "ok": True, "content": '{"contains_bell_schedule": true}',
                    "sent_params": ["max_tokens", "model", "provider", "response_format", "usage"]})
    lab = Lab(governor=None, catalog={})
    assert SCR.call_screen(lab, cache, m, payload, ALL_PARAMS) is None       # params differ -> not reused
    assert lab.stats["param_mismatch"] == 1
    ok = SCR.sent_params(m, payload, ALL_PARAMS)
    assert "messages" not in ok and "temperature" in ok and "seed" in ok
    cache.put(key, {"source": "lab", "ok": True, "content": '{"contains_bell_schedule": true}', "sent_params": ok})
    assert SCR.call_screen(Lab(governor=None, catalog={}), cache, m, payload, ALL_PARAMS)["ok"]


def test_1194_lab_candidates_use_the_production_family_rule():
    assert councils.diversity_error(["google/a", "google/b"], None)
    assert councils.diversity_error(["google/a", "openai/b"], "openai/c")
    assert councils.diversity_error(["google/a", "openai/b"], "qwen/c") is None
    cat = {m: {"architecture": {"input_modalities": ["text", "image"]}}
           for m in ("google/x", "mistralai/y", "qwen/z", "mistralai/w")}
    with pytest.raises(SystemExit, match="famil"):
        CLIMOD._check_candidates(["mistralai/w"], "mistralai/y", "qwen/z", cat)
    CLIMOD._check_candidates(["google/x"], "mistralai/y", "qwen/z", cat)


# ------------------------------------------------------------------ #1186: rule needs decide the fetch
def test_1186_the_third_model_is_needed_where_the_rule_consults_it():
    assert SCR.third_needed("any_of_three", False, False) and not SCR.third_needed("any_of_three", True, False)
    assert SCR.third_needed("judge", True, False) and not SCR.third_needed("judge", False, False)
    assert not SCR.third_needed("hold_on_disagreement", True, False)
    assert not SCR.third_needed("either_keeps", False, False)


def test_1186_a_rule_row_with_unmeasured_records_is_flagged_incomplete():
    rows = [{"rec_key": "D:a", "cls": "pos", "tier": "A", "page_type": "x", "cms": "n"}]
    V = {"a/x": {"D:a": {"source": "lab", "ok": True, "content": '{"contains_bell_schedule": false}'}},
         "b/y": {"D:a": {"source": "lab", "ok": True, "content": '{"contains_bell_schedule": false}'}},
         "c/z": {}}
    m = SCR.rule_metrics(SCR.rule_outcomes(rows, ("a/x", "b/y", "c/z"), V, "any_of_three"))
    assert m["n"] == 0 and m["incomplete"] is True


# ------------------------------------------------------------------ hold_on_disagreement (owner's choice)
@pytest.mark.parametrize("v1,v2,final", [(True, True, "keep"), (False, False, "reject"), (True, False, "hold"),
                                         (None, True, "hold"), (None, None, "hold")])
def test_hold_on_disagreement(v1, v2, final):
    d = SCR.decide_rule("hold_on_disagreement", v1, v2, lambda: pytest.fail("no third model"))
    assert d["final"] == final and not d["judge_called"]


def test_hold_on_disagreement_is_the_screen_default():
    assert SCR.DEFAULT_RULE == "hold_on_disagreement"
    ns = CLIMOD.build_parser().parse_args(["screen"])
    assert ns.rule == "hold_on_disagreement"
    assert SCR.canonical_rule("disagreement_to_human") == "hold_on_disagreement"


# ------------------------------------------------------------------ #1187 / #1188 / #1196 / #1197: accounting
def test_1187_a_timeout_before_the_first_chunk_books_the_estimate():
    to = OR.CallResult(model="m", ok=False, error_kind="transient", latency_ms=90000,
                       error="Request timed out. | ReadTimeout: timed out")
    assert reconcile_cost(to, 0.02) == (0.02, "estimate")
    refused = OR.CallResult(model="m", ok=False, error_kind="model_unavailable", latency_ms=5,
                            error="Error code: 404 - No endpoints found")
    assert reconcile_cost(refused, 0.02) == (0.0, "refused_4xx")
    rate_limited = OR.CallResult(model="m", ok=False, error_kind="transient", latency_ms=5,
                                 error="Error code: 429 - rate limited")
    assert reconcile_cost(rate_limited, 0.02) == (0.0, "refused_4xx")
    server = OR.CallResult(model="m", ok=False, error_kind="transient", latency_ms=5,
                           error="Error code: 502 - bad gateway")
    assert reconcile_cost(server, 0.02) == (0.02, "estimate")


def test_1188_estimate_covers_every_attempt_and_retries_are_partly_unknown():
    entry = {"pricing": {"prompt": "0.000001", "completion": "0.000002"}}
    one = CLI.estimate_attempt_cost(entry, 1000, 600)
    assert one == pytest.approx(1000e-6 + 600 * 2e-6)
    full = CLI.estimate_cost(entry, 1000, 600)
    assert full == pytest.approx((1 + OR.TRANSIENT_RETRIES) * one + 1000e-6 + OR.MAX_TOKENS_CEILING * 2e-6)
    retried = OR.CallResult(model="m", ok=True, cost_usd=0.001, transient_retries=2)
    assert reconcile_cost(retried, full, attempt_est=one) == (pytest.approx(0.001 + 2 * one), "usage+retries")


def test_1196_a_billing_auth_error_books_zero(tmp_path):
    g = Governor(1.0, tmp_path / "l.jsonl", "s", "r")
    lab = Lab(governor=g, catalog={"m": {}})

    def boom():
        raise OR.BillingAuthError("402")
    with pytest.raises(OR.BillingAuthError):
        lab.call(CACHE.ResponseCache(tmp_path, "x"), "k", "m", 0.5, boom)
    assert g.spent == 0.0 and json.loads((tmp_path / "l.jsonl").read_text())["cost_source"] == "billing_auth"


def test_1196_any_other_exception_still_books_the_estimate(tmp_path):
    g = Governor(1.0, tmp_path / "l.jsonl", "s", "r")

    def boom():
        raise RuntimeError("x")
    with pytest.raises(RuntimeError):
        Lab(governor=g, catalog={"m": {}}).call(CACHE.ResponseCache(tmp_path, "x"), "k", "m", 0.5, boom)
    assert g.spent == pytest.approx(0.5)


def test_1197_stats_are_exact_under_threads(tmp_path):
    cache = CACHE.ResponseCache(tmp_path, "x")
    cache.put("k", {"ok": True})
    lab = Lab(governor=None, catalog={})
    ts = [threading.Thread(target=lambda: [lab.call(cache, "k", "m", 0, lambda: None) for _ in range(500)])
          for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert lab.stats["cache_hits"] == 4000


# ------------------------------------------------------------------ #1189: validate specs before any fetch
def _args(**kw):
    base = dict(spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=True,
                models="a/x,b/y,c/z", judges=None, bar_recall=0.97, bar_spec=0.95, pin_sample=10,
                report_also=None, sample=None, rules=None, rule_pair=None, rule="hold_on_disagreement")
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.mark.parametrize("kw,msg", [
    ({"pin": ["a/x"]}, "MODEL=Provider"),
    ({"pin": ["q/unknown=P"]}, "not in the model pool"),
    ({"report_also": ["a/x,b/y,q/unknown"]}, "not in the model pool"),
    ({"report_also": ["a/x,b/y"]}, "VOTER_A,VOTER_B,JUDGE"),
    ({"rule_pair": ["a/x,q/unknown"]}, "not in the model pool"),
    ({"rule_pair": ["a/x,a/x2"], "models": "a/x,a/x2,b/y"}, "famil"),
    ({"rules": "judge,bogus"}, "unknown rule"),
])
def test_1189_bad_specs_fail_before_any_fetch(monkeypatch, kw, msg):
    monkeypatch.setattr(SCR, "call_screen", lambda *a, **k: pytest.fail("fetched before validating"))
    rows = [{"rec_key": "D:a", "cls": "pos", "split": "test", "tier": "A", "cms": "n", "page_type": "x",
             "district_id": "D", "payload": "p", "pnote": "ok"}]
    with pytest.raises(SystemExit, match=msg):
        CLIMOD.run_screen(_args(**kw), rows=rows)


# ------------------------------------------------------------------ #1192: judge replay through the governor
def _replay_receipt(tmp_path):
    (tmp_path / "extraction_zz_0100270_20260703T000001Z.json").write_text(json.dumps(
        {"district": {"district_id": "0100270", "reps": [
            {"rec_key": "0100270:aa", "file": "page.txt", "kind": "text", "judged": True,
             "calls": [{"model": "v1", "role": "voter", "facts": []}]}]}}))


def _replay_env(monkeypatch, tmp_path):
    monkeypatch.setattr(JR.paths, "ACQUISITION", tmp_path / "acq")
    monkeypatch.setattr(R7, "district_dirs", lambda ids: {"0100270": "dir"})
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "text")
    monkeypatch.setattr(R7, "consensus_context_for_district", lambda did, labels: None)
    monkeypatch.setattr(JR.C6, "get", lambda cid: {"judge": "qwen/j", "prompts": {"default": "stage6.extract.v4"}})


def test_1192_replay_offline_makes_no_paid_call(tmp_path, monkeypatch):
    _replay_receipt(tmp_path)
    _replay_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R7, "_call", lambda *a, **k: pytest.fail("paid call outside the governor"))
    lab = Lab(governor=None, catalog={})
    out = JR.replay_judge("zz", root=tmp_path, council_id="x", judge_model="qwen/j", labels={}, lab=lab,
                          cache=CACHE.ResponseCache(tmp_path, "judge"))
    assert out["aggregate"]["reps_replayed"] == 0 and out["aggregate"]["not_cached"] == 1


def test_1192_replay_spend_goes_through_the_governor_and_ledger(tmp_path, monkeypatch):
    _replay_receipt(tmp_path)
    _replay_env(monkeypatch, tmp_path)
    monkeypatch.setattr(R7, "_call", lambda *a, **k: OR.CallResult(model="qwen/j", ok=True, content="[]",
                                                                    cost_usd=0.003))
    g = Governor(1.0, tmp_path / "l.jsonl", "replay", "r")
    out = JR.replay_judge("zz", root=tmp_path, council_id="x", judge_model="qwen/j", labels={},
                          lab=Lab(governor=g, catalog={"qwen/j": {}}), cache=CACHE.ResponseCache(tmp_path, "judge"))
    assert out["aggregate"]["reps_replayed"] == 1 and g.spent == pytest.approx(0.003)


def test_1192_replay_requires_a_lab():
    with pytest.raises(TypeError):
        JR.replay_judge("zz")                                  # no lab -> no paid path at all


def test_1192_replay_cli_spend_requires_a_cap(monkeypatch):
    with pytest.raises(SystemExit, match="cap-usd"):
        JR.main(["zz", "--judge", "qwen/j", "--spend"])


# ------------------------------------------------------------------ #1200: old judge-replay command lines
@pytest.mark.parametrize("argv", [["--limit", "1", "a2bc-image"], ["a2bc-image", "--limit", "1"],
                                  ["--judge", "q/x", "a2bc-image"]])
def test_1200_flag_first_judge_replay_command_lines_still_route(monkeypatch, argv):
    seen = []
    monkeypatch.setattr(JR, "main", lambda a=None: seen.append(a))
    CLIMOD.main(argv)
    assert seen == [argv]


def test_1200_task_commands_are_not_rerouted(monkeypatch):
    monkeypatch.setattr(JR, "main", lambda a=None: pytest.fail("rerouted"))
    with pytest.raises(SystemExit, match="not built"):
        CLIMOD.main(["extract-text"])


# ------------------------------------------------------------------ #1264: no live-config / stale defaults
def test_1264_extract_image_parser_has_no_anchor_or_judge_defaults():
    a = CLIMOD.build_parser().parse_args(["extract-image", "--candidates", "google/a"])
    assert a.anchor is None and a.judge is None


@pytest.mark.parametrize("anchor,judge,missing", [
    (None, None, "--anchor and --judge"),
    ("openai/b", None, "--judge"),
    (None, "qwen/j", "--anchor"),
])
def test_1264_extract_image_requires_anchor_and_judge_unless_solo(monkeypatch, anchor, judge, missing):
    monkeypatch.setattr(XI, "load_reference", lambda: pytest.fail("must refuse before loading reference"))
    monkeypatch.setattr(CLIMOD, "_lab", lambda *a, **k: pytest.fail("must refuse before building lab"))
    args = argparse.Namespace(spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=True,
                              candidates="google/a", anchor=anchor, judge=judge, split="all", limit=None,
                              no_context=True, solo=False)
    with pytest.raises(SystemExit, match=missing):
        CLIMOD.run_extract_image(args)


def test_1264_judge_replay_refuses_implicit_live_judge(tmp_path):
    with pytest.raises(ValueError, match="judge_model is required"):
        JR.replay_judge("zz", root=tmp_path, council_id="image", labels={},
                        lab=Lab(governor=None, catalog={}), cache=CACHE.ResponseCache(tmp_path, "judge"))


def test_1264_judge_replay_cli_refuses_implicit_live_judge(capsys):
    with pytest.raises(SystemExit) as exc:
        JR.main(["zz"])
    assert exc.value.code == 2
    assert "--judge" in capsys.readouterr().err


def test_1264_judge_replay_help_shows_judge_as_required(capsys):
    with pytest.raises(SystemExit) as exc:
        JR.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--judge JUDGE" in out and "[--judge" not in out
