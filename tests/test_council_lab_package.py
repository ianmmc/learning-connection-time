"""Council Lab package (#1132) — governor, cache, council rule, reference split, scoring, receipts.

DB-free and network-free: every paid call is a fake `CallResult`, every reference row is built here."""
import importlib.util
import json
from pathlib import Path

import pytest

import openai_fakes as F
from infrastructure.acquisition.process_governance import council_lab as CL
from infrastructure.acquisition.process_governance import stage7_run as R7
from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.process_governance.council_lab import scorecard as SC
from infrastructure.acquisition.process_governance.council_lab import screen as SCR
from infrastructure.acquisition.process_governance.council_lab.governor import Governor, reconcile_cost
from infrastructure.acquisition.process_governance.council_lab.runner import Lab, ModelNotInCatalog
from infrastructure.acquisition.process_governance.council_lab.stats import NOTHING_MEASURED, rate, sha, wilson
from infrastructure.acquisition.stage7_extract import openrouter as OR

REPO = Path(__file__).resolve().parents[1]
BAKEOFF = REPO / "docs/technical-notes/production-quality-control-research/2026-12-01-stage5-classifier-bakeoff-measure.py"


@pytest.fixture(autouse=True)
def _no_network_catalog(monkeypatch):
    """Offline runs read the public catalog to build request keys; the suite never touches the network."""
    monkeypatch.setattr(CLI, "fetch_catalog", lambda: {})


def test_offline_lab_builds_the_same_request_key_as_a_paid_run(monkeypatch):
    """A seed-capable model's image request carries the seed only when the catalog says so — an offline
    replay without the catalog built a different key and missed every cached paid response."""
    cat = {"g/m": {"supported_parameters": ["seed"]}}
    monkeypatch.setattr(CLI, "fetch_catalog", lambda: cat)
    lab, gov, catalog = CLIMOD._lab(_args(), "extract-image", "rid")
    assert gov is None and catalog == cat and lab.catalog == cat
    seen = []

    class _Lab:
        def call(self, cache, key, model, est, invoke, meta=None, **kw):
            seen.append(key)
    content = "data:image/png;base64,AAAA"
    XI.call_extract(_Lab(), None, "g/m", content, catalog["g/m"], "p")
    XI.call_extract(_Lab(), None, "g/m", content, {}, "p")
    assert seen[0] != seen[1]          # the seed is part of the request, so the catalog must be present


def _res(**kw):
    base = dict(model="m", ok=True, content='{"contains_bell_schedule": true}', cost_usd=0.001,
                latency_ms=10, generation_id="gen-1", provider="P")
    base.update(kw)
    return OR.CallResult(**base)


# ------------------------------------------------------------------ governor
def test_governor_refuses_a_call_that_would_cross_the_cap(tmp_path):
    g = Governor(0.10, tmp_path / "l.jsonl", "job-a", "run1")
    assert g.reserve(0.06)
    assert not g.reserve(0.05)                 # 0.06 held + 0.05 > 0.10 — refused BEFORE the call
    g.settle(0.06, 0.02, {"model": "m"})
    assert g.reserve(0.05) and g.refused == 1


def test_governor_cap_is_cumulative_per_scope_across_runs(tmp_path):
    led = tmp_path / "l.jsonl"
    g1 = Governor(1.0, led, "job-a", "run1")
    g1.reserve(0.5)
    g1.settle(0.5, 0.7, {"model": "m"})
    Governor(5.0, led, "job-b", "x").settle(0.0, 3.0, {"model": "m"})     # another scope: not counted
    g2 = Governor(1.0, led, "job-a", "run2")
    assert g2.spent == pytest.approx(0.7) and not g2.reserve(0.31) and g2.reserve(0.3)
    rows = [json.loads(x) for x in led.read_text().splitlines()]
    assert {r["run_id"] for r in rows} == {"run1", "x"} and all("cost" in r and "est" in r for r in rows)


def test_reconcile_cost_order():
    assert reconcile_cost(_res(cost_usd=0.004), 1.0) == (0.004, "usage")
    refused = OR.CallResult(model="m", ok=False, error_kind="context")                 # pre-flight
    assert reconcile_cost(refused, 1.0) == (0.0, "not_billed")
    no_gen = OR.CallResult(model="m", ok=False, error_kind="model_unavailable", latency_ms=5, generation_id=None)
    assert reconcile_cost(no_gen, 1.0) == (0.0, "refused_4xx")                       # #1187: a 4xx refusal
    partial = _res(ok=False, cost_usd=None, content="half", error_kind="other")
    assert reconcile_cost(partial, 1.0, lambda g: 0.003) == (0.003, "generation")
    assert reconcile_cost(partial, 1.0, lambda g: None) == (1.0, "estimate")          # unknown -> conservative
    assert reconcile_cost(partial, 1.0, lambda g: 1 / 0) == (1.0, "estimate")


# ------------------------------------------------------------------ runner (the one gate)
def _lab(tmp_path, cap=1.0, catalog=None):
    g = Governor(cap, tmp_path / "ledger.jsonl", "s", "r")
    return Lab(governor=g, catalog=catalog if catalog is not None else {"m": {}}), g


def test_runner_cache_hit_costs_nothing(tmp_path):
    lab, g = _lab(tmp_path)
    cache = CACHE.ResponseCache(tmp_path, "x")
    cache.put("k", {"ok": True, "cost": 0.5})
    out = lab.call(cache, "k", "m", 0.1, lambda: pytest.fail("a cached response must not be re-bought"))
    assert out["cost"] == 0.5 and g.spent == 0 and not (tmp_path / "ledger.jsonl").exists()


def test_runner_offline_never_calls(tmp_path):
    lab = Lab(governor=None, catalog={})
    assert lab.call(CACHE.ResponseCache(tmp_path, "x"), "k", "m", 0.1, lambda: pytest.fail("offline")) is None


def test_runner_refuses_over_cap_without_calling(tmp_path):
    lab, g = _lab(tmp_path, cap=0.05)
    out = lab.call(CACHE.ResponseCache(tmp_path, "x"), "k", "m", 0.06, lambda: pytest.fail("over cap"))
    assert out == {"refused": True, "model": "m"} and g.refused == 1


def test_runner_refuses_a_model_absent_from_the_catalog(tmp_path):
    lab, _ = _lab(tmp_path, catalog={})
    with pytest.raises(ModelNotInCatalog):
        lab.call(CACHE.ResponseCache(tmp_path, "x"), "k", "m", 0.01, lambda: _res())


def test_runner_settles_caches_ok_and_does_not_cache_errors(tmp_path):
    lab, g = _lab(tmp_path)
    cache = CACHE.ResponseCache(tmp_path, "x")
    ok = lab.call(cache, "k1", "m", 0.01, lambda: _res(cost_usd=0.002))
    assert ok["provider"] == "P" and ok["generation_id"] == "gen-1" and cache.get("k1")["cost"] == 0.002
    failed = _res(ok=False, cost_usd=None, content="x", error_kind="transient")
    bad = lab.call(cache, "k2", "m", 0.01, lambda: failed)
    assert bad["cost_source"] == "estimate" and cache.get("k2") is None
    assert g.spent == pytest.approx(0.012)
    led = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert [r["provider"] for r in led] == ["P", "P"] and led[0]["generation_id"] == "gen-1"


def test_runner_books_the_estimate_when_the_call_raises(tmp_path):
    """Any exception books the estimate — except BillingAuthError (never billed, #1196, see the review
    tests)."""
    lab, g = _lab(tmp_path)

    def boom():
        raise ConnectionResetError("reset")
    with pytest.raises(ConnectionResetError):
        lab.call(CACHE.ResponseCache(tmp_path, "x"), "k", "m", 0.03, boom)
    assert g.spent == pytest.approx(0.03)


# ------------------------------------------------------------------ cache keys
def test_screen_key_matches_the_bakeoff_cache_key_scheme():
    assert CACHE.screen_key("a/b", "v1-2026-12-01", "URL: x\n\ny") == sha("a/b", "v1-2026-12-01", "", "URL: x\n\ny")
    assert CACHE.screen_key("a/b", "v1", "p", {"pin": {"order": ["X"]}}) != CACHE.screen_key("a/b", "v1", "p")


def test_prior_is_used_only_under_the_identical_key_and_never_written(tmp_path):
    prior = tmp_path / "prior"
    prior.mkdir()
    (prior / "k.json").write_text(json.dumps({"verdict": True, "parse_ok": True, "cost": 0.1}))
    c = CACHE.ResponseCache(tmp_path / "own", "screen", priors=[(prior, SCR.normalize_bakeoff)])
    assert c.get("k")["source"] == "prior:stage5-bakeoff" and c.get("other") is None
    c.put("k", {"source": "lab", "ok": True})
    assert c.get("k")["source"] == "lab" and json.loads((prior / "k.json").read_text())["verdict"] is True


# ------------------------------------------------------------------ screen: the frozen v1 request
def _bakeoff():
    spec = importlib.util.spec_from_file_location("bakeoff_for_parity", BAKEOFF)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_screen_prompt_is_the_bakeoff_v1_verbatim():
    """The prior cache is reused only because the request is identical — pin the copy."""
    bk = _bakeoff()
    assert SCR.PROMPT_VERSION == bk.PROMPT_VERSION and SCR.SYSTEM_PROMPT == bk.SYSTEM_PROMPT
    assert SCR.SCHEMA == bk.SCHEMA and SCR.SEED_V1 == bk.SEED and SCR.MAX_CHARS == bk.MAX_CHARS
    for m, cfg in bk.MODELS.items():
        mine = SCR.MODEL_SETTINGS[m]
        assert (mine["max_tokens"], mine["seed"], mine["temperature"], mine["extra"]) == \
            (cfg["max_tokens"], cfg["seed"], cfg["temperature"], cfg["extra"])


def test_screen_request_through_the_production_client(monkeypatch):
    entry = {"supported_parameters": ["seed", "reasoning", "temperature"]}
    body, extra, mt, temp = SCR.build_request("deepseek/deepseek-v4.1-flash-1017", "URL: u\n\ntext", entry)
    assert body["response_format"]["json_schema"]["strict"] is True and mt == 3000 and temp == 0.0
    assert extra == {"provider": {"require_parameters": True}, "seed": 20261201, "reasoning": {"effort": "low"}}
    _, pinned, _, _ = SCR.build_request("deepseek/deepseek-v4.1-flash-1017", "p", entry,
                                        {"order": ["Sail Research"], "allow_fallbacks": False})
    assert pinned["provider"] == {"order": ["Sail Research"], "allow_fallbacks": False, "require_parameters": True}
    captured = F.patch(monkeypatch, OR, [F.Chunk([F.Choice('{"contains_bell_schedule": false}', "stop")],
                                                 usage=F.Usage(5, 2, 0.0001))])
    res = OR.call(body, max_tokens=mt, temperature=temp, extra_body=extra)
    assert res.ok and captured["extra_body"]["seed"] == 20261201 and captured["response_format"]


@pytest.mark.parametrize("content,expected", [
    ('{"contains_bell_schedule": true, "schedule_kind": "bell_table", "evidence_quote": "8:00"}', True),
    ('noise {"contains_bell_schedule": false} noise', False),
    ('{"contains_bell_schedule": "yes"}', None),
    ("", None),
])
def test_verdict_of_lab_records(content, expected):
    assert SCR.verdict_of({"source": "lab", "ok": True, "content": content}) is expected


def test_verdict_of_failed_or_refused_is_none():
    assert SCR.verdict_of({"source": "lab", "ok": False, "content": '{"contains_bell_schedule": true}'}) is None
    assert SCR.verdict_of({"refused": True}) is None and SCR.verdict_of(None) is None


# ------------------------------------------------------------------ screen: the 2-of-3 rule
@pytest.mark.parametrize("v1,v2,j,final,path,called", [
    (True, True, None, "keep", "voters_agree", False),
    (False, False, None, "reject", "voters_agree", False),
    (True, False, True, "keep", "judge_decided", True),
    (True, False, False, "reject", "judge_decided", True),
    (True, False, None, "hold", "no_two_of_three", True),       # silent / unparseable judge -> HOLD
    (None, True, True, "keep", "judge_decided", True),          # a voter with no answer is non-agreement
    (None, True, False, "hold", "no_two_of_three", True),
    (None, None, True, "hold", "no_two_of_three", True),        # the judge alone is never 2 of 3
])
def test_two_of_three(v1, v2, j, final, path, called):
    asked = []
    d = SCR.decide(v1, v2, lambda: asked.append(1) or j)
    assert (d["final"], d["path"], d["judge_called"]) == (final, path, called)
    assert bool(asked) == called                                 # the judge is consulted ONLY on disagreement


def test_compositions_are_three_distinct_families():
    models = ["deepseek/deepseek-v4.1-flash-1017", "google/gemini-3.1-flash-lite", "openai/gpt-oss-120b",
              "google/gemini-2.5-flash-lite"]
    comps = SCR.compositions(models)
    assert comps and all(len({CLIMOD.C6.family_of(m) for m in c}) == 3 for c in comps)
    assert ("google/gemini-2.5-flash-lite", "google/gemini-3.1-flash-lite") not in [c[:2] for c in comps]


def test_split_is_seeded_district_grouped_and_forces_tuning_districts_into_dev():
    ids = [f"{i:07d}" for i in range(50)] + ["0601869"]
    a, b = SCR.split_districts(ids), SCR.split_districts(list(reversed(ids)))
    assert a == b and a["0601869"] == "dev"
    assert 0.25 < sum(1 for v in a.values() if v == "dev") / len(a) < 0.40


# ------------------------------------------------------------------ screen: scoring + the offline run
def _row(rk, cls, split="test", tier="A"):
    return {"rec_key": rk, "district_id": rk.split(":")[0], "cls": cls, "split": split, "tier": tier,
            "cms": "none", "page_type": "x", "payload": f"URL: u\n\n{rk}", "pnote": "ok"}


def _v(v, cost=0.001, model="m"):
    return {"source": "lab", "ok": True, "content": json.dumps({"contains_bell_schedule": v}),
            "cost": cost, "latency_ms": 100, "model": model, "provider": "P"}


def test_judge_rule_holds_are_excluded_from_auto_and_resolved_e2e():
    rows = [_row("D1:a", "pos"), _row("D1:b", "pos"), _row("D2:c", "neg")]
    comp = ("a/x", "b/y", "c/z")
    V = {"a/x": {"D1:a": _v(True), "D1:b": _v(True), "D2:c": _v(False)},
         "b/y": {"D1:a": _v(True), "D1:b": _v(False), "D2:c": _v(False)},
         "c/z": {"D1:b": {"source": "lab", "ok": True, "content": "garbage", "cost": 0.002, "latency_ms": 50}}}
    m = SCR.rule_metrics(SCR.rule_outcomes(rows, comp, V, "judge"))
    assert m["n"] == 3 and m["to_review"]["k"] == 1 and m["recall_auto"] == rate(1, 1)
    assert m["recall"] == rate(2, 2) and m["third_model_calls"] == 1 and not m["incomplete"]
    assert m["cost_per_1000_records_usd"] == pytest.approx(1000 * (0.006 + 0.002) / 3, abs=1e-3)


def test_missing_judge_response_is_unmeasured_not_a_hold():
    rows = [_row("D1:a", "pos")]
    V = {"a/x": {"D1:a": _v(True)}, "b/y": {"D1:a": _v(False)}, "c/z": {}}
    outs = SCR.rule_outcomes(rows, ("a/x", "b/y", "c/z"), V, "judge")
    assert outs[0]["unmeasured"] and SCR.rule_metrics(outs)["n"] == 0


def test_empty_sweep_reports_nothing_measured(tmp_path):
    m = SCR.rule_metrics([])
    assert m["n"] == 0 and m["recall"]["p"] is None and wilson(0, 0) == (None, None)
    p = SC.build("screen", "screen-x", {"fingerprint": "f"}, 0, {}, {})
    assert p["verdict"] == NOTHING_MEASURED
    path = SC.write("screen", p, ddir=tmp_path)
    assert path.name.startswith("council_lab_screen.") and json.loads(path.read_text())["verdict"] == NOTHING_MEASURED


def _args(**kw):
    import argparse
    base = dict(spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=False,
                models="a/x,b/y,c/z", judges=None, bar_recall=0.97, bar_spec=0.95, pin_sample=10,
                report_also=None, sample=None, rules=None, rule_pair=None, rule="hold_on_disagreement")
    base.update(kw)
    return argparse.Namespace(**base)


def test_run_screen_offline_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(CACHE, "ROOT", tmp_path / "lab")
    monkeypatch.setattr(SC, "RECEIPT_DIR", tmp_path / "receipts")
    rows = [_row(f"D{i}:{j}", "pos" if j % 2 else "neg", split="dev" if i < 2 else "test")
            for i in range(4) for j in range(6)]
    for r in rows:
        for m in ("a/x", "b/y", "c/z"):
            key = CACHE.screen_key(m, SCR.PROMPT_VERSION, r["payload"])
            CACHE.ResponseCache(tmp_path / "lab", "screen").put(key, _v(r["cls"] == "pos", model=m))
    out = CLIMOD.run_screen(_args(), rows=rows)
    assert out["verdict"] == "MEASURED" and out["spend"]["mode"] == "offline"
    rec = out["test_scorecards"][0]
    assert rec["rank"] == "recommended" and rec["n"] == 12 and rec["recall"]["p"] == 1.0
    assert rec["rule"] == "hold_on_disagreement" and rec["third"] is None
    assert out["reference"]["fingerprint"] and Path(out["receipt_path"]).exists()
    assert out["rule_comparison"] == []                          # no --rules: nothing compared


def test_run_screen_rule_comparison_on_test(tmp_path, monkeypatch):
    monkeypatch.setattr(CACHE, "ROOT", tmp_path / "lab")
    monkeypatch.setattr(SC, "RECEIPT_DIR", tmp_path / "receipts")
    rows = [_row(f"D{i}:{j}", "pos" if j % 2 else "neg", split="dev" if i < 2 else "test",
                 tier="A" if j < 3 else "B") for i in range(4) for j in range(6)]
    for r in rows:
        for m in ("a/x", "b/y", "c/z"):
            key = CACHE.screen_key(m, SCR.PROMPT_VERSION, r["payload"])
            CACHE.ResponseCache(tmp_path / "lab", "screen").put(key, _v(r["cls"] == "pos", model=m))
    out = CLIMOD.run_screen(_args(rules="judge,either_keeps,any_of_three,disagreement_to_human",
                                  rule_pair=["a/x,b/y"]), rows=rows)
    got = {(t["rule"], t["third"]) for t in out["rule_comparison"]}
    assert got == {("judge", "c/z"), ("either_keeps", None), ("any_of_three", "c/z"),
                   ("hold_on_disagreement", None)}                 # the old name is an alias
    for t in out["rule_comparison"]:
        assert t["n"] == 12 and t["recall"]["p"] == 1.0 and set(t["by_tier"]) == {"A", "B"}
    from infrastructure.acquisition.process_governance.council_lab.report import print_report
    print_report(out)                                            # the printer reads the receipt's shape


def test_run_screen_with_no_rows_writes_a_nothing_measured_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(CACHE, "ROOT", tmp_path / "lab")
    monkeypatch.setattr(SC, "RECEIPT_DIR", tmp_path / "receipts")
    out = CLIMOD.run_screen(_args(), rows=[])
    assert out["verdict"] == NOTHING_MEASURED and out["test_scorecards"] == []


def test_spend_requires_a_cap():
    with pytest.raises(SystemExit, match="cap-usd"):
        CLIMOD._lab(_args(spend=True), "screen", "rid")


def test_extract_text_is_a_reserved_seam():
    with pytest.raises(SystemExit, match="not built"):
        CLIMOD.main(["extract-text"])


def test_bare_handoff_hash_still_runs_the_judge_replay(monkeypatch):
    from infrastructure.acquisition.process_governance.council_lab import judge_replay as JR
    seen = []
    monkeypatch.setattr(JR, "main", lambda argv=None: seen.append(argv))
    CLIMOD.main(["a2bc80c004ca-image", "--limit", "1"])
    assert seen == [["a2bc80c004ca-image", "--limit", "1"]]


def test_pin_spec_parsing():
    assert CLIMOD._parse_pins(["d/m=Sail Research"]) == {"d/m": {"order": ["Sail Research"], "allow_fallbacks": False}}
    assert CLIMOD._parse_pins(["d/m=A,B+"])["d/m"] == {"order": ["A", "B"], "allow_fallbacks": True}


def test_estimates_are_conservative():
    entry = {"pricing": {"prompt": "0.000001", "completion": "0.000002", "image": "0"}}
    est = CLI.estimate_cost(entry, 1000, 600)           # every attempt + the ceiling retry (#1188)
    assert est == pytest.approx((1 + OR.TRANSIENT_RETRIES) * (1000e-6 + 600 * 2e-6)
                                + 1000e-6 + OR.MAX_TOKENS_CEILING * 2e-6)
    import base64
    import struct
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1280, 9000) + b"\x08\x02\x00\x00\x00"
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    assert CLI.png_size(url) == (1280, 9000)
    assert CLI.estimate_prompt_tokens(url) == int(1280 * 9000 / 750) + 3000
    assert CLI.routing() == {} and CLI.routing(seed=3) == {"seed": 3}


# ------------------------------------------------------------------ extract-image scoring
def test_match_is_one_to_one_within_tolerance_and_prefers_the_named_school():
    truth = [{"school": "Lincoln Elementary", "start": "08:00", "end": "14:30"},
             {"school": "Adams Middle", "start": "08:00", "end": "14:30"}]
    ext = [{"school_name": "Adams Middle", "start_time": "08:10", "end_time": "14:40"},
           {"school_name": "Other", "start_time": "07:45", "end_time": "14:15"}]
    m = XI.match(truth, ext)
    assert m["per_truth"] == ["pair", "named"] and m["unmatched_extracted"] == 0
    assert XI.match(truth[:1], [{"start": "08:16", "end": "14:30"}])["per_truth"] == [None]   # 16 > 15
    assert XI.match(truth, ext[:1])["per_truth"].count(None) == 1 and XI.match([], ext)["unmatched_extracted"] == 2


def test_image_council_consults_the_judge_only_on_unresolved(monkeypatch):
    calls = {"c": {"ok": True, "content": "[]"}, "a": {"ok": True, "content": "[]"}}
    monkeypatch.setattr(XI.AGG, "consensus_school_facts", lambda rows, judge=None, context=None: ([], []))
    out = XI.council("c", "a", "j", calls, None, lambda: pytest.fail("no disagreement -> no judge"))
    assert out["measured"] and not out["judged"]
    vote = {"school": "x", "starts": {"c": "08:00"}, "ends": {"c": "15:00"}}
    monkeypatch.setattr(XI.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: ([], [] if judge else [vote]))
    assert XI.council("c", "a", "j", calls, None, lambda: {"refused": True}) == {"measured": False}
    out = XI.council("c", "a", "j", calls, {"band_grain": False}, lambda: {"ok": True, "content": "[]"})
    assert out["judged"] and out["unresolved"] == []
    assert XI.council("c", "a", "j", {"c": None, "a": calls["a"]}, None, lambda: None) == {"measured": False}


def test_image_council_skips_judge_for_degenerate_name_disagreement():
    calls = {model: {"ok": True, "content": json.dumps([{
        "school_name": "Schools", "grade_level": "elementary", "start_time": "08:00", "end_time": end,
    }])} for model, end in (("c", "15:00"), ("a", "14:00"))}
    out = XI.council("c", "a", "j", calls, None, lambda: pytest.fail("judge cannot resolve the name"))
    assert out["measured"] and not out["judged"]
    assert [u["reason"] for u in out["unresolved"]] == ["degenerate_school_name"]


def test_facts_by_record_drops_excluded_and_human_added():
    receipts = {"D1": {"bands": {"elementary": {"schools": [
        {"fact_id": i, "school": f"S{i}", "start_time": "08:00", "end_time": "14:00", "rec_key": "D1:a", **x}
        for i, x in ((1, {}), (2, {"excluded": True}), (3, {"human_added": True}), (9, {}))]}}}}
    sf = {i: {"rec_key": "D1:a", "source_file": "page.txt"} for i in (1, 2, 3)}       # 9: no fact row
    out = XI._facts_by_record(receipts, sf)
    assert [f["school"] for f in out["D1:a"]] == ["S1"]


# ------------------------------------------------------------------ judge replay: #332 + #1128
def test_332_rep_without_calls_yields_no_voter_rows():
    assert CL._voter_rows({"rec_key": "r", "file": "x"}) == {}
    assert CL._voter_rows({"calls": [{"model": "m"}, "junk", {"role": "voter"}]}) == {}


def test_1128_replay_passes_productions_consensus_context(tmp_path, monkeypatch):
    from infrastructure.acquisition.process_governance.council_lab import judge_replay as JR
    (tmp_path / "extraction_zz_0100270_20260703T000001Z.json").write_text(json.dumps(
        {"district": {"district_id": "0100270", "reps": [
            {"rec_key": "0100270:aa", "file": "page.txt", "kind": "text", "judged": True,
             "calls": [{"model": "v1", "role": "voter", "facts": []}, {"model": "v2", "role": "voter", "facts": []}]},
            {"rec_key": "0100270:bb", "file": "page.txt", "kind": "text"}]}}))   # #332: no calls
    monkeypatch.setattr(JR.paths, "ACQUISITION", tmp_path / "acq")      # _dump_partial must not touch real data
    monkeypatch.setattr(R7, "district_dirs", lambda ids: {"0100270": "dir"})
    monkeypatch.setattr(R7, "resolve_content", lambda *a: "text")
    monkeypatch.setattr(R7, "_call", lambda *a, **k: OR.CallResult(model="j", ok=True, content="[]", cost_usd=0.0))
    monkeypatch.setattr(R7, "consensus_context_for_district",
                        lambda did, labels: {"labels_by_rec": labels, "roster_by_band": {"high": ["Only HS"]},
                                             "roster_recs": {}})
    monkeypatch.setattr(JR.C6, "get", lambda cid: {"judge": "qwen/qwen3-235b-a22b-2507",
                                                   "prompts": {"default": "stage6.extract.v4"}})
    seen = []
    monkeypatch.setattr(JR.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: seen.append(context) or ([], []))
    lab = Lab(governor=Governor(1.0, tmp_path / "l.jsonl", "s", "r"), catalog={"qwen/qwen3-235b-a22b-2507": {}})
    out = JR.replay_judge("zz", root=tmp_path, council_id="low-cost-text",
                          judge_model="qwen/qwen3-235b-a22b-2507", lab=lab,
                          cache=CACHE.ResponseCache(tmp_path, "judge"),
                          labels={"0100270:aa": "district_hub_by_band"})
    assert out["aggregate"]["reps_replayed"] == 1
    assert seen and all(c is not None and c["roster_by_band"] == {"high": ["Only HS"]} for c in seen)
    assert seen[0]["band_grain"] is True                       # the label grain production would pass


def test_image_telemetry_is_receipt_serializable_with_mixed_error_kinds(tmp_path):
    """A refused call has no error_kind (None) beside real kinds; the receipt writer sorts keys, so the
    rollup must key on strings (a paid run once lost its receipt to exactly this)."""
    calls = [{"ok": True, "content": "[]", "cost": 0.001, "latency_ms": 5, "provider": "P"},
             {"ok": False, "error_kind": "transient", "cost": 0.0, "latency_ms": 3},
             {"refused": True, "ok": False}]
    tel = XI._telemetry(calls)
    assert tel["error_kinds"] == {"transient": 1, "refused(budget)": 1}
    SC.write("extract-image", SC.build("extract-image", "r", {"fingerprint": "f"}, 1, {"t": tel}, {}), ddir=tmp_path)


# ------------------------------------------------------------------ screen: alternative decision rules
@pytest.mark.parametrize("rule,v1,v2,third,final,called", [
    ("either_keeps", True, False, None, "keep", False),
    ("either_keeps", False, False, None, "reject", False),
    ("either_keeps", True, None, None, "hold", False),          # an unparseable voter holds
    ("any_of_three", True, False, None, "keep", False),
    ("any_of_three", False, False, True, "keep", True),         # third model only on a double no
    ("any_of_three", False, False, False, "reject", True),      # reject only on three no's
    ("any_of_three", False, False, None, "hold", True),
    ("any_of_three", None, True, None, "hold", False),
    ("disagreement_to_human", True, True, None, "keep", False),     # alias of hold_on_disagreement
    ("disagreement_to_human", True, False, None, "hold", False),
    ("disagreement_to_human", None, False, None, "hold", False),
    ("judge", True, False, False, "reject", True),
    ("judge", True, False, None, "hold", True),
])
def test_decision_rules(rule, v1, v2, third, final, called):
    asked = []
    d = SCR.decide_rule(rule, v1, v2, lambda: asked.append(1) or third)
    assert d["final"] == final and d["judge_called"] == called and bool(asked) == called


def test_rule_metrics_send_holds_and_human_to_review_and_count_residual_false_rejects():
    rows = [_row("D1:a", "pos", tier="A"), _row("D1:b", "pos", tier="B"), _row("D2:c", "neg"),
            _row("D2:d", "neg")]
    rows[1]["page_type"] = "target_other_shape"
    V = {"a/x": {"D1:a": _v(True), "D1:b": _v(False), "D2:c": _v(False), "D2:d": _v(True)},
         "b/y": {"D1:a": _v(False), "D1:b": _v(False), "D2:c": _v(False), "D2:d": _v(True)},
         "c/z": {"D1:b": _v(False, cost=0.01), "D2:c": _v(False, cost=0.01)}}
    m = SCR.rule_metrics(SCR.rule_outcomes(rows, ("a/x", "b/y", "c/z"), V, "any_of_three"))
    assert m["auto_kept"]["k"] == 2 and m["auto_rejected"]["k"] == 2 and m["to_review"]["k"] == 0
    assert m["false_rejects"] == 1 and m["false_keeps"] == 1
    assert m["recall"] == rate(1, 2) and m["specificity"] == rate(1, 2)
    assert m["residual_false_rejects"] == {"by_tier": {"B": 1}, "by_page_type": {"target_other_shape": 1}}
    assert m["cost_per_1000_records_usd"] == pytest.approx(1000 * (8 * 0.001 + 2 * 0.01) / 4, abs=1e-3)
    h = SCR.rule_metrics(SCR.rule_outcomes(rows, ("a/x", "b/y", "c/z"), V, "disagreement_to_human"))
    assert h["to_review"]["k"] == 1 and h["recall"] == rate(1, 2) and h["false_rejects"] == 1
    assert h["cost_per_1000_records_usd"] == pytest.approx(1000 * 8 * 0.001 / 4, abs=1e-3)   # no third call
