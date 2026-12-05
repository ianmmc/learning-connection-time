"""#1274 — record-grain coverage: which slot-spine schools (and bands) each Stage 5 record names.

DB-free: `ingest_district` runs against a recording fake session (the cross-stage cache upsert and the
per-district DELETE are stubbed), so the stored `signals_json` is read straight off the INSERT.
"""
import itertools
import json

import pytest

from infrastructure.acquisition.common import paths
from infrastructure.acquisition.common import school_match as SM
from infrastructure.acquisition.common import school_sampling as SSAMP
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as R

DID = "9912740"
TIMES = "School begins at 8:20 AM and dismisses at 3:20 PM. "

# The slot spine (band_rosters_for_district shape). Kinston serves two bands; Apopka is a
# level-collapse pair (both norm to 'apopka'), so its key is ambiguous.
BAND_ROSTERS = {
    "elementary": {"schools": [], "slot_recs": [
        {"school_id": "S1", "name": "Lincoln Elementary School"},
        {"school_id": "S3", "name": "Kinston K-8 School"},
        {"school_id": "S4", "name": "Apopka Elementary"}]},
    "middle": {"schools": [], "slot_recs": [
        {"school_id": "S2", "name": "Washington Middle School"},
        {"school_id": "S3", "name": "Kinston K-8 School"}]},
    "high": {"schools": [], "slot_recs": [{"school_id": "S5", "name": "Apopka High"}]},
    "_unattributed": [], "_level_overrides": [], "_year": "2024_25",
}
# One school, whose key equals the district's own name: roster_match_keys keeps no key.
ONE_SCHOOL = {
    "elementary": {"schools": [], "slot_recs": []},
    "middle": {"schools": [], "slot_recs": [{"school_id": "T1", "name": "Marion High School"}]},
    "high": {"schools": [], "slot_recs": [{"school_id": "T1", "name": "Marion High School"}]},
    "_year": "2024_25",
}

PAGE = (TIMES * 3) + "Lincoln Elementary School and Kinston K-8 School and Apopka. "
MAIN = (TIMES * 3) + "Lincoln Elementary School. Washington Middle School. "


class _Result:
    def fetchall(self):
        return []


class FakeSess:
    def __init__(self):
        self.calls = []

    def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))
        return _Result()

    def record_rows(self):
        return [p for s, p in self.calls if s.startswith("INSERT INTO record")]


def _seed(root, *, name="D Unified", schools=("Lincoln Elementary School",), page=PAGE, main=MAIN):
    d = root / f"{DID}_d"
    rdir = d / "captures" / "h0"
    rdir.mkdir(parents=True)
    (d / "discovery.json").write_text(json.dumps(
        {"district_id": DID, "name": name, "state": "AK", "schools": [{"school": s} for s in schools]}))
    (rdir / "page.txt").write_text(page)
    if main is not None:
        (rdir / "page.main.txt").write_text(main)
    (d / "captures.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "ok": True, "kind": "html", "files": {"txt": "page.txt"}}]))
    (d / "processed.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "usable": True,
          "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": len(page), "n_times": 6,
                     "usable": True}]}]))
    return d


@pytest.fixture
def ingest(monkeypatch, tmp_path):
    monkeypatch.setattr(BS, "ingest_cross_stage_cache", lambda *a, **k: None)
    monkeypatch.setattr(BS, "delete_district_signal_rows", lambda *a, **k: None)
    monkeypatch.setattr(BS, "load_candidates", lambda ddir: {})
    monkeypatch.setattr(BS, "HARVEST_SLICES_DIR", tmp_path / "slices")

    def run(ddir, band_rosters):
        monkeypatch.setattr(SSAMP, "band_rosters_for_district", lambda did, year=None: band_rosters)
        sess = FakeSess()
        BS.ingest_district(sess, ddir, splits=set(), batches={}, nces={})
        (row,) = sess.record_rows()
        return json.loads(row["signals_json"])
    return run


def test_the_sample_roster_count_is_unchanged_and_independent_of_the_spine(ingest, tmp_path):
    ddir = _seed(tmp_path)
    with_spine, without = ingest(ddir, BAND_ROSTERS), ingest(ddir, None)
    # today's basis: the discovery SAMPLE roster over the de-chromed all_text
    all_text = BS.text_bases(ddir / "captures" / "h0", json.loads((ddir / "processed.json").read_text())[0]["texts"],
                             MAIN)["all_text"]
    keys = SM.roster_match_keys(["Lincoln Elementary School"], "D Unified")
    expected = sum(1 for k in keys if k in SM.norm_document(all_text))
    assert expected == 1
    assert with_spine["roster_school_names_hit"] == without["roster_school_names_hit"] == expected
    # nothing else in the record's signals moved either
    assert {k: v for k, v in with_spine.items() if k != "roster_coverage"} == without


def test_no_spine_means_the_fact_is_absent_not_empty(ingest, tmp_path):
    sig = ingest(_seed(tmp_path), None)
    assert "roster_coverage" not in sig
    empty = {b: {"slot_recs": []} for b in ("elementary", "middle", "high")}
    assert "roster_coverage" not in ingest(_seed(tmp_path / "e"), empty)


def test_named_set_per_usable_text_representation_against_the_spine(ingest, tmp_path):
    cov = ingest(_seed(tmp_path), BAND_ROSTERS)["roster_coverage"]
    assert cov["basis"] == "named" and cov["roster"] == "slot_spine" and cov["year"] == "2024_25"
    assert set(cov["by_file"]) == {"page.txt", "page.main.txt"}
    page = cov["by_file"]["page.txt"]
    # Kinston is on the spine but NOT in the discovery sample: the spine is what widens the set
    assert set(page["schools"]) == {"S1", "S3"}
    assert page["unresolved"] == {"apopka": ["Apopka Elementary", "Apopka High"]}
    assert set(cov["by_file"]["page.main.txt"]["schools"]) == {"S1", "S2"}


def test_a_school_spanning_two_bands_contributes_both_bands_once(ingest, tmp_path):
    page = ingest(_seed(tmp_path), BAND_ROSTERS)["roster_coverage"]["by_file"]["page.txt"]
    assert page["schools"]["S3"] == ["elementary", "middle"]
    assert page["bands"] == ["elementary", "middle"]
    assert len(page["bands"]) == len(set(page["bands"]))


def test_a_zero_key_district_is_marked_whole_district_not_empty(ingest, tmp_path):
    name = "Marion School District"
    assert SM.spine_key_identities(SSAMP.roster_recs_of(ONE_SCHOOL), name) == {}
    cov = ingest(_seed(tmp_path, name=name, schools=("Marion High School",)), ONE_SCHOOL)["roster_coverage"]
    assert cov["basis"] == "whole_district"
    assert "by_file" not in cov
    assert cov["schools"] == {"T1": ["high", "middle"]}
    assert cov["bands"] == ["high", "middle"]


def test_members_are_what_the_stage7_resolver_returns_at_the_call_site(ingest, tmp_path, monkeypatch):
    real = SM.resolve_school_identity
    seen = []

    def spy(name, band, roster_recs):
        seen.append((name, band))
        key, info = real(name, band, roster_recs)
        if info and info.get("school_id"):
            info = {**info, "school_id": "SPY:" + info["school_id"]}
        return key, info
    monkeypatch.setattr(SM, "resolve_school_identity", spy)
    cov = ingest(_seed(tmp_path), BAND_ROSTERS)["roster_coverage"]
    ids = {sid for f in cov["by_file"].values() for sid in f["schools"]}
    assert ids and all(sid.startswith("SPY:") for sid in ids)
    assert seen and all(band is None for _, band in seen)


def test_spine_input_is_the_one_projection_stage7_builds(ingest, tmp_path, monkeypatch):
    real = SSAMP.roster_recs_of
    built = []

    def spy(br):
        out = real(br)
        built.append(out)
        return out
    monkeypatch.setattr(SSAMP, "roster_recs_of", spy)
    ingest(_seed(tmp_path), BAND_ROSTERS)
    stage7 = S7R.consensus_context_for_district(DID, {})["roster_recs"]
    assert len(built) == 2 and built[0] == built[1] == stage7


def test_each_stored_set_is_the_set_of_the_text_stage7_would_be_sent(ingest, tmp_path, monkeypatch):
    ddir = _seed(tmp_path)
    cov = ingest(ddir, BAND_ROSTERS)["roster_coverage"]
    monkeypatch.setattr(paths, "RAW_CAPTURES", tmp_path)
    keys = SM.spine_key_identities(SSAMP.roster_recs_of(BAND_ROSTERS), "D Unified")
    for f, stored in cov["by_file"].items():
        sent = S7R.resolve_content(ddir.name, f"{DID}:h0", f, "text")
        assert SM.named_coverage(sent, keys) == stored


def test_the_measurement_prints_nothing_measured_on_an_empty_population(monkeypatch, capsys):
    import importlib.util
    import pathlib
    path = (pathlib.Path(__file__).resolve().parents[1] / "docs/technical-notes/production-quality-control-research"
            / "2026-12-05-record-coverage-stored-set-measure.py")
    spec = importlib.util.spec_from_file_location("record_coverage_stored_set_measure", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SM is SM and mod.SSAMP is SSAMP          # the production functions, imported
    monkeypatch.setattr(mod.RC, "load_units", lambda: ({}, {}, {}, {}, {}, {}, {}, {}, 0, (0, 0)))
    mod.main()
    assert "NOTHING MEASURED" in capsys.readouterr().out


# ----------------------------- no release decision changes -----------------------------
def _text_rep(filename, n_times=0, n_chars=200, usable=1, source="txt"):
    return {"source": source, "filename": filename, "file_kind": "text",
            "n_chars": n_chars, "n_times": n_times, "usable": usable}


REP_SHAPES = [
    [],
    [_text_rep("page.txt", 6)],
    [_text_rep("page.txt", 2), _text_rep("page.main.txt", 5, source="segment:main"),
     _text_rep("page.nav.txt", 9, source="segment:nav")],
    [_text_rep("page.txt", 0), {"source": "capture:png", "filename": "page.png", "file_kind": "image", "usable": 1}],
    [_text_rep("pdftotext.txt", 4, source="pdftotext"),
     _text_rep("harvest_slice.txt", 30, n_chars=90, source="harvest_slice"),
     {"source": "capture:pdf", "filename": "doc.pdf", "file_kind": "pdf", "usable": 1}],
]
SIGNALS = [{}, {"visual_text_gap": True}, {"is_handbook": True, "harvest_pages": [2]},
           {"content_school_year": "2014-15"}, {"timebearing_pages": [1]}]
LABELS = [None, "school_bell_table", "district_hub_by_band", "target_absent", "unusable"]
FACETS = [{}, {"needs_vision": "yes"}, {"_pages_list": [3]}]
COVERAGES = [
    {"basis": "named", "roster": "slot_spine", "year": "2024_25",
     "by_file": {"page.txt": {"schools": {"S1": ["elementary"]}, "unresolved": {}, "bands": ["elementary"]},
                 "pdftotext.txt": {"schools": {}, "unresolved": {}, "bands": []}}},
    {"basis": "whole_district", "roster": "slot_spine", "year": "2024_25",
     "schools": {"T1": ["high", "middle"]}, "bands": ["high", "middle"]},
]


def _corpus():
    for i, (reps, sig, label, tier, facets) in enumerate(itertools.product(
            REP_SHAPES, SIGNALS, LABELS, ("A", "B", "C", "D"), FACETS)):
        yield {"rec_key": f"{DID}:r{i}", "url": "http://d.org", "tier": tier, "category": "x", "label": label,
               "signals": sig, "facets": facets, "is_emergent": 0, "intended_schools": [], "reps": reps}


def test_no_release_decision_changes_with_the_new_fact():
    base = list(_corpus())
    assert len(base) == 1500
    decided = [R.decide(r) for r in base]
    assert {d["decision"] for d in decided} == {"send", "hold", "reject"}
    for cov in COVERAGES:
        withcov = [{**r, "signals": {**r["signals"], "roster_coverage": cov}} for r in base]
        assert [R.decide(r) for r in withcov] == decided
        district = {"district_id": DID, "district_dir": "x"}
        a, b = R.build_doc(district, base, {}), R.build_doc(district, withcov, {})
        a.pop("generated_at"), b.pop("generated_at")
        assert a == b
