"""Council Lab image designs (the wider image-council test): loss diagnosis, precision, D1-D3 designs,
and the solo-reader mode. DB-free and network-free."""
import argparse

import pytest

from infrastructure.acquisition.process_governance.council_lab import client as CLI
from infrastructure.acquisition.process_governance.council_lab import extract_image as XI
from infrastructure.acquisition.process_governance.council_lab import image_designs as ID
from infrastructure.acquisition.process_governance.council_lab import scorecard as SC

T = [{"school": "Lincoln Elementary", "band": "elementary", "start": "08:00", "end": "14:30"}]


def row(name, s, e, band="elementary"):
    return {"school_name": name, "grade_level": band, "start_time": s, "end_time": e}


@pytest.fixture(autouse=True)
def _no_network_catalog(monkeypatch):
    monkeypatch.setattr(CLI, "fetch_catalog", lambda: {})


# ------------------------------------------------------------------ step 0: why a council loses a fact
def test_diagnose_naming():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": [row("Abraham Lincoln Elementary", "08:00", "14:30")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, [], []) == {"a_naming": 1}


def test_diagnose_times_disagree():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": [row("Lincoln Elementary", "08:00", "15:30")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, [], []) == {"b_times_disagree": 1}


def test_diagnose_one_voter_silent_and_judge_silent():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": None}
    assert ID.diagnose_loss(T, rows, ["a", "b"], "j", [], []) == {"c_voter_silent_judge_silent": 1}
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": [row("Other School", "07:00", "13:00")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, None, []) == {"c_voter_silent_judge_silent": 1}


def test_diagnose_judge_renamed_the_school():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": None}
    judge = [row("Lincoln Primary", "08:00", "14:30")]
    assert ID.diagnose_loss(T, rows, ["a", "b"], "j", judge, []) == {"a_naming": 1}


def test_diagnose_row_gate():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30", band=None)], "b": None}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, [], []) == {"d_row_gate": 1}


def test_diagnose_other_and_ignores_facts_no_voter_read_or_the_council_accepted():
    both = {"a": [row("Lincoln Elementary", "07:50", "14:20")], "b": [row("Lincoln Elementary", "08:10", "14:40")]}
    assert ID.diagnose_loss(T, both, ["a", "b"], None, [], []) == {"e_other": 1}       # each ±10, 20 apart
    nobody = {"a": [row("X", "09:00", "16:00")], "b": [row("Y", "09:00", "16:00")]}
    assert ID.diagnose_loss(T, nobody, ["a", "b"], None, [], []) == {}
    accepted = [{"school": "lincoln elementary", "start": "08:00", "end": "14:30"}]
    assert ID.diagnose_loss(T, both, ["a", "b"], None, [], accepted) == {}


# ------------------------------------------------------------------ precision
def test_precision_counts_correct_wrong_and_unjudgeable():
    truth = T + [{"school": "Adams Middle", "band": "middle", "start": "08:30", "end": "15:30"}]
    accepted = [{"school": "Lincoln Elementary", "start": "08:05", "end": "14:30"},     # correct
                {"school": "Adams Middle", "start": "07:00", "end": "13:00"},           # known school, wrong times
                {"school": "Unknown Academy", "start": "08:00", "end": "15:00"}]       # cannot be judged
    p = ID.precision(truth, accepted)
    assert (p["correct"], p["wrong"], p["unjudgeable"]) == (1, 1, 1)


# ------------------------------------------------------------------ designs
def test_design_d2_is_production_consensus_over_three_readers(monkeypatch):
    seen = []
    monkeypatch.setattr(ID.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: seen.append((sorted(rows), judge)) or ([], []))
    out = ID.run_design(("d2", ("a", "b", "c")), {"a": [], "b": [], "c": []}, None, lambda m: None)
    assert seen == [(["a", "b", "c"], None)] and out["measured"]


def test_design_d1_consults_the_judge_only_on_unresolved(monkeypatch):
    calls = []
    monkeypatch.setattr(ID.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: ([], [] if judge else [{"school": "x"}]))
    out = ID.run_design(("d1", ("a", "b", "j")), {"a": [], "b": []}, None,
                        lambda m: calls.append(m) or {"ok": True, "content": "[]"})
    assert calls == ["j"] and out["judged"] and out["measured"]


def test_design_d3_accepts_the_readers_normalised_rows():
    out = ID.run_design(("d3", ("a",)), {"a": [row("Lincoln Elementary", "8:00", "2:30")]}, None, lambda m: None)
    assert out["accepted"][0]["end"] == "14:30" and out["measured"]


def test_a_design_with_a_failed_reader_is_unmeasured():
    assert ID.run_design(("d2", ("a", "b", "c")), {"a": [], "b": None, "c": []}, None, lambda m: None) == \
        {"measured": False}


def test_parse_design_specs_apply_the_family_rule():
    assert ID.parse_designs(["d1:google/a,openai/b,qwen/c", "d2:google/a,openai/b,qwen/c", "d3:google/a"]) == [
        ("d1", ("google/a", "openai/b", "qwen/c")), ("d2", ("google/a", "openai/b", "qwen/c")), ("d3", ("google/a",))]
    with pytest.raises(SystemExit, match="famil"):
        ID.parse_designs(["d1:google/a,google/b,qwen/c"])
    with pytest.raises(SystemExit, match="famil"):
        ID.parse_designs(["d2:google/a,openai/b,google/c"])
    with pytest.raises(SystemExit, match="design"):
        ID.parse_designs(["d9:google/a"])


def test_image_designs_receipt_has_a_literal_basename(tmp_path):
    p = SC.write("image-designs", SC.build("image-designs", "r", {"fingerprint": "f"}, 0, {}, {}), ddir=tmp_path)
    assert p.name.startswith("council_lab_image_designs.")


# ------------------------------------------------------------------ the solo-reader mode of extract-image
def test_solo_mode_reads_candidates_only_and_skips_the_family_rule(monkeypatch, tmp_path):
    from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
    from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
    monkeypatch.setattr(CACHE, "ROOT", tmp_path / "lab")
    monkeypatch.setattr(SC, "RECEIPT_DIR", tmp_path / "r")
    monkeypatch.setattr(CLIMOD.R7, "resolve_content", lambda *a: "data:image/png;base64,AAAA")
    monkeypatch.setattr(CLIMOD, "_live_labels", lambda: {})
    monkeypatch.setattr(CLIMOD.R7, "consensus_context_for_district", lambda d, l: None)
    asked = []
    monkeypatch.setattr(XI, "call_extract", lambda lab, cache, m, *a, **k: asked.append(m) or
                        {"ok": True, "content": '[{"school_name": "Lincoln Elementary", "grade_level": "elementary",'
                                                ' "start_time": "08:00", "end_time": "14:30"}]', "cost": 0.001,
                         "latency_ms": 5})
    units = [{"rec_key": "D1:a", "district_id": "D1", "ddir": "d", "file": "page.png", "truth": T}]
    args = argparse.Namespace(spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=True,
                              candidates="google/x,google/y", anchor="mistralai/mistral-large-2512", judge=None,
                              split="all", limit=None, no_context=True, solo=True)
    out = CLIMOD.run_extract_image(args, units=units)
    assert sorted(asked) == ["google/x", "google/y"]                       # same family is fine solo
    assert out["arms"]["google/x"]["solo_fact_recall"]["p"] == 1.0 and "council" not in out["arms"]["google/x"]
    assert out["verdict"] == "MEASURED"


def test_every_subparser_task_is_routed_as_a_task_not_to_the_judge_replay(monkeypatch):
    from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
    from infrastructure.acquisition.process_governance.council_lab import judge_replay as JR
    sub = next(a for a in CLIMOD.build_parser()._actions if a.dest == "task")
    assert set(sub.choices) <= set(CLIMOD.TASKS)
    monkeypatch.setattr(JR, "main", lambda a=None: pytest.fail("rerouted to judge-replay"))
    monkeypatch.setattr(CLIMOD, "run_image_designs", lambda a: {"task": "x"})
    monkeypatch.setattr("infrastructure.acquisition.process_governance.council_lab.report.print_report", lambda o: None)
    CLIMOD.main(["image-designs", "--design", "d3:google/a"])


def test_run_image_designs_end_to_end_offline(monkeypatch, tmp_path):
    from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
    from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
    monkeypatch.setattr(CACHE, "ROOT", tmp_path / "lab")
    monkeypatch.setattr(SC, "RECEIPT_DIR", tmp_path / "r")
    monkeypatch.setattr(CLIMOD.R7, "resolve_content", lambda *a: "data:image/png;base64,AAAA")
    monkeypatch.setattr(CLIMOD, "_live_labels", lambda: {})
    monkeypatch.setattr(CLIMOD.R7, "consensus_context_for_district", lambda d, l: None)
    reads = {"google/a": ("Lincoln Elementary", "08:00", "14:30"), "openai/b": ("Abraham Lincoln", "08:00", "14:30"),
             "qwen/c": ("Lincoln Elementary", "08:05", "14:35"), "meta-llama/j": ("Lincoln Elementary", "08:00", "14:30")}
    monkeypatch.setattr(XI, "call_extract", lambda lab, cache, m, *a, **k: {
        "ok": True, "cost": 0.001, "latency_ms": 10,
        "content": '[{"school_name": "%s", "grade_level": "elementary", "start_time": "%s", "end_time": "%s"}]'
                   % reads[m]})
    units = [{"rec_key": "D1:a", "district_id": "D1", "ddir": "d", "file": "page.png", "truth": T}]
    args = argparse.Namespace(spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=False,
                              design=["d2:google/a,openai/b,qwen/c", "d3:openai/b", "d4:google/a,openai/b"],
                              diagnose=["google/a,openai/b,meta-llama/j"], split="all", limit=None)
    monkeypatch.setattr(ID, "call_verify", lambda lab, cache, m, rows, content, entry: {
        "ok": True, "cost": 0.002, "latency_ms": 5, "content": '{"rows": [{"id": 0, "verdict": "confirm"}]}'})
    out = CLIMOD.run_image_designs(args, units=units)
    rows = {(t["design"], tuple(t["models"])): t for t in out["designs"]}
    d4a = rows[("d4a", ("google/a", "openai/b"))]
    assert d4a["fact_recall"]["p"] == 1.0 and d4a["verifier_verdicts"]["confirm"] == 1
    assert rows[("d4b", ("google/a", "openai/b"))]["cost_per_1000_records_usd"] == pytest.approx(3.0)
    assert out["verify_prompt"] == ID.VERIFY_PROMPT
    assert rows[("d2", ("google/a", "openai/b", "qwen/c"))]["fact_recall"]["p"] == 1.0
    assert rows[("d3", ("openai/b",))]["fact_recall"]["p"] == 1.0
    d1 = rows[("d1", ("google/a", "openai/b", "meta-llama/j"))]
    assert d1["n_records"] == 1 and "loss_diagnosis" in d1 and out["receipt_path"]
    from infrastructure.acquisition.process_governance.council_lab.report import print_report
    print_report(out)



# ------------------------------------------------------------------ d4: reader + different-family verifier
def test_d4_request_carries_the_minimal_prompt_the_rows_and_the_image():
    rows = [{"band": "elementary", "school": "Lincoln", "start": "08:00", "end": "14:30"}]
    body = ID.verify_request("openai/v", rows, "data:image/png;base64,AAAA")
    assert body["messages"][0]["content"] == ID.VERIFY_PROMPT
    parts = body["messages"][1]["content"]
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,AAAA"
    assert '"id": 0' in parts[0]["text"] and '"school": "Lincoln"' in parts[0]["text"]


def test_d4_applies_confirm_correct_and_not_visible():
    rows = [{"band": "elementary", "school": "A", "start": "08:00", "end": "14:30"},
            {"band": "middle", "school": "B", "start": "08:30", "end": "15:30"},
            {"band": "high", "school": "C", "start": "07:30", "end": "14:00"}]
    reply = ('{"rows": [{"id": 0, "verdict": "confirm"}, {"id": 1, "verdict": "correct", "start_time": "08:45",'
             ' "end_time": "15:45"}, {"id": 2, "verdict": "not_visible"}]}')
    strict = ID.apply_verdicts(rows, reply, accept_corrections=False)
    loose = ID.apply_verdicts(rows, reply, accept_corrections=True)
    assert [r["school"] for r in strict["accepted"]] == ["A"] and strict["counts"] == {
        "confirm": 1, "correct": 1, "not_visible": 1, "no_verdict": 0}
    assert [(r["school"], r["start"]) for r in loose["accepted"]] == [("A", "08:00"), ("B", "08:45")]


def test_d4_unparseable_reply_accepts_nothing():
    rows = [{"band": "elementary", "school": "A", "start": "08:00", "end": "14:30"}]
    out = ID.apply_verdicts(rows, "not json", accept_corrections=True)
    assert out["accepted"] == [] and out["counts"]["no_verdict"] == 1


def test_d4_design_spec_and_family_rule():
    assert ID.parse_designs(["d4:google/a,openai/b"]) == [("d4", ("google/a", "openai/b"))]
    with pytest.raises(SystemExit, match="famil"):
        ID.parse_designs(["d4:google/a,google/b"])
