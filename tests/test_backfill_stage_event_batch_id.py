"""#577: the one-time `state_event.batch_id` backfill, on connection-scoped TEMP tables only."""
import json
from contextlib import contextmanager

import pytest
from sqlalchemy import text

from infrastructure.acquisition.maintenance import backfill_stage_event_batch_id as BF

pytestmark = pytest.mark.govdb

T1, T2, T3 = "2026-06-01T00:00:00Z", "2026-07-01T00:00:00Z", "2026-08-01T00:00:00Z"


@pytest.fixture
def log(gov_session, monkeypatch):
    s = gov_session
    s.get_bind().commit()   # end gov_session's probe transaction, so commit/rollback below are real
    for table, columns in (
        ("batch", "batch_id, created_at, status, first_approved_at, approved_at"),
        ("batch_district", "batch_id, district_id, included"),
        ("state_event", "event_id, district_id, stage, outcome, batch_id, created_at, "
                        "checkpoint, event_type, note"),
    ):
        s.execute(text(f"CREATE TEMP TABLE {table} AS SELECT {columns} FROM public.{table} WITH NO DATA"))
    s.execute(text("""INSERT INTO batch VALUES
        ('b1', :a, 'approved', :a, :a), ('b2', :b, 'approved', :b, :b)"""), {"a": T1, "b": T3})
    s.execute(text("INSERT INTO batch_district VALUES ('b1','one',true), ('b1','two',true), "
                   "('b2','two',true), ('b1','dropped',false)"))
    s.execute(text("""INSERT INTO state_event VALUES
        (1,'one',3,'captured_all',NULL,:mid), (2,'two',4,'processed_all',NULL,:mid),
        (3,'two',4,'processed_all',NULL,:late), (4,'dropped',3,'captured_all',NULL,:mid),
        (5,'one',5,'ingested',NULL,:mid), (6,'one',NULL,'failed',NULL,:mid),
        (7,'two',2,'found_all','b2',:late)"""), {"mid": T2, "late": T3})
    s.commit()

    @contextmanager
    def scope():
        yield s
        s.commit()
    monkeypatch.setattr(BF.gdb, "session_scope", scope)
    monkeypatch.setattr(BF.DS, "export", lambda: 0)
    yield s
    s.rollback()
    s.execute(text("DROP TABLE pg_temp.state_event, pg_temp.batch_district, pg_temp.batch"))
    s.commit()


def _stamps(s):
    return dict(s.execute(text("SELECT event_id, batch_id FROM state_event ORDER BY 1")).all())


BEFORE = {1: None, 2: None, 3: None, 4: None, 5: None, 6: None, 7: "b2"}


@pytest.mark.parametrize("argv", [[], ["--dry-run"]])
def test_without_apply_nothing_is_written(log, tmp_path, capsys, argv):
    receipt = tmp_path / "r.json"
    BF.main([*argv, "--receipt", str(receipt)])
    assert _stamps(log) == BEFORE and not receipt.exists()
    out = capsys.readouterr().out
    assert "stamp: 2" in out and "leave NULL: 2" in out and "DRY RUN" in out


def test_apply_stamps_only_the_unambiguous_rows_and_is_idempotent(log, tmp_path):
    """Event 2 predates b2, so only b1 could have produced it; event 3 could be either batch's;
    event 4's district was dropped from its batch; 5 and 6 are out of scope; 7 is already stamped."""
    receipt = tmp_path / "r.json"
    BF.main(["--apply", "--receipt", str(receipt)])
    assert _stamps(log) == {**BEFORE, 1: "b1", 2: "b1"}
    doc = json.loads(receipt.read_text())
    assert [(r["event_id"], r["batch_id"]) for r in doc["stamped"]] == [(1, "b1"), (2, "b1")]
    assert [r["event_id"] for r in doc["ambiguous"]] == [3, 4]
    BF.main(["--apply", "--receipt", str(tmp_path / "second.json")])
    assert _stamps(log) == {**BEFORE, 1: "b1", 2: "b1"} and not (tmp_path / "second.json").exists()


def test_a_row_stamped_since_the_plan_rolls_everything_back(log, tmp_path):
    stamps, ambiguous = BF.plan(log)
    log.execute(text("UPDATE state_event SET batch_id = 'b9' WHERE event_id = 2"))
    log.commit()
    with pytest.raises(RuntimeError, match="event 2"):
        BF.apply(log, stamps, ambiguous, tmp_path / "r.json")
    assert _stamps(log) == {**BEFORE, 2: "b9"}
    assert not (tmp_path / "r.json").exists()


@pytest.mark.parametrize("status", ["abandoned", "draft", "approved"])
def test_unapproved_at_event_neither_receives_nor_blocks_stamp(log, tmp_path, status):
    log.execute(text("INSERT INTO batch VALUES ('bad', :a, :status, :approval, :approval)"),
                {"a": T1, "status": status, "approval": T3 if status == "approved" else None})
    log.execute(text("INSERT INTO batch_district VALUES ('bad','only_577',true), ('bad','one',true)"))
    log.execute(text("INSERT INTO state_event VALUES (8,'only_577',2,'found_all',NULL,:mid)"), {"mid": T2})
    BF.main(["--apply", "--receipt", str(tmp_path / "r.json")])
    assert _stamps(log) == {**BEFORE, 1: "b1", 2: "b1", 8: None}


@pytest.mark.parametrize("approval", ["approved", "auto-approved (follow-up autoflow)"])
def test_membership_at_event_not_after_reopen_and_exclusion(log, approval):
    log.execute(text("INSERT INTO batch VALUES ('old', :a, 'draft', :a, NULL)"), {"a": T1})
    log.execute(text("INSERT INTO batch_district VALUES ('old','one',false), ('old','old_577',false)"))
    log.execute(text("""INSERT INTO state_event VALUES
        (-2,'one',NULL,NULL,NULL,:a,'gate@1','approved',:note),
        (-1,'old_577',NULL,NULL,NULL,:a,'gate@1','approved',:note),
        (8,'old_577',2,'found_all',NULL,:mid,NULL,NULL,NULL),
        (9,'one',NULL,NULL,NULL,:late,'gate@1','reopened','gate@1 reopened old'),
        (10,'old_577',NULL,NULL,NULL,:late,'gate@1','reopened','gate@1 reopened old'),
        (11,'one',3,'captured_all',NULL,:late,NULL,NULL,NULL),
        (12,'old_577',3,'captured_all',NULL,:late,NULL,NULL,NULL)"""),
        {"a": T1, "mid": T2, "late": T3, "note": f"gate@1 {approval} old"})
    stamps, ambiguous = BF.plan(log)
    assert {r["event_id"]: r["batch_id"] for r in stamps} == {2: "b1", 8: "old", 11: "b1"}
    assert {r["event_id"]: r["candidates"] for r in ambiguous}[1] == ["b1", "old"]


def test_missing_prior_roster_cannot_make_another_batch_unique(log):
    log.execute(text("INSERT INTO batch VALUES ('reopened', :a, 'approved', :a, :late)"),
                {"a": T1, "late": T3})
    log.execute(text("INSERT INTO batch_district VALUES ('reopened','one',false), ('reopened','two',true)"))
    assert BF.plan(log)[0] == []
