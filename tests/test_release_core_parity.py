"""#1133 (P2a): the release rule has ONE Python definition, `release.release_core`, and one SQL twin,
the per-record projection inside `server.handoff_candidates`. This pins them row-for-row over the
full truth table of the rule's discrete inputs.

The SQL side is exercised for real: every truth-table row is seeded as its OWN district (one record,
its label row and its representation rows) in a rolled-back governance-DB transaction, and the
endpoint's per-district counts are read back as that record's decision (n_send=1 -> send, n_hold=1 ->
hold, neither -> reject). The Python side runs `decide()` over the same rows through the real loader
and `release_core` directly on the discrete inputs; all three must agree.

The label-status axis pins that BOTH sides ignore `label.status` today; #1124 changes that in P3, on
both sides together.
"""
import contextlib
import itertools
import json

import pytest
from sqlalchemy import text

from infrastructure.acquisition.process_governance import server as SRV
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as REL

# (primary_label, status); NO_ROW = the record has no label row at all
NO_ROW = "no-row"
LABEL_STATES = [NO_ROW, (None, "unsure"), ("school_bell_table", "labeled"), ("school_bell_table", "unsure"),
                ("target_absent", "labeled"), ("target_absent", "unsure")]
TIERS = ["A", "B", "C", "D", None]
SCHOOL_YEARS = [None, "2016-17", "2025-26"]          # unknown, below the #241 floor, in window
# rep shape -> (rows, has_sendable_rep): one usable text, image only, pdf only, sub-usable text only,
# usable chrome only (barred by NON_SWAPPABLE_SOURCES), no reps at all
REP_SHAPES = {
    "text": ([("capture:text", "page.txt", "text", 900, 4, 1)], True),
    "image": ([("capture:png", "page.png", "image", None, None, 1)], True),
    "pdf": ([("capture:pdf", "doc.pdf", "pdf", None, None, 1)], True),
    "unusable_text": ([("capture:text", "page.txt", "text", 40, 0, 0)], False),
    "chrome_only": ([("segment:header", "header.txt", "text", 300, 2, 1)], False),
    "none": ([], False),
}


def _truth_table():
    rows = []
    for state, oow, tier, csy, shape in itertools.product(
            LABEL_STATES, [False, True], TIERS, SCHOOL_YEARS, REP_SHAPES):
        if state == NO_ROW and oow:
            continue                                 # the out-of-window facet lives on the label row
        rows.append((state, oow, tier, csy, shape))
    return rows


def test_truth_table_is_the_full_product():
    assert len(_truth_table()) == (len(LABEL_STATES) * 2 - 1) * len(TIERS) * len(SCHOOL_YEARS) * len(REP_SHAPES)


def test_screen_final_is_inert_until_p2b():
    assert REL.release_core(None, False, "A", None, True) == REL.release_core(None, False, "A", None, True, None)
    for verdict in ("keep", "reject"):
        with pytest.raises(NotImplementedError):
            REL.release_core(None, False, "A", None, True, verdict)


@pytest.mark.govdb
@pytest.mark.integration
def test_release_core_and_candidates_sql_agree_on_every_row(gov_session, monkeypatch):
    table = _truth_table()
    expected = {}
    for i, (state, oow, tier, csy, shape) in enumerate(table):
        did = f"P2A{i:04d}"
        rk = f"{did}:r"
        ddir = f"p2a{i:04d}_dir"
        gov_session.execute(text(
            "INSERT INTO district (district_id, name, district_dir, labeled_topology, nces_school_count, "
            "n_records) VALUES (:d, 'T', :dd, 'per_school', 1, 1)"), {"d": did, "dd": ddir})
        gov_session.execute(BS.INSERT_RECORD, {
            "rec_key": rk, "district_id": did, "district_dir": ddir, "url": f"http://x/{did}",
            "hash": did, "kind": "html", "final_url": None, "content_hash": did, "duplicate_of": None,
            "tier": tier, "sort_score": 50.0, "category_hypothesis": "school_bell_table",
            "signals_json": json.dumps({"n_times": 4, **({"content_school_year": csy} if csy else {})}),
            "intended_schools_json": "[]", "candidate_tools_json": "[]", "is_emergent": 0})
        reps, has_rep = REP_SHAPES[shape]
        for rep in reps:
            gov_session.execute(BS.INSERT_REP, BS._rep(rk, *rep))
        label = None
        if state != NO_ROW:
            label, status = state
            gov_session.execute(text(
                "INSERT INTO label (rec_key, primary_label, facets_json, status) VALUES (:rk, :pl, :fj, :st)"),
                {"rk": rk, "pl": label, "st": status,
                 "fj": json.dumps({"out_of_window": "yes"}) if oow else None})
        expected[did] = (REL.release_core(label, oow, tier, csy, has_rep), label, oow,
                         (state, oow, tier, csy, shape))

    @contextlib.contextmanager
    def _scope():
        yield gov_session                      # same (uncommitted) txn, so the endpoint sees the seed
    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)
    sql = {r["district_id"]: r for r in SRV.handoff_candidates() if r["district_id"] in expected}
    recs = REL.load_districts_records(gov_session, list(expected))

    mismatches = []
    for did, ((decision, reason), label, oow, row) in expected.items():
        (rec,) = recs[did]
        d = REL.decide(rec)
        if (d["decision"], d["reason"]) != (decision, reason):
            mismatches.append(("decide", row, d["decision"], d["reason"], decision, reason))
        s = sql[did]
        assert s["n_send"] + s["n_hold"] <= 1, row
        sql_decision = "send" if s["n_send"] else "hold" if s["n_hold"] else "reject"
        if sql_decision != decision:
            mismatches.append(("sql", row, sql_decision, decision, reason))
        if s["n_verified"] != int(decision == "send" and label in REL.TARGET_LABELS):
            mismatches.append(("n_verified", row, s["n_verified"], decision))
    gov_session.rollback()

    assert len(expected) == len(table) == 990
    decisions = {v[0][0] for v in expected.values()}
    assert decisions == {"send", "hold", "reject"}     # the sweep reached every outcome
    assert not mismatches, f"{len(mismatches)} mismatches, e.g. {mismatches[:5]}"
