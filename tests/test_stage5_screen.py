"""P2b (#1134): the Stage-5 screening council runner in SHADOW mode.

DB-free tests drive the real runner (`process_governance/stage5_screen.py`) through the production paid
client (`openrouter.call`) with the OpenAI SDK faked the way the Stage-7 tests fake it (`openai_fakes`:
streamed chunks, and the REAL SDK's error types for failures); the DB seams are replaced by an in-memory
store. The govdb tests at the end use connection-scoped TEMP tables only — nothing is written to a live
governance table, not even inside a rolled-back transaction.
"""
import contextlib
import copy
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
from infrastructure.acquisition.stage5_filter.models import ScreenVerdict
from infrastructure.acquisition.stage7_extract import openrouter as OR

REPO = Path(__file__).resolve().parents[1]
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
    """The runner with its DB seams in memory: `store` holds the persisted verdict rows, `texts` the
    on-disk text each record's best_send resolves to, `recs` each district's canonical records."""
    store, texts = {}, {}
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
    return {"store": store, "texts": texts, "recs": recs, "run": run, "tmp": tmp_path}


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


def test_the_runner_puts_the_measured_request_on_the_wire(monkeypatch, tmp_path):
    """Behaviour, not only identity: through the REAL SDK, what the runner sends for each configured voter
    (its pin included) is exactly the lab's `request_json` — the definition tests/test_council_lab_review.py
    pins byte-equal to the 2026-12-01 bake-off request — plus `stream`; and the lab's gated call sends the
    same bytes."""
    from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
    from infrastructure.acquisition.process_governance.council_lab.governor import Governor
    ok = F.sse(F.chunk('{"contains_bell_schedule": true}', finish_reason="stop",
                       usage={"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0}), "[DONE]")
    payload = "URL: http://x\n\nSchool hours 8:00 to 3:10"
    cfg = S5S.load_config()
    for model in cfg["voters"]:
        pin = cfg["pins"].get(model)
        OR._client.cache_clear()
        sent = F.patch_real_stream(monkeypatch, OR, [ok])
        assert S5S.call_voter(model, payload, ENTRY, pin).ok
        lab = Lab(governor=Governor(1.0, tmp_path / "l.jsonl", "t", "r"), catalog={model: ENTRY})
        SCR.call_screen(lab, CACHE.ResponseCache(tmp_path / model.replace("/", "_"), "s"), model, payload, ENTRY, pin)
        assert len(sent) == 2 and sent[0] == sent[1] == {**SCR.request_json(model, payload, ENTRY, pin), "stream": True}
    assert sent[0]["provider"] == {"require_parameters": True}                     # gemini: no pin
    OR._client.cache_clear()
    sent = F.patch_real_stream(monkeypatch, OR, [ok])
    S5S.call_voter(DSK, payload, ENTRY, cfg["pins"][DSK])
    assert sent[0]["provider"] == {"order": ["Sail Research"], "allow_fallbacks": False, "require_parameters": True}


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
    (transient_failure(), ans(True), "hold", "voter_error"),
    (ans(False), [F.sdk_error(status=400, message="This endpoint's maximum context length is 1 tokens")],
     "hold", "voter_error"),
])
def test_each_verdict_and_hold_cause(env, monkeypatch, a, b, final, cause):
    batches = (a if isinstance(a[0], Exception) else [a]) + (b if isinstance(b[0], Exception) else [b])
    serve(monkeypatch, batches)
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
def test_shadow_release_never_reads_screen_verdicts():
    """P2b changes no dispatch decision: release and the gate@6 candidate SQL do not mention the table,
    and release_core still refuses a screen verdict (wiring it is P3)."""
    for f in ("infrastructure/acquisition/stage5_filter/release.py",
              "infrastructure/acquisition/process_governance/server.py",
              "infrastructure/acquisition/process_governance/stage6_dispatch.py",
              "infrastructure/acquisition/common/gate_mode.py"):
        assert "screen_verdict" not in (REPO / f).read_text(), f
    with pytest.raises(NotImplementedError):
        REL.release_core(None, False, "A", None, True, "keep")


def test_the_runner_never_writes_label():
    src = (REPO / "infrastructure/acquisition/process_governance/stage5_screen.py").read_text().lower()
    for verb in ("insert into label", "update label", "delete from label", "from label"):
        assert verb not in src


def test_every_defaulted_column_has_a_server_default():
    for col in ScreenVerdict.__table__.columns:
        if col.default is not None:
            assert col.server_default is not None, col.name
    t = ScreenVerdict.__table__
    assert [c.name for c in t.primary_key.columns] == ["rec_key", "screen_config_id", "prompt_version", "send_hash"]


def test_the_run_receipt_names_composition_caps_and_counts(env, monkeypatch):
    serve(monkeypatch, [ans(True)] * 8)
    out = env["run"]()
    (rp,) = (env["tmp"] / "receipts").glob("stage5_screen.*.py-*.json")
    r = json.loads(rp.read_text())
    assert r["mode"] == "shadow" and r["voters"] == [DSK, GEM] and r["pins"][DSK]["order"] == ["Sail Research"]
    assert r["caps"] == {"screen_per_district_usd": 0.25, "screen_per_run_usd": 5.0}
    assert r["provenance"]["lab_run_id"] and r["catalog_check"] == "checked"
    assert r["districts"]["D1"]["screened"] == 3 and r["run_id"] == out["run_id"]


# ------------------------------------------------------------------ govdb: TEMP tables only
def _temp_screen_verdict(sess):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable
    ddl = str(CreateTable(ScreenVerdict.__table__).compile(dialect=postgresql.dialect()))
    sess.execute(text(ddl.replace("CREATE TABLE", "CREATE TEMP TABLE", 1)))


def _row(rk="T:x", final="keep", cause=None, sh="h1"):
    return {"rec_key": rk, "screen_config_id": "screen-v1@deadbeef", "prompt_version": S5.PROMPT_VERSION,
            "send_hash": sh, "district_id": rk.split(":")[0], "run_id": "r", "final": final, "hold_cause": cause,
            "voter_a": DSK, "voter_a_answer": True, "voter_a_provider": "Sail Research", "voter_a_generation_id": "g1",
            "voter_b": GEM, "voter_b_answer": final == "keep", "voter_b_provider": "Google", "voter_b_generation_id": "g2",
            "send_file": "page.txt", "payload_chars": 10, "cost_usd": 0.0002, "calls_json": "[]", "created_at": "t"}


@pytest.mark.govdb
@pytest.mark.integration
def test_inserting_a_verdict_leaves_label_unchanged(gov_session):
    """Acceptance property 4, against the REAL `label` table (read only) — the verdict lands in a TEMP
    screen_verdict on the same connection."""
    _temp_screen_verdict(gov_session)
    before = gov_session.execute(text("SELECT COUNT(*), md5(string_agg(rec_key || coalesce(primary_label, '') "
                                      "|| coalesce(status, ''), ',' ORDER BY rec_key)) FROM label")).one()
    S5S.persist_verdict(gov_session, _row())
    S5S.persist_verdict(gov_session, _row())                         # same key: left as it is
    S5S.persist_verdict(gov_session, _row(final="hold", cause="disagreement", sh="h2"))
    after = gov_session.execute(text("SELECT COUNT(*), md5(string_agg(rec_key || coalesce(primary_label, '') "
                                     "|| coalesce(status, ''), ',' ORDER BY rec_key)) FROM label")).one()
    assert tuple(before) == tuple(after)
    assert gov_session.execute(text("SELECT COUNT(*) FROM pg_temp.screen_verdict")).scalar() == 2
    assert S5S.existing_verdicts(gov_session, ["T:x"], {"screen_config_id": "screen-v1@deadbeef",
                                                        "prompt_version": S5.PROMPT_VERSION}) == {("T:x", "h1"), ("T:x", "h2")}
    gov_session.rollback()


@pytest.mark.govdb
@pytest.mark.integration
def test_the_table_constraints_hold(gov_session):
    from sqlalchemy.exc import IntegrityError
    _temp_screen_verdict(gov_session)
    gov_session.execute(text("SAVEPOINT a"))
    with pytest.raises(IntegrityError):
        S5S.persist_verdict(gov_session, _row(final="hold", cause=None))
    gov_session.execute(text("ROLLBACK TO SAVEPOINT a"))
    with pytest.raises(IntegrityError):
        S5S.persist_verdict(gov_session, _row(final="maybe", sh="h3"))
    gov_session.rollback()


@pytest.mark.govdb
@pytest.mark.integration
def test_dispatch_outputs_are_identical_with_and_without_verdicts(gov_session, monkeypatch):
    """The SHADOW guarantee on live data, read-only: `server.handoff_candidates` and `release.decide` over
    every canonical record give byte-identical output before and after a TEMP screen_verdict holding a
    reject for every would-be send and a keep for every other record."""
    from infrastructure.acquisition.process_governance import server as SRV

    @contextlib.contextmanager
    def _scope():
        yield gov_session
    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)
    dids = [r[0] for r in gov_session.execute(text("SELECT district_id FROM district ORDER BY district_id"))]
    if not dids:
        pytest.skip("no districts in the governance DB")

    def snapshot():
        cands = json.dumps(SRV.handoff_candidates(), sort_keys=True, default=str)
        recs = REL.load_districts_records(gov_session, dids)
        dec = json.dumps({d: [REL.decide(r) for r in rs] for d, rs in recs.items()}, sort_keys=True, default=str)
        return cands, dec, recs

    c0, d0, recs = snapshot()
    _temp_screen_verdict(gov_session)
    n = 0
    for did, rs in recs.items():
        for r in rs:
            final = "reject" if REL.decide(r)["decision"] == "send" else "keep"
            S5S.persist_verdict(gov_session, {**_row(r["rec_key"], final), "district_id": did})
            n += 1
    assert n > 0
    c1, d1, _ = snapshot()
    gov_session.rollback()
    assert c0 == c1 and d0 == d1
