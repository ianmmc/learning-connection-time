"""#1431: synthetic names only; the sweep never opens a connection here."""
import json
import runpy
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from infrastructure.acquisition.common import school_sampling as SS
from infrastructure.acquisition.common.school_match import resolve_school_identity
from infrastructure.acquisition.stage8_aggregate import aggregate as AGG
from infrastructure.acquisition.stage8_aggregate import closing_argument as CA
from tests.test_closing_argument import _fact, _roster


ROSTER = {"elementary": [{"school_id": "S1", "name": "Founders Memorial School"}]}


def folded_band(names, schools, **kwargs):
    roster = _roster("middle", schools)
    records = SS.roster_recs_of(roster)
    rows = [_fact("middle", name, 420, ext=i) for i, name in enumerate(names, 1)]
    base, _ = AGG.merge_fact_runs(rows)
    ids = {info["school_id"] for f in base
           if (info := resolve_school_identity(f["school"], "middle", records)[1])
           and info.get("school_id")}
    accepted, pending = AGG.merge_fact_runs(rows, roster_recs=records)
    out = CA.build_closing_argument("ZZ1431", merged_accepted=accepted, merged_unresolved=pending,
                                    nces_total=len(schools), nces_by_level={}, schools_by_band={},
                                    band_rosters=roster, **kwargs)
    return ids, out["bands"]["middle"]


@pytest.mark.parametrize("school,exact,alias", [
    ("Vernon Middle School", "vernon", "vms"),
    ("Old Sturbridge Charter Public School", "old sturbridge charter public", "old sturbridge"),
])
@pytest.mark.parametrize("alias_first", [True, False])
def test_fold_keeps_one_sample_in_either_order(school, exact, alias, alias_first):
    names = [alias, exact] if alias_first else [exact, alias]
    ids, band = folded_band(names, [school])
    assert ids == {"0"}
    assert [s["school"] for s in band["schools"]] == names[:1]
    assert band["sampling"]["n_sampled"] == 1
    assert band["sampling"]["plurality_share"] == 1
    assert band["satisfied"]["satisfied"] and band["satisfied"]["basis"] == "coverage"
    assert not band["slot_extras"]
    assert band["slots"][0]["match"]["norm_school_fact"] == names[0]


@given(st.lists(st.sampled_from(["vernon", "vms", "old sturbridge charter public", "old sturbridge",
                                 "founders memorial", "fms", "founders", "unrelated"]), min_size=1))
def test_fold_preserves_distinct_sampled_ids(names):
    ids, band = folded_band(names, ["Vernon Middle School", "Old Sturbridge Charter Public School",
                                    "Founders Memorial School"])
    assert band["sampling"]["n_sampled"] == len(ids)
    assert {s["school_id"] for s in band["slots"] if s["slot_state"] == "filled"} == ids


def test_folded_override_is_visible_but_not_inherited():
    roster = _roster("middle", ["Vernon Middle School"])
    override = {"start_time": "08:15", "end_time": "15:15"}
    rows = [_fact("middle", "vernon", 420, ext=1),
            dict(_fact("middle", "vms", 400, ext=2), human_determination=json.dumps(override))]
    acc, pending, sup = AGG.merge_fact_runs(rows, roster_recs=SS.roster_recs_of(roster), with_superseded=True)
    ca = CA.build_closing_argument("ZZ1431", merged_accepted=acc, merged_unresolved=pending,
                                    merged_superseded=sup, nces_total=1, nces_by_level={},
                                    schools_by_band={}, band_rosters=roster)
    winner, = ca["bands"]["middle"]["schools"]
    assert winner["school"] == "vernon" and winner["human_override"] is None
    loser, = ca["negative_space"]["superseded_facts"]
    assert (loser["school"], loser["start_time"], loser["end_time"]) == ("vms", "08:00", "14:40")
    assert loser["has_human_determination"] is True
    assert loser["human_override"] == override


def test_undated_alias_conflict_with_unmatched_neighbor():
    rows = [fact("fms", 1), fact("founders memorial", 2, school_year="2025-26"), fact("unrelated", 3)]
    assert AGG.detect_year_conflicts(rows) == []
    conflict, = AGG.detect_year_conflicts(rows, roster_recs=ROSTER)
    assert conflict["mixes_unknown"] and not conflict["resolved"]
    assert [s["extraction_id"] for s in conflict["sides"]] == [1, 2]


def test_rejected_alias_cannot_refill_the_slot():
    _, band = folded_band(["vms", "vernon"], ["Vernon Middle School"], slot_assignments=[
        {"band": "middle", "norm_school_fact": "vms", "roster_school_id": "0", "disposition": "reject"}])
    assert band["sampling"]["n_sampled"] == 0
    assert not band["satisfied"]["satisfied"]


def fact(name, run, **extra):
    return {"school": name, "band": "elementary", "extraction_id": run, "status": "accepted",
            "start_time": "08:00", "end_time": "15:00", **extra}


def test_roster_merge_uses_existing_precedence_and_keeps_each_folded_fact():
    injected = fact("fms", 1, benchmark_provenance=True, school_year="2026-27")
    old = fact("founders", 2, school_year="2024-25")
    winner = fact("founders memorial", 3, school_year="2025-26")
    alias = fact("fms", 4)
    pending = fact("founders", 5, status="unresolved")
    rows = [pending, alias, old, winner, injected]
    assert AGG.merge_fact_runs(rows, roster_recs=ROSTER, with_superseded=True) == (
        [winner], [], [injected, alias, old])
    assert AGG.merge_fact_runs([alias, winner], roster_recs={}) == ([alias, winner], [])
    assert AGG.merge_fact_runs([pending, dict(alias, status="unresolved")], roster_recs=ROSTER) == (
        [], [pending])
    middle = dict(alias, band="middle")
    assert AGG.merge_fact_runs([middle, winner], roster_recs=ROSTER) == ([winner, middle], [])


def test_roster_merge_preserves_ambiguous_spelling_split_and_unmatched_names():
    names = ["Brookwood Jr High School", "Brookwood Middle School"]
    roster = {"middle": [{"school_id": str(i), "name": name} for i, name in enumerate(names)]}
    split = [fact("brookwood", 2, band="middle", status="unresolved", method="ambiguous_school_name",
                  identity_json=json.dumps({"raw_name": name})) for name in names]
    other = [fact("birch", 1), fact("cedar", 1)]
    assert AGG.merge_fact_runs(other + split, roster_recs=roster) == (other, split)


def test_standing_measure_counts_name_winners_not_runs_and_compares_both_clocks(capsys):
    path = (Path(__file__).parents[1] / "docs/technical-notes/production-quality-control-research"
            / "2027-01-02-accepted-roster-aliases-measure.py")
    report = runpy.run_path(str(path))["report"]
    rows = [fact("fms", 1), fact("founders memorial", 2), fact("fms", 3, end_time="16:00")]
    for empty in ([], [("ZZ1431", rows, {})], [("ZZ1431", [], ROSTER)]):
        report(empty)
        assert "NOTHING MEASURED" in capsys.readouterr().out
    shifted = dict(rows[1], start_time="08:30", end_time="15:30")
    report([("ZZ1431A", rows, ROSTER), ("ZZ1431B", [rows[0], shifted], ROSTER)])
    out = capsys.readouterr().out
    assert "ZZ1431A elementary S1 same" in out and "ZZ1431B elementary S1 DIFFER" in out
    assert "C1: 2 of 2" in out and "C2: 1 of 2" in out
    report([("ZZ1431", [rows[0], rows[2]], ROSTER)])
    assert "C1: 0 of 1" in capsys.readouterr().out
