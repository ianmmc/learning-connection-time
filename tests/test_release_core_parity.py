"""#1133 (P2a): the release rule has ONE Python definition, `release.release_core`, and one SQL twin,
the per-record projection inside `server.handoff_candidates`. This pins them row-for-row over the
full truth table of the rule's discrete inputs.

The SQL side is exercised for real: every truth-table row is seeded as its OWN district (one record,
its label row and its representation rows) in a rolled-back governance-DB transaction, and the
endpoint's per-district counts are read back as that record's decision (n_send=1 -> send, n_hold=1 ->
hold, neither -> reject). The Python side runs `decide()` over the same rows through the real loader
and `release_core` directly on the discrete inputs; all three must agree.

The label-status axis pins that BOTH sides hold a label marked unsure, whatever primary label is left on
the row and whatever the tier (#1124).

ONE known, named disagreement (#1150): a record whose ONLY sendable rep is a page slice. best_send
reaches a slice through `select_slice(signals, facets)`, which SQL cannot evaluate, so
`release.HAS_SENDABLE_REP_WHERE` does not count slices. Those rows are asserted to disagree in exactly
the expected way (Python send/hold, SQL reject) — never skipped. Whether any live record has the shape
is measured by docs/technical-notes/production-quality-control-research/2026-12-03-release-core-parity-measure.py.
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
SCHOOL_YEARS = [None, "2022-23", "2023-24"]          # unknown, just below the #241 floor, at it
# rep shape -> (rows, extra signals, has_sendable_rep): one usable text, image only, pdf only, sub-usable
# text only, usable chrome only (barred by NON_SWAPPABLE_SOURCES), no reps at all, and the two slice-only
# shapes WITH the signals that make select_slice choose them (the #1150 gap)
REP_SHAPES = {
    "text": ([("capture:text", "page.txt", "text", 900, 4, 1)], {}, True),
    "image": ([("capture:png", "page.png", "image", None, None, 1)], {}, True),
    "pdf": ([("capture:pdf", "doc.pdf", "pdf", None, None, 1)], {}, True),
    "unusable_text": ([("capture:text", "page.txt", "text", 40, 0, 0)], {}, False),
    "chrome_only": ([("segment:header", "header.txt", "text", 300, 2, 1)], {}, False),
    "none": ([], {}, False),
    "harvest_slice_only": ([(BS.HARVEST_SLICE_SOURCE, BS.HARVEST_SLICE_FILE, "text", 500, 4, 1)],
                           {"is_handbook": True, "harvest_pages": [3]}, True),
    "timebearing_slice_only": ([(BS.TIMEBEARING_SLICE_SOURCE, BS.TIMEBEARING_SLICE_FILE, "text", 500, 4, 1)],
                               {"timebearing_pages": [3]}, True),
}
SLICE_ONLY_SHAPES = {"harvest_slice_only", "timebearing_slice_only"}


def _is_known_slice_gap(state, oow, tier, csy, shape):
    """The #1150 rows: unlabeled, not held out of window, tier A, slice-only — Python sends (or
    floor-holds) on the slice, the SQL sees nothing sendable and rejects."""
    return (shape in SLICE_ONLY_SHAPES and not oow and tier == "A"
            and state == NO_ROW)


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


def test_declared_has_sendable_rep_is_what_best_send_returns():
    for shape, (reps, extra, has_rep) in REP_SHAPES.items():
        rows = [dict(zip(REL._REP_COLS, r)) for r in reps]
        assert bool(REL.best_send(rows, {"n_times": 4, **extra}, {})) is has_rep, shape


def test_decide_tolerates_reps_none():
    """#1153: decide() computes best_send before the precedence check; a hand-built record carrying
    `reps: None` must still decide instead of raising, as it did before release_core."""
    assert REL.decide({"tier": "D", "reps": None})["decision"] == "reject"
    assert REL.decide({"tier": "B", "reps": None})["decision"] == "hold"
    assert REL.decide({"tier": "A", "reps": None})["reason"] == "auto:tier-A;no-usable-rep"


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
        reps, extra, has_rep = REP_SHAPES[shape]
        gov_session.execute(text(
            "INSERT INTO district (district_id, name, district_dir, labeled_topology, nces_school_count, "
            "n_records) VALUES (:d, 'T', :dd, 'per_school', 1, 1)"), {"d": did, "dd": ddir})
        gov_session.execute(BS.INSERT_RECORD, {
            "year_start": REL.year_start(csy),
            "rec_key": rk, "district_id": did, "district_dir": ddir, "url": f"http://x/{did}",
            "hash": did, "kind": "html", "final_url": None, "content_hash": did, "duplicate_of": None,
            "tier": tier, "sort_score": 50.0, "category_hypothesis": "school_bell_table",
            "signals_json": json.dumps({"n_times": 4, **extra,
                                        **({"content_school_year": csy} if csy else {})}),
            "intended_schools_json": "[]", "candidate_tools_json": "[]", "is_emergent": 0})
        for rep in reps:
            gov_session.execute(BS.INSERT_REP, BS._rep(rk, *rep))
        label = None
        if state != NO_ROW:
            label, status = state
            gov_session.execute(text(
                "INSERT INTO label (rec_key, primary_label, facets_json, status) VALUES (:rk, :pl, :fj, :st)"),
                {"rk": rk, "pl": label, "st": status,
                 "fj": json.dumps({"out_of_window": "yes"}) if oow else None})
        expected[did] = (REL.release_core(label, oow, tier, csy, has_rep,
                                           unsure=state != NO_ROW and state[1] == "unsure"), label, oow,
                         (state, oow, tier, csy, shape))

    # Raw inserts and restored rows can be visible before the Python backfill.

    @contextlib.contextmanager
    def _scope():
        yield gov_session                      # same (uncommitted) txn, so the endpoint sees the seed
    monkeypatch.setattr(SRV.gdb, "session_scope", _scope)
    sql = {r["district_id"]: r for r in SRV.handoff_candidates() if r["district_id"] in expected}
    recs = REL.load_districts_records(gov_session, list(expected))

    mismatches, slice_gap = [], []
    for did, ((decision, reason), label, oow, row) in expected.items():
        (rec,) = recs[did]
        d = REL.decide(rec)
        if (d["decision"], d["reason"]) != (decision, reason):
            mismatches.append(("decide", row, d["decision"], d["reason"], decision, reason))
        s = sql[did]
        assert s["n_send"] + s["n_hold"] <= 1, row
        sql_decision = "send" if s["n_send"] else "hold" if s["n_hold"] else "reject"
        if _is_known_slice_gap(*row):
            slice_gap.append((row, sql_decision, decision))
        elif sql_decision != decision:
            mismatches.append(("sql", row, sql_decision, decision, reason))
        if s["n_verified"] != int(decision == "send" and label in REL.TARGET_LABELS):
            mismatches.append(("n_verified", row, s["n_verified"], decision))
    gov_session.rollback()

    assert len(expected) == len(table) == 1320
    # #1150, asserted not skipped: 2 slice shapes x 1 unlabeled state x 3 school years, each one
    # Python send (or floor hold) vs SQL reject
    assert len(slice_gap) == 6
    assert all(sql_d == "reject" and py_d in ("send", "hold") for _, sql_d, py_d in slice_gap), slice_gap
    unsure = [v[0] for v in expected.values() if v[3][0] != NO_ROW and v[3][0][1] == "unsure"]
    assert unsure and set(unsure) == {("hold", "human:marked-unsure")}
    decisions = {v[0][0] for v in expected.values()}
    assert decisions == {"send", "hold", "reject"}     # the sweep reached every outcome
    assert not mismatches, f"{len(mismatches)} mismatches, e.g. {mismatches[:5]}"


@pytest.mark.govdb
@pytest.mark.integration
@pytest.mark.parametrize("upgrade", [True, False], ids=["schema-only-upgrade", "raw-insert"])
def test_migrated_release_inputs_preserve_rows_and_match_python(gov_session, monkeypatch, tmp_path, upgrade):
    s = gov_session
    s.execute(text("CREATE SCHEMA zz_1144_scratch"))
    s.execute(text("SET LOCAL search_path TO zz_1144_scratch"))
    db = SRV.gdb
    db.Base.metadata.create_all(s.connection())
    BS.ensure_signal_schema(s)
    if upgrade:
        s.execute(text("ALTER TABLE record DROP COLUMN year_start"))
        s.execute(text("ALTER TABLE label DROP COLUMN has_primary, DROP COLUMN out_of_window"))
    added = {"year_start", "has_primary", "out_of_window"}
    columns = {t: ", ".join(c for c in s.execute(text(f"SELECT * FROM {t} LIMIT 0")).keys() if c not in added)
               for t in ("record", "label")}

    def snapshot():
        return ([s.execute(text(f"SELECT {cols} FROM {t} ORDER BY rec_key")).all()
                 for t, cols in columns.items()], REL.district_fingerprints(s, "H0"))

    # PostgreSQL jsonb rejects some valid Python inputs. Keep a recognizable decision
    # alongside each hostile field so dropping the entire object is observable.
    extras = ["NaN", "Infinity", r'"\ud800"', r'"\u0000"', json.dumps("[" * 2000),
              "9" * 5000, "[" * 2000 + "]" * 2000]
    signals = [json.dumps({"content_school_year": y}) for y in
               ("2016-17", "2023-24", "", "12-13", "2016-18", None)] + ["{", "[]"]
    signals += ['{"content_school_year":"2016-17","extra":' + x + '}' for x in extras]
    facets = [None, "{"] + ['{"out_of_window":"yes","extra":' + x + '}' for x in extras]
    expected = {}
    for i, (raw, fj, label) in enumerate(itertools.product(
            signals, facets, ["", "school_bell_table", "target_absent"])):
        did = f"H{i}"
        params = {"d": did, "sig": raw, "fj": fj, "pl": label}
        s.execute(text("INSERT INTO district (district_id, name) VALUES (:d, 'fixture')"), params)
        s.execute(text("INSERT INTO record (district_id, rec_key, tier, signals_json, url) "
                       "VALUES (:d, :d, 'A', :sig, 'http://x')"), params)
        s.execute(text("INSERT INTO label (rec_key, primary_label, facets_json, status, flags_json, note) "
                       "VALUES (:d, :pl, :fj, 'labeled', '[]', 'keep')"), params)
        s.execute(BS.INSERT_REP, BS._rep(did, *REP_SHAPES["text"][0][0]))
        year = REL.release_object(raw).get("content_school_year")
        held = REL.human_held_out_of_window(REL.release_object(fj))
        expected[did] = REL.release_core(label, held, "A", year, True)[0]

    s.execute(text("INSERT INTO label (rec_key, primary_label, facets_json) "
                   "VALUES ('detached', 'school_bell_table', :fj)"), {"fj": '{"out_of_window":"yes"}'})
    @contextlib.contextmanager
    def scope():
        yield s

    monkeypatch.setattr(db, "session_scope", scope)

    def check_counts():
        counts = SRV.handoff_candidates()
        assert all(r["n_send"] + r["n_hold"] <= 1 for r in counts)
        assert {r["district_id"]: "send" if r["n_send"] else "hold" if r["n_hold"] else "reject"
                for r in counts} == expected

    before = snapshot()
    for _ in range(2):
        db.execute_ddl_if_needed(s, db._PRECIOUS_ALTERS)
        BS.ensure_signal_schema(s)
        check_counts()  # Schema-only callers and interrupted upgrades expose this state.
        BS.backfill_record_years(s)
        assert s.scalar(text("SELECT year_start FROM record WHERE rec_key='H0'")) == 2016
        check_counts()  # A restored label can be read before the first label batch.
        BS.backfill_label_inputs(s)
        assert snapshot() == before
        check_counts()
    assert s.execute(text("SELECT has_primary, out_of_window FROM label "
                          "WHERE rec_key='detached'")).one() == (True, True)
    records = REL.load_districts_records(s, list(expected))
    assert {k: REL.decide(v[0])["decision"] for k, v in records.items()} == expected
    for i in range(6):
        detail = SRV.record(f"H{i * len(facets) * 3}")
        assert detail["below_floor"] is (i == 0)
        assert detail["validity_floor"] == REL.SY.BELL_VALIDITY_FLOOR_YEAR
    assert REL.human_held_out_of_window(REL.release_object(r'{"out_of_window":"yes","x":"\u0000"}'))

    src = tmp_path / "labels.json"
    src.write_text(json.dumps([{"rec_key": "detached", "primary_label": "", "facets_json": "{}"}]))
    assert BS.import_labels(s, src) == 1
    assert s.execute(text("SELECT has_primary, out_of_window FROM label "
                          "WHERE rec_key='detached'")).one() == (False, False)


def test_non_text_release_input_has_no_evidence():
    assert REL.release_object(123) == {}
