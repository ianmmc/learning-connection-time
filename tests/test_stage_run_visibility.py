"""Console run controls and the follow-up worker share the batch's in-flight state (#915)."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from infrastructure.acquisition.process_governance import server


def test_batch_run_acquisition_does_not_wait_after_an_idle_read(monkeypatch):
    bid = "batch_915"
    lock = Mock()
    lock.locked.return_value = False
    lock.acquire.return_value = False
    monkeypatch.setattr(server, "_BATCH_RUN_LOCKS", {bid: lock})

    with pytest.raises(HTTPException) as exc:
        server._acquire_batch_run(bid)
    assert exc.value.status_code == 409
    lock.acquire.assert_called_once_with(blocking=False)


@pytest.mark.parametrize("failure", [None, RuntimeError, SystemExit])
def test_autoflow_stage_run_visibility(monkeypatch, failure):
    bid = "batch_915"
    stages = ("discover", "capture", "process")
    summary = {"todo": 1, "skipped": 0, "results": []}
    for name in ("_BATCH_RUN_LOCKS", "_AUTOFLOW_JOBS", "_DISCOVER_JOBS", "_CAPTURE_JOBS",
                 "_PROCESS_JOBS"):
        monkeypatch.setattr(server, name, {})
    monkeypatch.setattr(server, "_batch_from_db", lambda _: {"batch_status": "approved"})
    monkeypatch.setattr(server.gdb, "session_scope", lambda: nullcontext(
        SimpleNamespace(scalars=lambda _: [])))
    monkeypatch.setattr(server.BSTORE, "approve_batch", lambda *a: None)
    monkeypatch.setattr(server.BSTORE, "list_batches", lambda _: [{"batch_id": bid, "status": "approved"}])
    monkeypatch.setattr(server, "_record_gate1", lambda *a, **kw: None)
    monkeypatch.setattr(server.H2, "status_for_batch", lambda _: [])
    for stage in (server.H3, server.H4):
        monkeypatch.setattr(stage, "status_for_batch", lambda _: {"districts": [], "rollup": {}})

    client = TestClient(server.app)
    snapshots = {}

    def queue_running():
        row, = client.get("/api/queue").json()
        return row["run_in_flight"]

    assert queue_running() is False

    def run(stage):
        def fake(batch, *, on_event=None, **kw):
            if on_event:
                on_event("completed", {"district_id": "test-district"})
            snapshots[stage] = [
                (client.get(f"/api/{pane}/{bid}").json(),
                 client.post(f"/api/{pane}/{bid}/run", json={}).status_code)
                for pane in stages
            ]
            assert queue_running() is True
            assert client.post(f"/api/capture/{bid}/retry", json={}).status_code == 409
            if stage == "capture" and failure:
                raise failure("fixture stop")
            return summary
        return fake

    monkeypatch.setattr(server.H2, "run_batch", run("discover"))
    monkeypatch.setattr(server.H3, "run_batch", run("capture"))
    monkeypatch.setattr(server, "run_stage4_with_ingest", run("process"))
    server._autoflow_followup(bid, "fixture")

    visited = stages[:2] if failure else stages
    assert tuple(snapshots) == visited
    missing = [stage for stage in visited if snapshots[stage][stages.index(stage)][0]["job"] is None]
    assert not missing, f"autoflow jobs invisible: {missing}"
    for stage in visited:
        for pane, (status, code) in zip(stages, snapshots[stage]):
            assert code == 409
            if pane == stage:
                assert status["job"]["state"] == "running"
                assert status["job"]["events"] == [
                    {"kind": "completed", "district_id": "test-district"}]
            assert status["run_in_flight"] is True

    for pane in stages:
        status = client.get(f"/api/{pane}/{bid}").json()
        assert status["run_in_flight"] is False
        if pane not in visited:
            assert status["job"] is None
        elif pane == "capture" and failure:
            assert status["job"]["state"] == ("halted" if failure is SystemExit else "error")
            assert "fixture stop" in status["job"]["error"]
        else:
            assert status["job"]["state"] == "done"
            assert status["job"]["summary"] == summary
    assert queue_running() is False
    server._acquire_batch_run(bid).release()
