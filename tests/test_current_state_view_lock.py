"""#1303 — `district_status.ensure_schema()` must not re-issue `CREATE OR REPLACE VIEW current_state`
on every load/save. Postgres takes ACCESS EXCLUSIVE on the view even when its definition is unchanged,
so every load/save waits behind an open reader (and later readers queue behind the DDL)."""
import hashlib
import threading
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, event, text

from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import district_status as DS
from infrastructure.utilities.db_url import engine_connect_args, sqlalchemy_url

pytestmark = pytest.mark.govdb

_LOCK_TIMEOUT = "2000ms"


def _empty():
    return {"schema_version": DS.SCHEMA_VERSION, "last_updated": None, "districts": {}, "_events": []}


def _require_govdb():
    try:
        gdb.get_engine().connect().close()
    except Exception as e:
        pytest.skip(f"governance Postgres unavailable: {type(e).__name__}: {e}")


def _engine_with_search_path(schemas: str, quote_all_identifiers: bool = False):
    url = gdb.governance_url()
    options = f"-c search_path={schemas} -c lock_timeout={_LOCK_TIMEOUT}"
    if quote_all_identifiers:
        options += " -c quote_all_identifiers=on"
    return create_engine(
        sqlalchemy_url(url),
        connect_args={**engine_connect_args(url), "options": options})


@pytest.fixture
def scratch_db(monkeypatch):
    """A uniquely named throwaway schema gdb points at via search_path. Never pre-dropped; dropped
    on teardown even if engine setup or disposal fails, so the configured database's own view and
    comment are never altered."""
    _require_govdb()
    admin = gdb.get_engine()
    schema = f"zz_1303_{uuid.uuid4().hex[:16]}"
    with admin.begin() as con:
        con.execute(text(f'CREATE SCHEMA "{schema}"'))
    eng = None
    try:
        eng = _engine_with_search_path(schema)
        monkeypatch.setattr(gdb, "_engine", eng)
        monkeypatch.setattr(gdb, "_SessionLocal", None)
        yield eng
    finally:
        try:
            if eng is not None:
                eng.dispose()
        finally:
            with admin.begin() as con:
                con.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


@pytest.fixture
def extra_schema():
    """A second uniquely named throwaway schema, for the two-schema input-binding test."""
    _require_govdb()
    admin = gdb.get_engine()
    schema = f"zz_1303_{uuid.uuid4().hex[:16]}"
    with admin.begin() as con:
        con.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        yield schema
    finally:
        with admin.begin() as con:
            con.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


@contextmanager
def _hold_reader(eng):
    """Hold an open transaction with an AccessShareLock on current_state."""
    with eng.connect() as reader:
        with reader.begin():
            reader.execute(text("SELECT 1 FROM current_state LIMIT 1")).fetchall()
            yield


def _view_columns(con):
    return {r[0] for r in con.execute(text(
        "SELECT a.attname FROM pg_attribute a "
        "JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relname = 'current_state' "
        "AND a.attnum > 0 AND NOT a.attisdropped"))}


def _view_comment(con):
    return con.execute(text(
        "SELECT obj_description(c.oid, 'pg_class') FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relname = 'current_state'")).scalar()


def _installed_sha(con):
    """sha256 of pg_get_viewdef under the fixed settings the view stamp is defined with."""
    if not con.in_transaction():
        con.begin()
    view_oid = con.execute(text("SELECT 'current_state'::regclass::oid")).scalar()
    search_path, quote_all = con.execute(text(
        "SELECT current_setting('search_path'), current_setting('quote_all_identifiers')")).one()
    try:
        con.execute(text(
            "SELECT set_config('search_path', 'pg_catalog', true), "
            "       set_config('quote_all_identifiers', 'off', true)"))
        viewdef = con.execute(
            text("SELECT pg_get_viewdef(CAST(:oid AS oid))"), {"oid": view_oid}).scalar()
    finally:
        con.execute(text(
            "SELECT set_config('search_path', :search_path, true), "
            "       set_config('quote_all_identifiers', :quote_all, true)"),
            {"search_path": search_path, "quote_all": quote_all})
    return hashlib.sha256(viewdef.encode()).hexdigest()


def _insert_event(con, district_id, stage):
    con.execute(DS.INSERT_STATE_EVENT, {
        "district_id": district_id, "name": "N", "state": "ZZ", "stage": stage,
        "stage_name": f"stage{stage}", "checkpoint": None, "event_type": "event",
        "outcome": None, "topology": None, "batch_id": None, "fingerprints_json": None,
        "actor": "test", "note": "", "created_at": "2026-12-28T00:00:00Z"})


def test_load_under_open_reader_does_not_wait(scratch_db):
    DS.ensure_schema()
    with _hold_reader(scratch_db):
        assert DS.load()["districts"] == {}


def test_save_under_open_reader_does_not_wait(scratch_db):
    DS.ensure_schema()
    with _hold_reader(scratch_db):
        assert DS.save(_empty(), export=False) == 0


def test_load_with_quote_all_identifiers_on_under_open_reader(scratch_db, monkeypatch):
    DS.ensure_schema()
    with scratch_db.begin() as con:
        _insert_event(con, "D1303", 2)
    with scratch_db.connect() as con:
        schema = con.execute(text("SELECT current_schema()")).scalar()
        oid_before = con.execute(text("SELECT 'current_state'::regclass::oid")).scalar()
        comment_before = _view_comment(con)
    on_eng = _engine_with_search_path(schema, quote_all_identifiers=True)
    ddl = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if "CREATE OR REPLACE VIEW" in statement.upper():
            ddl.append(statement)

    event.listen(on_eng, "before_cursor_execute", before_cursor_execute)
    try:
        monkeypatch.setattr(gdb, "_engine", on_eng)
        monkeypatch.setattr(gdb, "_SessionLocal", None)
        with _hold_reader(scratch_db):
            assert DS.load()["districts"]["D1303"]["furthest_stage"] == 2
        assert ddl == []
        with scratch_db.connect() as con:
            assert con.execute(text("SELECT 'current_state'::regclass::oid")).scalar() == oid_before
            assert _view_comment(con) == comment_before
    finally:
        event.remove(on_eng, "before_cursor_execute", before_cursor_execute)
        on_eng.dispose()


def test_ensure_schema_under_open_reader_does_not_wait(scratch_db):
    DS.ensure_schema()
    with scratch_db.connect() as con:
        oid_before = con.execute(text("SELECT 'current_state'::regclass::oid")).scalar()
        comment_before = _view_comment(con)
    with _hold_reader(scratch_db):
        DS.ensure_schema()
    with scratch_db.connect() as con:
        assert con.execute(text("SELECT 'current_state'::regclass::oid")).scalar() == oid_before
        assert _view_comment(con) == comment_before


def test_fresh_schema_creates_state_event_and_view(scratch_db):
    with scratch_db.connect() as con:
        assert con.execute(text("SELECT to_regclass('state_event')")).scalar() is None
        assert con.execute(text("SELECT to_regclass('current_state')")).scalar() is None
    DS.ensure_schema()
    with scratch_db.connect() as con:
        assert con.execute(text("SELECT to_regclass('state_event')")).scalar() is not None
        assert {"district_id", "name", "state", "furthest_stage"} <= _view_columns(con)
        source = hashlib.sha256(DS.CURRENT_STATE_VIEW.encode()).hexdigest()
        assert _view_comment(con) == f"definition-sha256:{source}:{_installed_sha(con)}"
    assert DS.load()["districts"] == {}


def test_changed_definition_reaches_existing_view(scratch_db, monkeypatch):
    DS.ensure_schema()
    with scratch_db.connect() as con:
        assert "probe" not in _view_columns(con)
    changed = DS.CURRENT_STATE_VIEW.replace(
        "la.last_event_at\n", "la.last_event_at,\n       'changed'::text AS probe\n")
    assert changed != DS.CURRENT_STATE_VIEW
    monkeypatch.setattr(DS, "CURRENT_STATE_VIEW", changed)
    DS.ensure_schema()
    with scratch_db.connect() as con:
        assert "probe" in _view_columns(con)
        source = hashlib.sha256(changed.encode()).hexdigest()
        assert _view_comment(con) == f"definition-sha256:{source}:{_installed_sha(con)}"


def test_legacy_view_replacement_is_detected_and_refreshed(scratch_db, monkeypatch):
    """B -> legacy -> B: an unpatched writer runs CREATE OR REPLACE VIEW directly and leaves B's
    comment in place; B must still detect the installed definition changed and refresh."""
    legacy_view = DS.CURRENT_STATE_VIEW
    min_view = legacy_view.replace("MAX(stage)", "MIN(stage)")
    assert min_view != legacy_view
    monkeypatch.setattr(DS, "CURRENT_STATE_VIEW", min_view)
    DS.ensure_schema()
    with scratch_db.begin() as con:
        _insert_event(con, "D1303", 2)
        _insert_event(con, "D1303", 7)
    assert DS.load()["districts"]["D1303"]["furthest_stage"] == 2
    with scratch_db.connect() as con:
        stamp_before = _view_comment(con)
    with scratch_db.begin() as con:          # legacy writer: DDL only, comment retained
        con.execute(text(legacy_view))
    with scratch_db.connect() as con:
        assert _view_comment(con) == stamp_before
    assert DS.load()["districts"]["D1303"]["furthest_stage"] == 2
    with scratch_db.connect() as con:
        source = hashlib.sha256(min_view.encode()).hexdigest()
        assert _view_comment(con) == f"definition-sha256:{source}:{_installed_sha(con)}"


def test_view_rebinds_when_state_event_resolves_to_another_schema(scratch_db, extra_schema, monkeypatch):
    with scratch_db.connect() as con:
        first_schema = con.execute(text("SELECT current_schema()")).scalar()
    second_eng = _engine_with_search_path(extra_schema)
    try:
        DS.StateEvent.__table__.create(second_eng, checkfirst=True)
        with second_eng.begin() as con:
            _insert_event(con, "other_schema", 4)
        path_eng = _engine_with_search_path(f"{first_schema},{extra_schema}")
        try:
            monkeypatch.setattr(gdb, "_engine", path_eng)
            monkeypatch.setattr(gdb, "_SessionLocal", None)
            assert set(DS.load()["districts"]) == {"other_schema"}
            # A state_event table now appears earlier in search_path; the view must rebind.
            DS.StateEvent.__table__.create(scratch_db, checkfirst=True)
            with scratch_db.begin() as con:
                _insert_event(con, "local", 4)
            assert set(DS.load()["districts"]) == {"local"}
        finally:
            path_eng.dispose()
    finally:
        second_eng.dispose()


def test_two_concurrent_refreshes_replace_view_once(scratch_db, monkeypatch):
    DS.ensure_schema()
    changed = DS.CURRENT_STATE_VIEW.replace(
        "la.last_event_at\n", "la.last_event_at,\n       'changed'::text AS probe\n")
    monkeypatch.setattr(DS, "CURRENT_STATE_VIEW", changed)

    barrier = threading.Barrier(2)
    ddl = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if "CREATE OR REPLACE VIEW" in statement.upper():
            ddl.append(statement)

    errors = []

    def worker():
        try:
            barrier.wait(timeout=10)
            DS.ensure_schema()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    event.listen(scratch_db, "before_cursor_execute", before_cursor_execute)
    try:
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        assert not any(t.is_alive() for t in threads)
    finally:
        event.remove(scratch_db, "before_cursor_execute", before_cursor_execute)
    assert errors == []
    assert len(ddl) == 1
    with scratch_db.connect() as con:
        assert "probe" in _view_columns(con)
