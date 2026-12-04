"""Council Lab image designs (the wider image-council test): loss diagnosis, precision, D1-D3 designs,
and the solo-reader mode. DB-free and network-free."""
import argparse
import json
import threading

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


def rec(*rows_):
    """A successful cached call record whose reply is `rows_`."""
    return {"ok": True, "content": json.dumps(list(rows_))}


# ------------------------------------------------------------------ step 0: why a council loses a fact
def test_diagnose_naming():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": [row("Abraham Lincoln Elementary", "08:00", "14:30")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], [], []) == {"a_naming": 1}


def test_diagnose_times_disagree():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": [row("Lincoln Elementary", "08:00", "15:30")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], [], []) == {"b_times_disagree": 1}


def test_diagnose_one_voter_silent_and_judge_silent():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": None}
    assert ID.diagnose_loss(T, rows, ["a", "b"], [], []) == {"c_voter_silent_judge_silent": 1}
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": [row("Other School", "07:00", "13:00")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, []) == {"c_voter_silent_judge_silent": 1}


def test_diagnose_judge_renamed_the_school():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": None}
    judge = [row("Lincoln Primary", "08:00", "14:30")]
    assert ID.diagnose_loss(T, rows, ["a", "b"], judge, []) == {"a_naming": 1}


def test_diagnose_row_gate():
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30", band=None)], "b": None}
    assert ID.diagnose_loss(T, rows, ["a", "b"], [], []) == {"d_row_gate": 1}


def test_diagnose_other_and_ignores_facts_no_voter_read_or_the_council_accepted():
    both = {"a": [row("Lincoln Elementary", "07:50", "14:20")], "b": [row("Lincoln Elementary", "08:10", "14:40")]}
    assert ID.diagnose_loss(T, both, ["a", "b"], [], []) == {"e_other": 1}       # each ±10, 20 apart
    nobody = {"a": [row("X", "09:00", "16:00")], "b": [row("Y", "09:00", "16:00")]}
    assert ID.diagnose_loss(T, nobody, ["a", "b"], [], []) == {}
    accepted = [{"school": "lincoln elementary", "start": "08:00", "end": "14:30"}]
    assert ID.diagnose_loss(T, both, ["a", "b"], [], accepted) == {}


def test_diagnose_another_schools_row_with_the_same_times_is_not_a_read(monkeypatch):
    """#1226: a voter's row is a read of a truth fact only through the one-to-one, named-first match —
    Adams' row (same bell times) is Adams' read, not Lincoln's."""
    truth = T + [{"school": "Adams Elementary", "band": "elementary", "start": "08:00", "end": "14:30"}]
    adams = [row("Adams Elementary", "08:00", "14:30")]
    accepted = [{"school": "adams elementary", "start": "08:00", "end": "14:30"}]
    assert ID.diagnose_loss(truth, {"a": adams, "b": adams}, ["a", "b"], None, accepted) == {}


def test_diagnose_reads_a_12_hour_end_as_production_does():
    """#1228: a raw '2:30' end is 14:30 after the consensus row normalisation, so voter a DID read it."""
    rows = {"a": [row("Lincoln Elementary", "08:00", "2:30")], "b": [row("Lincoln Elementary", "08:00", "15:30")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, []) == {"b_times_disagree": 1}
    gated = {"a": [row("Lincoln Elementary", "8:00", "2:30", band="k-8")], "b": None}
    assert ID.diagnose_loss(T, gated, ["a", "b"], None, []) == {"d_row_gate": 1}


def test_diagnose_judge_that_read_other_times_is_not_silent():
    """#1234: the judge named the school but read times beyond ±15 — its own reason."""
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": None}
    judge = [row("Lincoln Elementary", "09:00", "15:30")]
    assert ID.diagnose_loss(T, rows, ["a", "b"], judge, []) == {"f_judge_times_disagree": 1}


def test_diagnose_band_disagreement_is_not_a_naming_loss():
    """#1235: same name under a different band is a band disagreement."""
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")],
            "b": [row("Lincoln Elementary", "08:00", "14:30", band="middle")]}
    assert ID.diagnose_loss(T, rows, ["a", "b"], None, []) == {"g_band_disagree": 1}
    rows = {"a": [row("Lincoln Elementary", "08:00", "14:30")], "b": None}
    judge = [row("Lincoln Elementary", "08:00", "14:30", band="middle")]
    assert ID.diagnose_loss(T, rows, ["a", "b"], judge, []) == {"g_band_disagree": 1}


def test_diagnose_loss_takes_no_judge_model():
    """#1240: the judge's identity was never used."""
    import inspect
    assert "judge" not in inspect.signature(ID.diagnose_loss).parameters


# ------------------------------------------------------------------ precision
def test_precision_counts_correct_wrong_and_unjudgeable():
    truth = T + [{"school": "Adams Middle", "band": "middle", "start": "08:30", "end": "15:30"}]
    accepted = [{"school": "Lincoln Elementary", "start": "08:05", "end": "14:30"},     # correct
                {"school": "Adams Middle", "start": "07:00", "end": "13:00"},           # known school, wrong times
                {"school": "Unknown Academy", "start": "08:00", "end": "15:00"}]       # cannot be judged
    p = ID.precision(truth, accepted)
    assert (p["correct"], p["wrong"], p["unjudgeable"]) == (1, 1, 1)


def test_precision_pairs_named_first_like_recall():
    """#1227: Lincoln's times are also within ±15 of Adams' row; a times-only greedy pairing gave Adams'
    row to Lincoln and then called Lincoln's own row wrong. The recall match pairs both."""
    truth = [{"school": "Lincoln Elementary", "start": "08:00", "end": "14:30"},
             {"school": "Adams Elementary", "start": "08:10", "end": "14:40"}]
    accepted = [{"school": "Adams Elementary", "start": "08:10", "end": "14:40"},
                {"school": "Lincoln Elementary", "start": "07:50", "end": "14:20"}]
    p = ID.precision(truth, accepted)
    assert all(XI.match(truth, accepted)["per_truth"])
    assert (p["correct"], p["wrong"], p["unjudgeable"]) == (2, 0, 0)


def test_precision_judges_council_and_solo_names_in_one_identity_space():
    """#1233: a council fact carries the roster-resolved key, a solo fact the raw name; with the roster both
    resolve to the same school, so the same wrong fact is WRONG either way."""
    roster = {"elementary": [{"name": "Abraham Lincoln Elementary School", "school_id": "1"}]}
    truth = [{"school": "Abraham Lincoln Elementary School", "band": "elementary", "start": "08:00", "end": "14:30"}]
    council = [{"band": "elementary", "school": "abraham lincoln", "start": "10:00", "end": "16:30"}]
    solo = [{"band": "elementary", "school": "Lincoln Elementary", "start": "10:00", "end": "16:30"}]
    for acc in (council, solo):
        p = ID.precision(truth, acc, roster)
        assert (p["correct"], p["wrong"], p["unjudgeable"]) == (0, 1, 0), acc
    assert ID.precision(truth, solo)["unjudgeable"] == 1          # raw name space: the variant hides the error


# ------------------------------------------------------------------ designs
def test_design_d2_is_production_consensus_over_three_readers(monkeypatch):
    seen = []
    monkeypatch.setattr(ID.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: seen.append((sorted(rows), judge)) or ([], []))
    out = ID.run_design(("d2", ("a", "b", "c")), {"a": rec(), "b": rec(), "c": rec()}, None, lambda m: None)
    assert seen == [(["a", "b", "c"], None)] and out["measured"]


def test_design_d1_consults_the_judge_only_on_unresolved(monkeypatch):
    calls = []
    monkeypatch.setattr(XI.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: ([], [] if judge else [{"school": "x"}]))
    out = ID.run_design(("d1", ("a", "b", "j")), {"a": rec(), "b": rec()}, None,
                        lambda m: calls.append(m) or {"ok": True, "content": "[]"})
    assert calls == ["j"] and out["judged"] and out["measured"]


def test_design_d1_is_the_extract_image_council(monkeypatch):
    """#1239: ONE implementation of 'two voters, judge on unresolved' — d1 calls `XI.council`."""
    seen = []
    monkeypatch.setattr(XI, "council", lambda c, a, j, recs, ctx, gj: seen.append((c, a, j, sorted(recs), ctx))
                        or {"measured": True, "accepted": [], "unresolved": [], "judged": False, "judge_rec": None})
    ID.run_design(("d1", ("a", "b", "j")), {"a": rec(), "b": rec()}, {"band_grain": False}, lambda m: None)
    assert seen == [("a", "b", "j", ["a", "b"], {"band_grain": False})]


def test_design_d3_accepts_the_readers_normalised_rows():
    out = ID.run_design(("d3", ("a",)), {"a": rec(row("Lincoln Elementary", "8:00", "2:30"))}, None, lambda m: None)
    assert out["accepted"][0]["end"] == "14:30" and out["measured"]


def test_a_design_with_a_failed_reader_is_unmeasured():
    assert ID.run_design(("d2", ("a", "b", "c")), {"a": rec(), "b": None, "c": rec()}, None, lambda m: None) == \
        {"measured": False}
    assert ID.run_design(("d3", ("a",)), {"a": {"ok": False, "error": "500"}}, None, lambda m: None) == \
        {"measured": False}


def test_a_failed_judge_call_is_unmeasured_not_a_silent_judge(monkeypatch):
    """#1229's class on the judge: an ok=False judge record is not cached, so an offline replay cannot
    reproduce 'judge said nothing' — the paid run must not score it either."""
    monkeypatch.setattr(XI.AGG, "consensus_school_facts",
                        lambda rows, judge=None, context=None: ([], [{"school": "x"}]))
    assert XI.council("a", "b", "j", {"a": rec(), "b": rec()}, None, lambda: {"ok": False, "error": "500"}) == \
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
    monkeypatch.setattr(ID, "call_verify", lambda lab, cache, m, rows, content, entry, pin=None: {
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


def test_d4b_a_correction_of_one_time_keeps_the_readers_other_time():
    """#1236: a null start or end in a correction means 'unchanged', not 'drop the row'."""
    rows = [{"band": "middle", "school": "B", "start": "08:30", "end": "15:30"}]
    reply = '{"rows": [{"id": 0, "verdict": "correct", "start_time": null, "end_time": "15:45"}]}'
    out = ID.apply_verdicts(rows, reply, accept_corrections=True)
    assert [(r["start"], r["end"]) for r in out["accepted"]] == [("08:30", "15:45")]


def test_d4_verdicts_with_string_ids_or_a_bare_list_are_read():
    """#1237: '"id": "0"' and a top-level list are the same verdicts."""
    rows = [{"band": "elementary", "school": "A", "start": "08:00", "end": "14:30"}]
    for reply in ('{"rows": [{"id": "0", "verdict": "confirm"}]}', '[{"id": 0, "verdict": "confirm"}]',
                  '[{"id": "0", "verdict": "confirm"}]'):
        out = ID.apply_verdicts(rows, reply, accept_corrections=False)
        assert [r["school"] for r in out["accepted"]] == ["A"] and out["counts"]["confirm"] == 1, reply


# ------------------------------------------------------------------ run_image_designs: the CLI path
def _offline_env(monkeypatch, tmp_path, call_extract=None):
    from infrastructure.acquisition.process_governance.council_lab import cache as CACHE
    from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
    monkeypatch.setattr(CACHE, "ROOT", tmp_path / "lab")
    monkeypatch.setattr(SC, "RECEIPT_DIR", tmp_path / "r")
    monkeypatch.setattr(CLIMOD.R7, "resolve_content", lambda d, rk, f, k: f"data:image/png;base64,{rk}")
    monkeypatch.setattr(CLIMOD, "_live_labels", lambda: {})
    monkeypatch.setattr(CLIMOD.R7, "consensus_context_for_district", lambda d, l: None)
    if call_extract is not None:
        monkeypatch.setattr(XI, "call_extract", call_extract)
    return CLIMOD


def _designs_args(**kw):
    base = dict(spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=True, design=[],
                diagnose=None, split="all", limit=None)
    return argparse.Namespace(**{**base, **kw})


def _units(n):
    return [{"rec_key": f"D{i}:r{i}", "district_id": f"D{i}", "ddir": "d", "file": "page.png", "truth": T}
            for i in range(n)]


def _lincoln(*a, **k):
    return rec(row("Lincoln Elementary", "08:00", "14:30")) | {"cost": 0.001, "latency_ms": 1}


def test_d4_failed_verifier_call_is_unmeasured_not_zero(monkeypatch, tmp_path):
    """#1229: an ok=False verifier reply is not cached; scoring it as 'confirmed nothing' makes the paid
    table one an offline replay cannot reproduce."""
    CLIMOD = _offline_env(monkeypatch, tmp_path, _lincoln)
    monkeypatch.setattr(ID, "call_verify", lambda *a, **k: {"ok": False, "error": "502", "cost": 0.0})
    out = CLIMOD.run_image_designs(_designs_args(design=["d4:google/a,openai/b"]), units=_units(1))
    for t in out["designs"]:
        assert (t["n_records"], t["n_unmeasured"]) == (0, 1), t["design"]


def test_unreadable_records_are_listed_and_counted_unmeasured(monkeypatch, tmp_path):
    """#1230: a record whose image cannot be read is reported, not silently dropped."""
    CLIMOD = _offline_env(monkeypatch, tmp_path, _lincoln)

    def resolve(d, rk, f, k):
        if rk == "D1:r1":
            raise OSError("gone")
        return "data:image/png;base64,AAAA"
    monkeypatch.setattr(CLIMOD.R7, "resolve_content", resolve)
    out = CLIMOD.run_image_designs(_designs_args(design=["d3:google/a"]), units=_units(2))
    assert out["unreadable"] == ["D1:r1"]
    assert (out["designs"][0]["n_records"], out["designs"][0]["n_unmeasured"]) == (1, 1)


def test_image_designs_honours_pin(monkeypatch, tmp_path):
    """#1231: --pin reaches the read (and the verifier); a pin naming no design model is refused."""
    seen = {}
    CLIMOD = _offline_env(monkeypatch, tmp_path,
                          lambda lab, cache, m, content, entry, pid, pin=None: (seen.setdefault(m, pin), _lincoln())[1])
    vseen = {}
    monkeypatch.setattr(ID, "call_verify", lambda lab, cache, m, rows, content, entry, pin=None:
                        (vseen.setdefault(m, pin), {"ok": True, "content": '{"rows": []}', "cost": 0})[1])
    out = CLIMOD.run_image_designs(_designs_args(design=["d4:google/a,openai/b"],
                                                 pin=["google/a=ProvA", "openai/b=ProvB+"]), units=_units(1))
    assert seen["google/a"] == {"order": ["ProvA"], "allow_fallbacks": False}
    assert vseen["openai/b"] == {"order": ["ProvB"], "allow_fallbacks": True}
    assert out["pins"] == {"google/a": {"order": ["ProvA"], "allow_fallbacks": False},
                           "openai/b": {"order": ["ProvB"], "allow_fallbacks": True}}
    with pytest.raises(SystemExit, match="pin"):
        CLIMOD.run_image_designs(_designs_args(design=["d3:google/a"], pin=["qwen/z=P"]), units=_units(1))


def test_image_designs_and_extract_image_share_one_cache(monkeypatch, tmp_path):
    """#1232: the same request is looked up in the same places (lab cache + the stage5-sieve prior)."""
    caches = []
    CLIMOD = _offline_env(monkeypatch, tmp_path, lambda lab, cache, m, *a, **k: caches.append(cache) or _lincoln())
    CLIMOD.run_image_designs(_designs_args(design=["d3:google/a"]), units=_units(1))
    CLIMOD.run_extract_image(argparse.Namespace(
        spend=False, cap_usd=None, scope=None, workers=1, pin=None, no_receipt=True, candidates="google/a",
        anchor=None, judge=None, split="all", limit=None, no_context=True, solo=True), units=_units(1))
    a, b = caches[0], caches[-1]
    assert a.dir == b.dir and [str(d) for d, _ in a.priors] == [str(d) for d, _ in b.priors]
    assert any("stage5-sieve" in str(d) for d, _ in a.priors)


def test_both_tasks_select_the_same_pool(monkeypatch, tmp_path):
    """#1239: one pool-selection helper (split, seeded shuffle, limit)."""
    from infrastructure.acquisition.process_governance.council_lab import cli as CLIMOD
    units = [{"rec_key": f"D{i}:r", "district_id": f"D{i}"} for i in range(40)]
    a = CLIMOD._pool([dict(u) for u in units], "test", 7)
    b = CLIMOD._pool([dict(u) for u in units], "test", 7)
    assert [u["rec_key"] for u in a] == [u["rec_key"] for u in b] and len(a) == 7
    assert {u["split"] for u in a} == {"test"}


def _disagreeing_reads(barrier):
    def call(lab, cache, m, content, *a, **k):
        if m == "qwen/j":                               # the judge: both records' judges must overlap
            barrier.wait(timeout=5)
            return _lincoln()
        return rec(row("Lincoln Elementary", "08:00", "14:30" if m == "google/a" else "16:00")) | {"cost": 0}
    return call


def test_image_designs_judges_run_in_parallel(monkeypatch, tmp_path):
    """#1238: no run-wide lock around the paid judge call — two records' judges can be in flight at once."""
    CLIMOD = _offline_env(monkeypatch, tmp_path, _disagreeing_reads(threading.Barrier(2)))
    out = CLIMOD.run_image_designs(_designs_args(design=["d1:google/a,openai/b,qwen/j"], workers=2),
                                   units=_units(2))
    assert out["designs"][0]["judge_rate"]["k"] == 2


def test_extract_image_judges_run_in_parallel(monkeypatch, tmp_path):
    CLIMOD = _offline_env(monkeypatch, tmp_path, _disagreeing_reads(threading.Barrier(2)))
    out = CLIMOD.run_extract_image(argparse.Namespace(
        spend=False, cap_usd=None, scope=None, workers=2, pin=None, no_receipt=True, candidates="google/a",
        anchor="openai/b", judge="qwen/j", split="all", limit=None, no_context=True, solo=False), units=_units(2))
    assert out["arms"]["google/a"]["council"]["judge_rate"]["k"] == 2
