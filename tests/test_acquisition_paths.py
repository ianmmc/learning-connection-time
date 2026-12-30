"""REQ-087 — the acquisition paths module is the single source of truth for runtime-state
locations, with a configurable DATA_ROOT and config kept near code (not under DATA_ROOT)."""
import importlib
import sys
from pathlib import Path

import pytest

_PATHS_MOD = "infrastructure.acquisition.common.paths"


@pytest.fixture
def fresh_paths(monkeypatch):
    """Import (or re-import) paths.py with the current environment applied. At teardown, drop the
    (possibly DATA_ROOT-overridden) module from sys.modules so it never LEAKS a tmp-rooted paths into
    later tests/code that read paths.RAW_CAPTURES/DATA_ROOT — it gets lazily re-imported with the
    real (env-reverted) environment on next use."""
    def _load():
        monkeypatch.delitem(sys.modules, _PATHS_MOD, raising=False)
        return importlib.import_module(_PATHS_MOD)
    yield _load
    sys.modules.pop(_PATHS_MOD, None)


def test_default_data_root_is_repo_data(monkeypatch, fresh_paths):
    monkeypatch.delenv("LCT_DATA_ROOT", raising=False)
    p = fresh_paths()
    assert p.DATA_ROOT == p.REPO_ROOT / "data"
    assert p.data_root_is_default() is True


def test_runtime_state_lives_under_data_root(monkeypatch, fresh_paths):
    monkeypatch.delenv("LCT_DATA_ROOT", raising=False)
    p = fresh_paths()
    for loc in (p.RAW_CAPTURES, p.QUEUE_DIR, p.STATUS_FILE,
                p.LABELS_JSON, p.CLUSTER_SPLITS_JSON):
        assert str(loc).startswith(str(p.DATA_ROOT)), f"{loc} not under DATA_ROOT"


def test_runtime_paths_match_current_layout(monkeypatch, fresh_paths):
    """Behavior-preserving: the resolved relative paths are exactly today's on-disk layout."""
    monkeypatch.delenv("LCT_DATA_ROOT", raising=False)
    p = fresh_paths()
    rel = lambda x: str(x.relative_to(p.REPO_ROOT))
    assert rel(p.LABELS_JSON) == "data/acquisition/stage5_review/labels.json"
    assert rel(p.CLUSTER_SPLITS_JSON) == "data/acquisition/stage5_review/cluster_splits.json"
    assert rel(p.QUEUE_DIR) == "data/acquisition/queue"
    assert rel(p.STATUS_FILE) == "data/acquisition/status/district_status.json"
    assert rel(p.RAW_CAPTURES) == "data/raw/lea-website-captures"


def test_config_dir_is_near_code_not_under_data_root(monkeypatch, fresh_paths):
    """Config (versioned tunables) lives by the code, deliberately NOT under DATA_ROOT."""
    monkeypatch.delenv("LCT_DATA_ROOT", raising=False)
    p = fresh_paths()
    assert not str(p.CONFIG_DIR).startswith(str(p.DATA_ROOT))
    # config lives next to paths.py (the common/ package dir), not under DATA_ROOT
    assert p.CONFIG_DIR == Path(p.__file__).resolve().parent / "config"


def test_data_root_env_override_relocates_everything(monkeypatch, tmp_path, fresh_paths):
    monkeypatch.setenv("LCT_DATA_ROOT", str(tmp_path))
    p = fresh_paths()
    assert p.DATA_ROOT == tmp_path
    assert p.data_root_is_default() is False
    assert p.RAW_CAPTURES == tmp_path / "raw" / "lea-website-captures"
    # config does NOT follow DATA_ROOT
    assert not str(p.CONFIG_DIR).startswith(str(tmp_path))


# --- #1113: the one handoff-file resolver tolerates a moved repo / DATA_ROOT ---

def test_resolve_handoff_file_finds_a_moved_receipt_by_basename(tmp_path):
    from infrastructure.acquisition.common import paths as P
    f = tmp_path / "handoff_abc123_20260704T000000Z.json"
    f.write_text("{}")
    stale = "/Users/someone/old-checkout/data/acquisition/handoffs/" + f.name   # pre-move absolute path
    assert P.resolve_handoff_file(stale, "abc123", tmp_path) == f


def test_resolve_handoff_file_falls_back_to_stored_path_then_hash(tmp_path):
    from infrastructure.acquisition.common import paths as P
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    verbatim = elsewhere / "handoff_h1_t.json"
    verbatim.write_text("{}")
    assert P.resolve_handoff_file(str(verbatim), "h1", root) == verbatim          # stored path verbatim
    old, new = root / "handoff_h2_20260101T000000Z.json", root / "handoff_h2_20260202T000000Z.json"
    old.write_text("{}")
    new.write_text("{}")
    assert P.resolve_handoff_file("/gone/handoff_h2_x.json", "h2", root) == new   # newest by hash
    assert P.resolve_handoff_file(None, "h2", root) == new
    assert P.resolve_handoff_file("/gone/x.json", "nope", root) is None
    assert P.resolve_handoff_file(None, None, root) is None


def test_resolve_handoff_file_default_root_is_read_at_call_time(tmp_path, monkeypatch):
    from infrastructure.acquisition.common import paths as P
    f = tmp_path / "handoff_h3_t.json"
    f.write_text("{}")
    monkeypatch.setattr(P, "HANDOFFS_DIR", tmp_path)
    assert P.resolve_handoff_file("/old/machine/handoff_h3_t.json") == f


def test_resolve_handoff_file_survives_a_space_in_the_root(tmp_path):
    from infrastructure.acquisition.common import paths as P
    root = tmp_path / "Field Museum" / "handoffs"
    root.mkdir(parents=True)
    f = root / "handoff_h4_t.json"
    f.write_text("{}")
    assert P.resolve_handoff_file(None, "h4", root) == f


# --- #1114: what a writer stores is DATA_ROOT-relative, so it survives the next move ---

def test_to_stored_is_data_root_relative_inside_and_verbatim_outside(tmp_path, monkeypatch):
    from infrastructure.acquisition.common import paths as P
    monkeypatch.setattr(P, "DATA_ROOT", tmp_path / "data")
    inside = tmp_path / "data" / "acquisition" / "handoffs" / "handoff_h_t.json"
    assert P.to_stored(inside) == "acquisition/handoffs/handoff_h_t.json"
    assert P.to_stored(str(inside)) == "acquisition/handoffs/handoff_h_t.json"
    assert P.to_stored("/tmp/elsewhere/r.json") == "/tmp/elsewhere/r.json"
    assert P.to_stored(None) is None


def test_a_stored_path_round_trips_across_a_data_root_move(tmp_path, monkeypatch):
    from infrastructure.acquisition.common import paths as P
    old_root, new_root = tmp_path / "old drive" / "data", tmp_path / "new drive" / "data"
    rel = Path("acquisition") / "handoffs" / "handoff_h9_t.json"
    monkeypatch.setattr(P, "DATA_ROOT", old_root)
    stored = P.to_stored(old_root / rel)                       # written on the old machine
    assert not Path(stored).is_absolute()
    (new_root / rel).parent.mkdir(parents=True)
    (new_root / rel).write_text("{}")
    monkeypatch.setattr(P, "DATA_ROOT", new_root)               # read after the move
    monkeypatch.setattr(P, "HANDOFFS_DIR", tmp_path / "unrelated")   # force the DATA_ROOT-relative branch
    assert P.resolve_handoff_file(stored) == new_root / rel


def test_insert_handoff_row_stores_a_data_root_relative_path(tmp_path, monkeypatch):
    from infrastructure.acquisition.process_governance import stage6_dispatch as D6
    monkeypatch.setattr(D6.paths, "DATA_ROOT", tmp_path)   # the writer's OWN paths (fresh_paths re-imports)
    added = []

    class _Sess:
        def add(self, obj):
            added.append(obj)

        def flush(self):
            pass

    doc = {"handoff_hash": "hh", "created_at": "2026-11-30T00:00:00Z", "districts": [], "councils": {}}
    D6.insert_handoff_row(_Sess(), doc, tmp_path / "acquisition" / "handoffs" / "handoff_hh_t.json")
    assert added[0].path == "acquisition/handoffs/handoff_hh_t.json"


def test_resolve_stage7_receipt_finds_a_moved_receipt_by_basename(tmp_path):
    """#1377: extraction.receipt_path rows written before #1114 are absolute paths on an old drive."""
    from infrastructure.acquisition.common import paths as P
    f = tmp_path / "extraction_h_D_20260816T170005Z.json"
    f.write_text("{}")
    assert P.resolve_stage7_receipt("/old/drive/data/acquisition/extractions/" + f.name, tmp_path) == f


def test_resolve_stage7_receipt_never_guesses_another_run(tmp_path, monkeypatch):
    """Two receipts of one hash are different RUNS: no newest-by-hash fallback, unlike a handoff."""
    from infrastructure.acquisition.common import paths as P
    monkeypatch.setattr(P, "DATA_ROOT", tmp_path)
    (tmp_path / "extraction_h_D_20260816T170005Z.json").write_text("{}")
    assert P.resolve_stage7_receipt("/gone/extraction_h_D_20260101T000000Z.json", tmp_path) is None
    assert P.resolve_stage7_receipt(None, tmp_path) is None
    rel = tmp_path / "elsewhere" / "extraction_h_D_x.json"
    rel.parent.mkdir()
    rel.write_text("{}")
    assert P.resolve_stage7_receipt("elsewhere/extraction_h_D_x.json", tmp_path / "empty") == rel   # to_stored() value
    assert P.resolve_stage7_receipt(str(rel), tmp_path / "empty") == rel                           # verbatim


def test_resolve_stage7_receipt_prefers_the_stored_path_and_never_returns_a_directory(tmp_path):
    """A receipt that exists where the row says is not shadowed by a same-named file under root."""
    from infrastructure.acquisition.common import paths as P
    root = tmp_path / "extractions"
    root.mkdir()
    (root / "extraction_h_D_t.json").write_text('{"which": "other run"}')
    stored = tmp_path / "run2" / "extraction_h_D_t.json"
    stored.parent.mkdir()
    stored.write_text('{"which": "this run"}')
    assert P.resolve_stage7_receipt(str(stored), root) == stored
    assert P.resolve_stage7_receipt("/", root) is None
    assert P.resolve_stage7_receipt(str(tmp_path), tmp_path.parent) is None
