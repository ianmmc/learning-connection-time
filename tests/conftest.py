"""
PostgreSQL Test Fixtures for pytest

Copy this to your project's tests/conftest.py and customize as needed.

Usage:
    pytest tests/ -v

Environment Variables:
    TEST_DATABASE_URL: Connection string for test database
    USE_REAL_DB: Set to "true" to use real database (integration tests)
"""

import os
import pytest
from unittest.mock import MagicMock, patch
from contextlib import contextmanager
from datetime import datetime, date
from decimal import Decimal


# --- #201: DB-free test-job guard -------------------------------------------------------------------
# The CI test matrix splits into `test` (`-m "not integration"`, no database at all) and `governance-db`
# (`-m govdb`, a Postgres service container). Two failure modes this guards against:
#   (1) a `govdb` test that forgot the `integration` marker still matches `-m "not integration"`, so it
#       runs in the DB-free job and merely SKIPS (gov_session skips on an unreachable DB) — masking a test
#       that genuinely needs Postgres. `pytest_collection_modifyitems` enforces the marker doc's promise
#       ("every govdb is also integration") so those tests are cleanly EXCLUDED, not silently skipped.
#   (2) a genuinely DB-free test that opens a Postgres connection passes locally (Docker up) but skips or
#       fails confusingly in CI. `_guard_no_postgres_in_dbfree_tests` makes that a LOUD, named failure.

def pytest_collection_modifyitems(config, items):
    """#201: every `govdb` test is ALSO `integration` (the marker doc's stated contract), enforced here so
    the DB-free selection excludes them by marker rather than by the fixture's skip-on-unavailable."""
    for item in items:
        if item.get_closest_marker("govdb") and not item.get_closest_marker("integration"):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(autouse=True)
def _guard_no_postgres_in_dbfree_tests(request):
    """#201: a test NOT marked integration/govdb that opens a Postgres connection is a latent bug — it
    passes locally with Docker up but skips/fails in CI's DB-free job. Fail it loudly, naming the fix.
    Non-Postgres engines (e.g. an in-memory SQLite) pass through untouched — only the postgresql backend
    is blocked, so this catches 'touched the real DB' precisely, not 'built any engine'."""
    if request.node.get_closest_marker("integration") or request.node.get_closest_marker("govdb"):
        yield
        return
    # Fixture-name check first: the connect() interception below can't see a SESSION-SCOPED fixture's
    # already-open cached connection (real_db_connection opens once for the whole session), so an
    # unmarked test requesting one would slip past the patch. Requesting a real-DB fixture at all is
    # the violation — fail on the request, not the (possibly absent) connect call.
    real_db_fixtures = {"real_db_connection", "real_db_transaction", "gov_session", "_govdb_schema", "_govdb_target"} \
        .intersection(request.fixturenames)
    if real_db_fixtures:
        raise RuntimeError(
            f"DB-free test '{request.node.nodeid}' requests real-DB fixture(s) "
            f"{sorted(real_db_fixtures)} without @pytest.mark.integration/@pytest.mark.govdb — "
            f"add the marker (#201).")
    import importlib
    from sqlalchemy.engine import Engine
    nodeid = request.node.nodeid

    def _blocked(entrypoint):
        raise RuntimeError(
            f"DB-free test '{nodeid}' opened a Postgres connection via {entrypoint}. A test not marked "
            f"@pytest.mark.integration (or @pytest.mark.govdb for the isolated governance DB) must not "
            f"touch Postgres — it passes locally but skips/fails in CI's DB-free job. Add the marker, or "
            f"mock the database (#201).")

    # What is patched, exactly (#946): SQLAlchemy's two ways to a DBAPI connection, and — for every raw
    # driver that is importable (psycopg 3 is declared; an env upgraded in place still carries psycopg2) —
    # the module-level `connect` AND the `Connection.connect` classmethod it aliases (patching one does not
    # patch the other; `psycopg.connect` is a separate reference). NOT caught: a reference captured before
    # this fixture ran (`from psycopg import connect` at a module's top) — no repo code does that, and
    # tests/test_dbfree_guard.py pins each covered path so the list above cannot drift from the patches.
    saved = []

    def _patch(obj, attr, replacement):
        saved.append((obj, attr, obj.__dict__.get(attr, getattr(obj, attr))))
        setattr(obj, attr, replacement)

    def guarded_engine_connect(self, *a, **k):
        if self.url.get_backend_name() == "postgresql":
            _blocked("Engine.connect")
        return saved_engine_connect(self, *a, **k)

    def guarded_raw_connection(self, *a, **k):
        if self.url.get_backend_name() == "postgresql":
            _blocked("Engine.raw_connection")
        return saved_raw_connection(self, *a, **k)

    saved_engine_connect, saved_raw_connection = Engine.connect, Engine.raw_connection
    _patch(Engine, "connect", guarded_engine_connect)
    _patch(Engine, "raw_connection", guarded_raw_connection)
    for name in ("psycopg", "psycopg2"):
        try:
            mod = importlib.import_module(name)
        except ImportError:
            continue
        _patch(mod, "connect", lambda *a, _n=name, **k: _blocked(f"{_n}.connect"))
        for cls_name in ("Connection", "AsyncConnection"):
            cls = getattr(mod, cls_name, None)
            if cls is not None and "connect" in cls.__dict__:
                _patch(cls, "connect", classmethod(lambda cls_, *a, _n=f"{name}.{cls_name}.connect", **k: _blocked(_n)))
    try:
        yield
    finally:
        for obj, attr, original in reversed(saved):
            setattr(obj, attr, original)


# --- Governance Postgres fixture (REQ-103) ---

def _create_govdb(conn, name):
    import psycopg
    from psycopg import sql
    if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
        try:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        except (psycopg.errors.DuplicateDatabase, psycopg.errors.UniqueViolation):
            pass  # Another worker won; the real connection below must still succeed.
        except psycopg.errors.InsufficientPrivilege:
            from shlex import quote
            pytest.exit("govdb: run once: docker exec lct_postgres createdb -U lct_user "
                        f"-O {quote(conn.info.user)} -- {quote(name)}", returncode=1)


def pytest_configure(config):
    """Redirect before imports, even for file selection. Only open Postgres on first use."""
    from functools import cache
    import psycopg
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError
    from infrastructure.acquisition.common import db as gdb

    if config.getoption("numprocesses", default=0) and not hasattr(config, "workerinput"):
        return  # xdist controller: workers must inherit the original settings.
    name = os.getenv("GOVERNANCE_TEST_DB_NAME", "lct_governance_test")
    try:
        live = make_url(gdb.governance_url())
    except (ArgumentError, ValueError):
        pytest.exit("govdb: invalid governance URL.", returncode=1)
    config.govdb_live, config.govdb_name = live.database, name
    blocked = {live.database, gdb.CANONICAL_DB_NAME}
    if (not live.database or not name or name in blocked | {"postgres", "template0", "template1"}
            or {"dbname", "database"} & live.query.keys() or len(name.encode()) > 63
            or any(c in name for c in "/?#%\0\r\n")):
        pytest.exit("govdb: specify distinct live and test database names in the URL path "
                    "and GOVERNANCE_TEST_DB_NAME.", returncode=1)
    patcher = pytest.MonkeyPatch()
    config.add_cleanup(patcher.undo)
    patcher.setenv("GOVERNANCE_DB_NAME", name)
    patcher.setenv("GOVERNANCE_DATABASE_URL", live.set(database=name).render_as_string(hide_password=False))
    patcher.setattr(gdb, "_engine", None)
    patcher.setattr(gdb, "_SessionLocal", None)
    connect = psycopg.connect

    @cache
    def prepare():
        admin = live.set(drivername="postgresql", database="template1" if live.database == "postgres" else "postgres")
        with connect(admin.render_as_string(hide_password=False), autocommit=True) as conn:
            _create_govdb(conn, name)

    def guarded(conninfo="", **kwargs):
        db = kwargs.get("dbname") or psycopg.conninfo.conninfo_to_dict(conninfo).get("dbname")
        if db in blocked:
            pytest.exit("govdb: refused live governance connection.", returncode=1)
        try:
            if db == name:
                prepare()
            conn = connect(conninfo, **kwargs)
            actual = conn.info.dbname
            if db == name:
                with conn.transaction():
                    with conn.cursor(row_factory=psycopg.rows.tuple_row) as cur:   # the caller's row_factory may be dict_row
                        actual = cur.execute("SELECT current_database()").fetchone()[0]
        except psycopg.Error as exc:
            if db != name:
                raise
            pytest.exit(f"govdb: cannot open {name!r} ({type(exc).__name__}); check governance settings.", returncode=1)
        if actual in blocked or (db == name and actual != name):
            conn.close()
            pytest.exit("govdb: wrong database; connection closed.", returncode=1)
        return conn

    async_connect = psycopg.AsyncConnection.connect

    async def guarded_async(conninfo="", **kwargs):
        db = kwargs.get("dbname") or psycopg.conninfo.conninfo_to_dict(conninfo).get("dbname")
        if db != name:   # the async path is unused in this repo: allow the test database only, never a guess
            pytest.exit("govdb: refused async connection to a database other than the test database.", returncode=1)
        return await async_connect(conninfo, **kwargs)

    patcher.setattr(psycopg, "connect", guarded)
    patcher.setattr(psycopg.Connection, "connect", staticmethod(guarded))
    patcher.setattr(psycopg.AsyncConnection, "connect", staticmethod(guarded_async))


@pytest.fixture(autouse=True)
def _bootstrap_govdb(request):
    if request.node.get_closest_marker("govdb"):
        request.getfixturevalue("_govdb_schema")


@pytest.fixture(scope="session")
def _govdb_target(pytestconfig):
    from infrastructure.acquisition.common import db as gdb
    engine = gdb.get_engine()
    if engine.url.database != pytestconfig.govdb_name:
        pytest.exit("govdb: wrong engine; refusing schema setup.", returncode=1)
    return engine


@pytest.fixture(scope="session")
def _govdb_schema(_govdb_target):
    """Give the first govdb test the same schema regardless of collection order (#1391)."""
    from infrastructure.acquisition.common import db as gdb
    from infrastructure.acquisition.common import cache_ingest, district_status
    # The console registers every stage model before the precious migrations run.
    from infrastructure.acquisition.process_governance import server  # noqa: F401
    from infrastructure.acquisition.stage5_filter import build_signals

    gdb.init_precious_schema()
    district_status.ensure_schema()
    with gdb.session_scope() as con:
        cache_ingest.ensure_cache_schema(con)
        build_signals.ensure_signal_schema(con)
    return _govdb_target


@pytest.fixture
def gov_session():
    """A Session on the ISOLATED governance Postgres DB (REQ-103), for unit tests that exercise the
    Stage-5 SQL against the real engine. Tests create CONNECTION-SCOPED TEMP tables on it (auto-
    dropped at close), so they never touch real governance data and need no cleanup. The session is
    bound to a single checked-out connection so the temp tables are visible to every statement."""
    from sqlalchemy.orm import Session
    from infrastructure.acquisition.common import db as gdb
    conn = gdb.get_engine().connect()
    outer = conn.begin()   # the session JOINS this transaction, so a test's commit() is still rolled back
    sess = Session(bind=conn)
    try:
        yield sess
    finally:
        sess.close()
        if outer.is_active:
            outer.rollback()
        conn.close()


@pytest.fixture
def price_session(gov_session):
    from sqlalchemy import text
    from infrastructure.acquisition.common import db as gdb
    gov_session.execute(text(str(gdb._PRICE_DDL).replace("CREATE TABLE", "CREATE TEMP TABLE", 1)))
    return gov_session


# --- Configuration ---

TEST_DATABASE_URL = os.getenv(
    'TEST_DATABASE_URL',
    'postgresql://localhost:5432/test_db'
)
USE_REAL_DB = os.getenv('USE_REAL_DB', 'false').lower() == 'true'


# --- Mock Database Fixtures ---

@pytest.fixture
def mock_db_connection():
    """
    Mock psycopg connection for unit tests.

    Usage:
        def test_something(mock_db_connection):
            conn, cursor = mock_db_connection
            cursor.fetchall.return_value = [('row1',), ('row2',)]
            result = my_function(conn)
            assert result == expected
    """
    mock_conn = MagicMock()
    mock_cursor = MagicMock()

    # Setup context manager behavior
    mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
    mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

    # Setup transaction behavior
    mock_conn.commit = MagicMock()
    mock_conn.rollback = MagicMock()

    return mock_conn, mock_cursor


@pytest.fixture
def mock_cursor_factory():
    """
    Factory for creating mock cursors with preset return values.

    Usage:
        def test_query(mock_cursor_factory):
            cursor = mock_cursor_factory(
                fetchall=[('row1',), ('row2',)],
                fetchone=('single',),
                rowcount=2
            )
    """
    def factory(fetchall=None, fetchone=None, rowcount=0):
        cursor = MagicMock()
        cursor.fetchall.return_value = fetchall or []
        cursor.fetchone.return_value = fetchone
        cursor.rowcount = rowcount
        cursor.description = [('column1',), ('column2',)]
        return cursor
    return factory


# --- Sample Data Fixtures ---

@pytest.fixture
def sample_district():
    """Sample district record matching typical schema."""
    return {
        'nces_id': '0612345',
        'name': 'Test Unified School District',
        'state': 'CA',
        'enrollment': 5000,
        'staff_count': 250,
        'instructional_minutes': 360,
        'created_at': datetime.now(),
        'updated_at': datetime.now()
    }


@pytest.fixture
def sample_districts(sample_district):
    """Multiple sample districts for batch testing."""
    districts = []
    for i in range(5):
        d = sample_district.copy()
        d['nces_id'] = f'061234{i}'
        d['name'] = f'Test District {i}'
        d['enrollment'] = 1000 * (i + 1)
        districts.append(d)
    return districts


@pytest.fixture
def sample_lct_data():
    """Sample LCT calculation data."""
    return {
        'district_id': 'TEST001',
        'instructional_minutes': 360,
        'staff_count': 50,
        'enrollment': 1000,
        'expected_lct': Decimal('18.00')  # (360 * 50) / 1000
    }


# --- Database Transaction Fixtures ---

@pytest.fixture
def db_transaction(mock_db_connection):
    """
    Context manager for database transactions in tests.
    Automatically rolls back after test.
    """
    conn, cursor = mock_db_connection

    @contextmanager
    def transaction():
        try:
            yield conn, cursor
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return transaction


# --- Real Database Fixtures (Integration Tests) ---

@pytest.fixture(scope='session')
def real_db_connection():
    """
    Real database connection for integration tests.
    Only used when USE_REAL_DB=true.

    WARNING: This connects to a real database. Use with caution.
    """
    if not USE_REAL_DB:
        pytest.skip("Skipping real database test (USE_REAL_DB not set)")

    import psycopg
    conn = psycopg.connect(TEST_DATABASE_URL)
    yield conn
    conn.close()


@pytest.fixture
def real_db_transaction(real_db_connection):
    """
    Real database transaction that rolls back after test.
    Ensures tests don't pollute the database.
    """
    conn = real_db_connection
    conn.autocommit = False

    yield conn

    conn.rollback()  # Always rollback after test


# --- Assertion Helpers ---

@pytest.fixture
def assert_query_contains():
    """Helper to assert SQL query contains expected clauses."""
    def checker(cursor, *expected_clauses):
        call_args = cursor.execute.call_args
        if call_args is None:
            raise AssertionError("No query was executed")

        query = call_args[0][0].lower()
        for clause in expected_clauses:
            assert clause.lower() in query, \
                f"Query missing expected clause: {clause}\nQuery was: {query}"

    return checker


@pytest.fixture
def assert_query_params():
    """Helper to assert query was called with expected parameters."""
    def checker(cursor, expected_params):
        call_args = cursor.execute.call_args
        if call_args is None:
            raise AssertionError("No query was executed")

        actual_params = call_args[0][1] if len(call_args[0]) > 1 else {}
        assert actual_params == expected_params, \
            f"Query params mismatch.\nExpected: {expected_params}\nActual: {actual_params}"

    return checker


# --- Snapshot Testing Helpers ---

@pytest.fixture
def snapshot_serializer():
    """
    Custom serializer for snapshot testing with database results.
    Handles datetime, Decimal, and other non-JSON types.
    """
    import json

    class CustomEncoder(json.JSONEncoder):
        def default(self, obj):
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, date):
                return obj.isoformat()
            if isinstance(obj, Decimal):
                return str(obj)
            return super().default(obj)

    def serialize(data):
        return json.dumps(data, cls=CustomEncoder, indent=2, sort_keys=True)

    return serialize


@pytest.fixture(autouse=True)
def _no_transient_backoff_sleep(monkeypatch):
    """#711: the transient-retry backoff sleeps for real seconds. A test suite must never sleep —
    the retry LOGIC is what is under test, not the wall clock (leaving it live took the openrouter
    suite from ~1s to ~25s). Zeroed for every test; a test that wants to assert the backoff
    schedule reads TRANSIENT_BACKOFF_S from the module rather than waiting for it."""
    try:
        from infrastructure.acquisition.stage7_extract import openrouter as _OR
        monkeypatch.setattr(_OR, "TRANSIENT_BACKOFF_S", ())
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _no_catalog_network(monkeypatch):
    """#1120: the council catalog-liveness check runs inside `handoff.freeze` and the Stage 7 run, and
    its real fetcher is a network GET. No test touches the network: the default fetch fails (the check
    then fails open with a warning); a liveness test passes its own fake fetcher."""
    from infrastructure.acquisition.common import model_catalog as _MC

    def _offline():
        raise OSError("network disabled in tests")
    monkeypatch.setattr(_MC, "fetch_catalog_ids", _offline)
    monkeypatch.setattr(_MC, "fetch_catalog_entries", lambda *a, **k: _offline())


@pytest.fixture(autouse=True)
def _reset_openrouter_client_cache():
    """#148: `openrouter._client` is lru-cached per (key, timeout) for connection reuse. Tests swap
    `openai.OpenAI` for a fake per test — clear the cache before each so a prior test's cached fake
    client is never served (same (key, timeout))."""
    try:
        from infrastructure.acquisition.stage7_extract import openrouter as _OR
        _OR._client.cache_clear()
    except Exception:
        pass
    yield


# ---------------------------------------------------------------------------- #897: the console client
# The ONE construction of the gate@5 client's source path, shared by every source-pin test (the
# expression was hand-spelled in 5 test files / 10+ sites before this). Derived from the PACKAGE
# location — test_gate1_api.py's idiom — so a repo-layout move cannot silently break it the way a
# repo-relative literal would.
def _app_js_path():
    from pathlib import Path
    from infrastructure.acquisition import process_governance as _PG
    return Path(_PG.__file__).parent / "static" / "app.js"


@pytest.fixture(scope="session")
def app_js() -> str:
    """The gate@5 console client source, read once per session for source-pin tests."""
    return _app_js_path().read_text()
