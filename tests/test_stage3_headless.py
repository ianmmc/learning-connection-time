"""Stage 3 (Capture) batch runner — the console's orchestration half (REQ-110).

Except for the offline redo regression, Node is replaced by a fake `_run` that writes a captures.json (so no browser,
no subprocess), and the DB cache hook is monkeypatched to a no-op, so these are pure-Python unit tests
of the orchestration: reconcile (filesystem-authoritative), per-district sequential capture + finish,
event feed, and error isolation. The pure rollup helper is tested directly.
"""
import json
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from infrastructure.acquisition.common import district_status as DS
from infrastructure.acquisition.stage3_capture import capture_stage3 as C3
from infrastructure.acquisition.stage3_capture import headless as H3


@pytest.fixture
def inmem_registry(monkeypatch):
    reg = {"schema_version": 2, "districts": {}, "_events": []}
    monkeypatch.setattr(DS, "load", lambda: reg)
    monkeypatch.setattr(DS, "save", lambda r, **kw: len(r.get("_events", [])))
    monkeypatch.setattr(DS, "export", lambda: 0)   # run-end export (issue #49) — no Postgres in tests
    # the cross-stage cache hook + the #168 abandon guard each open their own DB session — no-op both
    # so the runner needs no Postgres
    monkeypatch.setattr(C3.CI, "cache_capture", lambda *a, **k: None)
    monkeypatch.setattr(H3.BG, "assert_runnable", lambda *a, **k: None)
    return reg


def _seed_district(root, did, name, *, captured=False):
    """Create a discovered (discovery.json + candidates.json) district dir under root. C3.find_districts
    reads the fields from discovery.json and uses the actual dir path, so the dir basename is arbitrary —
    it just has to match what the fake `_run` keys its records by (district['dir'].name)."""
    d = root / f"{did}_{name.lower().replace(' ', '_')}"
    d.mkdir(parents=True)
    (d / "discovery.json").write_text(json.dumps(
        {"district_id": did, "name": name, "state": "AK", "domain": f"{did}.org", "schools": []}))
    (d / "candidates.json").write_text(json.dumps({"candidates": [{"url": f"http://{did}.org/a"}]}))
    if captured:
        (d / "captures.json").write_text(json.dumps([{"hash": "h1", "url": "u", "ok": True}]))
    return d


def _summary_line(dir_name, recs):
    """The CAPTURE_SUMMARY stdout line the real Node run prints after its manifest write (#670) —
    the runner refuses a manifest whose summary is missing or disagrees, so the fakes must honor
    the same contract."""
    return "CAPTURE_SUMMARY " + json.dumps({"dir": dir_name, "n_records": len(recs),
                                            "n_ok": sum(1 for r in recs if r.get("ok"))})


def _fake_run(records_by_dir):
    """A fake subprocess.run: writes the district's captures.json + prints the summary line (what
    the Node capture does)."""
    def run(cmd, **kw):
        root, dir_name = cmd[3], cmd[4]
        from pathlib import Path
        recs = records_by_dir.get(dir_name, [])
        Path(root, dir_name, "captures.json").write_text(json.dumps(recs))
        return types.SimpleNamespace(returncode=0, stdout=_summary_line(dir_name, recs), stderr="")
    return run


def _batch(*dids):
    return {"batch_id": "batch_00077",
            "districts": [{"district_id": d, "name": f"D{d}", "state": "AK"} for d in dids]}


class TestRunBatch:
    def test_followup_carries_block_without_fetch(self, tmp_path, monkeypatch, inmem_registry):
        scraper = Path(H3.CAPTURE_MJS).parent
        if not shutil.which("node") or subprocess.run(
                ["node", "-p", "require.resolve('playwright')"], cwd=scraper, capture_output=True).returncode:
            pytest.skip("requires the scraper's Node dependencies")
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        monkeypatch.setenv("NODE_OPTIONS", "--import=" + (scraper / "capture_offline.mjs").as_uri())
        trace = tmp_path / "trace"
        monkeypatch.setenv("TRACE", str(trace))
        d = _seed_district(tmp_path, "111", "D111")
        urls = ["https://test.invalid/1", "https://test.invalid/ok.pdf"]
        (d / "candidates.json").write_text(json.dumps({"candidates": [{"url": u} for u in urls]}))
        batch = _batch("111")
        assert H3.run_batch(batch)["results"][0]["outcome"] == "captured_partial"
        prior = json.loads((d / "captures.json").read_text())
        assert urls[0] in trace.read_text().splitlines()
        trace.write_text("")
        batch.update(batch_id="batch_00078", batch_type="follow-up", redo_attempted=True)
        assert H3.run_batch(batch)["results"][0]["outcome"] == "captured_partial"
        assert trace.read_text() == ""
        assert json.loads((d / "captures.json").read_text()) == prior
        event = inmem_registry["_events"][-1]
        assert event["event_type"] == "captured_partial"
        assert json.loads(event["fingerprints_json"])["capture_summary"] == {
            "dir": d.name, "intended": 2, "planned_this_run": 0, "n_records": 2,
            "n_ok": 1, "n_failed": 1, "n_not_attempted": 0, "deadline_hit": False,
        }

    def test_captures_each_todo_district_and_finishes(self, tmp_path, monkeypatch, inmem_registry):
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        for did in ("111", "222"):
            _seed_district(tmp_path, did, f"D{did}")
        records = {f"111_d111": [{"hash": "a", "url": "u", "ok": True}],
                   f"222_d222": [{"hash": "b", "url": "u", "ok": True}]}
        events = []
        summary = H3.run_batch(_batch("111", "222"), _run=_fake_run(records),
                               on_event=lambda k, p: events.append((k, p.get("district_id"))))
        assert summary["todo"] == 2
        assert {r["outcome"] for r in summary["results"]} == {"captured_all"}
        assert ("dispatched", "111") in events and ("completed", "222") in events

    def test_partial_and_failed_outcomes(self, tmp_path, monkeypatch, inmem_registry):
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        _seed_district(tmp_path, "111", "D111")
        records = {"111_d111": [{"hash": "a", "ok": True}, {"hash": "b", "ok": False, "err": "timeout"}]}
        summary = H3.run_batch(_batch("111"), _run=_fake_run(records))
        assert summary["results"][0]["outcome"] == "captured_partial"

    def test_already_captured_is_skipped_not_redone(self, tmp_path, monkeypatch, inmem_registry):
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        _seed_district(tmp_path, "111", "D111", captured=True)
        ran = []
        summary = H3.run_batch(_batch("111"), _run=lambda *a, **k: ran.append(a) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
        assert summary["todo"] == 0 and summary["skipped"] == 1 and ran == []

    def test_node_failure_isolates_one_district(self, tmp_path, monkeypatch, inmem_registry):
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        for did in ("111", "222"):
            _seed_district(tmp_path, did, f"D{did}")

        def run(cmd, **kw):
            root, dir_name = cmd[3], cmd[4]
            if dir_name == "111_d111":
                return types.SimpleNamespace(returncode=1, stdout="", stderr="boom")
            from pathlib import Path
            recs = [{"hash": "b", "ok": True}]
            Path(root, dir_name, "captures.json").write_text(json.dumps(recs))
            return types.SimpleNamespace(returncode=0, stdout=_summary_line(dir_name, recs), stderr="")

        summary = H3.run_batch(_batch("111", "222"), _run=run)
        by_id = {r["district_id"]: r for r in summary["results"]}
        assert by_id["111"]["outcome"] == "error"
        assert by_id["222"]["outcome"] == "captured_all"


def test_rollup_counts():
    districts = [
        {"status": "done", "outcome": "captured_all", "n_captures": 5, "n_failed": 0, "n_emergent": 1},
        {"status": "done", "outcome": "captured_partial", "n_captures": 3, "n_failed": 1, "n_emergent": 0},
        {"status": "manual_flag_all", "outcome": "manual_flag_all", "n_captures": 0, "n_failed": 0, "n_emergent": 0},
        {"status": "failed", "outcome": "failed", "n_captures": 0, "n_failed": 0, "n_emergent": 0},
        {"status": "timed_out", "outcome": "timed_out", "n_captures": 0, "n_failed": 0, "n_emergent": 0},
        {"status": "todo", "outcome": None, "n_captures": 0, "n_failed": 0, "n_emergent": 0},
        {"status": "awaiting_discovery", "outcome": None, "n_captures": 0, "n_failed": 0, "n_emergent": 0},
    ]
    r = H3._rollup(districts)
    # resolved = captured (2) + flagged (1); failed + timed_out are retriable, NOT resolved/todo
    assert r == {"total": 7, "done": 2, "manual_flag_all": 1, "todo": 1, "failed": 2,
                 "awaiting_discovery": 1, "resolved": 3, "captured_all": 1, "captured_partial": 1,
                 "capture_failed_all": 0, "n_captures": 8, "n_failed": 1, "n_emergent": 1}


def test_no_link_districts_are_skipped_before_playwright(tmp_path, monkeypatch, inmem_registry):
    """A district whose candidates.json is empty (Stage 2 manual_flag_all) must NOT be dispatched to
    the Node capture — we know it has no links before sending it in. It gets no Stage-3 artifact/event."""
    monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
    _seed_district(tmp_path, "111", "D111")
    d2 = _seed_district(tmp_path, "222", "D222")
    (d2 / "candidates.json").write_text(json.dumps({"candidates": []}))   # no-link district
    ran = []

    def run(cmd, **kw):
        ran.append(cmd[4])   # the district dir the Node capture was invoked on
        from pathlib import Path
        Path(cmd[3], cmd[4], "captures.json").write_text(json.dumps([{"hash": "a", "ok": True}]))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    summary = H3.run_batch(_batch("111", "222"), _run=run)
    assert summary["todo"] == 1 and summary["no_links"] == 1
    assert ran == ["111_d111"]                        # only the with-links district hit Playwright
    assert not (d2 / "captures.json").exists()         # no Stage-3 artifact for the no-link district


class TestCorruptManifestMessage:
    """#267 — a truncated captures.json (crash mid-write) must fail finish_district with the
    delete-then-reconstruct recovery spelled out, not a bare JSONDecodeError (the silent-wedge
    state: reconcile skips forever, reconstruct refuses)."""

    def test_finish_district_names_the_recovery_path(self, tmp_path):
        (tmp_path / "captures.json").write_text('[{"url": "u", "ok": tru')   # truncated
        district = {"dir": tmp_path, "district_id": "D9", "name": "N", "state": "AK"}
        with pytest.raises(RuntimeError) as ei:
            C3.finish_district(district, registry={"districts": {}})
        msg = str(ei.value)
        assert "corrupt captures.json" in msg
        # The suggested command must ACTUALLY PARSE against the real reconstruct subparser
        # (review: the first draft cited a nonexistent <batch.json> positional).
        cmd_tail = msg.split("capture_stage3 ", 1)[1].rstrip("`").split()
        assert cmd_tail == ["reconstruct", "D9"]


class TestRetryPartial:
    """#116 — partial retry: re-attempt ONLY the retryable failures (not_attempted/not_recovered)
    of a batch's already-captured districts; one-attempt errs (security_block, needs_oauth_reauth)
    carry verbatim, and districts with nothing retryable are never dispatched."""

    def _seed_partial(self, root, did, name, captures, cand_urls=None):
        """One writer per file: candidates.json is written exactly once (review fix — the earlier
        seed-then-overwrite made it ambiguous which plan a test actually exercised)."""
        d = _seed_district(root, did, name)
        if cand_urls is not None:
            (d / "candidates.json").write_text(
                json.dumps({"candidates": [{"url": u} for u in cand_urls]}))
        (d / "captures.json").write_text(json.dumps(captures))
        return d

    def test_only_districts_with_retryable_planned_failures_are_dispatched(
            self, tmp_path, monkeypatch, inmem_registry):
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        # 111: deadline-truncated -> retryable
        self._seed_partial(tmp_path, "111", "D111",
                           [{"hash": "a", "url": "http://111.org/a", "ok": False,
                             "err": "not_attempted (capture deadline reached)"}])
        # 222: only a one-attempt failure -> NOT dispatched
        self._seed_partial(tmp_path, "222", "D222",
                           [{"hash": "b", "url": "http://222.org/a", "ok": False,
                             "err": "security_block"}])
        # 333: fully captured -> NOT dispatched
        self._seed_partial(tmp_path, "333", "D333",
                           [{"hash": "c", "url": "http://333.org/a", "ok": True}])
        ran = []

        def run(cmd, **kw):
            ran.append(cmd)
            from pathlib import Path
            recs = [{"hash": "a", "url": "http://111.org/a", "ok": True}]
            Path(cmd[3], cmd[4], "captures.json").write_text(json.dumps(recs))
            return types.SimpleNamespace(returncode=0, stdout=_summary_line(cmd[4], recs), stderr="")

        plan_sha = H3._plan_sha256(tmp_path / "111_d111")   # BEFORE the run overwrites captures
        summary = H3.retry_partial(_batch("111", "222", "333"), _run=run)
        assert summary["todo"] == 1
        assert [c[4] for c in ran] == ["111_d111"]
        assert "retryable-only" in ran[0]               # the Node run gets the #116 mode flag
        # review: the plan fingerprint rides along so Node can detect a concurrent Stage-2 rewrite
        assert ran[0][-1] == f"plan-sha256={plan_sha}"
        assert summary["results"][0]["outcome"] == "captured_all"   # honest re-resolve

    def test_retryable_failure_off_the_capture_plan_does_not_trigger(
            self, tmp_path, monkeypatch, inmem_registry):
        """An emergent record's retryable err can't retry via the delta re-run (its URL isn't
        planned), so it must not dispatch the district — #117's recovery territory."""
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        self._seed_partial(tmp_path, "111", "D111",
                           [{"hash": "a", "url": "http://elsewhere.org/emergent", "ok": False,
                             "source": "emergent",
                             "err": "not_attempted (capture deadline reached)"}])
        summary = H3.retry_partial(_batch("111"), _run=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not dispatch")))
        assert summary["todo"] == 0

    def test_uncaptured_district_is_not_touched_by_retry(self, tmp_path, monkeypatch, inmem_registry):
        """retry is for partials — a district with no captures.json belongs to `run`, not `retry`."""
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        _seed_district(tmp_path, "111", "D111")   # discovered, never captured
        summary = H3.retry_partial(_batch("111"), _run=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not dispatch")))
        assert summary["todo"] == 0

    def test_plan_sha_matches_the_node_side_pin(self, tmp_path):
        """Cross-language parity (#116 review): _plan_sha256 must equal mjs planSha256 for the
        same plan — the same literal is pinned in capture_records.test.mjs. Fragment-stripped,
        sorted, deduped."""
        d = tmp_path / "x"
        d.mkdir()
        (d / "candidates.json").write_text(json.dumps({"candidates": [
            {"url": "https://x.org/a"}, {"url": "https://x.org/b"}, {"url": "https://x.org/b#other"}]}))
        assert H3._plan_sha256(d) == \
            "048ef948ceafd914c4c1fbbb1ca2f55820564573dfa5a5e2a19fe3914e216cef"

    def test_unreadable_manifest_is_loud_not_nothing_to_retry(
            self, tmp_path, monkeypatch, inmem_registry):
        """Review (#267 convention): a corrupt/mis-shaped manifest must NEVER silently read as
        'nothing retryable' — the district is reported `unreadable` (summary + event stream),
        skipped, and the rest of the batch proceeds."""
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        d = self._seed_partial(tmp_path, "111", "D111",
                               [{"hash": "a", "url": "http://111.org/a", "ok": False,
                                 "err": "not_attempted (capture deadline reached)"}])
        # top-level list where a dict is expected -> AttributeError inside _retryable_failures
        (d / "candidates.json").write_text(json.dumps([{"url": "http://111.org/a"}]))
        events = []
        summary = H3.retry_partial(_batch("111"), on_event=lambda k, p: events.append((k, p)),
                                   _run=lambda *a, **k: (_ for _ in ()).throw(
                                       AssertionError("must not dispatch")))
        assert summary["todo"] == 0
        assert summary["unreadable"][0]["district_id"] == "111"
        assert "AttributeError" in summary["unreadable"][0]["error"]
        kinds = [k for k, _ in events]
        assert "retry_unreadable" in kinds
        reconciled = next(p for k, p in events if k == "retry_reconciled")
        assert reconciled["unreadable"] == ["111"]

    def test_fragment_variants_still_match_the_plan(self, tmp_path, monkeypatch, inmem_registry):
        """URL matching uses _strip_fragment parity — a candidates.json URL with a #fragment must
        still match the manifest record Node stored fragment-stripped."""
        monkeypatch.setattr(C3, "RAW_DIR", tmp_path)
        monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
        self._seed_partial(tmp_path, "111", "D111",
                           [{"hash": "a", "url": "http://111.org/a", "ok": False,
                             "err": "not_recovered (capture interrupted before completion)"}],
                           cand_urls=["http://111.org/a#top"])
        assert H3._retryable_failures(tmp_path / "111_d111") == 1


# ------------------ #647: a redo batch's Stage-3 status is BATCH-scoped ------------------
@pytest.mark.govdb
def test_647_a_redo_batch_reports_todo_until_this_batch_has_captured(gov_session, monkeypatch, tmp_path):
    """THE BUG, one stage on from #620's Stage-2 instance. `captures.json` existing means "captured at
    some point" — wrong for a batch whose purpose is re-capturing districts that already hold
    artifacts. All districts read `done`, the rollup read `todo: 0`, and stage3.js disables the Run
    control (`retriable > 0`), so the redo could not be started — while `reconcile(redo=True)` would
    have captured every one of them.

    Scoping is by the DISPATCHED event, not the completion event's own batch_id: completion events
    are only stamped from #647 onward (stage-3 carried it on 28 of 147 rows, stage-4 on 0 of 128), so
    keying on the stamp alone would declare all 18 historical follow-up batches un-run and invite
    re-paying for finished work. `dispatched` has always carried batch_id."""
    import contextlib
    from sqlalchemy import text
    from infrastructure.acquisition.common import db as gdb
    from infrastructure.acquisition.stage3_capture import headless as H3
    from infrastructure.acquisition.common import district_status as DS
    gdb.init_precious_schema()
    monkeypatch.setattr(DS.gdb, "session_scope", lambda: contextlib.nullcontext(gov_session))

    did = "ZZ647A"
    ddir = tmp_path / "ZZ647A_Redo"
    (ddir / "captures").mkdir(parents=True)
    (ddir / "captures.json").write_text("[]")
    (ddir / "candidates.json").write_text('{"candidates": [{"url": "http://x/a"}]}')
    (ddir / "discovery.json").write_text(
        '{"district_id": "ZZ647A", "name": "Redo", "state": "ZZ", "domain": "x.org"}')
    monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(H3.C3, "find_districts", lambda root: [
        {"district_id": did, "name": "Redo", "state": "ZZ", "domain": "x.org", "dir": ddir}])

    batch = {"batch_id": "batch_zz647", "batch_type": "follow-up", "redo_attempted": True,
             "districts": [{"district_id": did, "name": "Redo", "state": "ZZ", "domain": "x.org"}]}

    rows = H3.status_for_batch(batch)["districts"]
    assert rows[0]["status"] == "todo"          # was "done" — the button-hiding bug

    # #671: dispatched-but-not-finished is NOT done, even with the prior run's captures.json on
    # disk. This is the in-flight state of every redo district from t=0 of the run.
    gov_session.execute(text(
        "INSERT INTO state_event (district_id, stage_name, event_type, batch_id, created_at, actor) "
        "VALUES (:d, 'capture', 'dispatched', :b, 'now', 'zz')"),
        {"d": did, "b": "batch_zz647"})
    gov_session.flush()
    inflight = H3.status_for_batch(batch)["districts"][0]
    assert inflight["status"] == "todo"
    assert inflight["n_captures"] == 0        # and the prior run's counts are not shown as current

    # once a stage OUTCOME lands after that dispatch, it reads done
    gov_session.execute(text(
        "INSERT INTO state_event (district_id, stage_name, event_type, stage, batch_id, "
        "created_at, actor) VALUES (:d, 'capture', 'captured_all', 3, :b, 'now', 'zz')"),
        {"d": did, "b": "batch_zz647"})
    gov_session.flush()
    assert H3.status_for_batch(batch)["districts"][0]["status"] == "done"


@pytest.mark.govdb
def test_647_an_ordinary_batch_still_uses_the_disk_rule(gov_session, monkeypatch, tmp_path):
    """The non-regression that matters most: a first-run batch keeps the disk rule byte-for-byte, so
    the 11 pre-existing first-run/benchmark batches are untouched and no completed district reverts
    to `todo` (which would invite re-paying for capture)."""
    import contextlib
    from infrastructure.acquisition.common import db as gdb
    from infrastructure.acquisition.stage3_capture import headless as H3
    from infrastructure.acquisition.common import district_status as DS
    gdb.init_precious_schema()
    monkeypatch.setattr(DS.gdb, "session_scope", lambda: contextlib.nullcontext(gov_session))

    did = "ZZ647B"
    ddir = tmp_path / "ZZ647B_Ordinary"
    (ddir / "captures").mkdir(parents=True)
    (ddir / "captures.json").write_text("[]")
    (ddir / "candidates.json").write_text('{"candidates": [{"url": "http://y/a"}]}')
    (ddir / "discovery.json").write_text(
        '{"district_id": "ZZ647B", "name": "Ord", "state": "ZZ", "domain": "y.org"}')
    monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(H3.C3, "find_districts", lambda root: [
        {"district_id": did, "name": "Ord", "state": "ZZ", "domain": "y.org", "dir": ddir}])

    batch = {"batch_id": "batch_zz647b", "batch_type": "first-run",
             "districts": [{"district_id": did, "name": "Ord", "state": "ZZ", "domain": "y.org"}]}
    assert H3.status_for_batch(batch)["districts"][0]["status"] == "done"   # no dispatched event needed


# ------------------ #670: a failed-latest gov_db event VETOES artifact-existence done ------------------
@pytest.mark.govdb
def test_670_failed_latest_event_vetoes_disk_done_on_an_ordinary_batch(gov_session, monkeypatch, tmp_path):
    """#670's certain half, the ordinary-batch residue #671 left. A LATE capture timeout kills the
    subprocess after captures.json is already written (Orange County FL `1201440`, 119 ok=true records
    + a TimeoutExpired event), and artifact-existence outranked the gov_db failure — the district
    rendered a clean `done`, unretriable, on the exact surface the operator supervises with.

    The rule: a district whose LATEST capture event is `failed` never reads `done`, regardless of
    disk. gov_db outranks the artifact (epic #723's frame). Strictly-withdrawing — the no-events
    case is untouched (test_647_an_ordinary_batch_still_uses_the_disk_rule stays green byte-for-byte:
    the historical corpus, whose completion events predate the stamps, must keep asserting done from
    disk). #622's full inversion inherits this test as a pin."""
    import contextlib
    from sqlalchemy import text
    from infrastructure.acquisition.common import db as gdb
    from infrastructure.acquisition.stage3_capture import headless as H3
    from infrastructure.acquisition.common import district_status as DS
    gdb.init_precious_schema()
    monkeypatch.setattr(DS.gdb, "session_scope", lambda: contextlib.nullcontext(gov_session))

    did = "ZZ670A"
    ddir = tmp_path / "ZZ670A_LateTimeout"
    (ddir / "captures").mkdir(parents=True)
    # a populated, complete-LOOKING manifest — the artifact that masked the failure
    (ddir / "captures.json").write_text('[{"hash": "h1", "url": "http://z/a", "ok": true}]')
    (ddir / "candidates.json").write_text('{"candidates": [{"url": "http://z/a"}]}')
    (ddir / "discovery.json").write_text(
        '{"district_id": "ZZ670A", "name": "Late", "state": "ZZ", "domain": "z.org"}')
    monkeypatch.setattr(H3, "RAW_DIR", tmp_path)
    monkeypatch.setattr(H3.C3, "find_districts", lambda root: [
        {"district_id": did, "name": "Late", "state": "ZZ", "domain": "z.org", "dir": ddir}])

    batch = {"batch_id": "batch_zz670", "batch_type": "first-run",
             "districts": [{"district_id": did, "name": "Late", "state": "ZZ", "domain": "z.org"}]}

    # seed exactly the observed state: a `failed` event (TimeoutExpired note) as the LATEST capture
    # event, with the populated captures.json on disk
    gov_session.execute(text(
        "INSERT INTO state_event (district_id, stage_name, event_type, batch_id, created_at, actor, note) "
        "VALUES (:d, 'capture', 'failed', :b, 'now', 'zz', "
        "'TimeoutExpired: Command ''node capture_discovery.mjs'' timed out after 840 seconds')"),
        {"d": did, "b": "batch_zz670"})
    gov_session.flush()

    rows = H3.status_for_batch(batch)
    d = rows["districts"][0]
    assert d["status"] == "timed_out"            # was "done" — the masked failure
    assert rows["rollup"]["failed"] == 1         # retriable: the Run control reactivates
    assert rows["rollup"]["resolved"] == 0       # a timed-out district is NOT resolved

    # and the veto LIFTS on a genuine later completion — latest event wins, in both directions
    gov_session.execute(text(
        "INSERT INTO state_event (district_id, stage_name, event_type, stage, batch_id, created_at, actor) "
        "VALUES (:d, 'capture', 'captured_all', 3, :b, 'now', 'zz')"),
        {"d": did, "b": "batch_zz670"})
    gov_session.flush()
    assert H3.status_for_batch(batch)["districts"][0]["status"] == "done"


def test_647_finish_district_stamps_the_batch_on_the_completion_event(monkeypatch, tmp_path):
    """The writer half. The dispatched/failed events always carried batch_id; the COMPLETION event is
    written inside finish_district, which never received the batch — so stage=3 events landed with
    batch_id NULL (119 of 147) and stage=4 with 0 of 128. That gap is what made "did THIS batch do
    this work" unanswerable from gov_db in the first place."""
    from infrastructure.acquisition.stage3_capture import capture_stage3 as C3
    ddir = tmp_path / "ZZ647C_Stamp"
    ddir.mkdir(parents=True)
    (ddir / "captures.json").write_text("[]")
    seen = {}
    monkeypatch.setattr(C3.DS, "record_stage", lambda *a, **k: seen.update(k))
    monkeypatch.setattr(C3.CI, "cache_capture", lambda *a, **k: None)
    district = {"district_id": "ZZ647C", "name": "Stamp", "state": "ZZ", "dir": ddir}

    C3.finish_district(district, {}, "batch_zz647c")
    assert seen["batch_id"] == "batch_zz647c" and seen["stage"] == 3
    seen.clear()
    C3.finish_district(district, {})            # the CLI path has no batch — unchanged
    assert seen["batch_id"] is None


# ------------------ #670: the completeness cross-check is LOUD, and the counts land in gov_db ------------------
class Test670CaptureSummary:
    """The detection half: Node prints CAPTURE_SUMMARY only after a successful manifest write; the
    runner raises on a missing line or a count that disagrees with the manifest as read now — a
    killed/truncated run becomes a `failed` state_event (surfaced by the veto), never an inference
    from artifact existence. The summary itself is stamped onto the stage-3 outcome event so
    completeness is a gov_db fact (epic #723)."""

    def _district(self, tmp_path, recs):
        d = tmp_path / "999_d999"
        d.mkdir(parents=True)
        (d / "captures.json").write_text(json.dumps(recs))
        return {"district_id": "999", "name": "D999", "state": "AK", "dir": d}

    def test_missing_summary_line_raises(self, tmp_path):
        district = self._district(tmp_path, [{"hash": "a", "ok": True}])

        def run(cmd, **kw):   # manifest written, but killed before the summary print
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with pytest.raises(RuntimeError, match="no CAPTURE_SUMMARY line"):
            H3._capture_one(district, _run=run)

    def test_count_mismatch_raises(self, tmp_path):
        district = self._district(tmp_path, [{"hash": "a", "ok": True}, {"hash": "b", "ok": True}])

        def run(cmd, **kw):   # summary says 1, manifest holds 2 -> truncated or concurrently rewritten
            line = "CAPTURE_SUMMARY " + json.dumps({"dir": "999_d999", "n_records": 1})
            return types.SimpleNamespace(returncode=0, stdout=line, stderr="")
        with pytest.raises(RuntimeError, match="summary/manifest mismatch"):
            H3._capture_one(district, _run=run)

    def test_multi_district_stdout_matches_on_dir(self, tmp_path):
        district = self._district(tmp_path, [{"hash": "a", "ok": True}])
        lines = ("CAPTURE_SUMMARY " + json.dumps({"dir": "888_other", "n_records": 5}) + "\n"
                 + "CAPTURE_SUMMARY " + json.dumps({"dir": "999_d999", "n_records": 1}))

        def run(cmd, **kw):
            return types.SimpleNamespace(returncode=0, stdout=lines, stderr="")
        assert H3._capture_one(district, _run=run)["n_records"] == 1

    def test_finish_district_stamps_the_summary_into_fingerprints(self, monkeypatch, tmp_path):
        """P4: the counts land on the completion event (fingerprints_json.capture_summary), so
        "was this capture complete" is answerable from state_event — no file read."""
        ddir = tmp_path / "999_d999"
        ddir.mkdir(parents=True)
        (ddir / "captures.json").write_text("[]")
        seen = {}
        monkeypatch.setattr(C3.DS, "record_stage", lambda *a, **k: seen.update(k))
        monkeypatch.setattr(C3.CI, "cache_capture", lambda *a, **k: None)
        district = {"district_id": "999", "name": "D999", "state": "AK", "dir": ddir}
        summary = {"dir": "999_d999", "intended": 3, "n_records": 3, "n_ok": 2, "n_failed": 1,
                   "n_not_attempted": 1, "deadline_hit": True}

        C3.finish_district(district, {}, "batch_x", summary=summary)
        assert seen["fingerprints"] == {"capture_summary": summary}
        seen.clear()
        C3.finish_district(district, {})            # CLI/reconcile path: no summary -> no stamp
        assert seen["fingerprints"] is None


class Test916BackstopTimeoutOverCompleteWork:
    """#916: the Python subprocess timeout is a BACKSTOP over a deadline Node owns
    (CAPTURE_DEADLINE_S). When it fires late — after Node has already written captures.json and
    printed its CAPTURE_SUMMARY — the work is COMPLETE, but `subprocess.run` raises
    `TimeoutExpired` from the call itself, so every one of `_capture_one`'s four validity checks
    (returncode, manifest existence, summary presence, count match) is skipped and the district is
    recorded `failed`. Live instance: ORANGE `1201440` in batch_00044 — 416 records, every one
    `ok=true`, recorded as a timeout.

    The cost is NOT a batch stall (that chain has zero measured instances). A false `failed`
    leaves the district `awaiting_capture` with `retriable == 0`, so `stage4.js:83` offers a note
    instead of a Run button and the only way forward is a Stage-3 RE-CAPTURE — the redo path,
    which seeds from the prior manifest (#174). A first-run district silently becomes a redo
    district, voiding its validation value.

    The fix runs the SAME four checks on the timeout path. A timeout is only forgiven when the
    artifact proves the work finished; a timeout over incomplete work still fails loudly, and the
    fact that the backstop fired is preserved on the summary (#792: never trade a failure for its
    invisibility).
    """

    def _district(self, tmp_path, recs):
        d = tmp_path / "999_d999"
        d.mkdir(parents=True)
        (d / "captures.json").write_text(json.dumps(recs))
        return {"district_id": "999", "name": "D999", "state": "AK", "dir": d}

    @staticmethod
    def _timeout_run(stdout, *, encode=True):
        """A fake `_run` that behaves like the real backstop: raises TimeoutExpired carrying the
        output produced before the kill. NOTE the type — `subprocess.run` populates
        `TimeoutExpired.stdout` as BYTES even under `text=True` (verified on CPython 3.13), and
        `stderr` is None on POSIX. Handing those to a str parser silently never matches, so the
        fake reproduces the real types rather than a convenient str."""
        import subprocess as _sp

        def run(cmd, **kw):
            raise _sp.TimeoutExpired(
                cmd, 1.0, output=(stdout.encode() if encode else stdout), stderr=None)
        return run

    def test_timeout_after_a_complete_manifest_is_accepted(self, tmp_path):
        """THE FALSIFIER — must fail before the fix."""
        recs = [{"hash": "a", "ok": True}, {"hash": "b", "ok": True}]
        district = self._district(tmp_path, recs)
        summary = H3._capture_one(district, _run=self._timeout_run(_summary_line("999_d999", recs)))
        assert summary["n_records"] == 2

    def test_the_backstop_fact_survives_on_the_summary(self, tmp_path):
        """#792: accepting the work must not erase that the backstop fired — the flag rides the
        summary onto the completion event (fingerprints_json.capture_summary), so a run that only
        just made it is still auditable as such."""
        recs = [{"hash": "a", "ok": True}]
        district = self._district(tmp_path, recs)
        summary = H3._capture_one(district, _run=self._timeout_run(_summary_line("999_d999", recs)))
        assert summary.get("backstop_timeout") is True

    def test_a_normal_run_is_not_marked_with_the_backstop_flag(self, tmp_path):
        recs = [{"hash": "a", "ok": True}]
        district = self._district(tmp_path, recs)

        def run(cmd, **kw):
            return types.SimpleNamespace(
                returncode=0, stdout=_summary_line("999_d999", recs), stderr="")
        assert "backstop_timeout" not in H3._capture_one(district, _run=run)

    def test_timeout_with_a_count_mismatch_still_raises_and_classifies_as_timeout(self, tmp_path):
        """Killed mid-write: the manifest holds 2, the summary printed 1. Forgiving the timeout
        must not forgive a truncated artifact — and (#925) the failure must still CLASSIFY as a
        timeout: the pre-#924 behavior (TimeoutExpired escaping uncaught) rendered `timed_out`,
        and #924's first draft regressed this branch to a plain RuntimeError -> `failed`."""
        district = self._district(tmp_path, [{"hash": "a", "ok": True}, {"hash": "b", "ok": True}])
        line = "CAPTURE_SUMMARY " + json.dumps({"dir": "999_d999", "n_records": 1})
        with pytest.raises(H3.CaptureTimeout, match="summary/manifest mismatch") as ei:
            H3._capture_one(district, _run=self._timeout_run(line))
        assert H3.is_timeout_note(f"{type(ei.value).__name__}: {ei.value}")

    def test_timeout_with_no_summary_line_still_raises_and_classifies_as_timeout(self, tmp_path):
        """The RETRY-PARTIAL shape (#925): run_retry_partial only selects districts whose
        captures.json already exists, so on that path a genuine hang ALWAYS lands here — the
        manifest on disk is the prior run's seed, not this run's output. Must classify `timed_out`,
        and the message must not claim this run wrote the manifest."""
        district = self._district(tmp_path, [{"hash": "a", "ok": True}])
        with pytest.raises(H3.CaptureTimeout, match="no CAPTURE_SUMMARY on stdout") as ei:
            H3._capture_one(district, _run=self._timeout_run(""))
        assert H3.is_timeout_note(f"{type(ei.value).__name__}: {ei.value}")
        assert "prior run's seed" in str(ei.value)   # the message owns the retry-partial ambiguity

    def test_nontimeout_failures_still_raise_plain_runtimeerror(self, tmp_path):
        """#925's complement: the classification widening must not leak the other way — a normal
        run's summary-absent / count-mismatch failures stay `failed`, never `timed_out`."""
        district = self._district(tmp_path, [{"hash": "a", "ok": True}])

        def run_no_summary(cmd, **kw):
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with pytest.raises(RuntimeError, match="no CAPTURE_SUMMARY line") as ei:
            H3._capture_one(district, _run=run_no_summary)
        assert not isinstance(ei.value, H3.CaptureTimeout)
        assert not H3.is_timeout_note(f"{type(ei.value).__name__}: {ei.value}")

    def test_timeout_with_no_manifest_still_raises(self, tmp_path):
        """A real timeout over unfinished work — the case the backstop exists for."""
        d = tmp_path / "999_d999"
        d.mkdir(parents=True)
        district = {"district_id": "999", "name": "D999", "state": "AK", "dir": d}
        with pytest.raises(RuntimeError, match="timed out"):
            H3._capture_one(district, _run=self._timeout_run(""))

    def test_str_stdout_on_the_timeout_path_is_also_handled(self, tmp_path):
        """Defensive: `TimeoutExpired.stdout` is bytes on CPython today, but the attribute is
        documented loosely and Windows populates it by a different path. Both types must parse."""
        recs = [{"hash": "a", "ok": True}]
        district = self._district(tmp_path, recs)
        summary = H3._capture_one(
            district, _run=self._timeout_run(_summary_line("999_d999", recs), encode=False))
        assert summary["n_records"] == 1


class Test916TimeoutNoteClassification:
    """The coupling #916's fix nearly broke. `status_for_batch` renders `timed_out` by matching the
    failure note's exception NAME, and the note is built as f"{type(e).__name__}: …". Changing which
    exception escapes `_capture_one` therefore silently reclassifies genuine timeouts as plain
    `failed` — caught only because the predicate was re-read after the fix, not because a test
    failed. It now has ONE home (REQ-182) and both names are pinned: `TimeoutExpired` for the events
    already in gov_db, `CaptureTimeout` for everything written since."""

    def test_both_generations_of_timeout_note_classify_as_timeout(self):
        assert H3.is_timeout_note("TimeoutExpired: Command '[...]' timed out after 840 seconds")
        assert H3.is_timeout_note("CaptureTimeout: node capture timed out after 840s and wrote "
                                  "no captures.json")

    def test_other_failures_are_not_timeouts(self):
        assert not H3.is_timeout_note("RuntimeError: node capture exit 1: boom")
        assert not H3.is_timeout_note("RuntimeError: node capture wrote captures.json but printed "
                                      "no CAPTURE_SUMMARY line")
        assert not H3.is_timeout_note("")
        assert not H3.is_timeout_note(None)

    def test_an_unredeemed_timeout_raises_the_name_the_predicate_expects(self, tmp_path):
        """End-to-end on the coupling: the exception a real timeout-over-unfinished-work raises must
        produce a note the classifier still recognizes. Asserting the two halves separately would
        let them drift apart — which is exactly what happened."""
        import subprocess as _sp
        d = tmp_path / "999_d999"
        d.mkdir(parents=True)
        district = {"district_id": "999", "name": "D999", "state": "AK", "dir": d}

        def run(cmd, **kw):
            raise _sp.TimeoutExpired(cmd, 1.0, output=b"", stderr=None)
        with pytest.raises(Exception) as ei:
            H3._capture_one(district, _run=run)
        note = f"{type(ei.value).__name__}: {str(ei.value)[:200]}"
        assert H3.is_timeout_note(note), f"note would render `failed`, not `timed_out`: {note}"
