"""#1241 — the per-request schema bootstraps (`ensure_signal_schema`, `ensure_cache_schema`,
`init_precious_schema`) must not take blocking table locks when the schema is already in place.

In PostgreSQL, `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` acquires an `AccessExclusiveLock` even
when the column already exists, and `CREATE INDEX IF NOT EXISTS` acquires a `ShareLock` even when
the index already exists. Because console read endpoints (`/api/fidelity-triage`,
`/api/attribution`, and Stage 2/3/4 `status_for_batch`) deliberately self-bootstrap per request,
running those DDL statements unconditionally causes concurrent read-only transactions to block or
deadlock on `(district, record)` and `(capture, processed_doc)`.
"""
import threading
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from infrastructure.acquisition.common import cache_ingest as CI
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.stage5_filter import build_signals as BS

pytestmark = pytest.mark.govdb

_SCHEMA_TABLES = (
    "district",
    "record",
    "representation",
    "district_target",
    "discovery_school",
    "candidate",
    "capture",
    "processed_doc",
)


def _init_all_schemas():
    try:
        gdb.get_engine().connect().close()
    except Exception as e:
        pytest.skip(f"governance Postgres unavailable: {type(e).__name__}: {e}")
    gdb.init_precious_schema()
    with gdb.session_scope() as con:
        BS.ensure_signal_schema(con)
        CI.ensure_cache_schema(con)


def _held_relation_locks(con, tables):
    return con.execute(
        text(
            """SELECT c.relname, l.mode
               FROM pg_locks l
               JOIN pg_class c ON c.oid = l.relation
               WHERE l.pid = pg_backend_pid()
                 AND c.relnamespace = 'public'::regnamespace
                 AND c.relname = ANY(:tables)
               ORDER BY c.relname, l.mode"""
        ),
        {"tables": list(tables)},
    ).fetchall()


def test_ensure_signal_and_cache_schema_take_no_table_locks_when_present():
    """Steady-state calls must check the catalog before issuing ALTER/CREATE INDEX so they take
    no relation locks on existing signal or cache tables."""
    _init_all_schemas()

    with gdb.session_scope() as con:
        BS.ensure_signal_schema(con)
        CI.ensure_cache_schema(con)
        locks = _held_relation_locks(con, _SCHEMA_TABLES)

    assert locks == [], f"steady-state schema ensure acquired table locks: {locks}"


def test_console_read_endpoints_do_not_deadlock_concurrent_reader():
    """Reproduces #1241: a concurrent read-only transaction reading `record`/`processed_doc`
    then `district`/`capture` must not deadlock or block when `/api/fidelity-triage` or
    `/api/attribution` runs."""
    from fastapi.testclient import TestClient
    from infrastructure.acquisition.process_governance.server import app

    _init_all_schemas()
    client = TestClient(app)
    eng = gdb.get_engine()

    results: dict = {}

    def _call_endpoints():
        try:
            r1 = client.get("/api/fidelity-triage")
            r2 = client.get("/api/attribution")
            results["statuses"] = (r1.status_code, r2.status_code)
        except Exception as exc:  # noqa: BLE001
            results["error"] = exc

    with eng.connect() as reader:
        with reader.begin():
            # Hold AccessShareLock on record and processed_doc (opposite order from the ALTERs).
            reader.execute(text("SELECT 1 FROM record LIMIT 1")).fetchall()
            reader.execute(text("SELECT 1 FROM processed_doc LIMIT 1")).fetchall()

            worker = threading.Thread(target=_call_endpoints, daemon=True)
            worker.start()

            # Wait until either the worker finishes (fixed) or it blocks waiting for a lock (bug).
            blocked = None
            deadline = time.monotonic() + 2.0
            while worker.is_alive() and time.monotonic() < deadline:
                blocked = reader.execute(
                    text(
                        """SELECT 1
                           FROM pg_locks l
                           JOIN pg_class c ON c.oid = l.relation
                           WHERE NOT l.granted
                             AND c.relname IN ('record', 'processed_doc')"""
                    )
                ).first()
                if blocked:
                    break
                time.sleep(0.02)

            # Complete the read-only transaction's second read; before the fix this triggers
            # DeadlockDetected on (district, record) or (capture, processed_doc).
            reader.execute(text("SELECT 1 FROM district LIMIT 1")).fetchall()
            reader.execute(text("SELECT 1 FROM capture LIMIT 1")).fetchall()

    worker.join(timeout=5.0)
    assert not blocked, "console read endpoint waited behind an open reader"
    assert not worker.is_alive(), "console read endpoint thread hung waiting on table lock"
    assert "error" not in results, f"console read endpoint failed: {results.get('error')!r}"
    assert results.get("statuses") == (200, 200)


@pytest.fixture
def bounded_waits():
    """Every transaction in the test gives up on a lock after 1s, so a wait is an error, not a hang."""
    from sqlalchemy import event

    _init_all_schemas()
    eng = gdb.get_engine()

    def _bound(conn):
        conn.exec_driver_sql("SET LOCAL lock_timeout = '1s'")

    event.listen(eng, "begin", _bound)
    yield eng
    event.remove(eng, "begin", _bound)


def test_init_precious_schema_never_waits_on_a_reader_or_writer(bounded_waits):
    """`GET /api/discovery-policy` runs init_precious_schema per request. With the schema current, an
    open transaction on EVERY precious table must not make it wait (a reader used to block it on nine).
    ROW EXCLUSIVE is the writer's lock: it also conflicts with the SHARE lock of a no-op CREATE INDEX."""
    from infrastructure.acquisition.process_governance import server  # noqa: F401  (registers every precious model)

    tables = sorted(gdb.Base.metadata.tables)
    assert {"label", "gate_mode", "extraction", "handoff"} <= set(tables)
    with bounded_waits.connect() as other:
        other.execute(text(f"LOCK TABLE {', '.join(tables)} IN ROW EXCLUSIVE MODE"))
        gdb.init_precious_schema()      # LockNotAvailable here = the regression
        other.rollback()


def test_concurrent_precious_bootstraps_take_turns(bounded_waits):
    """On an outdated DB two unserialized bootstraps deadlock (both hold a backfill's lock, both then
    ALTER the same table), so the second must wait for the first."""
    with bounded_waits.connect() as first:
        first.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": gdb._PRECIOUS_BOOTSTRAP_LOCK})
        with pytest.raises(OperationalError, match="lock timeout"):
            gdb.init_precious_schema()
        first.rollback()


@pytest.fixture
def scratch(gov_session):
    """A rollback-only private schema: these tests drop columns, which must never lock (or touch) the
    real tables of a live local DB."""
    gov_session.execute(text("CREATE SCHEMA zz_1241_scratch"))
    gov_session.execute(text("SET LOCAL search_path TO zz_1241_scratch"))
    return gov_session


def _columns(con, table):
    return {r[0]: r for r in con.execute(text(
        "SELECT attname, attnotnull, atthasdef FROM pg_attribute "
        "WHERE attrelid = to_regclass(:t) AND attnum > 0 AND NOT attisdropped"), {"t": table})}


def test_missing_columns_and_indexes_are_still_added(scratch):
    """The incremental-migration path: a table that predates a column or index still gains it."""
    BS.ensure_signal_schema(scratch)
    CI.ensure_cache_schema(scratch)
    dropped = (("district", "attention_score"), ("record", "attention_reasons_json"),
               ("capture", "err"), ("processed_doc", "fidelity_json"))
    for tbl, col in dropped:
        scratch.execute(text(f"ALTER TABLE {tbl} DROP COLUMN {col}"))
    scratch.execute(text("DROP INDEX ix_record_tier"))

    BS.ensure_signal_schema(scratch)
    CI.ensure_cache_schema(scratch)

    for tbl, col in dropped:
        assert col in _columns(scratch, tbl), f"missing column {tbl}.{col} was not restored"
    assert scratch.execute(text("SELECT to_regclass('ix_record_tier')")).scalar() is not None


def test_precious_migrations_still_apply_to_an_older_table(scratch):
    """The precious list: a missing column is added, and gate_mode still sheds its legacy
    NOT NULL + DEFAULT (PR #248) now that its DO block is catalog-guarded."""
    from infrastructure.acquisition.process_governance import server  # noqa: F401  (registers every precious model)

    gdb.Base.metadata.create_all(scratch.connection())
    assert _columns(scratch, "gate_mode"), "create_all did not build into the scratch schema"
    scratch.execute(text("ALTER TABLE label DROP COLUMN facets_json"))
    scratch.execute(text("DROP INDEX ix_extraction_request_ask"))
    scratch.execute(text("ALTER TABLE gate_mode ALTER COLUMN configured_mode SET NOT NULL, "
                         "ALTER COLUMN configured_mode SET DEFAULT 'manual'"))

    gdb.execute_ddl_if_needed(scratch, gdb._PRECIOUS_ALTERS)

    assert "facets_json" in _columns(scratch, "label")
    assert scratch.execute(text("SELECT to_regclass('ix_extraction_request_ask')")).scalar() is not None
    _name, notnull, hasdef = _columns(scratch, "gate_mode")["configured_mode"]
    assert (notnull, hasdef) == (False, False)


def test_unsupported_ddl_forms_are_executed_not_skipped(scratch):
    """Only single-action, unqualified statements may be skipped on a catalog match."""
    scratch.execute(text("CREATE TABLE multi (x int)"))
    gdb.execute_ddl_if_needed(scratch, [
        "ALTER TABLE multi ADD COLUMN IF NOT EXISTS x int, ADD COLUMN IF NOT EXISTS y int"])
    assert "y" in _columns(scratch, "multi")
