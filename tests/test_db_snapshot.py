"""#1115 — the database snapshot's pure parts (DB-free). The docker round trip itself is measured by
running `python3 -m infrastructure.database.snapshot export --verify` against the live container."""
import json

import pytest

from infrastructure.database import snapshot as SNAP


def test_compare_matches_only_on_identical_tables():
    assert SNAP.compare({"a": 1, "b": 0}, {"a": 1, "b": 0}) == {"verdict": "MATCH", "diffs": []}


def test_compare_flags_a_count_drift_a_missing_and_an_extra_table():
    res = SNAP.compare({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 0})
    assert res["verdict"] == "MISMATCH"
    assert res["diffs"] == [{"table": "b", "expected": 2, "actual": 3},
                            {"table": "c", "expected": None, "actual": 0}]
    assert SNAP.compare({"a": 1}, {})["diffs"] == [{"table": "a", "expected": 1, "actual": None}]


def test_compare_on_an_empty_manifest_is_nothing_measured_not_green():
    assert SNAP.compare({}, {"a": 1})["verdict"] == "NOTHING MEASURED"
    assert SNAP.compare({}, {})["verdict"] == "NOTHING MEASURED"


def test_a_tampered_dump_is_refused_before_anything_is_restored(tmp_path):
    (tmp_path / "governance.dump").write_bytes(b"original")
    (tmp_path / SNAP.MANIFEST).write_text(json.dumps({"databases": {"governance": {
        "file": "governance.dump", "sha256": SNAP._sha256(tmp_path / "governance.dump"), "tables": {"t": 1}}}}))
    SNAP._load_manifest(tmp_path)                                  # intact: loads
    (tmp_path / "governance.dump").write_bytes(b"edited")
    with pytest.raises(RuntimeError, match="sha256"):
        SNAP._load_manifest(tmp_path)


def test_import_refuses_occupied_databases_without_replace(tmp_path, monkeypatch):
    (tmp_path / "governance.dump").write_bytes(b"x")
    (tmp_path / SNAP.MANIFEST).write_text(json.dumps({"databases": {"governance": {
        "file": "governance.dump", "sha256": SNAP._sha256(tmp_path / "governance.dump"), "tables": {"t": 1}}}}))
    monkeypatch.setattr(SNAP, "database_exists", lambda db: True)
    monkeypatch.setattr(SNAP, "table_counts", lambda db: {"t": 5})
    touched = []
    monkeypatch.setattr(SNAP, "_drop", lambda db: touched.append(db))
    monkeypatch.setattr(SNAP, "_restore", lambda *a: touched.append(a))
    assert SNAP.import_snapshot(tmp_path) is False
    assert touched == []                                           # nothing dropped, nothing restored


def test_default_out_dir_follows_lct_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LCT_DATA_ROOT", str(tmp_path / "Field Museum" / "data"))
    out = SNAP.default_out_dir()
    assert out.parent == tmp_path / "Field Museum" / "data" / "backups"
    assert out.name.startswith("snapshot-")
