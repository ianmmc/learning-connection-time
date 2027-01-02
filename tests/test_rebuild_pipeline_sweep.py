"""WP-6 sweep fixes over the rebuild-pipeline step scripts (epics #479/#480).

- #305/#306 reset_database.create_backup passes the full (driver-stripped)
  connection URL to pg_dump
- #426 truncate_all_tables fails loud + atomic (no per-table swallow)
- #466 rebuild threshold is the named EXPECTED_MIN_DISTRICTS constant
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


class TestCreateBackupConnection:
    def test_full_url_reaches_pg_dump_with_driver_stripped(self, tmp_path):
        from infrastructure.scripts import reset_database as rd

        fake_url = 'postgresql+psycopg2://user:pw@dbhost:5433/lct?sslmode=require'
        completed = MagicMock()
        with patch.object(rd, 'get_database_url', return_value=fake_url), \
             patch.object(rd.subprocess, 'run', return_value=completed) as run:
            # stat() the produced file path fails on the fake run — tolerate
            try:
                rd.create_backup(tmp_path)
            except FileNotFoundError:
                pass
        cmd = run.call_args[0][0]
        # -d carries the whole libpq URI (host/port/password/sslmode), with
        # the SQLAlchemy "+psycopg2" suffix stripped (issues #305/#306)
        d_arg = cmd[cmd.index('-d') + 1]
        assert d_arg == 'postgresql://user:pw@dbhost:5433/lct?sslmode=require'


class TestTruncateFailLoud:
    def test_error_rolls_back_and_raises(self):
        from infrastructure.scripts.reset_database import truncate_all_tables

        engine = MagicMock()
        conn = engine.connect.return_value.__enter__.return_value
        trans = conn.begin.return_value
        conn.execute.side_effect = RuntimeError('boom')

        with pytest.raises(RuntimeError):
            truncate_all_tables(engine, existing_tables={'districts'}, verbose=False)
        trans.rollback.assert_called_once()
        trans.commit.assert_not_called()


class TestRebuildThresholdConstant:
    def test_named_constant_exists(self):
        from infrastructure.scripts.rebuild_database import EXPECTED_MIN_DISTRICTS
        assert EXPECTED_MIN_DISTRICTS == 17000

    def test_no_inline_literal_left(self):
        src = Path('infrastructure/scripts/rebuild_database.py').read_text()
        assert 'counts.get("districts", 0) < 17000' not in src


class TestPhase1ScheduleGuard:
    @pytest.fixture
    def reset(self, monkeypatch):
        from infrastructure.scripts import reset_database as rd

        engine = MagicMock()
        conn = engine.connect.return_value.__enter__.return_value
        monkeypatch.setattr(rd, "get_engine", lambda: engine)
        # The status display predates the transaction. A writer may commit in between.
        conn.execute.return_value.__iter__.return_value = [("districts",), ("bell_schedules",)]
        monkeypatch.setattr(rd, "get_all_table_counts", lambda *args: {"districts": 1, "bell_schedules": 0})
        monkeypatch.setattr(rd, "verify_empty_state", lambda *args: True)
        conn.execute.return_value.scalar.return_value = 1
        return conn

    @pytest.mark.parametrize("table", ["bell_schedules", "district_grade_minutes"])
    def test_direct_reset_refuses_before_any_truncate(self, reset, table, monkeypatch, capsys):
        from infrastructure.scripts import reset_database as rd

        reset.execute.return_value.__iter__.return_value = [("lct_calculations",), (table,)]
        monkeypatch.setattr(sys, "argv", ["reset_database.py", "--force", "--no-backup"])
        assert rd.main() == 1
        assert f"Refusing reset: {table}" in capsys.readouterr().out
        sql = [str(c.args[0]) for c in reset.execute.call_args_list]
        assert sum("FROM pg_tables" in stmt for stmt in sql) == 2
        assert [stmt for stmt in sql if "FROM pg_tables" not in stmt] == [
            "SET LOCAL lock_timeout = '10s'",
            f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE", f"SELECT COUNT(*) FROM {table}"
        ]
        reset.begin.return_value.rollback.assert_called_once()

    def test_pre_migration_reset(self, reset, monkeypatch):
        from infrastructure.scripts import reset_database as rd

        reset.execute.return_value.scalar.return_value = 0
        monkeypatch.setattr(sys, "argv", ["reset_database.py", "--force", "--no-backup"])
        assert rd.main() == 0
        sql = [str(c.args[0]) for c in reset.execute.call_args_list]
        assert all("district_grade_minutes" not in stmt for stmt in sql)
        assert "TRUNCATE districts CASCADE" in sql

    def test_failed_read_rolls_back(self, reset, monkeypatch, capsys):
        from infrastructure.scripts import reset_database as rd

        reset.execute.return_value.scalar.side_effect = RuntimeError("unreadable")
        monkeypatch.setattr(sys, "argv", ["reset_database.py", "--force", "--no-backup"])
        assert rd.main() == 1
        assert "unreadable" in capsys.readouterr().out
        reset.begin.return_value.rollback.assert_called_once()

    def test_caller_supplied_table_set_cannot_hide_stage9(self, reset):
        """TRUNCATE districts CASCADE reaches the Stage 9 tables through their foreign keys, so
        the guard must read the live catalog, not a caller's possibly partial set."""
        from infrastructure.scripts import reset_database as rd

        with pytest.raises(RuntimeError, match="Refusing reset: bell_schedules"):
            rd.truncate_all_tables(rd.get_engine(), existing_tables={"districts"}, verbose=False)
        assert not any("TRUNCATE" in str(c.args[0]) for c in reset.execute.call_args_list)

    def test_refuses_before_confirmation_and_backup(self, reset, monkeypatch, capsys):
        from infrastructure.scripts import reset_database as rd

        monkeypatch.setattr(rd, "get_all_table_counts", lambda *args: {"districts": 1, "bell_schedules": 3})
        monkeypatch.setattr(rd, "create_backup", lambda *a: pytest.fail("backup written before refusing"))
        monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("asked to confirm before refusing"))
        monkeypatch.setattr(sys, "argv", ["reset_database.py"])
        assert rd.main() == 1
        assert "Refusing reset: bell_schedules" in capsys.readouterr().out
        assert not reset.begin.called

    def test_failed_status_read_is_not_empty(self, reset, monkeypatch):
        from infrastructure.scripts import reset_database as rd

        monkeypatch.setattr(rd, "get_all_table_counts", lambda *args: {"bell_schedules": "ERROR"})
        monkeypatch.setattr(sys, "argv", ["reset_database.py", "--force", "--no-backup"])
        assert rd.main() == 1
        assert not reset.begin.called

    @pytest.mark.parametrize("discard", [False, True])
    def test_timeout_once_before_locks_or_truncation(self, reset, discard):
        from infrastructure.scripts import reset_database as rd

        reset.execute.return_value.__iter__.return_value = [("bell_schedules",), ("district_grade_minutes",)]
        reset.execute.return_value.scalar.return_value = 0
        rd.truncate_all_tables(rd.get_engine(), discard_schedules=discard)
        sql = [str(c.args[0]) for c in reset.execute.call_args_list]
        timeout = "SET LOCAL lock_timeout = '10s'"
        assert sql.count(timeout) == 1
        assert sql.index(timeout) < next(i for i, stmt in enumerate(sql) if stmt.startswith(("LOCK", "TRUNCATE")))

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("late", [False, True])
    def test_single_refusal_names_all_populated_tables(self, reset, monkeypatch, capsys, dry_run, late):
        from infrastructure.scripts import reset_database as rd

        reset.execute.return_value.__iter__.return_value = [("bell_schedules",), ("district_grade_minutes",)]
        if not late:
            monkeypatch.setattr(rd, "get_all_table_counts", lambda *args: {
                "bell_schedules": 1, "district_grade_minutes": 1,
            })
        args = ["--dry-run"] if dry_run else ["--force", "--no-backup"]
        monkeypatch.setattr(sys, "argv", ["reset_database.py", *args])
        assert rd.main() == 1
        out = capsys.readouterr().out
        prefix = "DRY RUN: reset would be refused" if dry_run else "Refusing reset"
        assert out.count(prefix) == 1
        message = next(line for line in out.splitlines() if prefix in line)
        assert "bell_schedules" in message and "district_grade_minutes" in message
        assert "truncation failed" not in out.lower()
        assert not any("TRUNCATE" in str(c.args[0]) for c in reset.execute.call_args_list)

    @pytest.mark.parametrize("args, proceeds, truncates", [
        ([], False, False),
        (["--dry-run"], False, False),
        (["--discard-schedules"], True, True),
        (["--dry-run", "--discard-schedules"], True, False),
        (["--skip-reset"], True, False),
    ])
    def test_rebuild_cli(self, reset, args, proceeds, truncates, monkeypatch, capsys):
        from infrastructure.scripts import rebuild_database as rb, reset_database as rd

        def run_reset(script, flags, dry_run=False):
            assert script == rb.SCRIPTS["reset"] and not dry_run
            monkeypatch.setattr(sys, "argv", [script, *flags])
            return rd.main() == 0

        monkeypatch.setattr(sys, "argv", ["rebuild_database.py", *args])
        monkeypatch.setattr(rb, "district_inputs", MagicMock())
        with patch.object(rb, "session_scope"), patch.object(rb, "verify_table_counts", return_value={}), \
             patch.object(rb, "run_script", side_effect=run_reset) as run, \
             patch.object(rb, "phase_2_foundation", return_value=False) as phase2:
            assert rb.main() == 1  # Stop at Phase 2 even if reset succeeded.
        assert run.call_count == (0 if "--skip-reset" in args else 1)
        assert phase2.called is proceeds
        if not proceeds:
            prefix = "DRY RUN: reset would be refused" if "--dry-run" in args else "Refusing reset"
            assert f"{prefix}: bell_schedules" in capsys.readouterr().out
        assert any(str(c.args[0]).startswith("TRUNCATE") for c in reset.execute.call_args_list) is truncates


class TestPhase2bDryRun:
    def test_dry_run_short_circuits_before_subprocess(self):
        """Max-effort review: phase_2b_classifications hardcoded
        dry_run=False to run_script(), so a top-level --dry-run still spawned
        the real apply_ctc_classification.py subprocess (real CSV read, real
        DB query) instead of just printing the command like every other
        phase. run_script's own dry_run branch must fire."""
        from infrastructure.scripts import rebuild_database as rd

        with patch.object(rd, 'run_script', return_value=True) as run_script:
            rd.phase_2b_classifications(dry_run=True, year='2024-25')

        assert run_script.call_args.kwargs.get('dry_run') is True \
            or (len(run_script.call_args.args) >= 3 and run_script.call_args.args[2] is True)


class TestPhasesRunUnderTheCallersInterpreter:
    def test_run_script_uses_sys_executable_not_path_python3(self):
        """#934: phases ran as bare `python3` from PATH — launched as `.venv/bin/python rebuild_database.py`
        without activating, every phase silently ran under the GLOBAL interpreter (other pandas, other
        driver). A phase must run under exactly the interpreter that launched the orchestrator."""
        import sys
        from infrastructure.scripts import rebuild_database as rb

        with patch.object(rb.subprocess, 'run', return_value=MagicMock(returncode=0)) as run:
            assert rb.run_script("infrastructure/scripts/reset_database.py", ["--force"])
        cmd = run.call_args[0][0]
        assert cmd[0] == sys.executable
        assert cmd[1].endswith("reset_database.py") and cmd[2:] == ["--force"]
