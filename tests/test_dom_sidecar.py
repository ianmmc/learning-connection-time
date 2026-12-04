"""#864 DOM sidecar reader (common/dom_sidecar.py) — DB-free.

The parity table tests/fixtures/dom_sidecar/parity_cases.json is shared with
infrastructure/scraper/capture_dom_sidecar.test.mjs, which renders each case through the production
late read and commits the resulting capture dir (flat files + page.dom.json.gz) as
tests/fixtures/dom_sidecar/<name>/. Here the Python-derived views must reproduce those flat files and
meet the case expectations; the Node suite fails if the committed dirs go stale.
"""
import gzip
import json
from pathlib import Path

import pytest

from infrastructure.acquisition.common import dom_sidecar as DS
from infrastructure.acquisition.stage4_process.process_stage4 import TIME_RE

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dom_sidecar"
CASES = json.loads((FIXTURES / "parity_cases.json").read_text())["cases"]


def _has_time(text):
    return bool(TIME_RE.search(text))


def _flat(d: Path, name: str) -> str:
    p = d / name
    return p.read_text() if p.exists() else ""


def _write(d: Path, doc) -> None:
    with gzip.open(d / DS.SIDECAR_FILE, "wt", encoding="utf-8") as f:
        json.dump(doc, f)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_parity_views_equal_flat_files(case):
    d = FIXTURES / case["name"]
    sc = DS.load(d)
    assert DS.is_present(sc), sc
    # Property 8: full is the persisted late read; main is a subset of full.
    assert DS.page_text(sc) == _flat(d, "page.txt")
    assert DS.main_text(sc) == _flat(d, "page.main.txt")
    for line in filter(None, (ln.strip() for ln in DS.main_text(sc).splitlines())):
        assert line in sc["main_frame"]["full"]
    chrome = DS.chrome_text(sc)
    for seg in ("header", "footer", "nav"):
        assert chrome[seg] == _flat(d, f"page.{seg}.txt")


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_parity_case_expectations(case):
    sc = DS.load(FIXTURES / case["name"])
    exp = case["expect"]
    page, main, hidden = DS.page_text(sc), DS.main_text(sc), DS.hidden_panel_text(sc, _has_time)
    for s in exp["main_contains"]:
        assert s in main
    for s in exp["main_excludes"]:
        assert s not in main
    for s in exp.get("page_contains", []):
        assert s in page
    for seg, needles in exp["chrome"].items():
        for s in needles:
            assert s in DS.chrome_text(sc)[seg]
    for s in exp["hidden_panel_contains"]:
        assert s in hidden, f"{s!r} missing from hidden-panel view"
        assert s not in page, f"{s!r} is visible text, the case is mis-specified"
    for s in exp["hidden_panel_excludes"]:
        assert s not in hidden


def test_hidden_panel_groups_by_hiding_element_in_document_order():
    sc = DS.load(FIXTURES / "hidden_panels")
    groups = DS.hidden_panel_text(sc, _has_time).split("\n\n")
    assert [g.split()[0] for g in groups] == ["Middle", "Elementary", "Early", "Preschool"]


def test_hidden_panel_is_empty_string_when_measured_and_nothing_hidden_has_times():
    assert DS.hidden_panel_text(DS.load(FIXTURES / "chrome_basic"), _has_time) == ""


def test_missing_file_is_absent_and_every_view_is_none(tmp_path):
    sc = DS.load(tmp_path)
    assert sc == {"status": "absent", "reason": "no sidecar file"}
    assert DS.page_text(sc) is None
    assert DS.main_text(sc) is None
    assert DS.chrome_text(sc) is None
    assert DS.hidden_panel_text(sc, _has_time) is None


@pytest.mark.parametrize("raw", [b"not gzip at all", gzip.compress(b"{truncated"), gzip.compress(b"\xff\xfe"),
                                 gzip.compress(b"[1, 2]"), gzip.compress(b"x")[:10]])
def test_corrupt_file_is_absent_never_raises(tmp_path, raw):
    (tmp_path / DS.SIDECAR_FILE).write_bytes(raw)
    sc = DS.load(tmp_path)
    assert sc["status"] == "absent"
    assert sc["reason"].startswith("corrupt")


def test_unknown_version_is_absent(tmp_path):
    _write(tmp_path, {"schema": "dom_sidecar", "version": 99, "status": "ok", "main_frame": {}})
    assert DS.load(tmp_path) == {"status": "absent", "reason": "unsupported version 99"}


def test_a_failed_read_recorded_by_stage3_stays_absent_with_its_reason(tmp_path):
    _write(tmp_path, {"schema": "dom_sidecar", "version": DS.VERSION, "status": "absent",
                      "reason": "segment read failed: segment timed out after 45000ms"})
    sc = DS.load(tmp_path)
    assert not DS.is_present(sc)
    assert "timed out" in sc["reason"]
    assert DS.page_text(sc) is None


def test_page_text_is_none_when_page_txt_holds_the_early_read(tmp_path):
    """#1176: an empty late read leaves page.txt on the early read (text_phase 'early'); the sidecar's
    full is not what page.txt holds, so page_text must not pretend it is."""
    _write(tmp_path, {"schema": "dom_sidecar", "version": DS.VERSION, "status": "ok", "text_phase": "early",
                      "main_frame": {"full": "", "main": "", "nodes": []}, "frames": []})
    sc = DS.load(tmp_path)
    assert DS.is_present(sc)
    assert DS.page_text(sc) is None
    assert DS.main_text(sc) == ""


def test_hidden_table_is_one_group_with_its_label():
    """#1170: grouping on the outermost hider keeps 'Elementary' with its times."""
    groups = DS.hidden_panel_text(DS.load(FIXTURES / "hidden_table"), _has_time).split("\n\n")
    assert groups == ["Elementary\n8:50\n3:50", "Middle\n8:20"]


def test_failed_frame_contributes_no_text_and_cross_origin_frame_text_is_kept():
    sc = {"status": "ok", "text_phase": "final", "main_frame": {"full": "A", "main": "A", "nodes": []},
          "frames": [{"url": "x", "absent": "detached"},
                     {"url": "https://other.example/", "text": "B", "dom": {"skipped": "cross_origin"}}]}
    assert DS.page_text(sc) == "\nA\nB"
    assert DS.hidden_panel_text(sc, _has_time) == ""
