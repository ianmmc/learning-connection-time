"""#1382: exercise the monitor against PostgreSQL, without live catalog or paid calls."""
import pytest
from sqlalchemy import text

from infrastructure.acquisition.common import catalog_prices as CP
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.process_governance import stage6_dispatch as S6
from infrastructure.acquisition.stage6_handoff import handoff as HND

pytestmark = [pytest.mark.govdb, pytest.mark.integration]
AT = "2026-12-31T12:00:00Z"
COUNT = text("SELECT count(*) FROM catalog_price_observation")


def entries(prompt="0.000001", completion="0.000002"):
    return {"a": {"id": "a", "pricing": {"prompt": prompt, "completion": completion}}}


@pytest.fixture
def price_schema(gov_session, monkeypatch):
    """Two connections must see the same schema without locking any live tables."""
    from sqlalchemy import create_engine
    from uuid import uuid4

    schema = "price_" + uuid4().hex
    engine = gov_session.get_bind().engine
    isolated = create_engine(engine.url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(gdb, "get_engine", lambda: isolated)
    with engine.begin() as con:
        con.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        gov_session.execute(text(f"SET LOCAL search_path TO {schema}"))
        yield isolated
    finally:
        gov_session.rollback()
        isolated.dispose()
        with engine.begin() as con:
            con.execute(text(f"DROP SCHEMA {schema} CASCADE"))


@pytest.mark.parametrize("creating", [False, True])
def test_missing_table_is_not_created_by_a_run(price_schema, gov_session, caplog, creating):
    s = gov_session
    s.execute(text("SET LOCAL statement_timeout = '2s'"))
    with price_schema.connect() as other:
        if creating:
            other.execute(gdb._PRICE_DDL)
        assert CP.price_flags(s, entries(), ["a"]) == []
        CP.record_prices(s, entries(), ["a"], AT)
        assert s.scalar(text("SELECT to_regclass('catalog_price_observation')")) is None
        assert "recording skipped: catalog_price_observation missing" in caplog.text


def test_startup_creates_price_table_idempotently(price_schema):
    gdb.init_precious_schema()
    with price_schema.begin() as con:
        assert con.scalar(COUNT) == 0
        con.execute(text("INSERT INTO catalog_price_observation VALUES (1,'a',1,2,now(),'openrouter')"))
    gdb.init_precious_schema()
    with price_schema.begin() as con:
        assert con.scalar(COUNT) == 1


@pytest.mark.parametrize("operation", ["check", "recording"])
def test_locked_table_skips_monitor_only(price_schema, gov_session, caplog, operation):
    s = gov_session
    with price_schema.begin() as con:
        con.execute(gdb._PRICE_DDL)
    s.execute(text("SET LOCAL statement_timeout = '2s'"))
    s.execute(text("SET LOCAL lock_timeout = '5s'"))
    with price_schema.begin() as blocker:
        blocker.execute(text("LOCK TABLE catalog_price_observation IN ACCESS EXCLUSIVE MODE"))
        if operation == "check":
            assert CP.price_flags(s, entries(), ["a"]) == []
        else:
            CP.record_prices(s, entries(), ["a"], AT)
    assert f"{operation} skipped" in caplog.text
    assert "lock timeout" in caplog.text
    assert s.scalar(text("SHOW lock_timeout")) == "5s"


@pytest.mark.parametrize("current,kind", [
    (entries("0.00000105000001"), "prompt"),
    (entries(completion="0.00000211"), "completion"),
    (entries("0.00000105", "0.00000210"), None),
    (entries("0.0000009"), None),
    (entries(), None),
])
def test_threshold_and_read_only(price_session, current, kind):
    s = price_session
    s.execute(text("SET LOCAL lock_timeout = '3s'"))
    assert CP.price_flags(s, current, ["a"]) == []
    CP.record_prices(s, entries(), ["a", "a"], AT)
    flags = CP.price_flags(s, current, ["a"])
    if kind:
        assert len(flags) == 1 and f"a {kind}" in flags[0]
    else:
        assert not flags
    assert s.scalar(COUNT) == 1
    CP.record_prices(s, current, ["a"], AT)
    assert s.scalar(COUNT) == (1 if current == entries() else 2)
    assert not CP.price_flags(s, current, ["a"])
    assert s.scalar(text("SHOW lock_timeout")) == "3s"


def test_exact_threshold_beyond_default_decimal_precision(price_session):
    CP.record_prices(price_session, entries("1.00000000000000000000000000001"), ["a"], AT)
    assert not CP.price_flags(price_session, entries("1.0500000000000000000000000000105"), ["a"])


def test_latest_by_time_then_id(price_session):
    s = price_session
    for price, at in [("1", AT), ("0", AT), ("2", "2026-12-30T12:00:00Z")]:
        CP.record_prices(s, entries(price), ["a"], at)
    assert CP.price_flags(s, entries("0.01"), ["a"])


def test_failed_freeze_warns_again_and_clean_receipt_is_identical(price_session, tmp_path, capsys):
    s = price_session
    cfg = {"c": {"voters": ["a:nitro"], "judge": None}}
    pkg = {"districts": [{"district_id": "d", "records": [{"reps": [{"councils": ["c"]}]}]}]}
    doc = HND.freeze(pkg, cfg, {}, catalog_check="checked")
    before = HND.write(doc, tmp_path / "original").read_bytes()
    S6.observe_dispatch_prices(s, doc, {"rows": list(entries().values())})
    assert HND.write(doc, tmp_path / "clean").read_bytes() == before
    higher = {"rows": list(entries("0.000003").values())}
    with pytest.raises(FileExistsError), s.begin_nested():
        S6.observe_dispatch_prices(s, doc, higher)
        assert doc["price_flags"][0] in capsys.readouterr().out
        assert s.scalar(COUNT) == 2
        HND.write(doc, tmp_path / "clean")
    assert s.scalar(COUNT) == 1
    retry = HND.freeze(pkg, cfg, {}, catalog_check="checked")
    S6.observe_dispatch_prices(s, retry, higher)
    assert retry["price_flags"] == doc["price_flags"]
    assert retry["handoff_hash"] == doc["handoff_hash"]


def test_sql_errors_do_not_poison_transaction(price_session, caplog):
    s = price_session
    CP.record_prices(s, entries(), ["a"], "invalid timestamp")
    assert s.scalar(COUNT) == 0
    s.execute(text("ALTER TABLE pg_temp.catalog_price_observation DROP COLUMN prompt_price"))
    assert CP.price_flags(s, entries(), ["a"]) == []
    assert s.scalar(COUNT) == 0
    assert "recording skipped" in caplog.text and "check skipped" in caplog.text
