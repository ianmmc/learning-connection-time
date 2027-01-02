"""Incremental, batch-scoped Stage-5 ingest (the Stage-4 -> Stage-5 handoff).

`ingest_district` is the shared per-district unit of both the full `ingest()` and the incremental
`ingest_batch()`. Its two load-bearing incremental guarantees are tested here against the real
governance Postgres via CONNECTION-SCOPED TEMP tables (the gov_session fixture), so nothing touches
real governance data (safe even while the console is open):
  1. ISOLATION  — ingesting district B does not disturb district A's rows (the whole point of going
     incremental instead of the global DROP+rebuild).
  2. IDEMPOTENCY — re-ingesting the same district replaces its rows in place (no duplicates), and a
     human label on that district survives the re-ingest (the precious label table is never deleted).
"""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, text

from infrastructure.acquisition.common import cache_ingest as CI
from infrastructure.acquisition.stage5_filter import build_signals as BS
from infrastructure.acquisition.stage5_filter import release as REL
from infrastructure.acquisition.stage5_filter.build_signals import export_labels, import_labels
from infrastructure.acquisition.stage5_filter.models import HAS_HUMAN_WORK
from infrastructure.utilities.db_url import PSYCOPG_CONNECT_ARGS

# #201: all 3 tests hit the governance DB via gov_session (CONNECTION-SCOPED TEMP tables) — mark govdb so
# they run in CI's governance-db job and are excluded from the DB-free job (was leaking as a skip).
pytestmark = pytest.mark.govdb

USABLE_TXT = "School begins at 8:20 AM and dismisses at 3:20 PM. " * 6  # > 120 printable chars


def _create_temp_schema(sess):
    """The derived signal tables + cache tables + a minimal precious-label table, all as connection-
    scoped TEMP (auto-dropped, invisible to other connections). The signal DDL is lifted verbatim from
    the production list so the test can't drift from the real schema."""
    for ddl in BS._SIGNAL_CREATE_DDL:
        sess.execute(text(ddl.strip().replace("CREATE TABLE IF NOT EXISTS ", "CREATE TEMP TABLE ", 1)))
    for ddl in CI.CACHE_DDL:
        sess.execute(text(ddl.strip().replace("CREATE TABLE IF NOT EXISTS ", "CREATE TEMP TABLE ", 1)))
    sess.execute(text("CREATE TEMP TABLE label (rec_key text PRIMARY KEY, status text DEFAULT 'unlabeled', "
                      "facets_json text, has_primary boolean, primary_label text)"))


def _seed(root, did, *, n_records=1):
    """A Stage-4-complete district dir: discovery + captures + processed + a usable page.txt per record."""
    d = root / f"{did}_d{did}"
    d.mkdir(parents=True)
    (d / "discovery.json").write_text(json.dumps(
        {"district_id": did, "name": f"D{did}", "state": "AK", "schools": []}))
    caps, procs = [], []
    for i in range(n_records):
        h = f"h{i}"
        rdir = d / "captures" / h
        rdir.mkdir(parents=True)
        (rdir / "page.txt").write_text(USABLE_TXT)
        caps.append({"hash": h, "url": f"http://{did}.org/{h}", "ok": True, "kind": "html",
                     "files": {"txt": "page.txt"}})
        procs.append({"hash": h, "url": f"http://{did}.org/{h}", "usable": True,
                      "texts": [{"source": "txt", "text_file": "page.txt", "n_chars": len(USABLE_TXT),
                                 "n_times": 2, "usable": True}]})
    (d / "captures.json").write_text(json.dumps(caps))
    (d / "processed.json").write_text(json.dumps(procs))
    return d


def _ingest(sess, ddir):
    return BS.ingest_district(sess, ddir, splits=set(), batches={}, nces={})


def _record_count(sess, did):
    return sess.execute(text("SELECT COUNT(*) FROM record WHERE district_id=:d"), {"d": did}).scalar()


def test_three_image_only_records_stay_canonical(gov_session, tmp_path):
    """#1422: no text is not evidence that two schedules are the same."""
    _create_temp_schema(gov_session)
    did = "ZZ01422"
    d = tmp_path / f"{did}_riverview"
    d.mkdir()
    (d / "discovery.json").write_text(json.dumps(
        {"district_id": did, "name": "Riverview", "state": "AK", "schools": []}))
    caps, procs = [], []
    for school in ("lincoln", "washington", "jefferson"):
        url = f"https://riverview.invalid/{school}-bell.png"
        rdir = d / "captures" / school
        rdir.mkdir(parents=True)
        (rdir / "bell.png").write_bytes(b"\x89PNG" + school.encode())
        caps.append({"hash": school, "url": url, "ok": True, "kind": "image", "files": {"png": "bell.png"}})
        procs.append({"hash": school, "url": url, "usable": False, "texts": []})
    (d / "captures.json").write_text(json.dumps(caps))
    (d / "processed.json").write_text(json.dumps(procs))

    _ingest(gov_session, d)
    loaded = REL.load_district_records(gov_session, did)
    assert {r["url"] for r in loaded} == {c["url"] for c in caps}
    assert gov_session.execute(text(
        "SELECT cluster_id, is_cluster_rep, cluster_size FROM record WHERE district_id=:d"
    ), {"d": did}).all() == [(None, 1, 1)] * 3


def test_ingest_district_isolation(gov_session, tmp_path):
    """Ingesting B leaves A's rows untouched — the incremental guarantee that prior batches survive."""
    _create_temp_schema(gov_session)
    a = _seed(tmp_path, "111", n_records=2)
    b = _seed(tmp_path, "222", n_records=1)
    processed = b / "processed.json"
    rows = json.loads(processed.read_text())
    rows[0]["url"] += "/2016-17/schedule"
    processed.write_text(json.dumps(rows))
    assert _ingest(gov_session, a) == "111"
    assert _record_count(gov_session, "111") == 2
    assert _ingest(gov_session, b) == "222"
    # B's ingest must not have disturbed A
    assert _record_count(gov_session, "111") == 2
    assert _record_count(gov_session, "222") == 1
    assert gov_session.scalar(text("SELECT year_start FROM record WHERE district_id='222'")) == 2016
    assert gov_session.execute(text("SELECT COUNT(*) FROM district")).scalar() == 2


def test_reingest_is_idempotent_and_preserves_labels(gov_session, tmp_path):
    """Re-ingesting a district replaces its rows in place (no dupes), and a human label survives."""
    _create_temp_schema(gov_session)
    a = _seed(tmp_path, "111", n_records=2)
    _ingest(gov_session, a)
    assert _record_count(gov_session, "111") == 2
    rep_before = gov_session.execute(text("SELECT COUNT(*) FROM representation")).scalar()

    # a human labels one of the records (precious; lives in the label table)
    rk = gov_session.execute(text("SELECT rec_key FROM record WHERE district_id='111' LIMIT 1")).scalar()
    gov_session.execute(text("UPDATE label SET status='labeled' WHERE rec_key=:rk"), {"rk": rk})

    # re-ingest the SAME district -> rows replaced, not duplicated
    _ingest(gov_session, a)
    assert _record_count(gov_session, "111") == 2                       # not 4
    assert gov_session.execute(text("SELECT COUNT(*) FROM representation")).scalar() == rep_before
    # the label was NOT wiped by the re-ingest (delete_district_signal_rows never touches `label`)
    assert gov_session.execute(text("SELECT status FROM label WHERE rec_key=:rk"), {"rk": rk}).scalar() == "labeled"


def test_delete_scopes_to_one_district(gov_session, tmp_path):
    """delete_district_signal_rows removes only the named district's rows."""
    _create_temp_schema(gov_session)
    _ingest(gov_session, _seed(tmp_path, "111"))
    _ingest(gov_session, _seed(tmp_path, "222"))
    BS.delete_district_signal_rows(gov_session, "111")
    assert _record_count(gov_session, "111") == 0
    assert _record_count(gov_session, "222") == 1     # untouched


@pytest.fixture
def ingest_db(gov_session, tmp_path, monkeypatch):
    # TEMP tables can't exercise commits across connections. Never put public on this search path.
    admin = BS.gdb.get_engine()
    schema = "ingest_" + uuid4().hex
    engine = create_engine(admin.url, connect_args={
        **PSYCOPG_CONNECT_ARGS, "options": f"-c search_path={schema} -c lock_timeout=2s",
    })
    monkeypatch.setattr(BS.gdb, "_engine", engine)
    monkeypatch.setattr(BS.gdb, "_SessionLocal", None)
    for name in ("import_splits", "import_labels", "export_splits", "export_labels"):
        monkeypatch.setattr(BS, name, lambda sess: 0)
    monkeypatch.setattr(BS, "load_batches", dict)
    monkeypatch.setattr(BS, "nces_school_counts", dict)
    monkeypatch.setattr(BS, "HARVEST_SLICES_DIR", tmp_path / "slices")
    with admin.begin() as con:
        con.execute(text(f"CREATE SCHEMA {schema}"))
    try:
        BS.gdb.init_precious_schema()
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as con:
            con.execute(text(f"DROP SCHEMA {schema} CASCADE"))


def test_ingest_engine_disables_auto_prepare(ingest_db):
    with ingest_db.connect() as con:
        assert con.connection.driver_connection.prepare_threshold is None


def test_concurrent_release_migration_commits_between_batches(ingest_db, tmp_path):
    from sqlalchemy import event

    with ingest_db.begin() as con:
        CI.ensure_cache_schema(con)
        BS.ensure_signal_schema(con)
        con.execute(text("ALTER TABLE record DROP COLUMN year_start"))
        con.execute(text("INSERT INTO record (rec_key, signals_json) "
                         "SELECT i::text, :sig FROM generate_series(1, 1001) i"),
                    {"sig": '{"content_school_year":"2016-17"}'})
        con.execute(text("INSERT INTO label (rec_key) SELECT rec_key FROM record"))

    ready = Barrier(2, timeout=5)
    batches = {}
    alters = []

    @event.listens_for(ingest_db, "before_cursor_execute")
    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("ALTER TABLE record ADD COLUMN IF NOT EXISTS year_start"):
            alters.append(statement)
        if statement.startswith(("UPDATE record SET year_start", "UPDATE label SET has_primary")):
            with cursor.connection.cursor() as probe:
                probe.execute("SELECT txid_current(), EXISTS (SELECT FROM pg_locks "
                              "WHERE pid=pg_backend_pid() AND mode='AccessExclusiveLock' "
                              "AND relation IN ('record'::regclass, 'label'::regclass))")
                xid, exclusive = probe.fetchone()
            batches.setdefault(xid, []).append((statement.split()[1], exclusive,
                                                len(parameters) if executemany else 1))

    def start():
        ready.wait()
        BS.ingest_batch([], tmp_path, regenerate_filtered=False)

    with ThreadPoolExecutor(2) as pool:
        workers = [pool.submit(start) for _ in range(2)]
        for worker in workers:
            worker.result()
    assert not any(exclusive for batch in batches.values() for _, exclusive, _ in batch)
    assert len(alters) == 1
    assert sum(n for batch in batches.values() for _, _, n in batch) == 2002
    for batch in batches.values():
        assert len({table for table, _, _ in batch}) == 1
        assert sum(n for _, _, n in batch) <= 500
    with ingest_db.begin() as con:
        assert con.scalar(text("SELECT count(*) FROM record WHERE year_start=2016")) == 1001
        assert con.scalar(text("SELECT count(*) FROM label WHERE NOT has_primary")) == 1001


def test_negated_human_work(gov_session):
    rows = gov_session.execute(text(
        f"""SELECT l.status, NOT {HAS_HUMAN_WORK}
            FROM (VALUES (NULL), ('unlabeled'), ('labeled')) AS l(status)"""))
    assert dict(rows.fetchall()) == {None: True, "unlabeled": True, "labeled": False}


def _run(root, full):
    if full:
        return BS.ingest(root)
    return BS.ingest_batch(["111"], root, regenerate_filtered=False)


@pytest.mark.parametrize("action", ["direct", "cascade", "reset", "export", "remediate"])
def test_missing_backup_row_refuses_before_write(ingest_db, tmp_path, monkeypatch, action):
    import sys
    from fastapi.testclient import TestClient
    from infrastructure.acquisition.process_governance import remediate_contamination as remedy, server

    did = uuid4().hex
    rep, member = f"{did}:rep", f"{did}:member"
    missing = rep if action == "direct" else member
    backup = tmp_path / "labels.json"
    backup.write_text(json.dumps([{"rec_key": missing, "status": "unsure", "note": "keep"}]))
    original = backup.read_bytes()
    monkeypatch.setattr(server, "LABELS_JSON", backup)
    monkeypatch.setattr(server, "_refresh_filtered", lambda *args: None)
    monkeypatch.setattr(BS, "export_labels", export_labels)
    with BS.gdb.session_scope() as s:
        BS.ensure_signal_schema(s)
        s.execute(text("INSERT INTO district (district_id, name, state) VALUES (:d,'ZZ','CA')"), {"d": did})
        s.execute(text("INSERT INTO record (rec_key, district_id, cluster_id, is_cluster_rep, tier, sort_score) "
                       "VALUES (:rep, :d, :d, 1, 'D', 0.11), (:member, :d, :d, 0, 'D', 0.11)"),
                  {"rep": rep, "member": member, "d": did})
        if missing != rep:
            s.execute(text("INSERT INTO label (rec_key, status) VALUES (:k, 'labeled')"), {"k": rep})
        rows = s.execute(text("SELECT * FROM label")).all()

    if action in ("export", "remediate"):
        with pytest.raises(RuntimeError) as exc:
            if action == "export":
                with BS.gdb.session_scope() as s:
                    export_labels(s, backup)
            else:
                monkeypatch.setattr(sys, "argv", ["prog", "--execute"])
                monkeypatch.setattr(remedy.paths, "LABELS_JSON", backup)
                monkeypatch.setattr(remedy, "build_manifest", lambda *args: {"domain": {"current": ""}})
                monkeypatch.setattr(remedy, "_write_restore_point", lambda m: pytest.fail("restore point"))
                remedy.main()
        message = str(exc.value)
    else:
        client = TestClient(server.app)
        if action == "reset":
            response = client.post("/api/reset-labels", json={"scope": "district", "target_id": did})
        else:
            response = client.post(f"/api/label/{rep}", json={
                "primary_label": "school_bell_table", "status": "labeled", "note": "replacement"})
        assert response.status_code == 409, response.text
        message = response.json()["detail"]
    assert "1 " in message and missing in message and "full Stage 5 ingest" in message
    assert backup.read_bytes() == original
    with BS.gdb.session_scope() as s:
        assert s.execute(text("SELECT * FROM label")).all() == rows
        assert s.execute(text("SELECT COUNT(*) FROM calibration_event WHERE district_id=:d"),
                         {"d": did}).scalar() == 0


def test_export_allows_intentional_reset(ingest_db, tmp_path):
    backup = tmp_path / "labels.json"
    key = uuid4().hex
    with BS.gdb.session_scope() as s:
        s.execute(text("INSERT INTO label (rec_key, status) VALUES (:k, 'labeled')"), {"k": key})
        assert export_labels(s, backup) == 1
        assert BS.reset_labels_bulk(s, [key], "2026-12-31T00:00:00Z") == 1
        assert export_labels(s, backup) == 0
    assert backup.read_bytes() == b"[]"


@pytest.mark.parametrize("full", [False, True])
def test_backup_guard_after_restore(ingest_db, tmp_path, monkeypatch, full):
    backup = tmp_path / "labels.json"
    monkeypatch.setattr(BS, "import_labels", lambda s: import_labels(s, backup))
    monkeypatch.setattr(BS, "export_labels", lambda s: export_labels(s, backup))
    did, other = uuid4().hex, uuid4().hex
    _seed(tmp_path, did)
    backup.write_text(json.dumps([{"rec_key": f"{d}:h0", "status": "unsure"} for d in (did, other)]
                                 + [{"rec_key": "ignored", "status": "unlabeled"}]))
    original = backup.read_bytes()
    with pytest.raises(RuntimeError, match=f"1 .*{other}:h0"):
        if full:
            BS.ingest(tmp_path)
        else:
            BS.ingest_batch([did], tmp_path, regenerate_filtered=False)
    assert backup.read_bytes() == original
    with BS.gdb.session_scope() as s:
        assert not s.execute(text("SELECT rec_key FROM label")).all()
    _seed(tmp_path, other)
    BS.ingest(tmp_path)
    assert {r["rec_key"] for r in json.loads(backup.read_text())} == {f"{d}:h0" for d in (did, other)}


@pytest.mark.parametrize("full", [False, True])
def test_orphan_report(ingest_db, tmp_path, capsys, full):

    def run():
        _run(tmp_path, full)
        return capsys.readouterr().out

    empty = run()
    assert empty.splitlines()[-2:] == ["orphaned this run: NOTHING MEASURED", "orphaned labels: NOTHING MEASURED"]
    assert "NOTHING MEASURED" in empty and "orphaned this run: 0" not in empty
    assert "orphaned labels: NOTHING MEASURED" in empty
    path = _seed(tmp_path, "111", n_records=3) / "processed.json"
    rows = json.loads(path.read_text())
    run()
    with ingest_db.begin() as s:
        s.execute(text("UPDATE label SET status='labeled', primary_label='unusable' WHERE rec_key='111:h1'"))
        s.execute(text("INSERT INTO label (rec_key) VALUES ('222:old')"))
    path.write_text(json.dumps(rows[:1]))
    shrink = run()
    assert "orphaned this run: 2" in shrink
    assert "111: 1 labeled orphaned, 1 auto-seeded" in shrink
    assert "orphaned labels: 3 (1 with human work; 2 districts)" in shrink
    assert "orphaned this run: 0" in run()
    # Equal totals can hide a new loss when another URL returns.
    path.write_text(json.dumps(rows[1:2]))
    swap = run()
    assert "111: 0 labeled orphaned, 1 auto-seeded" in swap
    assert "orphaned labels: 3 (0 with human work; 2 districts)" in swap
    with ingest_db.connect() as s:
        assert s.scalar(text("SELECT primary_label FROM label WHERE rec_key='111:h1'")) == "unusable"


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("step", ["_attached_labels", "_orphan_report"])
def test_reporting_failure(ingest_db, tmp_path, monkeypatch, capsys, full, step):
    _seed(tmp_path, "111")
    observed = []

    def fail(sess, *args):
        observed.append(sess.scalar(text("SHOW transaction_read_only")))
        if step == "_orphan_report":
            with ingest_db.connect() as other:
                observed.append(_record_count(other, "111"))
        raise RuntimeError("probe\nsecond line")

    monkeypatch.setattr(BS, step, fail)
    result = _run(tmp_path, full)
    with ingest_db.connect() as con:
        assert _record_count(con, "111") == 1
    assert observed == (["on", 1] if step == "_orphan_report" else ["on"])
    assert result == (None if full else {"districts": ["111"], "n_districts": 1, "n_records": 1,
                                         "n_filtered_written": 0, "n_send": 0})
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2].startswith("labeled_topology:" if full else "ingest_batch:")
    assert lines[-1].startswith("[warn]") and "probe" in lines[-1]
    assert sum(line.startswith("[warn]") for line in lines) == 1


@pytest.mark.parametrize("full", [False, True])
def test_null_status(ingest_db, tmp_path, capsys, full):
    with ingest_db.begin() as con:
        con.execute(text("ALTER TABLE label ALTER COLUMN status DROP NOT NULL"))
        con.execute(text("INSERT INTO label (rec_key, status) VALUES ('999:old', NULL)"))
    _seed(tmp_path, "111")
    _run(tmp_path, full)
    assert capsys.readouterr().out.endswith("orphaned labels: 1 (0 with human work; 1 district)\n")
    with ingest_db.connect() as con:
        assert _record_count(con, "111") == 1


def test_concurrent_rebuilds(ingest_db, tmp_path, monkeypatch, capsys):
    _seed(tmp_path, "111")
    BS.ingest(tmp_path)
    assert "[warn]" not in capsys.readouterr().out
    barrier = Barrier(2, timeout=5)
    snapshot, report = BS._attached_labels, BS._orphan_report
    snapshot_errors, report_errors, snapshots, reports = [], [], [], []

    def synchronize(*args):
        snapshots.append(args)
        try:
            result = snapshot(*args)
        except Exception as exc:
            snapshot_errors.append(exc)
            raise
        barrier.wait()  # Both readers have touched record before either tries DROP.
        return result

    def watched_report(*args):
        reports.append(args)
        try:
            return report(*args)
        except Exception as exc:
            report_errors.append(exc)
            raise

    monkeypatch.setattr(BS, "_attached_labels", synchronize)
    monkeypatch.setattr(BS, "_orphan_report", watched_report)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(BS.ingest, [tmp_path, tmp_path]))
    assert not barrier.broken and not snapshot_errors
    assert len(snapshots) == len(reports) == 2   # both workers reached the snapshot and the report
    out = capsys.readouterr().out
    assert out.count("ingest done:") == 2
    warnings = [line for line in out.splitlines() if "[warn]" in line]
    # #1387: the first ingest's post-commit report gives up after its 100 ms lock_timeout when the
    # second is still rebuilding record. That one warning is allowed, and only when it is the report
    # query's own lock timeout: every printed warning must be an error that query raised.
    assert len(warnings) == len(report_errors) <= 1
    for line, exc in zip(warnings, report_errors):
        assert isinstance(exc.orig, psycopg.errors.LockNotAvailable), exc
        assert "lock timeout" in str(exc.orig)
        assert line.startswith("[warn] orphan report failed after commit (OperationalError: ")
        assert str(exc.orig).splitlines()[0] in line
    with ingest_db.connect() as con:
        assert _record_count(con, "111") == 1
    monkeypatch.setattr(BS, "_orphan_report", report)
    BS._print_orphan_report({})
    assert capsys.readouterr().out.splitlines()[-1] == "orphaned labels: 0 (0 with human work; 0 districts)"
    with ingest_db.begin() as con:   # the report must READ the tables, not repeat a zero
        con.execute(text("INSERT INTO label (rec_key) VALUES ('222:old')"))
    BS._print_orphan_report({})
    assert capsys.readouterr().out.splitlines()[-1] == "orphaned labels: 1 (0 with human work; 1 district)"


@pytest.mark.parametrize("ids", [set, tuple, iter])
def test_batch_iterable(ingest_db, tmp_path, ids, capsys):
    _seed(tmp_path, "111")
    BS.ingest(tmp_path)
    result = BS.ingest_batch(ids(["111"]), tmp_path, regenerate_filtered=False)
    assert result["districts"] == ["111"]
    assert "orphaned this run: 0" in capsys.readouterr().out


def test_snapshot_without_label(gov_session):
    gov_session.execute(text("SET LOCAL search_path TO pg_temp"))
    gov_session.execute(text("CREATE TEMP TABLE record (rec_key text, district_id text)"))
    assert BS._attached_labels(gov_session) == {}
