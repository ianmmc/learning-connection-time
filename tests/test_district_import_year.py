"""#1045: a crosswalk must not inherit a district year from another CCD vintage."""
import sys
from collections import defaultdict
from unittest.mock import MagicMock

import pytest

from infrastructure.database.migrations import import_all_data as importer
from infrastructure.scripts import rebuild_database as rebuild


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    monkeypatch.setenv("LCT_DATA_ROOT", str(tmp_path))
    normalized = tmp_path / "processed/normalized"
    normalized.mkdir(parents=True)

    def write(year):
        tag = year.replace("-", "_")
        districts = normalized / f"districts_{tag}_nces.csv"
        districts.write_text(f"district_id,year\n1,{year}\n")
        directory = tmp_path / "raw/federal/nces-ccd" / tag / "ccd_lea_029_test.csv"
        directory.parent.mkdir(parents=True)
        directory.write_text("LEAID,ST_LEAID\n1,NM-1\n")
        return districts, directory

    return write


@pytest.mark.parametrize("flags,year", [([], "2023-24"), (["--year", "2025-26"], "2025-26")])
def test_import_uses_both_selected_files(inputs, monkeypatch, flags, year):
    files = {y: inputs(y) for y in ("2023-24", "2025-26")}
    files["2025-26"][1].write_text("SCHOOL_YEAR,LEAID,ST_LEAID\n2025-2026,1,NM-1\n")
    monkeypatch.setattr(sys, "argv", ["import", *flags, "--skip-states", "--skip-schedules"])
    for name in ("configure_logging", "get_engine", "session_scope", "import_districts",
                 "populate_st_leaid", "build_crosswalk", "verify_data"):
        monkeypatch.setattr(importer, name, MagicMock())
    importer.verify_data.return_value = defaultdict(int)
    importer.main()
    assert importer.import_districts.call_args.args[1] == files[year][0]
    assert importer.populate_st_leaid.call_args.args[1] == files[year][1]


@pytest.mark.parametrize("bad,match", [
    ("districts", "districts_2023_24_nces.csv"),
    ("directory", "expected exactly one ccd_lea_029"),
    ("duplicate", "expected exactly one ccd_lea_029.*extra.csv.*test.csv"),
    ("wrong_raw", ":3: expected SCHOOL_YEAR 2023-2024, got '2024-2025'"),
    ("district_id\n1\n", "missing year"),
    ("year\n", "no district rows"),
    ("year\n2023-24\n2024-25\n", ":3: expected year 2023-24, got '2024-25'"),
])
def test_refusal_before_logging_or_connection(inputs, monkeypatch, bad, match):
    districts, directory = inputs("2023-24")
    if bad == "districts":
        districts.unlink()
    elif bad == "directory":
        directory.unlink()
    elif bad == "duplicate":
        directory.with_name("ccd_lea_029_extra.csv").write_bytes(directory.read_bytes())
    elif bad == "wrong_raw":
        directory.write_text("SCHOOL_YEAR,LEAID\n2023-2024,1\n2024-2025,2\n", encoding="utf-8-sig")
    else:
        districts.write_text(bad)
    monkeypatch.setattr(sys, "argv", ["import", "--skip-crosswalk"])
    for name in ("configure_logging", "get_engine", "session_scope"):
        monkeypatch.setattr(importer, name, pytest.fail)
    with pytest.raises(SystemExit, match=match):
        importer.main()


@pytest.mark.parametrize("year", ["2020-21", "2023_24", "2023-25"])
def test_invalid_year(monkeypatch, year):
    monkeypatch.setattr(sys, "argv", ["import", "--year", year])
    monkeypatch.setattr(importer, "configure_logging", pytest.fail)
    with pytest.raises(SystemExit, match="Invalid or excluded district year"):
        importer.main()


def test_skip_districts_without_files(inputs, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["import", "--skip-districts", "--dry-run"])
    for name in ("configure_logging", "get_engine", "session_scope", "import_state_requirements"):
        monkeypatch.setattr(importer, name, MagicMock())
    importer.main()
    importer.import_state_requirements.assert_called_once()


def test_bare_rebuild_missing_normalized(inputs, monkeypatch):
    year = rebuild.NCES_PRIMARY_YEAR
    districts, _ = inputs(year)
    districts.unlink()
    monkeypatch.setattr(sys, "argv", ["rebuild"])
    monkeypatch.setattr(rebuild, "session_scope", pytest.fail)
    monkeypatch.setattr(rebuild, "phase_1_reset", pytest.fail)
    with pytest.raises(SystemExit) as exc:
        rebuild.main()
    message = str(exc.value)
    assert str(districts) in message
    assert "merge_nces_files.py" in message and f"--year {year}" in message


@pytest.mark.parametrize("flags", [[], ["--phase", "2"]])
def test_rebuild_checks_before_initial_session_and_reset(inputs, monkeypatch, flags):
    districts, _ = inputs("2025-26")
    districts.write_text("year\n2024-25\n")
    monkeypatch.setattr(sys, "argv", ["rebuild", "--year", "2025-26", *flags])
    monkeypatch.setattr(rebuild, "session_scope", pytest.fail)
    monkeypatch.setattr(rebuild, "phase_1_reset", pytest.fail)
    with pytest.raises(SystemExit, match="expected year 2025-26, got '2024-25'"):
        rebuild.main()


def test_rebuild_forwards_year_only_when_importing(inputs, monkeypatch):
    inputs("2025-26")
    monkeypatch.setattr(rebuild, "session_scope", MagicMock())
    monkeypatch.setattr(rebuild, "verify_table_counts", lambda session: {})
    run = MagicMock(return_value=False)
    monkeypatch.setattr(rebuild, "run_script", run)
    monkeypatch.setattr(sys, "argv", ["rebuild", "--phase", "2", "--year", "2025-26"])
    assert rebuild.main() == 1
    run.assert_called_once_with(rebuild.SCRIPTS["import_all"], ["--year", "2025-26"], dry_run=False)
    monkeypatch.setattr(rebuild, "district_inputs", pytest.fail)
    monkeypatch.setattr(sys, "argv", ["rebuild", "--phase", "3"])
    assert rebuild.main() == 1
