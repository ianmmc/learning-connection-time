"""#1382 — shared catalog health check: retirement, limits drift/unknown, missing window,
delisting, malformed metadata tolerance, fail-open fetch, and all pre-run + doctor callers
(no network; fetcher/urlopen injected)."""
import contextlib
import copy
from datetime import date, timedelta
import io
import json
import logging
import types

import pytest

from infrastructure.acquisition.common import config_loader as CFG
from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.common import model_families as MF
from infrastructure.acquisition.common.model_families import MODEL_WINDOWS
from infrastructure.acquisition.process_governance import stage5_screen as S5S
from infrastructure.acquisition.process_governance import stage6_dispatch as S6D
from infrastructure.acquisition.process_governance import stage7_execute as S7E
from infrastructure.acquisition.process_governance import stage7_run as S7R
from infrastructure.acquisition.stage6_handoff import councils as C6
from infrastructure.acquisition.stage6_handoff import handoff as HND
from infrastructure.acquisition.stage7_extract import openrouter as OR
from infrastructure.scripts.dev import doctor as DOC

M_LITE = "google/gemini-2.5-flash-lite"
M_SMALL = "mistralai/mistral-small-24b-instruct-2501"
M_QWEN = "qwen/qwen3-235b-a22b-2507"
M_LEGACY = "google/gemini-2.5-flash"   # absent from MODEL_WINDOWS
TODAY = date(2026, 12, 29)
_REAL_FETCH = MC.fetch_catalog_entries   # captured at import, before conftest's autouse offline stub


def _entry(model_id: str, *, expiration_date=None, context_length=..., max_out=...,
           supported_parameters=None, canonical_slug=None) -> dict:
    w = MODEL_WINDOWS.get(model_id) or {"context": 128_000, "max_out": 16_384}
    out = {
        "id": model_id,
        "context_length": w["context"] if context_length is ... else context_length,
        "top_provider": {"max_completion_tokens": w["max_out"] if max_out is ... else max_out},
    }
    if expiration_date is not None:
        out["expiration_date"] = expiration_date
    if supported_parameters is not None:
        out["supported_parameters"] = supported_parameters
    if canonical_slug is not None:
        out["canonical_slug"] = canonical_slug
    return out


def _councils(voters=(M_LITE, M_SMALL), judge=M_QWEN):
    return {"low-cost-text": {"id": "low-cost-text", "voters": list(voters), "judge": judge}}


def _healthy_catalog():
    return {m: _entry(m) for m in (M_LITE, M_SMALL, M_QWEN)}


# ------------------------------------------------------------ core findings
def test_healthy_catalog_produces_no_blocking_or_warnings():
    report = MC.check_catalog_health(_councils(), fetcher=_healthy_catalog, today=TODAY)
    assert report["status"] == "checked"
    assert report["blocking"] == []
    assert report["warnings"] == []
    assert report["findings"] == []


def test_delisted_finding_blocks_liveness():
    cat = {M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, today=TODAY)
    assert [f["kind"] for f in report["blocking"]] == ["delisted"]
    assert report["blocking"][0]["model"] == M_LITE
    with pytest.raises(MC.ModelAbsentError, match=M_LITE):
        MC.check_catalog_liveness(_councils(), fetcher=lambda: cat, today=TODAY)


@pytest.mark.parametrize("days,should_block", [(13, True), (14, True), (15, False)])
def test_retirement_boundary_at_13_14_and_15_days(days, should_block):
    exp = (TODAY + timedelta(days=days)).isoformat()
    cat = {M_LITE: _entry(M_LITE, expiration_date=exp), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, today=TODAY)
    ret = [f for f in report["findings"] if f["kind"] == "retirement"]
    assert len(ret) == 1
    assert ret[0]["days_remaining"] == days
    assert ret[0]["expiration_date"] == exp
    if should_block:
        assert ret[0]["severity"] == "block"
        assert report["blocking"] == ret
        with pytest.raises(MC.ModelRetiringError, match=M_LITE):
            MC.check_catalog_liveness(_councils(), fetcher=lambda: cat, today=TODAY)
    else:
        assert ret[0]["severity"] == "warn"
        assert report["blocking"] == []
        warnings = []
        assert MC.check_catalog_liveness(
            _councils(), fetcher=lambda: cat, today=TODAY, warnings_out=warnings,
        ) == "checked"
        assert [w["kind"] for w in warnings] == ["retirement"]


@pytest.mark.parametrize("ts,want_date,want_days,want_sev", [
    # Positive offset (+14:00) crossing back into Jan 12 UTC -> identical instant to 2027-01-12T10:30:00Z
    ("2027-01-13T00:30:00+14:00", "2027-01-12", 14, "block"),
    ("2027-01-12T10:30:00Z", "2027-01-12", 14, "block"),
    # Negative offset (-08:00) crossing forward into Jan 13 UTC -> identical instant to 2027-01-13T07:30:00Z
    ("2027-01-12T23:30:00-08:00", "2027-01-13", 15, "warn"),
    ("2027-01-13T07:30:00Z", "2027-01-13", 15, "warn"),
    # Bare calendar date used literally; naive datetime treated as UTC
    ("2027-01-12", "2027-01-12", 14, "block"),
    ("2027-01-13", "2027-01-13", 15, "warn"),
    ("2027-01-12T23:30:00", "2027-01-12", 14, "block"),
    ("2027-01-13T00:30:00", "2027-01-13", 15, "warn"),
])
def test_retirement_timestamps_convert_aware_offsets_to_utc_at_boundary(ts, want_date, want_days, want_sev):
    cat = {M_LITE: _entry(M_LITE, expiration_date=ts), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, today=TODAY)
    [rf] = [f for f in report["findings"] if f["kind"] == "retirement"]
    assert rf["expiration_date"] == want_date
    assert rf["days_remaining"] == want_days
    assert rf["severity"] == want_sev


def test_limits_drift_distinguishes_changed_and_unknown():
    cat = {
        M_LITE: {"id": M_LITE, "context_length": 500_000},   # context changed; top_provider omitted -> max_out unknown
        M_SMALL: _entry(M_SMALL, max_out=8_192),
        M_QWEN: _entry(M_QWEN),
    }
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, today=TODAY)
    assert report["blocking"] == []
    by_m = {f["model"]: f for f in report["warnings"] if f["kind"] == "limits_drift"}
    assert set(by_m) == {M_LITE, M_SMALL}
    assert by_m[M_LITE]["drifts"]["context"] == {
        "status": "changed", "configured": MODEL_WINDOWS[M_LITE]["context"], "catalog": 500_000,
    }
    assert by_m[M_LITE]["drifts"]["max_out"] == {
        "status": "unknown", "configured": MODEL_WINDOWS[M_LITE]["max_out"], "catalog": None,
    }
    assert "max_out 65535->unknown" in by_m[M_LITE]["message"]
    assert by_m[M_SMALL]["drifts"]["max_out"]["status"] == "changed"
    assert by_m[M_SMALL]["drifts"]["max_out"]["catalog"] == 8_192
    # Integration drift detector reuses the exact same compare_entry_limits helper.
    assert MC.compare_entry_limits(cat[M_LITE], MODEL_WINDOWS[M_LITE]) == by_m[M_LITE]["drifts"]


def test_malformed_optional_fields_and_rows_are_ignored_without_hiding_real_findings(monkeypatch, caplog):
    payload = {
        "data": [
            "not-a-mapping-row",
            {"id": M_LITE, "top_provider": "oops", "canonical_slug": ["oops"],
             "context_length": "bad", "expiration_date": 12345},
            {"id": M_SMALL, "expiration_date": (TODAY + timedelta(days=5)).isoformat(),
             "context_length": MODEL_WINDOWS[M_SMALL]["context"],
             "top_provider": {"max_completion_tokens": MODEL_WINDOWS[M_SMALL]["max_out"]}},
            # M_QWEN intentionally omitted -> must still be reported as delisted
        ]
    }
    raw_bytes = json.dumps(payload).encode()
    monkeypatch.setattr(MC, "fetch_catalog_entries", _REAL_FETCH)
    monkeypatch.setattr(MC.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(raw_bytes))

    with caplog.at_level(logging.WARNING, logger=MC.log.name):
        report = MC.check_catalog_health(_councils(), today=TODAY)
    assert report["status"] == "checked"
    blocking = {(f["kind"], f["model"]) for f in report["blocking"]}
    assert ("delisted", M_QWEN) in blocking
    assert ("retirement", M_SMALL) in blocking
    assert any("non-mapping row" in r.message for r in caplog.records)
    assert any("top_provider" in r.message for r in caplog.records)
    assert any("canonical_slug" in r.message for r in caplog.records)


def test_duplicate_ids_keep_earliest_expiration_and_slug_only_rows_are_indexed(monkeypatch):
    payload = {
        "data": [
            {"id": M_LITE, "expiration_date": (TODAY + timedelta(days=10)).isoformat(),
             "context_length": MODEL_WINDOWS[M_LITE]["context"],
             "top_provider": {"max_completion_tokens": MODEL_WINDOWS[M_LITE]["max_out"]}},
            {"id": M_LITE,   # undated duplicate later in payload must not overwrite retirement
             "context_length": MODEL_WINDOWS[M_LITE]["context"],
             "top_provider": {"max_completion_tokens": MODEL_WINDOWS[M_LITE]["max_out"]}},
            {"id": M_SMALL, "expiration_date": (TODAY + timedelta(days=30)).isoformat(),
             "context_length": MODEL_WINDOWS[M_SMALL]["context"],
             "top_provider": {"max_completion_tokens": MODEL_WINDOWS[M_SMALL]["max_out"]}},
            {"id": M_SMALL, "expiration_date": (TODAY + timedelta(days=7)).isoformat(),
             "context_length": MODEL_WINDOWS[M_SMALL]["context"],
             "top_provider": {"max_completion_tokens": MODEL_WINDOWS[M_SMALL]["max_out"]}},
            {"canonical_slug": M_QWEN,   # slug-only row without 'id' must not cause false delisting
             "context_length": MODEL_WINDOWS[M_QWEN]["context"],
             "top_provider": {"max_completion_tokens": MODEL_WINDOWS[M_QWEN]["max_out"]}},
        ]
    }
    raw_bytes = json.dumps(payload).encode()
    monkeypatch.setattr(MC, "fetch_catalog_entries", _REAL_FETCH)
    monkeypatch.setattr(MC.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(raw_bytes))

    report = MC.check_catalog_health(_councils(), today=TODAY)
    assert report["status"] == "checked"
    assert not any(f["kind"] == "delisted" for f in report["findings"])
    rets = {f["model"]: f for f in report["findings"] if f["kind"] == "retirement"}
    assert rets[M_LITE]["days_remaining"] == 10 and rets[M_LITE]["severity"] == "block"
    assert rets[M_SMALL]["days_remaining"] == 7 and rets[M_SMALL]["severity"] == "block"


def test_missing_window_finding_is_reported():
    cat = {M_LEGACY: _entry(M_LEGACY), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(_councils(voters=(M_LEGACY, M_SMALL)), fetcher=lambda: cat, today=TODAY)
    assert report["blocking"] == []
    mw = [f for f in report["warnings"] if f["kind"] == "missing_window"]
    assert len(mw) == 1 and mw[0]["model"] == M_LEGACY


@pytest.mark.parametrize("fetcher,want_status", [
    (lambda: (_ for _ in ()).throw(OSError("offline")), "skipped:fetch_failed"),
    (lambda: {}, "skipped:empty_catalog"),
])
def test_fetch_failure_and_empty_catalog_fail_open(fetcher, want_status):
    report = MC.check_catalog_health(_councils(), fetcher=fetcher, today=TODAY)
    assert report["status"] == want_status
    assert report["blocking"] == []
    assert MC.check_catalog_liveness(_councils(), fetcher=fetcher, today=TODAY) == want_status


def test_active_councils_covers_extraction_and_screen_and_reports_invalid_pointer(monkeypatch):
    active = MC.active_councils()
    assert "low-cost-text" in active and "image" in active
    assert any(k.startswith("screen:") for k in active)

    orig_load = CFG.load

    def bad_screen(knob):
        doc = copy.deepcopy(orig_load(knob))
        if knob == "screen_councils":
            doc["active"] = "oops"
        return doc

    monkeypatch.setattr(CFG, "load", bad_screen)
    with pytest.raises(ValueError, match="oops"):
        MC.active_councils()
    report = MC.check_catalog_health(fetcher=_healthy_catalog, today=TODAY)
    inv = [f for f in report["blocking"] if f["kind"] == "invalid_config"]
    assert len(inv) == 1 and "oops" in inv[0]["message"]
    lvl, _, detail = DOC.format_catalog_check(report)
    assert lvl == DOC.WARN and "oops" in detail


# ------------------------------------------------------------ callers & real file writes
def test_freeze_caller_blocks_retiring_model_and_stamps_warnings_outside_hash():
    real = C6.load_configs()
    pkg = {"districts": [{"district_id": "d", "records": [
        {"rec_key": "r", "decision": "send",
         "reps": [{"file": "a.txt", "kind": "text", "councils": ["low-cost-text"]}]}]}], "cost": {}}

    exp_soon = (date.today() + timedelta(days=10)).isoformat()
    retiring_cat = MC.load_catalog(fetcher=lambda: {
        M_LITE: _entry(M_LITE, expiration_date=exp_soon),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    with pytest.raises(MC.ModelRetiringError, match=M_LITE):
        HND.check_liveness(pkg, real, catalog=retiring_cat)

    drifted_cat = MC.load_catalog(fetcher=lambda: {
        M_LITE: _entry(M_LITE, context_length=999),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    warnings = []
    status = HND.check_liveness(pkg, real, catalog=drifted_cat, warnings_out=warnings)
    assert status == "checked" and len(warnings) == 1 and warnings[0]["kind"] == "limits_drift"
    plain = HND.freeze(pkg, real, {})
    stamped = HND.freeze(pkg, real, {}, catalog_check=status, catalog_warnings=warnings)
    assert stamped["handoff_hash"] == plain["handoff_hash"]
    assert stamped["catalog_warnings"] == warnings


def test_real_freeze_orchestrators_write_catalog_warnings_to_disk(tmp_path, monkeypatch):
    """Exercise dispatch_handoff, _bundle_alternate, and _dispatch_recover_band end to end
    (with DB seams stubbed) and assert the WRITTEN handoff JSON files on disk carry catalog_warnings."""
    real = C6.load_configs()
    drifted_cat = MC.load_catalog(fetcher=lambda: {
        M_LITE: _entry(M_LITE, context_length=999),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    pkg = {
        "dispatch_type": "production",
        "districts": [{"district_id": "D1", "records": [
            {"rec_key": "D1:r1", "decision": "send",
             "reps": [{"file": "a.txt", "kind": "text", "councils": ["low-cost-text"]}]}]}],
        "cost": {"n_reps": 1},
    }

    # 1. stage6_dispatch.dispatch_handoff
    monkeypatch.setattr(S6D.REL, "district_fingerprints", lambda s, did: {"data": "fp1"})
    monkeypatch.setattr(S6D, "assert_dispatch_type_allowed", lambda s, p: None)
    monkeypatch.setattr(S6D, "record_dispatch", lambda *a, **k: None)
    monkeypatch.setattr(S6D, "_stage6_capture_receipts", lambda *a, **k: None)
    monkeypatch.setattr(S6D.DS, "export_status", lambda s: None)
    bundle = types.SimpleNamespace(package=copy.deepcopy(pkg), metas={"D1": {"district_id": "D1"}}, skipped=[])
    d1_root = tmp_path / "dispatch"
    _, p1 = S6D.dispatch_handoff(None, ["D1"], root=d1_root, councils=real, bundle=bundle, catalog=drifted_cat)
    written1 = json.loads(p1.read_text())
    assert [w["kind"] for w in written1["catalog_warnings"]] == ["limits_drift"]

    # 2. stage7_execute._bundle_alternate
    class _FakeSession:
        def execute(self, *a, **k):
            return types.SimpleNamespace(
                mappings=lambda: types.SimpleNamespace(all=lambda: [{"request_id": 1, "target": "D1:r1"}])
            )

        def add(self, obj):
            obj.request_id = 42

        def flush(self):
            pass

    monkeypatch.setattr(S7E.BM, "benchmark_provenance_request_ids", lambda s, ids: set())
    monkeypatch.setattr(S7E.BM, "is_benchmark_provenance", lambda s, **k: False)
    monkeypatch.setattr(S7E, "_executed_rounds_76", lambda s, did: 0)
    monkeypatch.setattr(S7E.REL, "load_district", lambda s, did: {"district_id": "D1"})
    monkeypatch.setattr(S7E.REL, "load_records_by_key", lambda s, keys: [{
        "rec_key": "D1:r1", "handoff_hash": "oldh",
        "reps": [{"filename": "a.txt", "file_kind": "text", "usable": 1}],
    }])
    monkeypatch.setattr(S7E, "_sent_files_by_rec", lambda s, did: {})
    monkeypatch.setattr(S7E.XD, "already_extracted_reps", lambda s, did: [])
    monkeypatch.setattr(S7E, "live_alternates", lambda rec, sent: [{"file": "a.txt", "kind": "text"}])
    monkeypatch.setattr(S7E, "pick_alternate", lambda alts: alts[0])
    monkeypatch.setattr(S7E, "build_alternate_bundle_input", lambda meta, sels: ([], {}))
    monkeypatch.setattr(S7E.PKG6, "assemble_package", lambda *a, **k: copy.deepcopy(pkg))
    monkeypatch.setattr(S7E, "_refuse_benchmark_reps", lambda s, p: None)
    monkeypatch.setattr(S7E.REL, "district_fingerprints", lambda s, did: {"data": "fp1"})
    monkeypatch.setattr(S7E.H6, "record_dispatch", lambda *a, **k: None)
    monkeypatch.setattr(S7E, "_flip", lambda *a, **k: None)
    d2_root = tmp_path / "alt"
    res2 = S7E._bundle_alternate(_FakeSession(), "D1", "ian", d2_root, catalog=drifted_cat)
    written2 = json.loads((d2_root / S7E.Path(res2["path"]).name).read_text())
    assert [w["kind"] for w in written2["catalog_warnings"]] == ["limits_drift"]

    # 3. stage7_execute._dispatch_recover_band
    monkeypatch.setattr(S7E, "build_alternate_input", lambda meta, rec, alt: ([], {}))
    d3_root = tmp_path / "recover"
    res3 = S7E._dispatch_recover_band(_FakeSession(), "D1", "elementary", "D1:r1", "a.txt",
                                      "ian", d3_root, catalog=drifted_cat)
    written3 = json.loads((d3_root / S7E.Path(res3["path"]).name).read_text())
    assert [w["kind"] for w in written3["catalog_warnings"]] == ["limits_drift"]


def test_stage7_start_caller_blocks_retiring_and_writes_receipt_warnings(tmp_path, monkeypatch):
    doc = {
        "councils": _councils(), "handoff_hash": "h1",
        "districts": [{"district_id": "d1", "records": [
            {"rec_key": "d1:r", "decision": "send",
             "reps": [{"file": "a.txt", "kind": "text", "councils": ["low-cost-text"]}]}]}],
    }
    monkeypatch.setattr(S7R, "district_dirs", lambda ids: {"d1": tmp_path})
    monkeypatch.setattr(OR, "has_key", lambda *a, **k: True)
    monkeypatch.setattr(S7R, "_run_district", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))

    exp_soon = (date.today() + timedelta(days=7)).isoformat()
    monkeypatch.setattr(MC, "fetch_catalog_entries", lambda *a, **k: {
        M_LITE: _entry(M_LITE, expiration_date=exp_soon),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    with pytest.raises(MC.ModelRetiringError, match=M_LITE):
        S7R.run_council_streaming(doc)

    # Completed streaming district with fake persistence writes catalog_warnings to the central receipt
    # file on disk AND forwards them to persist_run_session.
    monkeypatch.setattr(MC, "fetch_catalog_entries", lambda *a, **k: {
        M_LITE: _entry(M_LITE, context_length=123),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    monkeypatch.setattr(S7R, "_run_district", lambda *a, **k: {
        "district_id": "d1", "name": "D1", "n_reps": 1, "reps": [], "accepted": [],
        "unresolved": [], "bands": {}, "telemetry": {"cost_usd": 0.0, "n_calls": 0, "n_judges": 0},
    })
    monkeypatch.setattr(S7R, "_print_district_progress", lambda *a, **k: None)
    monkeypatch.setattr(S7R.gdb, "init_precious_schema", lambda: None)
    monkeypatch.setattr(S7R, "_already_extracted", lambda hh: set())
    monkeypatch.setattr(S7R, "_spend_by_district", lambda **k: {})
    monkeypatch.setattr(S7R, "_stage7_capture_receipt", lambda *a, **k: None)
    monkeypatch.setattr(S7R.paths, "ACQUISITION", tmp_path / "acq")
    monkeypatch.setattr(S7R.gdb, "session_scope", lambda: contextlib.nullcontext(None))
    persisted = []
    monkeypatch.setattr(S7R, "persist_run_session", lambda s, r, **k: persisted.append(r))
    monkeypatch.setattr(S7R, "detect_and_persist_requests", lambda *a, **k: None)
    monkeypatch.setattr(S7R, "withdraw_satisfied_requests", lambda *a, **k: None)
    monkeypatch.setattr(S7R.DS, "export_status", lambda s: None)

    res = S7R.run_council_streaming(doc, persist=True)
    assert res["catalog_check"] == "checked"
    assert [w["kind"] for w in res["catalog_warnings"]] == ["limits_drift"]
    (receipt_file,) = (tmp_path / "acq" / "extractions").glob("extraction_h1_d1_*.json")
    written = json.loads(receipt_file.read_text())
    assert written["catalog_warnings"] == res["catalog_warnings"]
    assert len(persisted) == 1 and persisted[0]["catalog_warnings"] == res["catalog_warnings"]


def test_stage5_screen_caller_blocks_retiring_and_stamps_warnings(tmp_path, monkeypatch):
    # Supply fixture windows for the two shipped screen voters so run_screen can reach liveness.
    v1, v2 = MC.select_active_screen()["voters"]
    monkeypatch.setitem(MF.MODEL_WINDOWS, v1, {"context": 1_048_576, "max_out": 943_718})
    monkeypatch.setitem(MF.MODEL_WINDOWS, v2, {"context": 1_048_576, "max_out": 65_536})

    base_params = ["max_tokens", "model", "provider", "reasoning", "response_format", "seed", "temperature", "usage"]
    exp_soon = (date.today() + timedelta(days=5)).isoformat()
    retiring_cat = {
        v1: _entry(v1, expiration_date=exp_soon, supported_parameters=base_params),
        v2: _entry(v2, supported_parameters=base_params),
    }
    with pytest.raises(MC.ModelRetiringError, match=v1):
        S5S.run_screen(["D1"], spend=False, fetcher=lambda: retiring_cat)

    monkeypatch.setattr(S5S, "load_catalog", lambda fetcher=None: retiring_cat)
    with pytest.raises(SystemExit, match="refused: .*retiring within 14 days"):
        S5S.main(["--district", "D1"])

    exp_later = (date.today() + timedelta(days=30)).isoformat()
    warn_cat = {
        v1: _entry(v1, expiration_date=exp_later, supported_parameters=base_params),
        v2: _entry(v2, supported_parameters=base_params),
    }
    monkeypatch.undo()
    monkeypatch.setitem(MF.MODEL_WINDOWS, v1, {"context": 1_048_576, "max_out": 943_718})
    monkeypatch.setitem(MF.MODEL_WINDOWS, v2, {"context": 1_048_576, "max_out": 65_536})
    monkeypatch.setattr(S5S, "check_request_params", lambda c, e: None)
    monkeypatch.setattr(S5S.R7, "district_dirs", lambda dids: {})
    monkeypatch.setattr(S5S.OR, "has_key", lambda: True)
    monkeypatch.setattr(S5S.gdb, "init_precious_schema", lambda: None)
    out = S5S.run_screen([], spend=True, fetcher=lambda: warn_cat,
                         receipt_dir=tmp_path / "screen_receipts", lock=S5S._no_lock)
    assert out["catalog_check"] == "checked"
    assert any(w["kind"] == "retirement" and w["model"] == v1 for w in out["catalog_warnings"])
    (rp,) = (tmp_path / "screen_receipts").glob("stage5_screen.*.json")
    written = json.loads(rp.read_text())
    assert written["catalog_warnings"] == out["catalog_warnings"]


def test_doctor_caller_formats_report_from_check_catalog_health(tmp_path, monkeypatch):
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    monkeypatch.setattr(DOC, "VENV_PY", py)
    fake_report = MC.check_catalog_health(
        _councils(),
        fetcher=lambda: {M_LITE: _entry(M_LITE, context_length=42), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)},
        today=TODAY,
    )
    seen = {}

    def fake_run(cmd, cwd=None, timeout=None):
        seen["cmd"], seen["timeout"] = cmd, timeout
        return (0, json.dumps(fake_report), "")

    monkeypatch.setattr(DOC, "_run", fake_run)
    [(lvl, name, detail)] = DOC.check_catalog({})
    assert (lvl, name) == (DOC.WARN, "model catalog")
    assert "limits drifted" in detail
    assert seen["cmd"][:2] == [str(py), "-c"]
    assert f"mc.check_catalog_health(timeout={DOC.CATALOG_TIMEOUT_S})" in seen["cmd"][2]
    assert seen["timeout"] == DOC.CATALOG_TIMEOUT_S + 5
