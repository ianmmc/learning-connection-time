"""Stage 4 timing is audit-only: no extra representations or changed text."""
import json
from pathlib import Path
import runpy

import pytest

from infrastructure.acquisition.stage4_process import process_stage4 as C4


def test_timed_receipt_preserves_original_bytes(tmp_path, monkeypatch):
    def fail(_):
        raise ValueError("broken")

    directory = tmp_path / "captures" / "h"
    directory.mkdir(parents=True)
    files = {"pdf": "p.pdf", "txt": "original.txt", "png": "p.png", "bin": "i.jpg"}
    for name in files.values():
        (directory / name).touch()
    rec = {"url": "bell-schedule", "hash": "h", "ok": True, "files": files}
    district = {"dir": tmp_path, "captures": [rec]}
    readers = [lambda _: "a" * 120, lambda _: "", fail, lambda _: ""]
    monkeypatch.setattr(C4, "PDF_TOOLS", [(name, fn) for (name, _), fn in
                                        zip(C4.PDF_TOOLS, readers, strict=True)])
    monkeypatch.setattr(C4, "run_tesseract", lambda _: "")
    monkeypatch.setattr(C4, "rasterize", lambda *_: ["page"])
    monkeypatch.setattr(C4, "run_tesseract_multi", lambda _: "")
    ticks = iter(t for i in range(1, 9) for t in (i * 10000000, i * 11000000))
    monkeypatch.setattr(C4, "monotonic_ns", lambda: next(ticks))
    receipt = C4.write_processed(district, C4.process_district(district)).read_bytes()
    records = json.loads(receipt)
    entries = records[0]["texts"]

    def original(source, filename, size=0):
        return {"source": source, "text_file": filename, "n_chars": size, "n_times": 0,
                "usable": bool(size)}

    expected = [{"url": "bell-schedule", "hash": "h", "usable": True, "texts": [
        original("txt", "original.txt"),
        original("pdftotext", "pdftotext.txt", 120),
        original("pdfplumber_lines", "pdfplumber_lines.txt"),
        dict(original("camelot_stream", None), error="ValueError: broken"),
        original("camelot_hybrid", "camelot_hybrid.txt"),
        original("tesseract_screenshot", "tesseract_screenshot.txt"),
        original("tesseract_image", "tesseract_image.txt"),
        original("tesseract_raster", "tesseract_raster.txt"),
    ], "fidelity": ["time_blind"]}]
    assert receipt == json.dumps(records, indent=2).encode()
    assert [entry.pop("elapsed_ms", None) for entry in entries] == [None, 1, 2, 3, 4, 5, 6, 8]
    assert entries[-1].pop("rasterize_elapsed_ms") == 7
    assert json.dumps(records, indent=2).encode() == json.dumps(expected, indent=2).encode()
    assert (directory / "pdftotext.txt").read_bytes() == b"a" * 120


@pytest.mark.parametrize("raises", [False, True])
def test_raster_failure_does_not_charge_ocr(tmp_path, monkeypatch, raises):
    def rasterize(*_):
        if raises:
            raise ValueError("broken")
        return []

    (tmp_path / "p.pdf").touch()
    monkeypatch.setattr(C4, "PDF_TOOLS", [])
    monkeypatch.setattr(C4, "rasterize", rasterize)
    rec = {"url": "u", "hash": "h", "files": {"pdf": "p.pdf"}}
    entry, = C4.process_record(rec, tmp_path)["texts"]
    assert entry["rasterize_elapsed_ms"] > 0
    assert "elapsed_ms" not in entry
    assert entry["error"] == ("ValueError: broken" if raises else "pdftoppm produced no pages")


def load_report():
    script = (Path(__file__).resolve().parents[1] / "docs/technical-notes/"
              "production-quality-control-research/2026-12-29-stage4-cost-measure.py")
    return runpy.run_path(str(script))["report"]


def test_report_matches_cost_to_yield(tmp_path, capsys):
    report = load_report()
    directory = tmp_path / "district" / "captures" / "h"
    directory.mkdir(parents=True)
    receipt = tmp_path / "district" / "processed.json"
    legacy = {"hash": "h", "texts": [{"source": "pdftotext", "text_file": "old"}]}
    receipt.write_text(json.dumps([legacy]))
    report(tmp_path)
    assert "NOTHING MEASURED" in capsys.readouterr().out

    entries = []
    for source, ms, text in [
        ("pdftotext", 4, "8:00 8:00"),
        ("pdfplumber_lines", 10, "9:00"),
        ("camelot_stream", 20, "9:00"),
        ("camelot_hybrid", 30, "10:00 11:00"),
        ("tesseract_raster", 6, "12:00"),
        ("tesseract_image", 3, "8:00 7:00"),
    ]:
        (directory / source).write_text(text)
        entries.append({"source": source, "elapsed_ms": ms, "text_file": source})
    entries[4]["rasterize_elapsed_ms"] = 90
    failed = {"hash": "bad", "texts": [{"source": "pdftotext", "elapsed_ms": 100,
                                        "error": "timeout", "text_file": None}]}
    receipt.write_text(json.dumps([legacy, failed, {"hash": "h", "texts": entries}]))
    report(tmp_path)
    output = capsys.readouterr().out
    assert "pdftotext 2 104.000 52.000 100.000" in output
    assert "rasterize 1 90.000 90.000 90.000" in output
    assert "tesseract_image 3.000 1 3.000" in output
    assert output.split("ms_saved_per_time_lost\n")[-1].splitlines()[:6] == [
        "camelot_stream 20.000 0 no loss",
        "pdfplumber_lines 10.000 0 no loss",
        "camelot_hybrid 30.000 2 15.000",
        "tesseract_raster 6.000 1 6.000",
        "pdftotext 4.000 1 4.000",
        "combined 60.000 3 20.000",
    ]


def measure(tmp_path, capsys, sources, text="8:00 AM - 3:00 PM", extra=()):
    directory = tmp_path / "district" / "captures" / "h"
    directory.mkdir(parents=True)
    entries = list(extra)
    for source in sources:
        (directory / source).write_text(text)
        entries.append({"source": source, "elapsed_ms": 15, "text_file": source})
    (tmp_path / "district" / "processed.json").write_text(
        json.dumps([{"hash": "h", "texts": entries}]))
    load_report()(tmp_path)
    return capsys.readouterr().out


def pdf_sources():
    return [name for name, _ in C4.PDF_TOOLS] + ["tesseract_raster"]


def test_failed_image_is_only_an_attempt(tmp_path, capsys):
    failed = {"source": "tesseract_image", "elapsed_ms": 60000,
              "text_file": None, "error": "TimeoutExpired: 60s"}
    output = measure(tmp_path, capsys, [], extra=[failed])
    assert "tesseract_image 1 60000.000" in output
    assert "tesseract_image: NOTHING MEASURED" in output
    assert "no loss" not in output


def test_missing_sibling_preserves_pdf_pair(tmp_path, capsys):
    output = measure(tmp_path, capsys, pdf_sources() + ["tesseract_screenshot"],
                     extra=[{"source": "txt", "text_file": "missing_page.txt"}])
    assert "district/h unreadable txt (missing_page.txt)" in output
    assert "tesseract_screenshot comparisons skipped: 1" in output
    assert "Paired PDFs: 1; observed clock times: 2" in output
    assert "combined 45.000 0 no loss" in output
    assert "Images vs" not in output


def test_no_clock_times_is_not_no_loss(tmp_path, capsys):
    output = measure(tmp_path, capsys, pdf_sources() + ["tesseract_image"], "Portal login")
    assert "Paired PDFs: 1; observed clock times: 0" in output
    assert "NOTHING MEASURED — paired PDFs contain zero clock times" in output
    assert "tesseract_image: NOTHING MEASURED" in output
    assert "no loss" not in output


@pytest.mark.parametrize("remaining", [1, 3])
def test_combined_tracks_retired_tools(tmp_path, capsys, monkeypatch, remaining):
    monkeypatch.setattr(C4, "PDF_TOOLS", C4.PDF_TOOLS[:remaining])
    output = measure(tmp_path, capsys, pdf_sources())
    assert "Paired PDFs: 1" in output
    if remaining == 1:
        assert "combined" not in output
    else:
        assert "combined 30.000 0 no loss" in output
        assert "combined = camelot_stream + pdfplumber_lines" in output
