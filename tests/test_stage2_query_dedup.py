"""Issue #1359: synthetic gated hits and local receipts only."""
import json

import pytest

from infrastructure.acquisition.stage2_discover import discover_stage2 as D2
from infrastructure.acquisition.stage3_capture import capture_stage3 as C3


def row(school, *urls):
    return dict(school=school, school_id=school, bands=[], query="stub",
                wave1_raw_urls=list(urls), wave2_raw_urls=[], wave2_invoked=False,
                wave1_gated=[{"url": url, "kept": True} for url in urls], wave2_gated=[])


@pytest.mark.parametrize("name", ["id", "itemId", "FileID", "uREC_ID", "pageId"])
def test_document_identity_is_independent_of_roster_order(name):
    base = "https://d.example/download.aspx"
    oak, pine = [f"{base}?{name}={n}" for n in (41, 72)]
    roster = [row("Oak", oak), row("Pine", pine), row("Hub", base)]
    for order in (roster, roster[::-1]):
        assert {c["url"]: c["schools"] for c in D2.flatten(order)} == {
            oak: ["Oak"], pine: ["Pine"], base: ["Hub"]}


def test_repeated_ids_and_noise():
    base = "https://d.example/hub?"
    urls = [base + q for q in ("id=A&id=B&pageId=5", "pageId=5&ID=A&id=B&view=list",
                               "id=C&id=B&pageId=5", "id=A&id=b&pageId=5")]
    assert [c["url"] for c in D2.flatten([row("Oak", *urls)])] == [urls[0], *urls[2:]]


def test_receipt_counts_distinct_urls_including_losers_and_seeds(tmp_path, monkeypatch):
    monkeypatch.setattr(D2, "RAW_DIR", tmp_path)
    a = "https://www.d.example/hub?extra=a&extra=b"
    b = "https://d.example/hub?extra=c"
    noise = "https://d.example/hub?page_no=2&start=1&eventDate=x&view=y&accessibility=z&utm_source=m"
    district = dict(district_id="TEST1359", name="Stub", state="ZZ",
                    seed_urls=[b, "https://other.example/a?extra="])
    roster = [row("Oak", a, noise), row("Pine", a, b)]
    roster[0]["wave2_gated"] = [{"url": "https://d.example/x?ignored=1", "kept": False}]
    out = D2.write_discovery(district, roster, "batch_00001")
    doc = json.loads((out / "discovery.json").read_text())
    assert doc["unclassified_query_params"] == [
        {"host": "d.example", "name": "extra", "count": 2},
        {"host": "other.example", "name": "extra", "count": 1}]
    candidates = json.loads((out / "candidates.json").read_text())["candidates"]
    assert [c["url"] for c in candidates] == [a, district["seed_urls"][1]]
    assert candidates[0]["schools"] == ["Oak", "Pine"]


def test_merge_and_seed_preserve_existing_rec_key(tmp_path, monkeypatch):
    monkeypatch.setattr(D2, "RAW_DIR", tmp_path)
    district = dict(district_id="TEST1359", name="Stub", state="ZZ")
    base = "https://d.example/download.aspx?FileID="
    old = base + "41&page_no=2"
    D2.write_discovery(district, [row("Oak", old)], "batch_00001")
    district["seed_urls"] = [base + "41", base + "72", base + "93", base + "93&view=grid"]
    out = D2.write_discovery(district, [row("Pine", base + "41&start=1", base + "72")],
                             "batch_00002", merge=True)
    doc = json.loads((out / "candidates.json").read_text())
    urls = [c["url"] for c in doc["candidates"]]
    assert urls == [old, base + "72", base + "93"]
    # Frozen pre-change district:hash, using the real (pure) Stage 3 URL hash.
    assert f"{doc['district_id']}:{C3._url_hash(urls[0])}" == "TEST1359:9e9dc551dd"
    assert len({C3._url_hash(url) for url in urls}) == 3
    assert not json.loads((out / "discovery.json").read_text()).get("unclassified_query_params")


@pytest.fixture
def receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(D2, "RAW_DIR", tmp_path)
    district = dict(district_id="TEST1359", name="Stub", state="ZZ")

    def write(*urls, merge=False):
        out = D2.write_discovery(district, [row("Oak", *urls)], "stub", merge=merge)
        return json.loads((out / "discovery.json").read_text())

    return write


def test_district_limit_and_overflow_survive_merge(receipt):
    many = "https://d.example/p?" + "&".join(f"p{i}=1" for i in range(5000))
    doc = receipt(many)
    assert len(doc["unclassified_query_params"]) == 100
    assert doc["unclassified_query_params_dropped"] == 4900
    merged = receipt("https://other.example/q?another=1", merge=True)
    assert merged["unclassified_query_params"] == doc["unclassified_query_params"]
    assert merged["unclassified_query_params_dropped"] == 4901


def test_name_limit(receipt):
    doc = receipt("https://d.example/p?" + "x" * 20000 + "=1")
    assert len(doc["unclassified_query_params"][0]["name"]) == 64


def test_case_and_empty_names(receipt):
    doc = receipt("https://d.example/hub?Filter=1", "https://d.example/hub?filter=2&=foo")
    assert doc["unclassified_query_params"] == [
        {"host": "d.example", "name": "filter", "count": 2}]


def test_merge_keeps_loser_without_recounting_old_winner(receipt):
    hub = "https://d.example/hub"
    receipt(hub + "?winner=1", hub + "?prec_id=999")
    merged = receipt("https://d.example/about", merge=True)
    assert merged.get("unclassified_query_params") == [
        {"host": "d.example", "name": "prec_id", "count": 1},
        {"host": "d.example", "name": "winner", "count": 1}]
    again = receipt(hub + "?winner=2", merge=True)
    assert again["unclassified_query_params"][1]["count"] == 2
    assert "unclassified_query_params" not in receipt(hub)


def test_legacy_candidates_logged_once_without_prior_tally(receipt, tmp_path):
    receipt("https://d.example/hub?legacy=1")
    path = next(tmp_path.glob("*/discovery.json"))
    doc = json.loads(path.read_text())
    doc.pop("unclassified_query_params", None)
    path.write_text(json.dumps(doc))
    for _ in range(2):
        assert receipt("https://d.example/about", merge=True).get("unclassified_query_params") == [
            {"host": "d.example", "name": "legacy", "count": 1}]
