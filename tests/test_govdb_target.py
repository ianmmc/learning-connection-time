"""#1304: guard collection, fixture ordering and first-use provisioning."""
import os
from unittest.mock import MagicMock

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from infrastructure.acquisition.common import db as gdb
import conftest

ENGINE = gdb.get_engine()
FACTORY = gdb.get_session_factory()
CURRENT = text("SELECT current_database()")
EXPECTED = os.getenv("GOVERNANCE_TEST_DB_NAME", "lct_governance_test")


@pytest.fixture(scope="session")
def session_db():
    with gdb.session_scope() as session:
        return session.scalar(CURRENT)


@pytest.fixture(scope="module")
def module_db():
    with gdb.get_engine().connect() as conn:
        return conn.scalar(CURRENT)


@pytest.fixture(scope="class")
def class_db():
    with gdb.session_scope() as session:
        return session.scalar(CURRENT)


@pytest.mark.govdb
def test_direct_schema(_govdb_schema):
    with _govdb_schema.connect() as conn:
        assert conn.scalar(CURRENT) == EXPECTED


@pytest.mark.govdb
def test_early_fixtures(session_db, module_db, class_db):
    assert (session_db, module_db, class_db) == (EXPECTED,) * 3


@pytest.mark.govdb
def test_import_time_bindings():
    with ENGINE.connect() as conn, FACTORY() as session:
        assert (conn.scalar(CURRENT), session.scalar(CURRENT)) == (EXPECTED,) * 2


@pytest.mark.govdb
def test_govdb_uses_dedicated_database(gov_session, pytestconfig):
    connected = gov_session.scalar(CURRENT)
    assert connected == EXPECTED
    assert connected != pytestconfig.govdb_live
    assert make_url(gdb.governance_url()).database == connected


@pytest.mark.parametrize("error", [psycopg.errors.DuplicateDatabase, psycopg.errors.UniqueViolation])
def test_concurrent_create(error):
    admin = MagicMock()
    admin.execute.side_effect = [MagicMock(fetchone=lambda: None), error()]
    conftest._create_govdb(admin, EXPECTED)
    assert admin.execute.call_count == 2


def test_createdb_instruction():
    admin = MagicMock()
    admin.info.user = "governance_user"
    admin.execute.side_effect = [MagicMock(fetchone=lambda: None), psycopg.errors.InsufficientPrivilege()]
    with pytest.raises(pytest.exit.Exception, match="createdb -U lct_user -O governance_user -- my_test"):
        conftest._create_govdb(admin, "my_test")


def test_dbfree_rejects_cached_target():
    request = MagicMock(fixturenames=["_govdb_target"])
    request.node.get_closest_marker.return_value = None
    with pytest.raises(RuntimeError, match="_govdb_target"):
        next(conftest._guard_no_postgres_in_dbfree_tests.__wrapped__(request))


def test_refuse_live_before_connect_and_check_server_reply(monkeypatch, request):
    config = MagicMock()
    config.add_cleanup = request.addfinalizer
    monkeypatch.setenv("GOVERNANCE_DATABASE_URL", "postgresql://user@localhost/live?sslmode=disable")
    monkeypatch.setenv("GOVERNANCE_TEST_DB_NAME", "my_test")
    connect = MagicMock()
    monkeypatch.setattr(psycopg, "connect", connect)
    conftest.pytest_configure(config)
    assert gdb.governance_url() == "postgresql://user@localhost/my_test?sslmode=disable"
    with pytest.raises(pytest.exit.Exception, match="refused live"):
        psycopg.connect(dbname="live")
    connect.assert_not_called()
    connect.return_value.execute.return_value.fetchone.return_value = ("live",)
    with pytest.raises(pytest.exit.Exception, match="wrong database"):
        psycopg.Connection.connect(dbname="my_test")
    connect.return_value.close.assert_called_once()
