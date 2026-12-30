"""#1117 — the project doctor's pure helpers and its failure reporting (DB-free, no docker).
The live checks are exercised by running the script; these pin the logic that decides a verdict."""
import os
from datetime import datetime, timezone
from pathlib import Path

from infrastructure.scripts.dev import doctor as DOC


def test_claude_project_key_matches_claude_codes_path_keying():
    p = Path("/Volumes/Field Museum/development-2/learning-connection-time")
    assert DOC.claude_project_key(p) == "-Volumes-Field-Museum-development-2-learning-connection-time"


def test_parse_migrate_status_reads_the_summary_line_and_refuses_garbage():
    line = "34 numbered migrations | applied=34 pending=0 drift=0 orphans=0"
    assert DOC.parse_migrate_status("noise\n" + line) == {"applied": 34, "pending": 0, "drift": 0, "orphans": 0}
    assert DOC.parse_migrate_status("Traceback (most recent call last): ...") is None


def test_bind_sources_outside_flags_a_container_still_bound_to_the_old_path():
    repo = Path("/Volumes/Field Museum/dev/lct")
    mounts = [
        {"Type": "bind", "Source": "/host_mnt/Users/me/Development/lct/infrastructure/database/schema.sql"},
        {"Type": "bind", "Source": "/Volumes/Field Museum/dev/lct/infrastructure/database/docker/backup"},
        {"Type": "bind", "Source": "/Volumes/Field Museum/dev/lct-other/x"},    # prefix-sibling, NOT inside
        {"Type": "volume", "Source": "/var/lib/docker/volumes/v/_data"},
    ]
    assert DOC.bind_sources_outside(mounts, repo) == [
        "/Users/me/Development/lct/infrastructure/database/schema.sql", "/Volumes/Field Museum/dev/lct-other/x"]


def test_snapshot_age_uses_the_newest_well_formed_name():
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)
    names = ["snapshot-20261201T000000Z", "snapshot-20261230T120000Z", "snapshot-bogus", "precious.sql"]
    assert DOC.snapshot_age_days(names, now) == 0
    assert DOC.snapshot_age_days(["snapshot-20261101T000000Z"], now) == 60
    assert DOC.snapshot_age_days(["precious.sql"], now) is None


def test_a_missing_venv_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(DOC, "VENV_PY", tmp_path / ".venv" / "bin" / "python")
    [(lvl, name, detail)] = DOC.check_venv({})
    assert (lvl, name) == (DOC.FAIL, "venv") and "missing" in detail


def test_a_venv_whose_interpreter_was_moved_away_fails(tmp_path, monkeypatch):
    """This morning's shape: the file exists, but its shebang names an interpreter that is gone."""
    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/Users/someone/old-checkout/.venv/bin/python3.13\n")
    os.chmod(py, 0o755)
    monkeypatch.setattr(DOC, "VENV_PY", py)
    [(lvl, name, _)] = DOC.check_venv({})
    assert (lvl, name) == (DOC.FAIL, "venv")


def test_a_crashing_check_is_a_fail_and_does_not_hide_the_others(monkeypatch, capsys):
    def boom(ctx):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(DOC, "CHECKS", (("first", boom), ("second", lambda ctx: [(DOC.PASS, "ok", "fine")])))
    assert DOC.main([]) == 1
    out = capsys.readouterr().out
    assert "FAIL  first — check crashed: RuntimeError: kaboom" in out and "PASS  ok — fine" in out
    assert "doctor: FAIL — 1 pass, 0 warn, 1 fail" in out


def test_warn_alone_does_not_fail_the_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(DOC, "CHECKS", (("g", lambda ctx: [(DOC.WARN, "w", "look")]),))
    assert DOC.main(["--quiet"]) == 0
    assert "doctor: WARN" in capsys.readouterr().out


def test_format_catalog_check_healthy_findings_and_offline():
    assert DOC.format_catalog_check({"status": "checked", "models": {"a": {}, "b": {}},
                                     "blocking": [], "warnings": []}) == (
        DOC.PASS, "model catalog", "2 active model(s) healthy")
    lvl, name, detail = DOC.format_catalog_check({
        "status": "checked", "models": {"a": {}},
        "blocking": [{"message": "a: retires 2027-01-05 (7d remaining)"}],
        "warnings": [{"message": "b: limits drifted (context 10->20)"}],
    })
    assert (lvl, name) == (DOC.WARN, "model catalog")
    assert "2 finding(s)" in detail and "retires 2027-01-05" in detail and "limits drifted" in detail
    lvl2, _, detail2 = DOC.format_catalog_check({"status": "skipped:fetch_failed", "blocking": [], "warnings": []})
    assert lvl2 == DOC.WARN and "skipped:fetch_failed" in detail2


def test_check_catalog_fails_open_when_offline_or_venv_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(DOC, "VENV_PY", tmp_path / ".venv" / "bin" / "python")
    [(lvl, name, detail)] = DOC.check_catalog({})
    assert (lvl, name) == (DOC.WARN, "model catalog") and "venv missing" in detail

    py = tmp_path / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    monkeypatch.setattr(DOC, "VENV_PY", py)
    seen = {}

    def fake_run(cmd, cwd=None, timeout=None):
        seen["cmd"], seen["cwd"], seen["timeout"] = cmd, cwd, timeout
        return (124, "", "timed out after 10s")

    monkeypatch.setattr(DOC, "_run", fake_run)
    [(lvl2, _, detail2)] = DOC.check_catalog({})
    assert lvl2 == DOC.WARN and "timed out" in detail2
    assert seen["cmd"][:2] == [str(py), "-c"]
    assert f"mc.check_catalog_health(timeout={DOC.CATALOG_TIMEOUT_S})" in seen["cmd"][2]
    assert seen["timeout"] == DOC.CATALOG_TIMEOUT_S + 5
    assert 1 <= DOC.CATALOG_TIMEOUT_S <= 15


def test_check_catalog_child_command_runs_against_offline_fixture(monkeypatch):
    import sys
    monkeypatch.setattr(DOC, "VENV_PY", Path(sys.executable))
    # Force an immediate offline failure inside the real child subprocess via a refused local proxy.
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    [(lvl, name, detail)] = DOC.check_catalog({})
    assert (lvl, name) == (DOC.WARN, "model catalog")
    assert "skipped:fetch_failed" in detail
