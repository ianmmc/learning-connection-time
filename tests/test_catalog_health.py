"""#1382 — shared catalog health check: retirement, limits drift, price change, missing window,
delisting, fail-open fetch, and all pre-run + doctor callers (no network; fetcher injected)."""
from datetime import date, timedelta
import json

import pytest

from infrastructure.acquisition.common import model_catalog as MC
from infrastructure.acquisition.common.model_families import MODEL_WINDOWS
from infrastructure.acquisition.process_governance import stage5_screen as S5S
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


def _entry(model_id: str, *, expiration_date=None, context_length=..., max_out=...,
           prompt_per_mtok=None, completion_per_mtok=None, supported_parameters=None) -> dict:
    w = MODEL_WINDOWS.get(model_id) or {"context": 128_000, "max_out": 16_384}
    out = {
        "id": model_id,
        "context_length": w["context"] if context_length is ... else context_length,
        "top_provider": {"max_completion_tokens": w["max_out"] if max_out is ... else max_out},
    }
    if expiration_date is not None:
        out["expiration_date"] = expiration_date
    if prompt_per_mtok is not None or completion_per_mtok is not None:
        out["pricing"] = {
            "prompt": str((prompt_per_mtok or 0.0) / 1e6),
            "completion": str((completion_per_mtok or 0.0) / 1e6),
        }
    if supported_parameters is not None:
        out["supported_parameters"] = supported_parameters
    return out


def _councils(voters=(M_LITE, M_SMALL), judge=M_QWEN):
    return {"low-cost-text": {"id": "low-cost-text", "voters": list(voters), "judge": judge}}


def _healthy_catalog():
    return {m: _entry(m) for m in (M_LITE, M_SMALL, M_QWEN)}


# ------------------------------------------------------------ core findings
def test_healthy_catalog_produces_no_blocking_or_warnings():
    report = MC.check_catalog_health(
        _councils(), fetcher=_healthy_catalog, cost_model={"models": {}}, today=TODAY,
    )
    assert report["status"] == "checked"
    assert report["blocking"] == []
    assert report["warnings"] == []
    assert report["findings"] == []


def test_delisted_finding_blocks_liveness():
    cat = {M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY)
    assert [f["kind"] for f in report["blocking"]] == ["delisted"]
    assert report["blocking"][0]["model"] == M_LITE
    with pytest.raises(MC.ModelAbsentError, match=M_LITE):
        MC.check_catalog_liveness(_councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY)


@pytest.mark.parametrize("days,should_block", [(13, True), (14, True), (15, False)])
def test_retirement_boundary_at_13_14_and_15_days(days, should_block):
    exp = (TODAY + timedelta(days=days)).isoformat()
    cat = {M_LITE: _entry(M_LITE, expiration_date=exp), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY)
    ret = [f for f in report["findings"] if f["kind"] == "retirement"]
    assert len(ret) == 1
    assert ret[0]["days_remaining"] == days
    assert ret[0]["expiration_date"] == exp
    if should_block:
        assert ret[0]["severity"] == "block"
        assert report["blocking"] == ret
        with pytest.raises(MC.ModelRetiringError, match=M_LITE):
            MC.check_catalog_liveness(_councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY)
    else:
        assert ret[0]["severity"] == "warn"
        assert report["blocking"] == []
        warnings = []
        assert MC.check_catalog_liveness(
            _councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY, warnings_out=warnings,
        ) == "checked"
        assert [w["kind"] for w in warnings] == ["retirement"]


def test_retirement_accepts_iso_datetime_with_z():
    exp = f"{(TODAY + timedelta(days=10)).isoformat()}T00:00:00Z"
    cat = {M_LITE: _entry(M_LITE, expiration_date=exp), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    with pytest.raises(MC.ModelRetiringError, match="10d"):
        MC.check_catalog_liveness(_councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY)


def test_limits_drift_warns_on_context_and_max_out():
    cat = {
        M_LITE: _entry(M_LITE, context_length=500_000),
        M_SMALL: _entry(M_SMALL, max_out=8_192),
        M_QWEN: _entry(M_QWEN),
    }
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY)
    assert report["blocking"] == []
    drifts = {f["model"]: f["drifts"] for f in report["warnings"] if f["kind"] == "limits_drift"}
    assert set(drifts) == {M_LITE, M_SMALL}
    assert drifts[M_LITE]["context"]["catalog"] == 500_000
    assert drifts[M_SMALL]["max_out"]["catalog"] == 8_192


def test_price_rise_fall_unchanged_and_flat_not_comparable():
    cat = {
        M_LITE: _entry(M_LITE, prompt_per_mtok=0.20, completion_per_mtok=0.80),   # rise vs 0.10/0.40
        M_SMALL: _entry(M_SMALL, prompt_per_mtok=0.05, completion_per_mtok=0.10),  # fall vs 0.10/0.20
        M_QWEN: _entry(M_QWEN, prompt_per_mtok=0.30, completion_per_mtok=0.90),    # unchanged vs 0.30/0.90
    }
    cm = {
        "models": {
            M_LITE: {"price_in_per_mtok": 0.10, "price_out_per_mtok": 0.40},
            M_SMALL: {"price_in_per_mtok": 0.10, "price_out_per_mtok": 0.20},
            M_QWEN: {"price_in_per_mtok": 0.30, "price_out_per_mtok": 0.90},
        }
    }
    report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, cost_model=cm, today=TODAY)
    assert report["blocking"] == []
    by_m = {f["model"]: f for f in report["warnings"] if f["kind"] == "price_change"}
    assert set(by_m) == {M_LITE, M_SMALL}
    assert by_m[M_LITE]["direction"] == "rise"
    assert by_m[M_LITE]["old_in_per_mtok"] == 0.10 and by_m[M_LITE]["new_in_per_mtok"] == 0.20
    assert by_m[M_SMALL]["direction"] == "fall"
    assert by_m[M_SMALL]["old_out_per_mtok"] == 0.20 and by_m[M_SMALL]["new_out_per_mtok"] == 0.10

    # Flat per-call cost model entry -> reported as 'not comparable' (info, non-blocking).
    flat_cm = {"models": {M_LITE: {"per_call_usd": 0.00050, "source": "bootstrap"}}}
    flat_report = MC.check_catalog_health(_councils(), fetcher=lambda: cat, cost_model=flat_cm, today=TODAY)
    nc = [f for f in flat_report["findings"] if f["kind"] == "price_not_comparable"]
    assert len(nc) == 1 and nc[0]["comparable"] is False and "not comparable" in nc[0]["message"]


def test_missing_window_finding_is_reported():
    cat = {M_LEGACY: _entry(M_LEGACY), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)}
    report = MC.check_catalog_health(
        _councils(voters=(M_LEGACY, M_SMALL)), fetcher=lambda: cat, cost_model={"models": {}}, today=TODAY,
    )
    assert report["blocking"] == []
    mw = [f for f in report["warnings"] if f["kind"] == "missing_window"]
    assert len(mw) == 1 and mw[0]["model"] == M_LEGACY


@pytest.mark.parametrize("fetcher,want_status", [
    (lambda: (_ for _ in ()).throw(OSError("offline")), "skipped:fetch_failed"),
    (lambda: {}, "skipped:empty_catalog"),
])
def test_fetch_failure_and_empty_catalog_fail_open(fetcher, want_status):
    report = MC.check_catalog_health(_councils(), fetcher=fetcher, cost_model={"models": {}}, today=TODAY)
    assert report["status"] == want_status
    assert report["blocking"] == []
    assert MC.check_catalog_liveness(_councils(), fetcher=fetcher, cost_model={"models": {}}, today=TODAY) == want_status


def test_active_councils_covers_extraction_and_screen():
    active = MC.active_councils()
    assert "low-cost-text" in active and "image" in active
    assert any(k.startswith("screen:") for k in active)


# ------------------------------------------------------------ callers
def test_freeze_caller_blocks_retiring_model_and_stamps_warnings_outside_hash():
    real = C6.load_configs()
    pkg = {"districts": [{"district_id": "d", "records": [
        {"rec_key": "r", "decision": "send",
         "reps": [{"file": "a.txt", "kind": "text", "councils": ["low-cost-text"]}]}]}], "cost": {}}

    # Retiring within 14d blocks check_liveness.
    exp_soon = (date.today() + timedelta(days=10)).isoformat()
    retiring_cat = MC.load_catalog(fetcher=lambda: {
        M_LITE: _entry(M_LITE, expiration_date=exp_soon),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    with pytest.raises(MC.ModelRetiringError, match=M_LITE):
        HND.check_liveness(pkg, real, catalog=retiring_cat)

    # Non-blocking drift warning is stamped without changing handoff_hash.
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


def test_stage7_start_caller_blocks_retiring_and_records_warnings(monkeypatch):
    doc = {
        "councils": _councils(), "handoff_hash": "h1",
        "districts": [{"district_id": "d1", "records": [
            {"rec_key": "d1:r", "decision": "send",
             "reps": [{"file": "a.txt", "kind": "text", "councils": ["low-cost-text"]}]}]}],
    }
    monkeypatch.setattr(S7R, "district_dirs", lambda ids: {})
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

    # Non-blocking drift warning rides onto results + district receipt.
    monkeypatch.setattr(MC, "fetch_catalog_entries", lambda *a, **k: {
        M_LITE: _entry(M_LITE, context_length=123),
        M_SMALL: _entry(M_SMALL),
        M_QWEN: _entry(M_QWEN),
    })
    res = S7R.run_council_streaming(doc)
    assert res["catalog_check"] == "checked"
    assert [w["kind"] for w in res["catalog_warnings"]] == ["limits_drift"]
    saved = {}
    monkeypatch.setattr(S7R.paths, "atomic_write_json", lambda path, payload: saved.update(payload))
    monkeypatch.setattr(S7R, "_stage7_capture_receipt", lambda *a, **k: None)
    S7R.write_district_receipt({"district_id": "d1"}, "h1", root="/tmp/unused",
                               catalog_check="checked", catalog_warnings=res["catalog_warnings"])
    assert saved["catalog_warnings"] == res["catalog_warnings"]


def test_stage5_screen_caller_blocks_retiring_and_stamps_warnings(monkeypatch):
    cfg = S5S.load_config()
    v1, v2 = cfg["voters"]
    base_params = ["max_tokens", "model", "provider", "reasoning", "response_format", "seed", "temperature", "usage"]
    exp_soon = (date.today() + timedelta(days=5)).isoformat()
    retiring_cat = {
        v1: _entry(v1, expiration_date=exp_soon, prompt_per_mtok=0.1, completion_per_mtok=0.2,
                   supported_parameters=base_params),
        v2: _entry(v2, prompt_per_mtok=0.1, completion_per_mtok=0.2, supported_parameters=base_params),
    }
    with pytest.raises(MC.ModelRetiringError, match=v1):
        S5S.run_screen(["D1"], spend=False, fetcher=lambda: retiring_cat)

    # CLI maps ModelRetiringError to a clean SystemExit refusal.
    monkeypatch.setattr(S5S, "load_catalog", lambda fetcher=None: retiring_cat)
    with pytest.raises(SystemExit, match="refused: .*retiring within 14 days"):
        S5S.main(["--district", "D1"])

    # Warning (>14d retirement) does not block and is stamped on result["catalog_warnings"].
    exp_later = (date.today() + timedelta(days=30)).isoformat()
    warn_cat = {
        v1: _entry(v1, expiration_date=exp_later, prompt_per_mtok=0.1, completion_per_mtok=0.2,
                   supported_parameters=base_params),
        v2: _entry(v2, prompt_per_mtok=0.1, completion_per_mtok=0.2, supported_parameters=base_params),
    }
    monkeypatch.undo()
    monkeypatch.setattr(S5S, "check_request_params", lambda c, e: None)
    monkeypatch.setattr(S5S.R7, "district_dirs", lambda dids: {})
    out = S5S.run_screen([], spend=False, fetcher=lambda: warn_cat)
    assert out["catalog_check"] == "checked"
    assert any(w["kind"] == "retirement" and w["model"] == v1 for w in out["catalog_warnings"])


def test_doctor_caller_formats_report_from_check_catalog_health(tmp_path, monkeypatch):
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    monkeypatch.setattr(DOC, "VENV_PY", py)
    fake_report = MC.check_catalog_health(
        _councils(),
        fetcher=lambda: {M_LITE: _entry(M_LITE, context_length=42), M_SMALL: _entry(M_SMALL), M_QWEN: _entry(M_QWEN)},
        cost_model={"models": {}},
        today=TODAY,
    )
    monkeypatch.setattr(DOC, "_run", lambda *a, **k: (0, json.dumps(fake_report), ""))
    [(lvl, name, detail)] = DOC.check_catalog({})
    assert (lvl, name) == (DOC.WARN, "model catalog")
    assert "limits drifted" in detail
