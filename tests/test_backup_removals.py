"""#1439: actual exporters over empty, connection-local tables. Rollback drops all fixtures."""
import json

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from infrastructure.acquisition.common import district_status as DS, paths
from infrastructure.acquisition.process_governance import server
from infrastructure.acquisition.stage5_filter import build_signals as BS

pytestmark = [pytest.mark.integration, pytest.mark.govdb]
DID = "ZZ1439X"
FLAG = dict(scope="district", target_id=DID, district_id=DID, directive="check",
            actor="tester", created_at="2027-01-02", resolved_at=None)
EVENT = dict(stage=1, stage_name="queue", outcome="queued", at="2027-01-02",
             checkpoint="gate@1", event_type="approved", actor="tester")


def refused(out, backup, export):
    out.write_text(json.dumps(backup) + "\n")
    before = out.read_bytes()
    with pytest.raises(RuntimeError, match=f"Refusing to overwrite {out.name}"):
        export()
    assert out.read_bytes() == before


def test_split(gov_session, tmp_path):
    out = tmp_path / "cluster_splits.json"
    gov_session.execute(text("CREATE TEMP TABLE cluster_split (rec_key text PRIMARY KEY, created_at text)"))
    refused(out, [DID], lambda: BS.export_splits(gov_session, out))
    BS.import_splits(gov_session, out)
    assert BS.export_splits(gov_session, out) == 1
    assert json.loads(out.read_text()) == [DID]


def test_flags(gov_session, tmp_path, monkeypatch):
    out = tmp_path / "followup_flags.json"
    monkeypatch.setattr(paths, "FOLLOWUP_FLAGS_JSON", out)
    gov_session.execute(text("CREATE TEMP TABLE followup_flag (LIKE public.followup_flag)"))

    def export():
        return server._backup_followups(gov_session)

    refused(out, [FLAG], export)
    gov_session.execute(text("""
        INSERT INTO followup_flag (id, scope, target_id, district_id, directive, actor, created_at)
        VALUES (1, :scope, :target_id, :district_id, :directive, :actor, :created_at)
    """), FLAG)
    refused(out, [FLAG, FLAG], export)
    out.write_text(json.dumps([FLAG]))
    gov_session.execute(text("UPDATE followup_flag SET resolved_at='2027-01-03' WHERE id=1"))
    assert export() == 1
    assert json.loads(out.read_text()) == [dict(FLAG, resolved_at="2027-01-03")]
    gov_session.execute(text("DELETE FROM followup_flag WHERE id=1"))
    refused(out, [dict(FLAG, resolved_at="2027-01-03")], export)


def test_lost_resolution(gov_session, tmp_path, monkeypatch):
    out = tmp_path / "followup_flags.json"
    monkeypatch.setattr(paths, "FOLLOWUP_FLAGS_JSON", out)
    gov_session.execute(text("CREATE TEMP TABLE followup_flag (LIKE public.followup_flag)"))
    gov_session.execute(text("""
        INSERT INTO followup_flag (id, scope, target_id, district_id, directive, actor, created_at)
        VALUES (1, :scope, :target_id, :district_id, :directive, :actor, :created_at)
    """), FLAG)
    refused(out, [dict(FLAG, resolved_at="2027-01-03")], lambda: server._backup_followups(gov_session))


@pytest.mark.parametrize("action", ["split", "create", "resolve"])
def test_console_conflict(action, gov_session, tmp_path, monkeypatch):
    # Endpoint commits release savepoints only. The fixture rolls back the outer transaction.
    factory = sessionmaker(bind=gov_session.connection(), join_transaction_mode="create_savepoint")
    monkeypatch.setattr(server.gdb, "get_session_factory", lambda: factory)
    monkeypatch.setattr(BS, "recompute_attention", lambda *_: None)
    monkeypatch.setattr(BS, "recompute_labeled_topology", lambda *_: None)
    refreshed = []
    monkeypatch.setattr(server, "_refresh_filtered", lambda con, did: refreshed.append(did))
    if action == "split":
        out = tmp_path / "cluster_splits.json"
        monkeypatch.setattr(server, "CLUSTER_SPLITS_JSON", out)
        gov_session.execute(text("CREATE TEMP TABLE cluster_split (rec_key text PRIMARY KEY, created_at text)"))
        gov_session.execute(text("CREATE TEMP TABLE record (rec_key text, district_id text, cluster_id text)"))
        gov_session.execute(text("INSERT INTO record VALUES (:d, :d, NULL)"), {"d": DID})
        url, backup = f"/api/split/{DID}", ["ZZ_LOST"]
        query = text("SELECT rec_key FROM cluster_split")
    else:
        out = tmp_path / "followup_flags.json"
        monkeypatch.setattr(paths, "FOLLOWUP_FLAGS_JSON", out)
        gov_session.execute(text("CREATE TEMP TABLE followup_flag (LIKE public.followup_flag)"))
        gov_session.execute(text("ALTER TABLE followup_flag ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY"))
        if action == "resolve":
            gov_session.execute(text("""
                INSERT INTO followup_flag (scope, target_id, district_id, directive, actor, created_at)
                VALUES (:scope, :target_id, :district_id, :directive, :actor, :created_at)
            """), FLAG)
        url = "/api/followup" + ("/1/resolve" if action == "resolve" else "")
        backup = [dict(FLAG, directive="lost")]
        query = text("SELECT id, resolved_at FROM followup_flag")
    out.write_text(json.dumps(backup) + "\n")
    before = out.read_bytes()
    rows = gov_session.execute(query).all()
    client = TestClient(server.app, raise_server_exceptions=False)
    response = client.post(url, json=FLAG)
    after = gov_session.execute(query).all()
    assert (response.status_code, after, refreshed) == (409, rows, [])
    assert f"Refusing to overwrite {out.name}" in response.json()["detail"]
    assert out.read_bytes() == before
    out.write_text("[]")
    assert client.post(url, json=FLAG).status_code == 200
    assert gov_session.execute(query).all() != rows
    assert refreshed == ([DID] if action == "split" else [])
    result = json.loads(out.read_text())
    if action == "split":
        assert result == [DID]
    else:
        assert bool(result[0]["resolved_at"]) == (action == "resolve")


def test_status(gov_session, tmp_path):
    out = tmp_path / "district_status.json"
    gov_session.execute(text("CREATE TEMP TABLE state_event (LIKE public.state_event)"))
    gov_session.execute(text(DS.CURRENT_STATE_VIEW.replace("CREATE OR REPLACE VIEW", "CREATE TEMP VIEW")))

    def export():
        return DS.export_status(gov_session, out)

    backup = {"districts": {DID: {"history": [EVENT], "outcome": "queued"}}}
    refused(out, backup, export)
    gov_session.execute(text("""
        INSERT INTO state_event (event_id, district_id, stage, stage_name, event_type, outcome, created_at)
        VALUES (2, :did, 2, 'discover', 'done', 'done', '2027-01-03')
    """), {"did": DID})
    refused(out, backup, export)
    gov_session.execute(text("""
        INSERT INTO state_event (event_id, district_id, stage, stage_name, event_type, outcome,
                                 created_at, checkpoint, actor)
        VALUES (1, :did, :stage, :stage_name, :event_type, :outcome, :at, :checkpoint, :actor)
    """), dict(EVENT, did=DID))
    assert export() == 1
    district = json.loads(out.read_text())["districts"][DID]
    assert district["outcome"] == "done"
    assert district["history"][0] == EVENT
