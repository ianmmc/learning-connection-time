"""#40: NCES file lookups in common/school_sampling.py -- the fast-path filename slice for
'YYYY_YY' years (was year[7:9] == '', so the glob fallback always ran) and a clear
FileNotFoundError (not a bare StopIteration) when neither the fast path nor the glob hits."""
import pytest

from infrastructure.acquisition.common import school_sampling as SS


@pytest.fixture
def nces(tmp_path, monkeypatch):
    monkeypatch.setattr(SS, "_NCES_DIR", tmp_path)
    return tmp_path


def test_sch_file_fast_path_uses_the_yyyy_yy_slice(nces):
    d = nces / "2024_25"
    d.mkdir()
    fast = d / "ccd_sch_029_2425_w_1a_073025.csv"   # year[2:4]+year[5:7] == '2425'
    fast.write_text("x")
    # what the old year[7:9]=='' slice would have looked for -- must NOT be preferred
    (d / "ccd_sch_029_24_w_1a_073025.csv").write_text("x")
    assert SS._sch_file("2024_25") == fast


def test_sch_file_glob_fallback_still_works(nces):
    d = nces / "2023_24"
    d.mkdir()
    only = d / "ccd_sch_029_2324_w_1a_073124.csv"   # different vintage suffix -> fast path misses
    only.write_text("x")
    assert SS._sch_file("2023_24") == only


def test_sch_file_missing_raises_clear_error_not_stopiteration(nces):
    (nces / "2023_24").mkdir()   # empty dir: fast path AND glob both miss
    with pytest.raises(FileNotFoundError, match=r"ccd_sch_029.*2023_24"):
        SS._sch_file("2023_24")


def test_virtual_file_same_slice_and_error(nces):
    d = nces / "2024_25"
    d.mkdir()
    fast = d / "ccd_sch_129_2425_w_1a_073025.csv"
    fast.write_text("x")
    assert SS._virtual_file("2024_25") == fast
    (nces / "2023_24").mkdir()
    with pytest.raises(FileNotFoundError, match="ccd_sch_129"):
        SS._virtual_file("2023_24")


def test_lea_file_missing_raises_filenotfound_not_systemexit(nces):
    # Epic-#499 review round (altitude): a missing/ambiguous CCD file is an ordinary
    # FileNotFoundError like the _sch_file/_virtual_file siblings — the old SystemExit slipped
    # past every best-effort `except Exception` guard downstream.
    (nces / "2024_25").mkdir()
    with pytest.raises(FileNotFoundError, match="ccd_lea_029"):
        SS._lea_file("2024_25")


@pytest.mark.parametrize("lo,hi,expected", [
    ("KG", "06", {"elementary"}),
    ("PK", "06", {"elementary"}),
    ("05", "08", {"middle"}),
    ("05", "12", {"middle", "high"}),
])
def test_rule7_matching_spans(nces, monkeypatch, lo, hi, expected):
    """#1365: a district with one matching school claims no phantom band."""
    from infrastructure.acquisition.stage1_queue import queue_batch as Q

    d = nces / "2024_25"
    d.mkdir()
    (d / "ccd_lea_029_test.csv").write_text(
        f"LEAID,SY_STATUS_TEXT,GSLO,GSHI\nZZ01365,Open,{lo},{hi}\n")
    school = {"school_id": "synthetic", "gslo": lo, "gshi": hi}
    monkeypatch.setattr(SS, "_district_schools", lambda year: {"ZZ01365": [school]})
    monkeypatch.setattr(Q, "load_ctc_ids", lambda: set())
    monkeypatch.setattr(Q, "load_enrollment", lambda: {"ZZ01365": 100})

    pool, _, gaps = Q.eligible_pool("2024_25", {"districts": {}})
    assert gaps == []
    assert pool["ZZ01365"]["claimed_bands"] == expected


def test_charter_lookup_collision_never_drops_a_yes(nces):
    # Epic-#499 review round: norm_school strips NCES abbreviation tails, so two sibling
    # schools can collide on one key ('Roosevelt El' / 'Roosevelt Sch') — the charter tag must
    # survive the collision in BOTH row orders (REQ-060: tag charters, never exclude).
    d = nces / "2024_25"
    d.mkdir()
    f = d / "ccd_sch_029_2425_w_1a_073025.csv"
    f.write_text(
        "LEAID,SY_STATUS,SCH_NAME,CHARTER_TEXT\n"
        "0100001,1,Roosevelt El,Yes\n"
        "0100001,1,Roosevelt Sch,No\n"          # same norm key, charter tag first
        "0100001,1,Liberty Bell,No\n"
        "0100001,1,Liberty Bell El Sch,Yes\n")  # same norm key, charter tag second
    look = SS.charter_lookup("0100001", year="2024_25")
    assert look["roosevelt"] == "Yes"
    assert look["liberty bell"] == "Yes"


def test_facility_name_flags_matches_facility_names_only():
    """#222 — the gate@1 flag-for-review heuristic: facility-type name tokens (juvenile/detention/
    correctional) flag; ordinary school names never do. NCES mis-codes these facilities as
    SCH_TYPE=1 Regular (verified on 2900593 'Jackson County Juvenile Ctr.'), so the name is the
    only signal — hence flag, never hard-exclude."""
    assert SS.facility_name_flags("Jackson County Juvenile Ctr.") == ["facility_name"]
    assert SS.facility_name_flags("Lincoln Detention Education Program") == ["facility_name"]
    assert SS.facility_name_flags("Ozark Correctional Facility School") == ["facility_name"]
    assert SS.facility_name_flags("Metro Youth Center") == ["facility_name"]
    assert SS.facility_name_flags("Jefferson High School") == []
    assert SS.facility_name_flags("Youthful Scholars Academy") == []   # 'youth' alone is NOT a token
    assert SS.facility_name_flags("") == []
    assert SS.facility_name_flags(None) == []
