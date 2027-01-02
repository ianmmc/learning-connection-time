"""#871: stub SERPs only. Exercise the receipt and capture plan, not just the predicate."""
import json
from types import SimpleNamespace

import pytest

from infrastructure.acquisition.common import discover
from infrastructure.acquisition.stage2_discover import discover_stage2 as D2, headless


DRIVE = "https://drive.google.com/file/d/1AbC_xyz/view"
DOCS = "https://docs.google.com/document/d/xyz/edit"
PDF = "https://bucket.invalid/a.PDF?download=1"


def district():
    return {"district_id": "TEST871", "name": "Cedar District", "state": "NE", "domain": "",
            "geo": {"city": "Elm", "zip": "68000"}, "band_processing_order": ["high"],
            "schools_by_band": {"high": {"schools": [
                {"school_id": str(i), "name": f"North High {i}"} for i in range(3)]}}}


@pytest.mark.parametrize("scope", ["geo", "off_domain_asset"])
def test_receipt_and_plan_without_derivation(scope, monkeypatch, tmp_path):
    d = district()
    if scope == "off_domain_asset":
        d["domain"] = "cedar.invalid"
    monkeypatch.setattr(D2, "RAW_DIR", tmp_path)
    monkeypatch.setattr(D2.DS, "record_stage", lambda *a, **kw: None)
    monkeypatch.setattr(D2.CI, "cache_discovery_docs", lambda *a: None)
    batch = {"batch_id": "batch_00871", "batch_type": "first-run", "discovery_scope": scope}
    positives = [PDF, "https://a.invalid/x.doc", "https://b.invalid/y.docx#page"]
    negatives = ["https://other.invalid/schedule", "https://query.invalid/?p=x.pdf",
                 "https://news.patch.com/x.pdf", "https://path.invalid/x.pdf/site", "/bad.pdf"]
    outcome = headless.discover_district(
        batch, d, {}, wave1_search=lambda q, host: ("stub", positives + negatives),
        wave2_runner=lambda *a: pytest.fail("no unscoped Wave 2"))
    receipt = json.loads(next(tmp_path.rglob("discovery.json")).read_text())
    plan = json.loads(next(tmp_path.rglob("candidates.json")).read_text())
    assert outcome == "found_all" and "_geo_refused" not in d
    assert {c["url"] for c in plan["candidates"]} == set(positives)
    if scope == "geo":
        assert receipt["geo_discovery"]["outcome"] == "below threshold"
    else:
        assert "geo_discovery" not in receipt and receipt["domain"] == "cedar.invalid"
    for row in receipt["schools"]:
        kept = [g for g in row["wave1_gated"] if g["kept"]]
        assert [g["url"] for g in kept] == positives
        for g in kept:
            assert g["discovery_scope"] == "off_domain_asset"
            assert g["query"] == row["query"] + " Elm 68000"
            assert g["satisfier"] == "document_shape" and g["provider"] == "stub"


@pytest.mark.parametrize("provider,key", [("brightdata_search", "url"), ("serper_search", "link")])
def test_opaque_titles_from_both_providers(provider, key, monkeypatch):
    organic = [{key: DRIVE, "title": "Hours: NORTH HIGH 0"},
               {key: DOCS, "title": "cedar district schedule"},
               {key: "https://drive.google.com/file/d/no/view", "title": "Other District"},
               {key: "https://notdrive.google.com/file/d/id", "title": "Cedar District"},
               {key: "https://cdn.invalid/page", "title": "Cedar District"}]
    monkeypatch.setattr(discover, "_require_secrets", lambda *a: None)
    monkeypatch.setattr(discover, "_secret", lambda *a: "stub")
    monkeypatch.setattr("requests.post", lambda *a, **kw: SimpleNamespace(
        status_code=200, raise_for_status=lambda: None, json=lambda: {"organic": organic}))
    roster = D2.build_roster(district(), geo=True)[:1]
    D2.run_wave1(roster, "", getattr(discover, provider))
    D2.apply_geo_derivation(roster)
    assert [(g["url"], g["satisfier"]) for g in roster[0]["wave1_gated"] if g["kept"]] == [
        (DRIVE, "school_title"), (DOCS, "district_title")]


def test_derived_family_and_later_qualifying_query():
    d = district()
    d["schools_by_band"]["high"]["query_strategy"] = "widen_queries"
    roster = D2.build_roster(d, geo=True)
    first, second = roster[0]["queries"][:2]
    home = "https://cedar.invalid/handbook.pdf"

    def stub(q, host):
        if q == first:
            return "early", [DRIVE]
        if q == second:
            return "later", [{"url": DRIVE, "title": "North High 0"}, PDF]
        return "other", [home, "https://cedar.invalid/hours", "https://else.invalid/page"]

    D2.run_wave1(roster, "", stub)
    assert D2.apply_geo_derivation(roster)[0] == "cedar.invalid"
    kept = {g["url"]: g for g in roster[0]["wave1_gated"] if g["kept"]}
    assert set(kept) == {home, "https://cedar.invalid/hours", DRIVE, PDF}
    assert kept[home]["reason"] == "on-domain"
    assert kept[DRIVE]["query"] == second and kept[DRIVE]["provider"] == "later"
    assert kept[PDF]["satisfier"] == "document_shape"


def test_only_actual_anchored_hit_counts():
    roster = D2.build_roster(district(), geo=True)[:1]
    row = roster[0]
    row["queries"].insert(0, row["query"])
    D2.run_wave1(roster, "", lambda q, host: [PDF] if q == row["query"] else [DOCS + ".pdf"])
    D2.apply_geo_derivation(roster)
    assert [g["kept"] for g in row["wave1_gated"]] == [False, True]
    d = district()
    d["geo"] = {"city": " ", "zip": ""}
    roster = D2.build_roster(d, geo=True)[:1]
    D2.run_wave1(roster, "", lambda *a: [PDF])
    D2.apply_geo_derivation(roster)
    assert not D2.kept_in(roster[0])
    assert not D2.gate_urls([PDF], "cedar.invalid")[0]["kept"]


def test_known_domain_matches_base_gate_except_external_asset(monkeypatch, tmp_path):
    d = dict(district(), domain="cedar.invalid")
    monkeypatch.setattr(D2.DS, "record_stage", lambda *a, **kw: None)
    monkeypatch.setattr(D2.CI, "cache_discovery_docs", lambda *a: None)
    hits = ["https://cedar.invalid/bell-schedule.pdf", "https://cedar.invalid/bell-schedule",
            "https://hs.cedar.invalid/a.docx", "https://thrillshare.com/cedar/bell",
            "https://thrillshare.com/cedar/bell.pdf", "https://other.invalid/page", PDF]
    def run(scope):
        root = tmp_path / scope
        monkeypatch.setattr(D2, "RAW_DIR", root)
        batch = {"batch_id": "batch_00871", "batch_type": "follow-up", "discovery_scope": scope}
        calls = []
        def search(q, host):
            calls.append((q, host))
            return "stub", hits
        headless.discover_district(batch, d, {}, wave1_search=search,
                                   wave2_runner=lambda *a: pytest.fail("no residual"))
        doc = json.loads(next(root.rglob("discovery.json")).read_text())
        return doc["schools"][0]["wave1_gated"], calls

    base, _ = run("domain")
    actual, calls = run("off_domain_asset")
    assert [g["reason"] for g in base] == ["on-domain"] * 3 + ["cms-slug"] * 2 + ["off-district"] * 2
    assert actual[:-1] == base[:-1]
    assert all(q.endswith(" Elm 68000") and not host for q, host in calls)
    assert actual[-1]["kept"] and actual[-1]["discovery_scope"] == "off_domain_asset"


@pytest.mark.parametrize("derive", [False, True])
def test_geo_does_not_rescue_known_family_as_assets(derive):
    d = dict(district(), domain="cedar.invalid")
    roster = D2.build_roster(d, geo=True)
    hits = ["https://hs.cedar.invalid/a.pdf", "https://thrillshare.com/cedar/a.pdf", PDF]
    if derive:
        hits += ["https://derived.invalid/a", "https://derived.invalid/b"]
    D2.run_wave1(roster, "", lambda *a: hits)
    derived, _ = D2.apply_geo_derivation(roster)
    assert bool(derived) == derive
    # Base geo gates only against the derived host (or refuses all if none).
    gated = roster[0]["wave1_gated"]
    assert [{k: g[k] for k in ("url", "kept", "reason")} for g in gated[:2]] == (
        D2.gate_urls(hits[:2], derived or ""))
    assert gated[2]["discovery_scope"] == "off_domain_asset"


@pytest.mark.parametrize("url,title,school,district_name", [
    (DRIVE, "North Highland Elementary Bell Schedule", "North High", "Cedar District"),
    (DOCS, "Class Reunion Schedule 2026", "Oak High", "Union"),
    (DRIVE, "Eastern Regional High Hours", "East", "Other USD"),
])
def test_title_requires_whole_name(url, title, school, district_name):
    assert discover.gate(url, "", "", True, geo_hit=(title, school, district_name)) == (
        False, "off-district")


@pytest.mark.parametrize("url", [DRIVE, DOCS])
def test_title_uses_normalized_host(url):
    www = url.replace("https://", "https://www.")
    assert discover.gate(www, "", "", True, geo_hit=("Hours (NORTH HIGH)", "North High", "Cedar")) == (
        True, "school_title")
