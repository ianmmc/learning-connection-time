"""Stage 4 tool-runner hardening: #32 (exit-code policy in _run -- nonzero+empty stdout is an
error surfaced on the representation entry; nonzero+substantial stdout is success, the text is
the product) and #45 (raster page cap, per-page OCR tolerance, pdftoppm returncode check +
stale-raster clearing). Every subprocess call is monkeypatched -- no poppler/tesseract needed
(except TestPdftotextPageSeparators, which runs the REAL toolchain and skips where absent)."""
import shutil
import subprocess

import pytest

from infrastructure.acquisition.stage4_process import process_stage4 as C4
from infrastructure.acquisition.stage5_filter import build_signals as BS


def _cp(rc, stdout="", stderr=""):
    return subprocess.CompletedProcess(["x"], rc, stdout=stdout, stderr=stderr)


def test_panel_texts_scored_like_page_in_one_record(tmp_path):
    folder = tmp_path / "captures" / "fixture"
    folder.mkdir(parents=True)
    files = {"txt": "page.txt"}
    (folder / "page.txt").write_text("Short")
    for i, body in enumerate(["School begins 8:50, dismissed 3:50. " * 5, "7:50"], 1):
        for ext in ("html", "txt", "pdf", "png"):
            name = f"panel-{i}.{ext}"
            files[f"panel-{i}_{ext}"] = name
            (folder / name).write_text(body)
    rec = {"url": "https://fixture.test/", "hash": "fixture", "ok": True, "files": files}
    district = {"dir": tmp_path, "captures": [rec]}
    assert C4.check_file_consistency(district) == []
    result, = C4.process_district(district)
    assert [(t["source"], t["text_file"], t["usable"], t["n_times"]) for t in result["texts"]] == [
        ("txt", "page.txt", False, 0), ("panel-1_txt", "panel-1.txt", True, 10),
        ("panel-2_txt", "panel-2.txt", False, 1)]
    assert result["usable"]


class TestRunExitCodes:
    def test_nonzero_exit_empty_stdout_raises_tool_error(self, monkeypatch):
        monkeypatch.setattr(C4.subprocess, "run", lambda *a, **k: _cp(2, "", "boom went the tool"))
        with pytest.raises(C4.ToolError, match=r"exit 2: boom"):
            C4._run(["pdftotext", "x"])

    def test_nonzero_exit_with_substantial_stdout_is_success_with_text(self, monkeypatch):
        # pdftotext-style: warns on stderr and exits 1, but still emits usable text
        monkeypatch.setattr(C4.subprocess, "run",
                            lambda *a, **k: _cp(1, "School starts at 8:00", "Syntax Warning"))
        assert C4._run(["pdftotext", "x"]) == "School starts at 8:00"

    def test_zero_exit_empty_stdout_is_plain_empty(self, monkeypatch):
        monkeypatch.setattr(C4.subprocess, "run", lambda *a, **k: _cp(0, "", ""))
        assert C4._run(["tesseract", "x"]) == ""

    def test_crashed_tool_records_error_entry_in_process_record(self, monkeypatch, tmp_path):
        """The old _run returned '' on a crash, so the representation entry read as a
        non-errored empty text (#32) -- it must carry `error` instead."""
        (tmp_path / "page.pdf").write_bytes(b"%PDF")
        monkeypatch.setattr(C4.subprocess, "run", lambda *a, **k: _cp(127, "", "not found"))
        monkeypatch.setattr(C4, "PDF_TOOLS", [("pdftotext", C4.run_pdftotext)])
        out = C4.process_record({"url": "u", "hash": "h", "ok": True,
                                 "files": {"pdf": "page.pdf"}}, tmp_path)
        entry = {t["source"]: t for t in out["texts"]}["pdftotext"]
        assert entry["error"].startswith("ToolError: exit 127")
        assert entry["usable"] is False and entry["text_file"] is None


class TestRasterize:
    def test_stale_rasters_cleared_and_returncode_checked(self, monkeypatch, tmp_path):
        (tmp_path / "raster_p1.png").write_bytes(b"stale from a prior failed run")
        monkeypatch.setattr(C4.subprocess, "run", lambda *a, **k: _cp(1, "", "pdftoppm blew up"))
        with pytest.raises(C4.ToolError, match="pdftoppm exit 1"):
            C4.rasterize(tmp_path / "x.pdf", tmp_path)
        assert not (tmp_path / "raster_p1.png").exists()   # stale raster not resurrected

    def test_partial_pages_on_nonzero_exit_are_kept(self, monkeypatch, tmp_path):
        def fake(cmd, **k):
            (tmp_path / "raster_p1.png").write_bytes(b"new")
            return _cp(3, "", "died on page 2")
        monkeypatch.setattr(C4.subprocess, "run", fake)
        assert [p.name for p in C4.rasterize(tmp_path / "x.pdf", tmp_path)] == ["raster_p1.png"]

    def test_page_cap_passed_to_pdftoppm(self, monkeypatch, tmp_path):
        seen = {}

        def fake(cmd, **k):
            seen["cmd"] = cmd
            return _cp(0)
        monkeypatch.setattr(C4.subprocess, "run", fake)
        C4.rasterize(tmp_path / "x.pdf", tmp_path)
        i = seen["cmd"].index("-l")
        assert seen["cmd"][i + 1] == str(C4.OCR_RASTER_PAGE_CAP)


class TestTesseractMulti:
    def test_per_page_error_tolerance(self, monkeypatch, tmp_path):
        """One page's timeout must not discard the other pages' text (#45)."""
        pages = [tmp_path / f"raster_p{i}.png" for i in (1, 2, 3)]

        def ocr(p):
            if p.name == "raster_p2.png":
                raise subprocess.TimeoutExpired("tesseract", 60)
            return f"text {p.name}"
        monkeypatch.setattr(C4, "run_tesseract", ocr)
        out = C4.run_tesseract_multi(pages)
        assert "text raster_p1.png" in out and "text raster_p3.png" in out
        assert "[ocr failed: raster_p2.png: TimeoutExpired" in out

    def test_page_cap_bounds_the_ocr_and_records_a_note(self, monkeypatch, tmp_path):
        monkeypatch.setattr(C4, "OCR_RASTER_PAGE_CAP", 2)
        calls = []
        monkeypatch.setattr(C4, "run_tesseract",
                            lambda p: calls.append(p.name) or f"t {p.name}")
        pages = [tmp_path / f"raster_p{i}.png" for i in range(1, 6)]
        out = C4.run_tesseract_multi(pages)
        assert calls == ["raster_p1.png", "raster_p2.png"]
        assert "3 page(s) beyond 2 not OCR'd" in out

    @pytest.mark.parametrize("n_pages", [1, 2, 3])
    def test_all_pages_failing_raises_tool_error(self, monkeypatch, tmp_path, n_pages):
        """#1371 — when every page raises, failure notes must not be returned as text."""
        pages = [tmp_path / f"raster_p{i}.png" for i in range(1, n_pages + 1)]

        def fail(p):
            raise subprocess.TimeoutExpired(["tesseract", str(p), "stdout"], 60)

        monkeypatch.setattr(C4, "run_tesseract", fail)
        with pytest.raises(C4.ToolError, match=rf"all {n_pages} page\(s\) failed OCR.*raster_p1\.png"):
            C4.run_tesseract_multi(pages)

    def test_all_capped_pages_failing_raises_tool_error(self, monkeypatch, tmp_path):
        """#1371 — when every attempted page up to OCR_RASTER_PAGE_CAP fails, raise ToolError."""
        monkeypatch.setattr(C4, "OCR_RASTER_PAGE_CAP", 2)
        pages = [tmp_path / f"raster_p{i}.png" for i in range(1, 5)]
        monkeypatch.setattr(C4, "run_tesseract",
                            lambda p: (_ for _ in ()).throw(C4.ToolError("exit 1: boom")))
        with pytest.raises(C4.ToolError, match=r"all 2 page\(s\) failed OCR"):
            C4.run_tesseract_multi(pages)

    def test_all_pages_failing_in_process_record_preserves_visual_text_gap(self, monkeypatch, tmp_path):
        """#1371 caller test — all-page OCR failure must surface as usable=False with error,
        0 recovered chars, no_usable_text_any outcome, and visual_text_gap=True in Stage 5."""
        (tmp_path / "page.pdf").write_bytes(b"%PDF")
        pages = [tmp_path / f"raster_p{i}.png" for i in (1, 2, 3)]
        for p in pages:
            p.write_bytes(b"\x89PNG")

        # Scanned PDF: text tools recover nothing, and every rasterized page fails OCR.
        monkeypatch.setattr(C4, "PDF_TOOLS", [("pdftotext", lambda _: "")])
        monkeypatch.setattr(C4, "rasterize", lambda pdf, out_dir: pages)

        def fail_ocr(p):
            raise subprocess.TimeoutExpired(["tesseract", str(p), "stdout"], 60)

        monkeypatch.setattr(C4, "run_tesseract", fail_ocr)
        monkeypatch.setattr(BS, "pdf_page_texts", lambda _: [])

        files = {"pdf": "page.pdf"}
        out = C4.process_record(
            {"url": "https://x.org/bell-schedule", "hash": "h", "ok": True, "files": files},
            tmp_path,
        )
        entry = {t["source"]: t for t in out["texts"]}["tesseract_raster"]
        assert entry["usable"] is False
        assert entry["error"].startswith("ToolError: all 3 page(s) failed OCR")
        assert entry["text_file"] is None
        assert entry["n_chars"] == 0
        assert not (tmp_path / "tesseract_raster.txt").exists()
        assert out["usable"] is False
        assert "fidelity" not in out
        assert C4.compute_outcome([out]) == "no_usable_text_any"

        sig, _, _ = BS.compute_signals(tmp_path, out["texts"], [], files)
        assert sig["max_text_chars"] == 0
        assert sig["visual_text_gap"] is True


@pytest.mark.skipif(
    not (shutil.which("gs") and shutil.which("pdftotext")),
    reason="needs ghostscript + poppler (the Stage-4 toolchain)")
class TestPdftotextPageSeparators:
    """The #522 console's bookmark→PDF-page map splits Stage-4's pdftotext output on \\f — pin that
    real `pdftotext -layout` emits ONE form-feed per page with page content BEFORE its \\f, so the
    client-side rule `page = (form-feeds strictly before offset) + 1` stays deterministic. If a
    poppler upgrade ever changes \\f emission, this fails instead of bookmarks silently mislabeling
    pages (the map is otherwise tied to the server by nothing)."""

    def test_layout_output_carries_one_formfeed_per_page(self, tmp_path):
        pdf = tmp_path / "three.pdf"
        subprocess.run(
            ["gs", "-q", "-o", str(pdf), "-sDEVICE=pdfwrite", "-c",
             "/Helvetica findfont 12 scalefont setfont "
             "72 720 moveto (page one 8:00 am) show showpage "
             "72 720 moveto (page two dismissal 3:15 pm) show showpage "
             "72 720 moveto (page three) show showpage"],
            check=True, capture_output=True)
        text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"],
                              check=True, capture_output=True, text=True).stdout
        assert text.count("\f") == 3, "one \\f per page (including a trailing one)"
        # The client rule: page N's content precedes the Nth \f — "dismissal" (page 2) has exactly 1 \f before it.
        assert text[:text.index("\f")].count("page one") == 1
        assert text[:text.index("dismissal")].count("\f") == 1


class TestMalformedManifestTolerance:
    """#351 — a non-string files{} value (hand-edited/corrupt captures.json; Stage 3 never
    writes one) degrades to representation-absent / a reported inconsistency, never a crash."""

    def test_process_record_drops_non_string_files_values(self, tmp_path):
        out = C4.process_record({"url": "u", "hash": "h", "ok": True,
                                 "files": {"bin": None, "pdf": 123, "txt": ""}}, tmp_path)
        assert out["texts"] == []   # nothing crashed; nothing claimed

    def test_check_file_consistency_reports_non_string_entry_instead_of_crashing(self, tmp_path):
        district = {"dir": tmp_path,
                    "captures": [{"url": "u", "hash": "h", "ok": True, "files": {"bin": None}}]}
        problems = C4.check_file_consistency(district)
        assert len(problems) == 1 and "non-string files entry" in problems[0]


class TestTimeBlindFidelity:
    """#518 — the SILENT capture-fidelity shape: a schedule-promising URL whose usable reps
    all recovered zero clock times gets fidelity=['time_blind']. Assertion is on the URL
    (capture metadata), never the text — text-aboutness stays Stage 5's (is_usable docstring)."""

    FILLER = "Our district is committed to student success and community engagement. " * 4

    def _rec(self, tmp_path, url, text, final_url=None):
        (tmp_path / "page.txt").write_text(text)
        rec = {"url": url, "hash": "h", "ok": True, "files": {"txt": "page.txt"}}
        if final_url:
            rec["final_url"] = final_url
        return C4.process_record(rec, tmp_path)

    def test_schedule_url_with_zero_times_is_flagged(self, tmp_path):
        out = self._rec(tmp_path, "https://x.org/about-us/bell-schedule", self.FILLER)
        assert out["usable"] is True and out["fidelity"] == ["time_blind"]

    def test_times_present_means_no_flag(self, tmp_path):
        out = self._rec(tmp_path, "https://x.org/bell-schedule",
                        self.FILLER + " Breakfast 8:55 AM, dismissal 3:43 PM.")
        assert "fidelity" not in out

    def test_non_schedule_url_with_zero_times_is_not_flagged(self, tmp_path):
        out = self._rec(tmp_path, "https://x.org/news/article-42", self.FILLER)
        assert "fidelity" not in out

    def test_unusable_record_is_not_flagged_its_failure_is_already_visible(self, tmp_path):
        out = self._rec(tmp_path, "https://x.org/bell-schedule", "tiny")
        assert out["usable"] is False and "fidelity" not in out

    def test_post_redirect_final_url_asserting_a_schedule_counts(self, tmp_path):
        out = self._rec(tmp_path, "https://x.org/documents/716886", self.FILLER,
                        final_url="https://x.org/documents/bus-%26-bell-schedules/716886")
        assert out["fidelity"] == ["time_blind"]

    def test_percent_encoded_separator_still_matches(self, tmp_path):
        """Review-round-2 fix: SCHED_URL_RE's `[-_ ]?` character class can only ever consume a
        single literal char, never a real 3-char percent-encoded separator like %20 -- a raw
        regex match on 'Bell%20Schedule%20pdf.pdf' (a real in-corpus filename, per the 2026-07-19
        combined-diff review) would silently miss it. sched_url_matches() unquotes first."""
        out = self._rec(tmp_path, "https://x.org/file/Bell%20Schedule%20pdf.pdf", self.FILLER)
        assert out["fidelity"] == ["time_blind"]
        assert C4.sched_url_matches("https://x.org/file/Bell%20Schedule%20pdf.pdf") is True
        assert C4.sched_url_matches(None) is False

    def test_spurious_time_in_an_unusable_rep_does_not_suppress_the_flag(self, tmp_path):
        """Review fix: the gate reads USABLE reps only -- a garbled below-bar OCR rep whose
        noise happens to contain '12:00' must not hide a genuinely time-blind usable capture."""
        (tmp_path / "page.txt").write_text(self.FILLER)          # usable, zero times
        (tmp_path / "extra.txt").write_text("g@rb1e 12:00 x")    # < USABLE_MIN_CHARS -> unusable, 1 time
        out = C4.process_record({"url": "https://x.org/bell-schedule", "hash": "h", "ok": True,
                                 "files": {"txt": "page.txt", "md": "extra.txt"}}, tmp_path)
        assert out["usable"] is True and out["fidelity"] == ["time_blind"]
