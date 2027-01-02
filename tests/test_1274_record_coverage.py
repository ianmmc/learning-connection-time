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


def _seed(root, *, name="D Unified", schools=("Lincoln Elementary School",), page=PAGE, main=MAIN,
          extra_texts=(), files=None):
    d = root / f"{DID}_d"
    rdir = d / "captures" / "h0"
    rdir.mkdir(parents=True)
    (d / "discovery.json").write_text(json.dumps(
        {"district_id": DID, "name": name, "state": "AK", "schools": [{"school": s} for s in schools]}))
    (rdir / "page.txt").write_text(page)
    if main is not None:
        (rdir / "page.main.txt").write_text(main)
    texts = [{"source": "txt", "text_file": "page.txt", "n_chars": len(page), "n_times": 6, "usable": True}]
    for fname, body, usable in extra_texts:
        (rdir / fname).write_text(body)
        texts.append({"source": "ocr", "text_file": fname, "n_chars": len(body), "n_times": 6, "usable": usable})
    for fname in (files or {}).values():
        (rdir / fname).write_bytes(b"%PDF-1.4 stub")
    (d / "captures.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "ok": True, "kind": "html",
          "files": {"txt": "page.txt", **(files or {})}}]))
    (d / "processed.json").write_text(json.dumps(
        [{"hash": "h0", "url": "http://d.org/a", "usable": True, "texts": texts}]))
    return d


@pytest.fixture
def ingest(monkeypatch, tmp_path):
    monkeypatch.setattr(BS, "ingest_cross_stage_cache", lambda *a, **k: None)
    monkeypatch.setattr(BS, "delete_district_signal_rows", lambda *a, **k: None)
    monkeypatch.setattr(BS, "load_candidates", lambda ddir: {})
    monkeypatch.setattr(BS, "HARVEST_SLICES_DIR", tmp_path / "slices")
    years = []

    def run(ddir, band_rosters):
        def rosters(did, year=None):
            years.append(year)
            if isinstance(band_rosters, Exception):
                raise band_rosters
            return band_rosters
        monkeypatch.setattr(SSAMP, "band_rosters_for_district", rosters)
        sess = FakeSess()
        BS.ingest_district(sess, ddir, splits=set(), batches={}, nces={})
        (row,) = sess.record_rows()
        return json.loads(row["signals_json"])
    run.years = years
    return run


def test_the_sample_roster_count_is_unchanged_and_independent_of_the_spine(ingest, tmp_path):
    ddir = _seed(tmp_path)
    empty = {b: {"slot_recs": []} for b in ("elementary", "middle", "high")}
    with_spine, without = ingest(ddir, BAND_ROSTERS), ingest(ddir, empty)
    # today's basis: the discovery SAMPLE roster over the de-chromed all_text
    all_text = BS.text_bases(ddir / "captures" / "h0", json.loads((ddir / "processed.json").read_text())[0]["texts"],
                             MAIN)["all_text"]
    keys = SM.roster_match_keys(["Lincoln Elementary School"], "D Unified")
    expected = sum(1 for k in keys if k in SM.norm_document(all_text))
    assert expected == 1
    assert with_spine["roster_school_names_hit"] == without["roster_school_names_hit"] == expected
    # nothing else in the record's signals moved either
    assert {k: v for k, v in with_spine.items() if k != "roster_coverage"} == without


def test_no_spine_school_means_the_fact_is_absent_not_empty(ingest, tmp_path):
    empty = {b: {"slot_recs": []} for b in ("elementary", "middle", "high")}
    assert "roster_coverage" not in ingest(_seed(tmp_path), empty)


@pytest.mark.parametrize("failure", [None, PermissionError("drive gone"), OSError("eject")])
def test_an_unreadable_ccd_never_aborts_ingest_and_says_why(ingest, tmp_path, failure):
    # #1292: best-effort like every other CCD read; the marker is never confused with "no spine"
    cov = ingest(_seed(tmp_path), failure)["roster_coverage"]
    assert cov["basis"] == "ccd_unavailable" and cov["year"] == BS.NCES_YEAR
    assert cov["error"] == (type(failure).__name__ if failure else "not on disk")


def test_the_spine_is_read_at_the_ingests_pinned_year(ingest, tmp_path):
    cov = ingest(_seed(tmp_path), BAND_ROSTERS)["roster_coverage"]
    assert ingest.years == [BS.NCES_YEAR] and cov["year"] == BS.NCES_YEAR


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


def _rosters(*rows):
    out = {b: {"schools": [], "slot_recs": []} for b in ("elementary", "middle", "high")}
    for sid, name, bands in rows:
        for b in bands:
            out[b]["slot_recs"].append({"school_id": sid, "name": name})
    return {**out, "_year": "2024_25"}


MARION = "Marion School District"


def test_exactly_one_key_is_named_coverage_not_whole_district(ingest, tmp_path):
    # one school collides with the district name, the other keeps its key: ONE key, so names are matched
    br = _rosters(("T1", "Marion High School", ["high"]), ("L1", "Lincoln Elementary School", ["elementary"]))
    assert list(SM.spine_key_identities(SSAMP.roster_recs_of(br), MARION)) == ["lincoln"]
    cov = ingest(_seed(tmp_path, name=MARION), br)["roster_coverage"]
    assert cov["basis"] == "named"
    assert cov["by_file"]["page.txt"]["schools"] == {"L1": ["elementary"]}


def test_two_colliding_schools_store_no_key_and_claim_none(ingest, tmp_path):
    # #1289: no key is not one school — 'ROY ELEMENTARY' must not read as covering 'ROY HIGH'
    br = _rosters(("T1", "Marion High School", ["high"]), ("T2", "Marion Middle School", ["middle"]))
    cov = ingest(_seed(tmp_path, name=MARION), br)["roster_coverage"]
    assert cov["basis"] == "no_key"
    assert "schools" not in cov and "by_file" not in cov and "bands" not in cov
    assert cov["candidates"] == [{"school_id": "T1", "name": "Marion High School", "bands": ["high"]},
                                 {"school_id": "T2", "name": "Marion Middle School", "bands": ["middle"]}]


def test_a_single_school_with_a_blank_ncessch_is_explicit(ingest, tmp_path):
    br = _rosters(("", "Marion High School", ["middle", "high"]))
    cov = ingest(_seed(tmp_path, name=MARION), br)["roster_coverage"]
    assert cov["basis"] == "whole_district_no_id"
    assert "schools" not in cov
    assert cov["school_name"] == "Marion High School" and cov["bands"] == ["high", "middle"]


def test_the_page_slice_has_its_own_set(ingest, tmp_path, monkeypatch):
    # #1293: for a PDF the materialised slice is what is sent, so it must carry a set
    monkeypatch.setattr(BS, "pdf_page_texts", lambda pdf: BS.PageTexts([TIMES * 3 + "Washington Middle School"]))
    monkeypatch.setattr(BS, "select_slice", lambda sig, facets: (BS.TIMEBEARING_SLICE_SOURCE, [1]))
    cov = ingest(_seed(tmp_path, files={"pdf": "doc.pdf"}), BAND_ROSTERS)["roster_coverage"]
    assert cov["by_file"][BS.TIMEBEARING_SLICE_FILE]["schools"] == {"S2": ["middle"]}


def test_an_unusable_text_representation_gets_no_set(ingest, tmp_path):
    ddir = _seed(tmp_path, extra_texts=[("ocr.txt", TIMES + "Washington Middle School", False),
                                        ("good.txt", TIMES + "Washington Middle School", True)])
    by_file = ingest(ddir, BAND_ROSTERS)["roster_coverage"]["by_file"]
    assert "ocr.txt" not in by_file
    assert by_file["good.txt"]["schools"] == {"S2": ["middle"]}


# ----------------------------- the matching rule (#1290) -----------------------------
def test_a_key_inside_a_longer_word_does_not_match():
    assert SM.named_keys("Parking is behind the gym. See November.", ["park", "nova"]) == set()
    assert SM.named_keys("Park Elementary starts at 8.", ["park"]) == {"park"}


def test_a_name_wrapped_across_a_newline_or_tab_matches():
    assert SM.named_keys("Washington\nIrving Middle", ["washington irving"]) == {"washington irving"}
    assert SM.named_keys("Washington\tIrving", ["washington irving"]) == {"washington irving"}


def test_a_longer_key_suppresses_the_shorter_key_it_contains():
    keys = ["lincoln", "lincoln park"]
    assert SM.named_keys("Lincoln Park Elementary", keys) == {"lincoln park"}
    assert SM.named_keys("Lincoln Park and Lincoln Elementary", keys) == {"lincoln", "lincoln park"}


def test_the_stored_set_follows_the_matching_rule(ingest, tmp_path):
    br = _rosters(("P1", "Park Elementary", ["elementary"]), ("W1", "Washington Irving Middle", ["middle"]),
                  ("L1", "Lincoln Elementary", ["elementary"]), ("L2", "Lincoln Park High", ["high"]))
    page = TIMES * 3 + "Parking lot opens at 7. Washington\nIrving Middle. Lincoln Park High School."
    by_file = ingest(_seed(tmp_path, page=page, main=None), br)["roster_coverage"]["by_file"]
    assert by_file["page.txt"]["schools"] == {"L2": ["high"], "W1": ["middle"]}


def test_the_new_fact_does_not_move_the_existing_substring_count():
    # roster_school_names_hit keeps its matcher: 'park' inside 'parking' still counts there
    assert "park" in SM.norm_document("Parking")
    assert SM.named_keys("Parking", ["park"]) == set()


def test_a_type_words_only_school_is_not_scanned_for():
    # #1296: 'The Academy' resolves to no candidate, so 'the academy' in prose names nothing
    rr = SSAMP.roster_recs_of(_rosters(("A1", "The Academy", ["high"]), ("L1", "Lincoln Elementary", ["elementary"])))
    keys = SM.spine_key_identities(rr, "D Unified")
    assert "the academy" not in keys and "lincoln" in keys
    assert SM.named_coverage("Welcome to the academy of music", keys)["unresolved"] == {}


def test_an_id_less_school_keeps_its_name_as_the_candidate():
    rr = SSAMP.roster_recs_of(_rosters(("", "Kinston Middle School", ["middle"]),
                                       ("L1", "Lincoln Elementary", ["elementary"])))
    keys = SM.spine_key_identities(rr, "D Unified")
    assert SM.named_coverage("Kinston Middle School bell times", keys)["unresolved"] == {
        "kinston": ["Kinston Middle School"]}


def test_public_schools_stem_end_to_end_signals_coverage_and_release(ingest, tmp_path):
    from infrastructure.acquisition.stage5_filter import combiner as COMB
    # #1426: both roster_school_names_hit and roster_coverage enforce bounded, whitespace-tolerant qualification
    br = _rosters(("B1", "Bangor High School", ["high"]), ("D1", "Downeast School", ["elementary"]))
    dist = "Bangor Public Schools"
    schools = ("Bangor High School", "Downeast School")

    for tag, body, want_hits, want_cov in (
        ("district", "Welcome to Bangor Public Schools.", 0, {}),
        ("bare", "Welcome to Bangor.", 0, {}),
        ("highway", "Bangor Highway exit 4.", 0, {}),
        ("prefix", "Eastbangor High bell schedule.", 0, {}),
        ("abbrev", "Bangor HS bell schedule.", 0, {}),
        ("high", "Bangor High starts at 8:00 AM.", 1, {"B1": ["high"]}),
        ("newline", "Bangor\nHigh starts at 8:00 AM.", 1, {"B1": ["high"]}),
    ):
        sig = ingest(_seed(tmp_path / tag, name=dist, schools=schools, page=TIMES * 3 + body, main=None), br)
        assert sig["roster_school_names_hit"] == want_hits, tag
        assert sig["roster_coverage"]["by_file"]["page.txt"]["schools"] == want_cov, tag

    # Release eligibility: bare district name and partial word 'Highway' drop from 3->2 hits (A/send);
    # alias pair ('Bangor High School', 'Bangor HS') stays 2 hits (A/send) rather than inflating to 3 (B/hold).
    for tag, disc_schools, prefix in (
        ("rel_dist", ("Bangor High School", "Lincoln School", "Oakton School"), "Bangor Public Schools Lincoln Oakton"),
        ("rel_hwy", ("Bangor High School", "Lincoln School", "Oakton School"), "Bangor Highway Lincoln Oakton"),
        ("rel_alias", ("Bangor High School", "Bangor HS", "Oakton School"), "Bangor High (Bangor HS) Oakton"),
    ):
        ddir = _seed(tmp_path / tag, name=dist, schools=disc_schools,
                     page=f"{prefix} {TIMES * 3} Bell schedule", main=None)
        sig = ingest(ddir, br)
        sig["url_rootish"] = True
        scored = COMB.score_record(sig)
        assert sig["roster_school_names_hit"] == 2, tag
        assert scored["tier"] == "A", tag
        assert R.release_core(None, False, scored["tier"], None, True)[0] == "send", tag


def test_file_boundary_does_not_supply_second_word_or_flip_release(tmp_path):
    from infrastructure.acquisition.stage5_filter import combiner as COMB
    dist = "Bangor Public Schools"
    schools = ["Bangor High School", "Lincoln School", "Oakton School"]
    keys = SM.roster_match_keys(schools, dist)
    quals = SM.roster_stem_qualifiers(schools, dist)

    rdir = tmp_path / "split"
    rdir.mkdir()
    (rdir / "a.txt").write_text("Lincoln Oakton " + TIMES * 3 + " Bell schedule Welcome to Bangor")
    (rdir / "b.txt").write_text("High priority notices")
    for order in ([("a.txt", 6), ("b.txt", 0)], [("b.txt", 0), ("a.txt", 6)]):
        texts = [{"source": "txt", "text_file": fn, "n_chars": 200, "n_times": nt, "usable": True}
                 for fn, nt in order]
        sig, _, _ = BS.compute_signals(rdir, texts, keys, {}, main_text=None, roster_qualifiers=quals)
        sig["url_rootish"] = True
        scored = COMB.score_record(sig)
        assert sig["roster_school_names_hit"] == 2, order
        assert scored["tier"] == "A", order
        assert R.release_core(None, False, scored["tier"], None, True)[0] == "send", order

    # Real within-file newline still counts; repeated hit across two files still counts once
    (rdir / "nl.txt").write_text("Lincoln Oakton " + TIMES * 3 + " Bell schedule Bangor\nHigh")
    (rdir / "dup.txt").write_text("Bangor High bell schedule")
    for tag, files_spec in (
        ("within_file_nl", [("nl.txt", 6), ("b.txt", 0)]),
        ("repeated_across_files", [("nl.txt", 6), ("dup.txt", 0)]),
    ):
        texts = [{"source": "txt", "text_file": fn, "n_chars": 200, "n_times": nt, "usable": True}
                 for fn, nt in files_spec]
        sig, _, _ = BS.compute_signals(rdir, texts, keys, {}, main_text=None, roster_qualifiers=quals)
        assert sig["roster_school_names_hit"] == 3, tag


def test_measurement_scripts_keep_band_and_school_joins_for_public_schools(tmp_path, monkeypatch):
    import importlib.util
    import pathlib

    research = pathlib.Path(__file__).resolve().parents[1] / "docs/technical-notes/production-quality-control-research"

    def _load(name, fname):
        spec = importlib.util.spec_from_file_location(name, research / fname)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    DS = _load("dispatch_page_scope_measure_1426", "2026-12-04-dispatch-page-scope-measure.py")
    RC = _load("record_coverage_vs_extracted_1426", "2026-12-04-record-coverage-vs-extracted-measure.py")

    ddir = tmp_path / "2302820_bangor"
    for h, body in (
        ("h_dist", "Welcome to Bangor Public Schools."),
        ("h_hwy", "Bangor Highway"),
        ("h_high", "Bangor High starts at 8:00 AM."),
        ("h_nl", "Bangor\nHigh starts at 8:00 AM."),
    ):
        rdir = ddir / "captures" / h
        rdir.mkdir(parents=True)
        (rdir / "page.txt").write_text(body)
    (ddir / "discovery.json").write_text(json.dumps({
        "district_id": "2302820", "name": "Bangor Public Schools", "state": "ME",
        "schools": [{"school": "Bangor High School", "bands": ["high"]}],
    }))
    processed = {
        h: {"hash": h, "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": 40, "n_times": 0, "usable": True}]}
        for h in ("h_dist", "h_hwy", "h_high", "h_nl")
    }
    monkeypatch.setattr(paths, "RAW_CAPTURES", tmp_path)

    keys, kb = DS.roster_of(ddir.name)
    quals = DS.roster_qualifiers_of(ddir.name)
    assert keys == ["bangor"] and kb == {"bangor": {"high"}}
    assert DS.rederive_hits(ddir.name, "h_dist", keys, processed, quals) == []
    assert DS.rederive_hits(ddir.name, "h_hwy", keys, processed, quals) == []
    hits_high = DS.rederive_hits(ddir.name, "h_high", keys, processed, quals)
    assert hits_high == ["bangor"]
    assert DS.rederive_hits(ddir.name, "h_nl", keys, processed, quals) == ["bangor"]
    assert SM.norm_school("Bangor High School") in hits_high

    # Replay (both all_text and full_all) respects file boundaries and deduplicates hits across files
    for h, file_bodies in (
        ("h_split_ab", [("a.txt", "Welcome to Bangor"), ("b.txt", "High priority notices")]),
        ("h_split_ba", [("b.txt", "High priority notices"), ("a.txt", "Welcome to Bangor")]),
        ("h_dup", [("a.txt", "Bangor High"), ("b.txt", "Bangor High")]),
    ):
        rdir = ddir / "captures" / h
        rdir.mkdir(parents=True)
        for fn, txt in file_bodies:
            (rdir / fn).write_text(txt)
        processed[h] = {
            "hash": h,
            "texts": [{"source": "txt", "text_file": fn, "n_chars": len(txt), "n_times": 0, "usable": True}
                      for fn, txt in file_bodies],
        }
    for h in ("h_split_ab", "h_split_ba"):
        assert DS.rederive_hits(ddir.name, h, keys, processed, quals) == [], h
        assert RC.rederive_full(ddir.name, h, keys, processed, quals) == [], h
    assert DS.rederive_hits(ddir.name, "h_dup", keys, processed, quals) == ["bangor"]
    assert RC.rederive_full(ddir.name, "h_dup", keys, processed, quals) == ["bangor"]

    roster = {"high": [{"school_id": "B1", "name": "Bangor High School"}]}
    _, named_ids, _ = RC.make_ident({"2302820": roster})
    assert named_ids("2302820", "bangor") == {"B1"}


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
    assert mod.SM is SM and mod.BS is BS                # the production functions, imported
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
