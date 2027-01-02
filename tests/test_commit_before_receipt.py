"""REQ-164 / #1409. Real flushes, stubbed inputs, outer gov_session rollback."""
import asyncio
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.process_governance import server, stage6_dispatch as D6
from infrastructure.acquisition.process_governance import stage7_execute as EX, stage7_run as R7
from tests.test_stage7_execute import _seed_req
from tests.test_stage7_streaming import DOC, _mock_env

pytestmark = [pytest.mark.integration, pytest.mark.govdb]
DID = "ZZ1409"


@pytest.fixture
def isolated(gov_session, tmp_path, monkeypatch):
    # The application owns its sessions; the fixture owns the enclosing test transaction.
    factory = sessionmaker(bind=gov_session.connection(), join_transaction_mode="create_savepoint")
    monkeypatch.setattr(gdb, "get_session_factory", lambda: factory)
    monkeypatch.setattr(gdb, "init_precious_schema", lambda: None)
    monkeypatch.setattr(D6.HND, "DEFAULT_ROOT", tmp_path)
    monkeypatch.setattr(R7.paths, "ACQUISITION", tmp_path)
    monkeypatch.setattr(R7.RCPT.paths, "RAW_CAPTURES", tmp_path / "raw")
    monkeypatch.setattr(D6.DS, "export_status", lambda s: (tmp_path / "status.json").touch())
    monkeypatch.setattr(D6.REL, "district_fingerprints", lambda *a: {})
    meta = {"district_id": DID, "name": "Fixture", "state": "ZZ"}
    package = {"dispatch_type": "production", "districts": [dict(meta, records=[])], "cost": {"n_reps": 1}}
    monkeypatch.setattr(D6, "release_bundle", lambda *a, **k: D6.ReleaseBundle(package, {DID: meta}, []))
    monkeypatch.setattr(D6, "observe_dispatch_prices", lambda s, doc, c: doc.update(price_flags=["test"]))
    monkeypatch.setattr(EX.REL, "load_district", lambda *a: meta)
    monkeypatch.setattr(EX.REL, "load_records_by_key", lambda *a: [
        {"rec_key": DID, "reps": [{"filename": "x.txt", "file_kind": "text", "usable": 1}]}])
    monkeypatch.setattr(EX.PKG6, "assemble_package", lambda *a: package)
    return factory


def _stream(monkeypatch):
    scope, persist, write, export = (gdb.session_scope, R7.persist_run_session,
                                     R7.write_district_receipt, R7.DS.export_status)
    _mock_env(monkeypatch, already={"ZZS2"})
    monkeypatch.setattr(R7, "_early_exit_enabled", lambda *a: False)
    monkeypatch.setattr(gdb, "session_scope", scope)
    monkeypatch.setattr(R7, "persist_run_session", persist)
    monkeypatch.setattr(R7, "write_district_receipt", write)
    monkeypatch.setattr(R7.DS, "export_status", export)
    return R7.run_council_streaming(DOC, persist=True)


@pytest.mark.parametrize("route", ["dispatch", "draft", "alternate", "recover", "stream"])
def test_failed_commit_leaves_no_files(route, isolated, gov_session, monkeypatch, tmp_path):
    session = isolated()
    failure = Mock(side_effect=RuntimeError("commit failed"))
    monkeypatch.setattr(session, "commit", failure)
    monkeypatch.setattr(gdb, "get_session_factory", lambda: lambda: session)
    if route == "alternate":
        _seed_req(gov_session, "zz1409", DID, EX.RQ.ROUTE_ALT_REP, "high")
    with pytest.raises(RuntimeError, match="commit failed"):
        if route == "dispatch":
            asyncio.run(server.handoff_dispatch({"district_ids": [DID]}))
        elif route == "draft":
            monkeypatch.setattr(server.DSTORE6, "freeze_draft",
                                lambda s, *a, **kw: D6.dispatch_handoff(s, [DID])[0])
            asyncio.run(server.dispatch_freeze("zz1409", {}))
        elif route == "alternate":
            EX.compose_alternate_bundle(DID)
        elif route == "recover":
            EX.recover_band_dispatch(DID, "high", DID, "x.txt")
        else:
            _stream(monkeypatch)
    failure.assert_called_once()
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


@pytest.mark.parametrize("route", ["alternate", "recover"])
def test_redispatch_publishes_after_commit(route, isolated, gov_session, tmp_path):
    from sqlalchemy import event

    @event.listens_for(isolated, "before_commit", once=True)
    def still_pending(session):
        assert not list(tmp_path.glob("handoff_*.json"))

    if route == "alternate":
        _seed_req(gov_session, "zz1409", DID, EX.RQ.ROUTE_ALT_REP, "high")
        result = EX.compose_alternate_bundle(DID)
    else:
        result = EX.recover_band_dispatch(DID, "high", DID, "x.txt")
    handoff = next(tmp_path.glob("handoff_*.json"))
    assert result["path"] == str(handoff) and "_frozen" not in result
    assert json.loads(handoff.read_text()) == json.loads(gov_session.get(D6.Handoff, handoff.stem).frozen_json)


def test_existing_handoff_blocks_commit(isolated, gov_session, tmp_path, monkeypatch):
    from sqlalchemy import event

    @event.listens_for(isolated, "before_flush")
    def no_insert(session, *args):
        if any(isinstance(obj, D6.Handoff) for obj in session.new):
            pytest.fail("existing file must be detected before inserting the handoff")

    path = tmp_path / "handoff_zz1409_t.json"
    path.write_text("prior dispatch")
    monkeypatch.setattr(D6.HND, "handoff_filename", lambda doc: path.name)
    with pytest.raises(server.HTTPException) as exc:
        asyncio.run(server.handoff_dispatch({"district_ids": [DID]}))
    assert exc.value.status_code == 409 and path.read_text() == "prior dispatch"
    assert gov_session.get(D6.Handoff, path.stem) is None


def test_handoff_recovery_and_missing_exact_file(isolated, gov_session, tmp_path, monkeypatch):
    result = asyncio.run(server.handoff_dispatch({"district_ids": [DID]}))
    row = gov_session.get(D6.Handoff, result["handoff_id"])
    path = tmp_path / (row.handoff_id + ".json")
    original = path.read_bytes()
    assert list(tmp_path.rglob("stage6_dispatch.*.json")) and (tmp_path / "status.json").exists()
    monkeypatch.setattr(server.paths, "HANDOFFS_DIR", tmp_path)
    path.rename(tmp_path / f"handoff_{row.handoff_hash}_older.json")
    with pytest.raises(server.HTTPException, match="frozen_json"):
        server.handoff_detail(row.handoff_id)
    D6.HND.write(json.loads(row.frozen_json), root=tmp_path)
    assert path.read_bytes() == original


def test_stream_recovery(isolated, gov_session, tmp_path, monkeypatch):
    result = _stream(monkeypatch)
    row = gov_session.scalar(select(R7.M7.Extraction).filter_by(
        district_id="ZZS1", handoff_hash=DOC["handoff_hash"]).order_by(R7.M7.Extraction.extraction_id.desc()))
    central = next(tmp_path.rglob("extraction_*.json"))
    cap = next(tmp_path.rglob("stage7_extract.*.json"))
    original = central.read_bytes(), json.loads(cap.read_text())
    assert str(central) == row.receipt_path
    central.unlink()
    cap.unlink()
    payload = json.loads(row.receipt_json)
    assert payload["district"] == result["districts"]["ZZS1"]
    R7.write_district_receipt(payload.pop("district"), path=central, **payload)
    assert (central.read_bytes(), json.loads(next(tmp_path.rglob("stage7_extract.*.json")).read_text())) == original


@pytest.mark.parametrize("route", ["dispatch", "recover"])
def test_disk_failure_retry_republishes_original(route, isolated, gov_session, tmp_path, monkeypatch):
    from sqlalchemy import text

    def retry():
        if route == "recover":
            return EX.recover_band_dispatch(DID, "high", DID, "x.txt")
        return asyncio.run(server.handoff_dispatch({"district_ids": [DID]}))

    with monkeypatch.context() as m:
        m.setattr(D6.HND, "_now", lambda: "2027-01-02T01:00:01Z")
        m.setattr(D6.HND, "write", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            retry()
    row = gov_session.query(D6.Handoff).filter_by(created_at="2027-01-02T01:00:01Z").one()
    assert not list(tmp_path.glob("handoff_*.json"))
    monkeypatch.setattr(D6.HND, "_now", lambda: "2027-01-02T01:00:03Z")
    result = retry()
    assert gov_session.query(D6.Handoff).filter_by(handoff_hash=row.handoff_hash).count() == 1
    assert result["path"] == row.path
    assert json.loads(next(tmp_path.glob("handoff_*.json")).read_text()) == json.loads(row.frozen_json)
    assert gov_session.scalar(text("SELECT count(*) FROM state_event WHERE district_id=:d"), {"d": DID}) == 1
    if route == "recover":
        req = gov_session.query(EX.M7.ExtractionRequest).filter_by(district_id=DID).one()
        assert result["request_id"] == req.request_id
        normal = EX.recover_band_dispatch(DID, "middle", DID, "x.txt")
        assert result.keys() == normal.keys()
        assert result["next"] == normal["next"]


def test_extract_uses_latest_exact_dispatch(isolated, monkeypatch, tmp_path):
    import types
    from sqlalchemy import event

    monkeypatch.setattr(server, "_EXTRACT_JOBS", {})
    monkeypatch.setattr(server, "threading", types.SimpleNamespace(
        Thread=lambda target, **kw: types.SimpleNamespace(start=target)))
    run = Mock(return_value={})
    monkeypatch.setattr(R7, "run_council_streaming", run)
    for second in ("01", "03"):
        stamp = f"2027-01-02T01:00:{second}Z"
        monkeypatch.setattr(D6.HND, "_now", lambda: stamp)
        result = asyncio.run(server.handoff_dispatch({"district_ids": [DID]}))
    old, new = sorted(tmp_path.glob("handoff_*.json"))
    original = old.read_bytes()
    old.unlink()
    hh = result["handoff_hash"]
    queries = []

    @event.listens_for(isolated, "do_orm_execute")
    def record_query(ctx):
        queries.append(str(ctx.statement))

    asyncio.run(server.extract_run(hh, {}))
    assert server._EXTRACT_JOBS[hh]["state"] == "done", server._EXTRACT_JOBS[hh]["error"]
    assert run.call_args.args[0] == json.loads(new.read_text())
    assert any("ORDER BY" in sql.upper() for sql in queries if "handoff" in sql)
    old.write_bytes(original)
    new.unlink()
    asyncio.run(server.extract_run(hh, {}))
    assert "frozen_json" in server._EXTRACT_JOBS[hh]["error"]
    run.assert_called_once()


@pytest.mark.parametrize("draft", [True, False])
def test_collision_after_commit_is_not_precommit_409(isolated, gov_session, monkeypatch, draft):
    monkeypatch.setattr(D6, "publish_dispatch", Mock(side_effect=FileExistsError("raced")))
    monkeypatch.setattr(server.DSTORE6, "freeze_draft", lambda s, *a, **kw: D6.dispatch_handoff(s, [DID])[0])
    with pytest.raises(FileExistsError, match="raced"):
        asyncio.run(server.dispatch_freeze("zz1409", {}) if draft else server.handoff_dispatch({"district_ids": [DID]}))
    doc = D6.publish_dispatch.call_args.args[0]
    assert gov_session.get(D6.Handoff, D6.HND.handoff_filename(doc)[:-5]) is not None


def test_record_dispatch_string(isolated, gov_session, tmp_path):
    doc, _ = D6.dispatch_handoff(gov_session, [DID])
    doc["handoff_hash"] = "zz1409str"
    target = tmp_path / D6.HND.handoff_filename(doc)
    target.touch()
    with pytest.raises(FileExistsError):
        D6.record_dispatch(gov_session, doc, str(target))
    target.unlink()
    assert D6.record_dispatch(gov_session, doc, str(target)) == target.stem


def test_receipt_string(isolated, tmp_path):
    path = tmp_path / "nested" / "receipt.json"
    assert R7.write_district_receipt({"district_id": DID}, "zz1409", path=str(path)) == str(path)
    assert path.is_file()


def test_blank_path(isolated):
    with pytest.raises(FileNotFoundError, match="frozen_json"):
        R7.load_recorded_handoff("")
