"""gate@8 console API — HTTP wiring, DB-free (fake session_scope + fake connection). The heavy logic
(closing-argument assembly, approval record) is unit-tested in test_closing_argument / test_stage8_approval,
and exercised end-to-end by the Playwright self-verify against the live DB."""
import contextlib
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from infrastructure.acquisition.process_governance import server as SRV
from tests.test_stage7_api import _Con, _Result, _use   # reuse the fake session harness

client = TestClient(SRV.app)


def test_aggregate_districts_queue_shape(monkeypatch):
    _use(monkeypatch, _Con([_Result(rows=[
        {"district_id": "D1", "name": "One", "state": "AL", "n_accepted": 6,
         "n_unresolved": 1, "disposition": None}])]))
    r = client.get("/api/aggregate/districts")
    assert r.status_code == 200
    row = r.json()[0]
    assert row["district_id"] == "D1" and row["n_accepted"] == 6 and row["disposition"] is None


def test_withheld_endpoint_reports_what_the_queue_holds_back(monkeypatch):
    """#660: a benchmark-provenance district never reaches the queue, so nothing in the console said
    it existed — and REQ-169's escape hatch (strike the stale rep at gate@8, band_exclusion) is only
    usable by a human who can open the district. Same row shape as the queue, plus a reason."""
    _use(monkeypatch, _Con([_Result(rows=[
        {"district_id": "D9", "name": "Benchy", "state": "AL", "n_accepted": 4,
         "n_unresolved": 0, "disposition": None}])]))
    r = client.get("/api/aggregate/withheld")
    assert r.status_code == 200
    row = r.json()[0]
    assert row["district_id"] == "D9" and row["reason"] == "benchmark provenance"
    assert row["n_accepted"] == 4                       # renderable by the same districtRow()


def test_the_queue_and_the_withheld_list_are_exact_complements():
    """They must partition the same population, or "withheld: N" is a number an operator cannot
    trust. Asserted on the SQL: identical FROM/WHERE, differing only in the negation of the shared
    provenance predicate — so a future edit to one that is not mirrored is visible here."""
    import inspect
    q = inspect.getsource(SRV.aggregate_districts)
    w = inspect.getsource(SRV.aggregate_withheld)
    assert "AND NOT {IS_BENCHMARK_PROVENANCE_SQL" in q
    assert "AND {IS_BENCHMARK_PROVENANCE_SQL" in w and "AND NOT {IS_BENCHMARK_PROVENANCE_SQL" not in w
    for clause in ("run_kind='production'", "COALESCE(cf.n_accepted, 0) > 0",
                   "EX.RQ.OPEN_STATUSES_SQL"):
        assert clause in q and clause in w, f"the two endpoints disagree on: {clause}"


def test_the_withheld_district_is_still_openable():
    """Deliberately NOT a second wall: the detail endpoint has no provenance guard, which is what
    makes the withheld list a ROUTE to the escape hatch rather than a second dead end."""
    import inspect
    detail = inspect.getsource(SRV.aggregate_district_detail)
    assert "IS_BENCHMARK_PROVENANCE_SQL" not in detail and "is_benchmark_provenance" not in detail


def test_decision_rejects_bad_disposition():
    # validation happens BEFORE any DB access — no session needed
    r = client.post("/api/aggregate/decision/D1", json={"disposition": "maybe"})
    assert r.status_code == 400


def test_decision_requires_expected_fingerprint():
    # PR #252 review: the verdict must reference the picture the reviewer actually read
    r = client.post("/api/aggregate/decision/D1", json={"disposition": "approved"})
    assert r.status_code == 400
    assert "expected_fingerprint" in r.json()["detail"]


def test_decision_409_when_facts_moved_after_review(monkeypatch):
    # PR #252 review (TOCTOU): a Stage-7 run landing between the reviewer's GET and their click must
    # refuse the verdict — the decision may only freeze the picture the human actually saw.
    _use(monkeypatch, _Con([]))
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400, "sampling": {"coverage": 1.0},
                                                        "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    live_fp = SRV.CA8.fingerprint(ca)
    r = client.post("/api/aggregate/decision/D1",
                    json={"disposition": "approved", "expected_fingerprint": "stale" + live_fp})
    assert r.status_code == 409
    assert "changed after you loaded" in r.json()["detail"]


def test_equal_duration_hand_add_shift_stales_approval_and_review_token(monkeypatch):
    _use(monkeypatch, _Con([]))
    school = {"school": "oak", "gross": 360, "start_time": "08:00", "end_time": "14:00",
              "human_added": {"source_url": "https://example.invalid/a", "reason": "Published schedule"}}
    ca = {"district_id": "D1", "bands": {"high": {"gross_minutes": 360, "schools": [school]}}}
    approved = {"disposition": "approved", "receipt_json": json.dumps(ca),
                "facts_fingerprint": SRV.CA8.fingerprint(ca)}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV.APV8, "latest_decision", lambda con, did, with_receipt: approved.copy())
    monkeypatch.setattr(SRV, "_gate8_decision_extras", lambda *args: (None, None, None))
    before = client.get("/api/aggregate/district/D1").json()
    assert before["decision"]["is_approved"]

    school.update(start_time="08:30", end_time="14:30")
    after = client.get("/api/aggregate/district/D1").json()
    assert after["fingerprint"] != before["fingerprint"]
    assert after["decision"]["is_stale"] and not after["decision"]["is_approved"]
    r = client.post("/api/aggregate/decision/D1",
                    json={"disposition": "approved", "expected_fingerprint": before["fingerprint"]})
    assert r.status_code == 409


def test_override_requires_fact_id_and_reason():
    r1 = client.post("/api/aggregate/override", json={"fact_id": 7})          # no reason
    r2 = client.post("/api/aggregate/override", json={"reason": "fix it"})    # no fact_id
    assert r1.status_code == 400 and r2.status_code == 400


def test_override_fact_id_zero_is_not_missing(monkeypatch):
    # PR #252 review (falsy-zero): a present-but-falsy id must reach the lookup and 404 honestly,
    # never be misreported as a missing field.
    _use(monkeypatch, _Con([_Result(rows=[])]))   # SELECT finds no such fact
    r = client.post("/api/aggregate/override", json={"fact_id": 0, "reason": "fix it"})
    assert r.status_code == 404


def test_override_rejects_unparseable_time(monkeypatch):
    # 15c67c4 review: a "3pm" typo used to be stored verbatim and silently fail downstream — now the
    # endpoint validates the EFFECTIVE pair via the canonical gross_from_times and 400s immediately.
    _use(monkeypatch, _Con([_Result(rows=[{"start_time": "08:00", "end_time": "15:20"}])]))
    r = client.post("/api/aggregate/override",
                    json={"fact_id": 7, "end_time": "3pm", "reason": "recency"})
    assert r.status_code == 400 and "unparseable" in r.json()["detail"]


def test_override_rejects_implausible_gross(monkeypatch):
    # 15c67c4 review: the REQ-055 PLAUSIBLE gate applies to the human path too — a typo'd pair
    # yielding gross=125 is rejected at the door, not published as a modal determination.
    _use(monkeypatch, _Con([_Result(rows=[{"start_time": "08:00", "end_time": "15:20"}])]))
    r = client.post("/api/aggregate/override",
                    json={"fact_id": 7, "end_time": "10:05", "reason": "typo'd, meant 18:05"})
    assert r.status_code == 400 and "implausible" in r.json()["detail"]


def test_override_accepts_seconds_but_not_meridiem(monkeypatch):
    for value, expected in [("8:00:59", 200), ("8:00 AM", 400), ("8:00:60", 400), ("", 400), (0, 400)]:
        _use(monkeypatch, _Con([_Result(rows=[{"start_time": "08:00", "end_time": "15:00"}]),
                                _Result(rowcount=1)]))
        r = client.post("/api/aggregate/override",
                        json={"fact_id": 7, "start_time": value, "reason": "verified"})
        assert r.status_code == expected


def test_override_accepts_valid_single_endpoint(monkeypatch):
    # one endpoint overridden, the council's other endpoint completes the pair: 08:00-15:25 = 445, ok
    _use(monkeypatch, _Con([_Result(rows=[{"start_time": "08:00", "end_time": "15:20"}]),
                            _Result(rowcount=1)]))
    r = client.post("/api/aggregate/override",
                    json={"fact_id": 7, "end_time": "15:25", "reason": "2025-26 schedule"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_override_404_when_fact_missing(monkeypatch):
    _use(monkeypatch, _Con([_Result(rowcount=0)]))   # UPDATE affects 0 rows
    r = client.post("/api/aggregate/override",
                    json={"fact_id": 999, "reason": "wrong bell", "start_time": "08:00"})
    assert r.status_code == 404


# ---------------------------------------------------------------- #257 exclude-from-band
def test_exclude_requires_fields_and_valid_band():
    r1 = client.post("/api/aggregate/exclude", json={"district_id": "D1", "band": "elementary",
                                                     "school": "Kinston"})            # no reason
    r2 = client.post("/api/aggregate/exclude", json={"district_id": "D1", "band": "college",
                                                     "school": "Kinston", "reason": "x"})  # bad band
    r3 = client.post("/api/aggregate/exclude", json={"band": "elementary",
                                                     "school": "Kinston", "reason": "x"})   # no district
    assert r1.status_code == 400 and r2.status_code == 400 and r3.status_code == 400


def test_exclude_upserts_and_backs_up(monkeypatch):
    # DELETE (replace-on-re-exclude) -> INSERT -> backup SELECT (quarantined under pytest) -> commit
    con = _Con([_Result(), _Result(), _Result(rows=[])])
    _use(monkeypatch, con)
    r = client.post("/api/aggregate/exclude",
                    json={"district_id": "0100810", "band": "elementary",
                          "school": "Kinston School", "reason": "presents as a high school (2025-26)"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["norm_school"]        # normalized key computed server-side


def test_exclude_rejects_name_that_normalizes_to_nothing():
    r = client.post("/api/aggregate/exclude",
                    json={"district_id": "D1", "band": "elementary",
                          "school": "Schools", "reason": "x"})   # pure stopword name (#245 class)
    assert r.status_code == 400


def test_restore_404s_when_no_exclusion(monkeypatch):
    _use(monkeypatch, _Con([_Result(rowcount=0)]))
    r = client.post("/api/aggregate/exclude/restore",
                    json={"district_id": "D1", "band": "elementary", "school": "Kinston"})
    assert r.status_code == 404


def test_restore_deletes_and_backs_up(monkeypatch):
    _use(monkeypatch, _Con([_Result(rowcount=1), _Result(rows=[])]))
    r = client.post("/api/aggregate/exclude/restore",
                    json={"district_id": "D1", "band": "elementary", "school": "Kinston"})
    assert r.status_code == 200 and r.json()["ok"]


def test_stage8_console_renders_supersession():
    import subprocess
    from pathlib import Path

    # Expose the private renderers only inside the test VM.
    script = r"""
    const assert = require("node:assert/strict");
    const js = require("node:fs").readFileSync("stage8.js", "utf8");
    const window = {LCT: {esc: String}};
    require("node:vm").runInNewContext(js.replace(/\}\s*\)\s*\(\s*\);?\s*$/,
        "Object.assign(window, {renderSchool, renderNegativeSpace, renderRereviewDelta});})();"), {window});
    const fact = {school: "All Elementary", band: "elementary", superseded_by: "All Elementary Schools"};
    const row = window.renderSchool({school: fact.school, excluded: fact, combined_scope: fact}, fact.band);
    assert.match(row, /Superseded by human-added All Elementary Schools/);
    assert.doesNotMatch(row, /restore-exclusion|data-feat="combined-scope"/);
    assert.match(window.renderSchool({excluded: {reason: "duplicate"}}, fact.band), /restore-exclusion/);
    const flags = window.renderNegativeSpace({combined_scope_facts: [fact]}, []);
    assert.match(flags, /superseded by human-added All Elementary Schools/);
    assert.doesNotMatch(flags, /already excluded/);
    const band = {moved: true, approved_gross: 360, live_gross: 360, n_approved_schools: 1,
                  n_live_schools: 1, schools_added: [], schools_removed: [], supersession_changed: true};
    const decision = {decided: true, disposition: "approved", is_stale: true};
    assert.match(window.renderRereviewDelta(decision, {bands: {elementary: band}}),
                 /superseded council evidence changed/);
    """
    subprocess.run(["node", "-e", script], cwd=Path(SRV.__file__).parent / "static", check=True)


def test_stage8_console_carries_the_exclusion_ui_markers():
    """UI-visibility regression (the console-features rule): the #257 exclude-from-band affordances
    must not silently disappear from the gate@8 console. Source-presence check on the data-feat
    markers + the struck-through render class. The negative-space flag lists render through the
    shared pushFlag helper (PR #500 review round), so THOSE feats appear in source as pushFlag's
    first argument ('band-exclusions', ...) rather than an inline data-feat attribute — the grep
    asserts the call-site literal, which disappearing still means the feature disappeared."""
    from pathlib import Path
    js = (Path(SRV.__file__).parent / "static" / "stage8.js").read_text()
    for marker in ('data-feat="exclude"', 'data-feat="restore-exclusion"',
                   'data-feat="superseded-by-human"',
                   'data-feat="excluded-reason"', 'data-feat="excluded-row"',
                   "/api/aggregate/exclude",
                   'data-feat="human-add"', 'data-feat="human-added"',
                   'data-feat="human-add-remove"', 'data-feat="recover-band"',
                   'data-feat="recoverable-band"', "/api/aggregate/human-add",
                   "/api/aggregate/recover-band",
                   # #253: the per-row combined-scope flag + denominator provenance/criteria
                   'data-feat="combined-scope"',
                   'data-feat="denominator-provenance"', 'data-feat="denominator-criteria"',
                   # #254: the per-school year chip
                   'data-feat="school-year"',
                   # the pushFlag-rendered negative-space lists (call-site feat literals)
                   'pushFlag("band-exclusions"', 'pushFlag("name-level-mismatch"',
                   'pushFlag("invalid-clocks"', 'Re-enter</button>',
                   'humanAdd(did, btn.dataset.band, btn.dataset.school)',
                   'pushFlag("combined-scope-facts"', 'pushFlag("level-override"',
                   'pushFlag("stale-roster-band"',
                   'pushFlag("superseded-facts"', 'pushFlag("year-conflicts"',
                   # #499 (REQ-144): the slot spine — the strip, its states, and the drift flags
                   'data-feat="slot-view"', 'data-feat="slot-stats"', 'data-feat="slot-filled"',
                   'data-feat="slot-unfilled"', 'data-feat="slot-ambiguous"',
                   'data-feat="slot-extra"', 'data-feat="slot-unheard"',
                   'pushFlag("slot-drift-added"', 'pushFlag("slot-drift-removed"',
                   'pushFlag("slot-drift-band-moved"',
                   # #499 REQ-145: the slot-disposition affordances + intent hint + orphan flag
                   'data-feat="slot-assign"', 'data-feat="slot-reject"',
                   'data-feat="slot-extra-confirm"', 'data-feat="slot-intent-hint"',
                   'data-feat="slot-disposition-remove"',
                   "/api/aggregate/slot-assign",
                   'pushFlag("slot-orphaned-disposition"',
                   # review round 2: per-KIND orphan copy + the displaced/duplicate extras — the
                   # old grep only pinned the pushFlag call-site, so a kind falling into the
                   # wrong message branch was invisible to the suite
                   "assign_shadowed:", "assign_fact_absent:", "still_in_district_roster",
                   'data-feat="slot-extra-displaced"', 'data-feat="slot-extra-duplicate"',
                   # #499 REQ-146: band-grain fact + projection + the conflict ladder
                   'data-feat="band-fact"', 'data-feat="slot-projected"',
                   'data-feat="conflict-rung"', 'pushFlag("slot-conflict"',
                   # #499 REQ-149: the satisfied badge
                   'data-feat="band-satisfied"'):
        assert marker in js, f"stage8.js lost the marker {marker!r}"
    css = (Path(SRV.__file__).parent / "static" / "app.css").read_text()
    assert "line-through" in css and ".s8-excluded" in css


# ---------------------------------------------------------------- #474 human-add
def test_human_add_requires_citation_and_both_times():
    base = {"district_id": "D1", "band": "elementary", "school": "Battle Hill",
            "start_time": "08:45", "end_time": "15:10", "reason": "council can't read the table"}
    r1 = client.post("/api/aggregate/human-add", json=base)                          # no source_url
    r2 = client.post("/api/aggregate/human-add", json={**base, "source_url": "https://tusd.org/x",
                                                       "end_time": ""})              # one time only
    assert r1.status_code == 400 and "source" in r1.json()["detail"].lower()
    assert r2.status_code == 400


def test_human_add_enforces_the_plausibility_gate():
    r = client.post("/api/aggregate/human-add", json={
        "district_id": "D1", "band": "elementary", "school": "Battle Hill",
        "start_time": "08:45", "end_time": "10:00",                     # gross 75 — implausible
        "source_url": "https://tusd.org/x", "reason": "r"})
    assert r.status_code == 400 and "implausible" in r.json()["detail"]


def test_human_add_refused_when_school_is_excluded(monkeypatch):
    # #257 and #474 must never fight silently: an excluded (band, school) refuses a hand-add
    _use(monkeypatch, _Con([_Result(rows=[{"school": "Kinston", "reason": "reconfigured"}])]))
    r = client.post("/api/aggregate/human-add", json={
        "district_id": "D1", "band": "elementary", "school": "Kinston",
        "start_time": "08:45", "end_time": "15:10",
        "source_url": "https://x.org/doc", "reason": "r"})
    assert r.status_code == 409 and "excluded" in r.json()["detail"]


def test_human_add_upserts_and_backs_up(monkeypatch):
    # No exclusion, accepted fact or existing hand-add.
    _use(monkeypatch, _Con([_Result(rows=[]), _Result(rows=[]), _Result(), _Result(),
                            _Result(rows=[])]))
    r = client.post("/api/aggregate/human-add", json={
        "district_id": "3416500", "band": "elementary", "school": "Battle Hill",
        "start_time": "08:45", "end_time": "15:10",
        "source_url": "https://tusd.org/hub.pdf", "reason": "re-extraction failed; table is an image"})
    assert r.status_code == 200 and r.json()["gross"] == 385


def test_human_add_refused_when_school_already_has_an_accepted_fact(monkeypatch):
    # Review round 2: a hand-add duplicating a still-accepted council fact would double-vote the
    # mode and silently duplicate in the projection — corrections go through the override.
    _use(monkeypatch, _Con([_Result(rows=[]),                              # no exclusion
                            _Result(rows=[{"school": "Battle Hill El Sch"}])]))  # accepted fact
    r = client.post("/api/aggregate/human-add", json={
        "district_id": "3416500", "band": "elementary", "school": "Battle Hill",
        "start_time": "08:45", "end_time": "15:10",
        "source_url": "https://tusd.org/hub.pdf", "reason": "r"})
    assert r.status_code == 409 and "override" in r.json()["detail"]


@pytest.mark.govdb
@pytest.mark.parametrize("existing", ["council", "exclusion", "hand-add"])
def test_human_add_alias(monkeypatch, gov_session, existing):
    name = "John F Kennedy Elementary School"
    roster = {"elementary": {"slot_recs": [{"name": name, "school_id": "001"}]}}
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: roster)
    _use(monkeypatch, gov_session)
    monkeypatch.setattr(gov_session, "commit", lambda: None)
    monkeypatch.setattr(SRV, "_backup_human_added", lambda con: None)
    gov_session.execute(text("""
        CREATE TEMP TABLE extraction (extraction_id int, run_kind text);
        CREATE TEMP TABLE school_fact (district_id text, band text, school text, status text, extraction_id int);
        CREATE TEMP TABLE band_exclusion (district_id text, band text, school text, norm_school text, reason text);
        CREATE TEMP TABLE human_added_fact (district_id text, band text, school text, norm_school text,
            start_time text, end_time text, source_url text, reason text, actor text, created_at text)
    """))
    payload = {"district_id": "D", "band": "elementary", "school": name, "start_time": "08:00",
               "end_time": "14:00", "source_url": "artifact-1", "reason": "schedule"}
    if existing == "council":
        gov_session.execute(text("INSERT INTO extraction VALUES (1, 'production')"))
        gov_session.execute(text("INSERT INTO school_fact VALUES ('D','elementary','Kennedy','accepted',1)"))
    elif existing == "exclusion":
        gov_session.execute(text("INSERT INTO band_exclusion VALUES ('D','elementary','Kennedy','kennedy','closed')"))
    else:
        assert client.post("/api/aggregate/human-add", json=dict(payload, school="Kennedy")).status_code == 200
    response = client.post("/api/aggregate/human-add", json=payload)
    assert response.status_code == (200 if existing == "hand-add" else 409)
    schools = gov_session.execute(text("SELECT school FROM human_added_fact")).scalars().all()
    assert schools == ([name] if existing == "hand-add" else [])


def test_human_add_remove_404s_when_absent(monkeypatch):
    _use(monkeypatch, _Con([_Result(rowcount=0)]))
    r = client.post("/api/aggregate/human-add/remove",
                    json={"district_id": "D1", "band": "elementary", "school": "Battle Hill"})
    assert r.status_code == 404


# ---------------------------------------------------------------- #473 recover-band
def test_recover_band_validates_fields():
    r = client.post("/api/aggregate/recover-band", json={"district_id": "D1", "band": "elementary"})
    assert r.status_code == 400


def test_recover_band_maps_executor_refusal(monkeypatch):
    monkeypatch.setattr(SRV.EX, "recover_band_dispatch",
                        lambda *a, **k: {"ok": False, "reason": "record X not found"})
    r = client.post("/api/aggregate/recover-band", json={
        "district_id": "D1", "band": "elementary", "rec_key": "D1:hub", "file": "camelot_hybrid.txt"})
    assert r.status_code == 400 and "not found" in r.json()["detail"]


def test_recover_band_depth_guard_is_409(monkeypatch):
    monkeypatch.setattr(SRV.EX, "recover_band_dispatch",
                        lambda *a, **k: {"ok": False, "blocked": True, "reason": "depth guard"})
    r = client.post("/api/aggregate/recover-band", json={
        "district_id": "D1", "band": "elementary", "rec_key": "D1:hub", "file": "camelot_hybrid.txt"})
    assert r.status_code == 409


def test_recover_band_success_passthrough(monkeypatch):
    monkeypatch.setattr(SRV.EX, "recover_band_dispatch",
                        lambda *a, **k: {"ok": True, "handoff_hash": "abc123", "request_id": 9,
                                         "file": "camelot_hybrid.txt", "next": "run at gate@7"})
    r = client.post("/api/aggregate/recover-band", json={
        "district_id": "3416500", "band": "elementary", "rec_key": "3416500:hub",
        "file": "camelot_hybrid.txt"})
    assert r.status_code == 200 and r.json()["handoff_hash"] == "abc123"


# ---------------------------------------------------------------- #499 REQ-145 slot dispositions
def test_slot_assign_validation():
    r1 = client.post("/api/aggregate/slot-assign", json={"district_id": "D1", "band": "elementary",
                                                         "school": "Oak", "disposition": "assign",
                                                         "reason": "x"})   # assign needs a slot id
    r2 = client.post("/api/aggregate/slot-assign", json={"district_id": "D1", "band": "elementary",
                                                         "school": "Oak", "roster_school_id": "001",
                                                         "disposition": "confirm_extra",
                                                         "reason": "x"})   # confirm_extra takes none
    r3 = client.post("/api/aggregate/slot-assign", json={"district_id": "D1", "band": "elementary",
                                                         "school": "Oak", "roster_school_id": "001",
                                                         "disposition": "maybe", "reason": "x"})
    r4 = client.post("/api/aggregate/slot-assign", json={"district_id": "D1", "band": "elementary",
                                                         "school": "Oak", "roster_school_id": "001",
                                                         "disposition": "assign"})   # no reason
    r5 = client.post("/api/aggregate/slot-assign", json={"district_id": "D1", "band": "elementary",
                                                         "school": "Schools",
                                                         "disposition": "confirm_extra",
                                                         "reason": "x"})   # degenerate name (#245)
    assert [r.status_code for r in (r1, r2, r3, r4, r5)] == [400, 400, 400, 400, 400]


def test_slot_assign_upserts_and_backs_up(monkeypatch):
    # SELECT (find replaceable rows through the CURRENT normalizer, #783) -> INSERT -> backup
    # SELECT (quarantined under pytest) -> commit. CCD-absent (roster None) skips the live-slot
    # check — best-effort, never blocks.
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: None)
    _use(monkeypatch, _Con([_Result(rows=[]), _Result(), _Result(rows=[])]))
    r = client.post("/api/aggregate/slot-assign",
                    json={"district_id": "0100810", "band": "elementary", "school": "Washington",
                          "roster_school_id": "010081000001", "disposition": "assign",
                          "reason": "district site lists it as the elementary campus"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["norm_school_fact"] == "washington" and body["disposition"] == "assign"


def test_slot_assign_rejects_a_slot_id_not_in_the_live_roster(monkeypatch):
    # Epic-#499 review round: a mistyped/stale slot_id must 400 at write time — inserted, it
    # would surface only later as an orphan, byte-identical to legitimate roster drift.
    rosters = {"elementary": {"slot_recs": [
        {"school_id": "010081000001", "name": "Washington Elementary School", "is_charter": "No",
         "gslo": "KG", "gshi": "05", "level": "Elementary", "effective_band": "elementary",
         "source": "level_clean"}]}, "_year": "2024_25"}
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: rosters)
    _use(monkeypatch, _Con([_Result(rows=[]), _Result(), _Result(rows=[])]))
    bad = client.post("/api/aggregate/slot-assign",
                      json={"district_id": "0100810", "band": "elementary", "school": "Washington",
                            "roster_school_id": "999NOTASLOT", "disposition": "assign",
                            "reason": "x"})
    assert bad.status_code == 400 and "not a live" in bad.json()["detail"]
    good = client.post("/api/aggregate/slot-assign",
                       json={"district_id": "0100810", "band": "elementary", "school": "Washington",
                             "roster_school_id": "010081000001", "disposition": "assign",
                             "reason": "x"})
    assert good.status_code == 200


def test_slot_assign_remove_404s_when_absent(monkeypatch):
    _use(monkeypatch, _Con([_Result(rows=[])]))   # SELECT finds no candidate rows -> 404
    r = client.post("/api/aggregate/slot-assign/remove",
                    json={"district_id": "D1", "band": "elementary", "school": "Washington",
                          "roster_school_id": "001"})
    assert r.status_code == 404


def test_slot_assign_remove_deletes_and_backs_up(monkeypatch):
    _use(monkeypatch, _Con([
        _Result(rows=[{"assignment_id": 7, "norm_school_fact": "washington"}]),   # SELECT
        _Result(rowcount=1),                                                       # DELETE by id
        _Result(rows=[])]))                                                        # backup
    r = client.post("/api/aggregate/slot-assign/remove",
                    json={"district_id": "D1", "band": "elementary", "school": "Washington",
                          "roster_school_id": "001"})
    assert r.status_code == 200 and r.json()["ok"]


def test_783_stale_raw_key_still_replaced_and_removable(monkeypatch):
    """#783 (review round): a row persisted under an OLDER normalizer ('lewis and clark') must
    still be found by the current key ('lewis clark') — the upsert replaces it instead of
    minting a duplicate, and the remove succeeds instead of 404ing."""
    monkeypatch.setattr(SRV.SS_SAMPLING, "band_rosters_for_district", lambda d: None)
    stale = {"assignment_id": 3, "norm_school_fact": "lewis and clark"}
    con = _Con([_Result(rows=[stale]),      # SELECT: the stale row, matched via re-norm
                _Result(rowcount=1),         # DELETE by assignment_id
                _Result(),                   # INSERT
                _Result(rows=[])])           # backup
    _use(monkeypatch, con)
    r = client.post("/api/aggregate/slot-assign",
                    json={"district_id": "D1", "band": "elementary", "school": "Lewis Clark",
                          "roster_school_id": "001", "disposition": "assign", "reason": "x"})
    assert r.status_code == 200 and r.json()["norm_school_fact"] == "lewis clark"
    _use(monkeypatch, _Con([_Result(rows=[stale]), _Result(rowcount=1), _Result(rows=[])]))
    r = client.post("/api/aggregate/slot-assign/remove",
                    json={"district_id": "D1", "band": "elementary", "school": "Lewis Clark",
                          "roster_school_id": "001"})
    assert r.status_code == 200 and r.json()["ok"]


# ===================== #682: the approve → Stage-9 write arrow =====================
# The gap this closes: the gate model documents "gate@8 (Aggregate — Stage 9 then auto-writes)", but
# the decide endpoint recorded the approval and returned. Worcester 2513230 was approved 2026-07-28
# and `district_grade_minutes` stayed EMPTY until someone remembered the CLI 25 minutes later.


class _Res9:
    """Stand-in for IncorporationResult (the endpoint reads only these fields)."""
    def __init__(self, status, reason=None, written=(), grades=0):
        self.status, self.reason, self.written, self.grades = status, reason, list(written), grades


def _approve(monkeypatch, *, result=None, raises=None, disposition="approved", plan=None,
             offline=False, mode="manual", **extra):
    """Drive the real decide endpoint through to the #682 wiring, DB-free."""
    monkeypatch.setattr(SRV.GM, "effective_gate_mode", lambda con, gate: mode)
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400,
          "sampling": {"coverage": 0.9}, "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    if offline:
        monkeypatch.setattr(SRV.INC9, "lct_session_scope", Mock(side_effect=SQLAlchemyError("offline")))
    else:
        monkeypatch.setattr(SRV.INC9, "approval_shadow_plan", lambda *_: plan, raising=False)

    def record(con, receipt, **kw):
        seen["approval"] = (receipt, kw)
        return 42
    monkeypatch.setattr(SRV.APV8, "record_decision", record)
    monkeypatch.setattr(SRV, "_backup_stage8_approvals", lambda con: 0)
    monkeypatch.setattr(SRV, "_gate8_refresh_twin_and_receipt", lambda *a, **k: None)
    monkeypatch.setattr(SRV.CAL, "record_calibration", lambda con, rec: None)
    seen = {"calls": [], "blocked": []}

    def _inc(did, **kw):
        seen["calls"].append((did, kw))
        if raises:
            raise raises
        return result or _Res9("incorporated", written=[{"grade_level": "elementary"}], grades=6)

    monkeypatch.setattr(SRV.INC9, "incorporate_district", _inc)
    monkeypatch.setattr(SRV.LEDGER9, "record_incorporation_blocked",
                        lambda con, did, **kw: seen["blocked"].append((did, kw)))
    # #1420: approval acquires the per-district xact lock before loading facts / reading district meta.
    _use(monkeypatch, _Con(([_Result()] if disposition == "approved" else []) + [_Result(rows=[{"name": "Test District", "state": "PA"}])]))
    r = client.post("/api/aggregate/decision/D1",
                    json={"disposition": disposition, "expected_fingerprint": SRV.CA8.fingerprint(ca),
                          "reviewed_bands": ["elementary"],
                          "reason": "thin" if disposition == "sent_back" else None, "actor": "ian", **extra})
    return r, seen


def test_only_reviewed_manual_override(monkeypatch):
    for opts in ({"mode": "auto"}, {"actor": "auto:gate8"}, {"reviewed_bands": []}):
        r, seen = _approve(monkeypatch, **opts)
        assert r.status_code == 409 and "approval" not in seen and not seen["calls"]
    r, seen = _approve(monkeypatch)
    assert r.json()["ok"] and seen["approval"][0]["override_bands"] == ["elementary"]


def test_approval_fires_the_stage9_write(monkeypatch):
    """MUST FAIL against pre-#682 code: the endpoint used to record the approval and return."""
    r, seen = _approve(monkeypatch)
    assert r.status_code == 200
    assert [d for d, _ in seen["calls"]] == ["D1"]
    assert seen["calls"][0][1]["actor"] == "ian"        # the gate actor, not a generic machine actor
    inc = r.json()["incorporation"]
    assert inc["status"] == "incorporated" and inc["bands"] == ["elementary"] and inc["grades"] == 6
    assert not seen["blocked"]                          # a successful write stamps nothing extra
    assert "confirmed_shadow" not in seen["approval"][0]


def test_offline_lct_refuses_approval(monkeypatch):
    r, seen = _approve(monkeypatch, offline=True)
    assert r.status_code == 503 and "retry" in r.json()["detail"]
    assert "approval" not in seen and not seen["calls"]


def test_shadow_confirmation_precedes_approval(monkeypatch):
    plan = {"rows": [{"id": 7, "year": "2023-24", "minutes": 410}]}
    r, seen = _approve(monkeypatch, plan=plan)
    assert r.json() == {"ok": False, "confirm_shadow": plan}
    assert "approval" not in seen and not seen["calls"]
    for confirmation, reason, status in [({}, "why", 409), (plan, "  ", 400), (plan, None, 400)]:
        r, seen = _approve(monkeypatch, plan=plan, confirmed_shadow=confirmation, reason=reason)
        assert r.status_code == status
        assert "approval" not in seen and not seen["calls"]
    r, seen = _approve(monkeypatch, plan=plan, confirmed_shadow=plan, reason="Schedule retired")
    assert r.json()["ok"] and seen["calls"]
    receipt, kw = seen["approval"]
    assert receipt["confirmed_shadow"] == plan
    assert receipt["override_bands"] == ["elementary"]
    assert kw["reason"] == "Schedule retired" and kw["actor"] == "ian"


def test_console_only_posts_confirmation_with_an_explanation():
    import shutil
    import subprocess
    from pathlib import Path

    if not shutil.which("node"):
        import pytest
        pytest.skip("node unavailable")
    js = (Path(SRV.__file__).parent / "static/stage8.js").read_text()
    decide = js[js.index("async function decide("):js.index("async function override(")]
    subprocess.run(["node", "-e", decide + """
        const assert = require("node:assert/strict");
        const plan = {rows: [{id: 7, year: "2023-24"}], bands: []};
        const currentActor = () => "reviewer", REVIEWED_FP = "fp", postJSON = x => x;
        const REVIEWED_BANDS = ["elementary", "middle"];
        const reportIncorporation = () => {}, loadDistricts = () => {}, openDistrict = () => {};
        const posts = [], api = async (_, body) => posts.push(body) === 1 ? {confirm_shadow: plan} : {};
        async function check(confirm, reason, count) {
            posts.length = 0;
            const answers = [true, confirm];
            const dialogs = [];
            global.window = {confirm: msg => { dialogs.push(msg); return answers.shift(); }, prompt: () => reason};
            await decide("D1", "approved");
            assert.match(dialogs[0], /elementary, middle/);
            assert.deepEqual(posts[0].reviewed_bands, REVIEWED_BANDS);
            assert.equal(posts.length, count);
            assert.equal(posts[0].confirmed_shadow, undefined);
            if (count === 2) {
                assert.deepEqual(posts[1].confirmed_shadow, plan);
                assert.equal(posts[1].reason, "Retired");
            }
        }
        (async () => {
            await check(false, "Retired", 1);
            await check(true, null, 1);
            await check(true, "  ", 1);
            await check(true, " Retired ", 2);
        })().catch(e => { console.error(e); process.exitCode = 1; });
    """], check=True)


def test_send_back_never_fires_the_write(monkeypatch):
    r, seen = _approve(monkeypatch, disposition="sent_back")
    assert r.status_code == 200 and seen["calls"] == []
    assert "incorporation" not in r.json()


def test_a_faulted_write_never_takes_the_approval_with_it(monkeypatch):
    """The approval is precious and ALREADY COMMITTED when the write runs — a fault is reported, never
    rolled back, and never turned into a 500 that would leave the operator thinking they must re-decide."""
    r, seen = _approve(monkeypatch, raises=RuntimeError("Stage 9 verify failed"))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["approval_id"] == 42     # the decision stands
    assert body["incorporation"]["status"] == "error"
    assert "Stage 9 verify failed" in body["incorporation"]["reason"]
    assert [d for d, _ in seen["blocked"]] == ["D1"]    # and the miss is on the record


def test_a_blocked_write_makes_approved_but_unwritten_queryable(monkeypatch):
    """A guard refusal (benchmark provenance is the common one) is not an error — but it MUST leave a
    trace, or the timeline ends at 'approved' with production holding nothing (the #682 silence)."""
    r, seen = _approve(monkeypatch,
                       result=_Res9("not_eligible", reason="benchmark provenance — walled off"))
    assert r.status_code == 200 and r.json()["incorporation"]["status"] == "not_eligible"
    assert len(seen["blocked"]) == 1
    did, kw = seen["blocked"][0]
    assert did == "D1" and kw["status"] == "not_eligible"
    assert "benchmark provenance" in kw["reason"]
    assert kw["approval_id"] == 42 and kw["actor"] == "ian"


def test_a_ledger_hiccup_is_reported_not_raised(monkeypatch):
    """The blocked-stamp is the observability layer, not a THIRD place to lose the approval: if the
    stamp itself fails, the caller still gets its answer (with the hiccup named), never an exception."""
    def _boom(con, did, **kw):
        raise RuntimeError("gov_db went away")
    monkeypatch.setattr(SRV.INC9, "incorporate_district",
                        lambda did, **kw: _Res9("no_bands", reason="receipt carried no bands"))
    monkeypatch.setattr(SRV.LEDGER9, "record_incorporation_blocked", _boom)
    _use(monkeypatch, _Con([]))
    out = SRV._incorporate_after_approval("D1", actor="ian", approval_id=1, fingerprint="fp")
    assert out["status"] == "no_bands" and "gov_db went away" in out["ledger_warning"]


def test_the_endpoint_and_the_cli_share_one_entry_point():
    """The issue's explicit consistency requirement: two callers, ONE `incorporate_district`, so the
    console path and the CLI can never drift into two behaviours."""
    import inspect
    from infrastructure.acquisition.stage9_incorporate import __main__ as CLI9
    assert "INC9.incorporate_district(" in inspect.getsource(SRV._incorporate_after_approval)
    assert "incorporate_district(" in inspect.getsource(CLI9.main)


def test_the_write_runs_after_the_approval_session_commits():
    """Stage 9 re-validates the decision from the DB in its OWN session (the TOCTOU re-check), so it
    must be called with the approval committed — i.e. OUTSIDE the endpoint's `with gdb.session_scope()`."""
    import inspect
    src = inspect.getsource(SRV.aggregate_decision)
    body = src[src.index("with gdb.session_scope"):]
    with_block, _, after = body.partition("\n    out = ")
    assert "_incorporate_after_approval" not in with_block
    assert "_incorporate_after_approval" in after


def test_detail_explains_all_votes_veto(monkeypatch):
    from pathlib import Path
    band = {"gross_minutes": 400, "sampling": {"n_sampled": 6, "plurality_share": 0.833},
            "schools": [{"gross": g} for g in [400] * 5 + [390] * 4]}
    ca = {"district_id": "D1", "bands": {"middle": band}}
    _use(monkeypatch, _Con([]))
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV.APV8, "decision_status", lambda *a, **kw: {})
    monkeypatch.setattr(SRV, "_gate8_decision_extras", lambda *a: (None, None, None))
    detail = client.get("/api/aggregate/district/D1").json()
    assert detail["closing_argument"]["bands"]["middle"]["sampling"]["all_votes_share"] == 5 / 9
    js = (Path(SRV.__file__).parent / "static/stage8.js").read_text()
    assert "pct(s.all_votes_share)" in js


def test_detail_reports_what_the_write_did(monkeypatch):
    """#682: approval and incorporation are two records — the detail view carries both, and a district
    written from facts that have since MOVED reads as written-but-not-current."""
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400,
          "sampling": {"coverage": 0.9}, "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV.APV8, "decision_status", lambda con, did, current_fingerprint=None: {})
    fp = SRV.CA8.fingerprint(ca)
    _use(monkeypatch, _Con([]))

    for att, expect_current in (
            ({"kind": "incorporated", "fingerprint": fp}, True),
            ({"kind": "incorporated", "fingerprint": "older"}, False),
            ({"kind": "incorporation_blocked", "fingerprint": fp}, False)):
        monkeypatch.setattr(SRV.LEDGER9, "latest_attempt", lambda con, did, a=att: dict(a))
        got = client.get("/api/aggregate/district/D1").json()["incorporation"]
        assert got["current"] is expect_current, att

    monkeypatch.setattr(SRV.LEDGER9, "latest_attempt", lambda con, did: None)
    assert client.get("/api/aggregate/district/D1").json()["incorporation"] is None


def test_stage8_js_shows_the_write_beside_the_decision_682():
    """Source-pin (no JS harness): an approved district must never render as done when production
    never received it — the badge is the standing surface for that distinction."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "infrastructure/acquisition/process_governance"
          / "static/stage8.js").read_text()
    assert 'data-feat="incorporation"' in js
    assert "approved, not written" in js and "written — from earlier facts" in js
    assert "reportIncorporation(did, out.incorporation)" in js


# ===================== #1420: refuse approval while gate@7 has open requests =====================
class _SqlCon:
    """SQL-aware fake connection for #1420 HTTP tests: dispatches on query text instead of brittle
    positional queues, so an unexpected extraction_request guard on sent_back would actually see the
    open row and fail with 409."""
    def __init__(self, *, open_rows=None, approval_id=99):
        self.open_rows = list(open_rows or [])
        self.approval_id = approval_id
        self.sqls = []
        self.committed = False

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sqls.append((sql, params))
        if "pg_advisory_xact_lock" in sql:
            return _Result()
        if "FROM district" in sql:
            return _Result(rows=[{"name": "Test District", "state": "PA"}])
        if "FROM extraction_request" in sql:
            return _Result(rows=self.open_rows)
        if "INSERT INTO stage8_approval" in sql:
            return _Result(scalar=self.approval_id)
        return _Result()

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


def test_decision_409_when_open_evidence_request_exists(monkeypatch):
    """#1420: HTTP decision endpoint refuses approval with 409 naming open request(s), writing nothing."""
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400,
          "sampling": {"coverage": 0.9}, "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV.GM, "effective_gate_mode", lambda con, gate: "manual")
    seen = {"cal": 0, "backup": 0, "inc": 0}
    monkeypatch.setattr(SRV.INC9, "approval_shadow_plan", lambda *_: None)
    monkeypatch.setattr(SRV.CAL, "record_calibration",
                        lambda con, rec: seen.__setitem__("cal", seen["cal"] + 1))
    monkeypatch.setattr(SRV, "_backup_stage8_approvals",
                        lambda con: seen.__setitem__("backup", seen["backup"] + 1) or 0)
    monkeypatch.setattr(SRV.INC9, "incorporate_district",
                        lambda *a, **k: seen.__setitem__("inc", seen["inc"] + 1))
    con = _SqlCon(open_rows=[{
        "request_id": 17, "route": "7->1", "altitude": "district",
        "target": "D1", "band": "elementary", "status": "pending",
        "reason": "Missing band",
    }])
    _use(monkeypatch, con)
    r = client.post("/api/aggregate/decision/D1",
                    json={"disposition": "approved", "expected_fingerprint": SRV.CA8.fingerprint(ca),
                          "actor": "ian", "reviewed_bands": ["elementary"]})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "#17" in detail and "7->1" in detail and "pending" in detail and "elementary" in detail
    assert seen == {"cal": 0, "backup": 0, "inc": 0}
    assert not con.committed
    # Lock must be acquired BEFORE the open_requests SELECT
    lock_idx = next(i for i, (s, _) in enumerate(con.sqls) if "pg_advisory_xact_lock" in s)
    sel_idx = next(i for i, (s, _) in enumerate(con.sqls) if "FROM extraction_request" in s)
    assert lock_idx < sel_idx


def test_decision_allows_send_back_while_open_request_exists_http(monkeypatch):
    """#1420: send-back stays allowed at the HTTP endpoint even when open requests exist."""
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400,
          "sampling": {"coverage": 0.9}, "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV, "_backup_stage8_approvals", lambda con: 0)
    monkeypatch.setattr(SRV, "_gate8_refresh_twin_and_receipt", lambda *a, **k: None)
    monkeypatch.setattr(SRV.CAL, "record_calibration", lambda con, rec: None)
    inc_calls = []
    monkeypatch.setattr(SRV.INC9, "incorporate_district", lambda *a, **k: inc_calls.append(a))
    # Supply a real open row via the SQL-aware fake so extending the guard to sent_back fails with 409.
    con = _SqlCon(open_rows=[{
        "request_id": 17, "route": "7->1", "altitude": "district",
        "target": "D1", "band": "elementary", "status": "pending",
        "reason": "Missing band",
    }], approval_id=99)
    _use(monkeypatch, con)
    r = client.post("/api/aggregate/decision/D1",
                    json={"disposition": "sent_back", "reason": "unresolved band",
                          "expected_fingerprint": SRV.CA8.fingerprint(ca), "actor": "ian"})
    assert r.status_code == 200 and r.json()["approval_id"] == 99
    assert inc_calls == []


def test_detail_returns_server_open_requests_1420(monkeypatch):
    """#1420: detail endpoint ships server-computed open_requests so the console never duplicates the rule."""
    ca = {"district_id": "D1", "bands": {"elementary": {"gross_minutes": 400,
          "sampling": {"coverage": 0.9}, "schools": [{"school": "a", "gross": 400}]}}}
    monkeypatch.setattr(SRV.CA8, "load_closing_argument", lambda con, did: ca)
    monkeypatch.setattr(SRV.APV8, "decision_status", lambda con, did, current_fingerprint=None: {})
    monkeypatch.setattr(SRV.LEDGER9, "latest_attempt", lambda con, did: None)
    open_row = {"request_id": 23, "route": "7->6", "altitude": "representation",
                "target": "D1:oak", "band": None, "status": "approved", "reason": "Retry rep"}
    _use(monkeypatch, _Con([_Result(rows=[open_row])]))
    r = client.get("/api/aggregate/district/D1")
    assert r.status_code == 200
    assert r.json()["open_requests"] == [open_row]
    assert r.json()["unsatisfied_served_bands"] == ["elementary"]


def test_open_statuses_single_home_behavior_1420(monkeypatch):
    """#1420: consumers follow the ONE OPEN_STATUSES definition — extending it in-memory flows through
    server._request_lineage and stage7_execute._reject_dead_76 without literal drift."""
    from infrastructure.acquisition.common import extraction_requests as ERQ
    from infrastructure.acquisition.stage7_extract import requests as RQ
    from infrastructure.acquisition.process_governance import stage7_execute as EX

    assert RQ.OPEN_STATUSES is ERQ.OPEN_STATUSES
    assert RQ.OPEN_STATUSES_SQL is ERQ.OPEN_STATUSES_SQL

    extended = (*ERQ.OPEN_STATUSES, "queued")
    monkeypatch.setattr(ERQ, "OPEN_STATUSES", extended)
    monkeypatch.setattr(RQ, "OPEN_STATUSES", extended)

    ctx = {"maxr": 2, "rounds_76": 2, "defers": True, "n_unexec_76": 1}
    blocked = SRV._request_lineage(None, "D1", {"route": RQ.ROUTE_ALT_REP, "status": "queued"}, ctx)
    assert blocked and blocked.get("blocked") is True
    deferred = SRV._request_lineage(None, "D1", {"route": RQ.ROUTE_REDISCOVER, "status": "queued"}, ctx)
    assert deferred and deferred.get("deferred") is True

    captured = {}
    monkeypatch.setattr(EX, "_auto_resolve",
                        lambda sess, rows, *, note_prefix, from_statuses: captured.setdefault("from", from_statuses) or 0)
    EX._reject_dead_76(None, [{"request_id": 1, "district_id": "D1", "reason": "depth"}])
    assert captured["from"] == extended


def test_stage8_js_verdict_renders_open_requests_and_prior_approval_1420():
    """#1420: execute the real common.js + stage8.js verdict renderer in Node for zero requests,
    multiple requests (with HTML escaping), and previously-approved-with-open-request wording."""
    import json
    import subprocess
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "infrastructure/acquisition/process_governance/static"
    common_js = (static / "common.js").read_text()
    stage8_js = (static / "stage8.js").read_text()

    driver = r"""
const vm = require("vm");
const payload = JSON.parse(process.argv[1]);
const results = {};

async function runCase(name, detail) {
  let detailHtml = "";
  const detEl = {
    set innerHTML(v) { detailHtml = v; },
    get innerHTML() { return detailHtml; },
    querySelectorAll() { return []; },
    querySelector() { return null; },
  };
  const listEl = { innerHTML: "", appendChild(el) { this._children.push(el); }, _children: [] };
  const doc = {
    querySelector(sel) {
      if (sel === "#stage8view") return { innerHTML: "" };
      if (sel === "#s8-detail") return detEl;
      if (sel === "#s8-list") return listEl;
      return null;
    },
    querySelectorAll() { return []; },
    createElement() { return { className: "", dataset: {}, innerHTML: "", onclick: null }; },
  };
  const sandbox = {
    window: { prompt: () => null },
    document: doc,
    alert: () => {},
    console,
    setTimeout, clearTimeout,
  };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(payload.common_js, sandbox);
  sandbox.window.LCT.api = async (url) => {
    if (url === "/api/aggregate/districts") return [{ district_id: "D1", bands: ["elementary"], decision: detail.decision }];
    if (url === "/api/aggregate/withheld") return [];
    if (url === "/api/aggregate/district/D1") return detail;
    throw new Error("unexpected url " + url);
  };
  vm.runInContext(payload.stage8_js, sandbox);
  sandbox.window.initStage8();
  await new Promise((r) => setTimeout(r, 15));
  await listEl._children[0].onclick();
  results[name] = detailHtml;
}

(async () => {
  const baseCa = { district_id: "D1", bands: { elementary: { gross_minutes: 400, sampling: { coverage: 0.9 }, schools: [] } } };
  await runCase("zero", {
    closing_argument: baseCa, fingerprint: "fp1",
    decision: { decided: false, is_approved: false, is_stale: false },
    open_requests: [],
  });
  await runCase("multi", {
    closing_argument: baseCa, fingerprint: "fp1",
    decision: { decided: false, is_approved: false, is_stale: false },
    open_requests: [
      { request_id: 17, route: "7->1", altitude: "district", target: "D1", band: "elementary", status: "pending", reason: "Missing <script>alert(1)</script>" },
      { request_id: 23, route: "7->6", altitude: "representation", target: "D1:oak", band: null, status: "approved", reason: "Retry & check" },
    ],
  });
  await runCase("prev_approved_blocked", {
    closing_argument: baseCa, fingerprint: "fp1",
    decision: { decided: true, disposition: "approved", is_approved: true, is_stale: false },
    open_requests: [
      { request_id: 31, route: "7->1", altitude: "district", target: "D1", band: "middle", status: "pending", reason: "Late gap" },
    ],
  });
  await runCase("prev_approved_clear", {
    closing_argument: baseCa, fingerprint: "fp1",
    decision: { decided: true, disposition: "approved", is_approved: true, is_stale: false },
    open_requests: [],
  });
  process.stdout.write(JSON.stringify(results));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", driver, json.dumps({"common_js": common_js, "stage8_js": stage8_js})],
        capture_output=True, text=True, check=True,
    )
    out = json.loads(proc.stdout)

    # Zero open requests: no block, Approve enabled, Send back enabled
    assert 'data-feat="open-requests-block"' not in out["zero"]
    assert 'data-decide="approved">' in out["zero"]
    assert 'data-decide="sent_back">' in out["zero"]

    # Multiple open requests: block shown, details escaped, Approve disabled, Send back enabled
    multi = out["multi"]
    assert 'data-feat="open-requests-block"' in multi
    assert "approval blocked — 2 open gate@7 requests" in multi
    assert "#17" in multi and "7-&gt;1" in multi or "#17" in multi and "7->1" in multi
    assert "elementary" in multi and "D1:oak" in multi
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in multi or "&lt;script>alert(1)&lt;/script>" in multi
    assert "<script>" not in multi
    assert "Retry &amp; check" in multi
    assert 'data-decide="approved" disabled' in multi
    assert 'data-decide="sent_back">' in multi

    # Previously approved + open request: plain distinction without unverified chronology
    pab = out["prev_approved_blocked"]
    assert "new approval blocked — 1 open gate@7 request" in pab
    assert "Previously approved. New approval is blocked until these requests are resolved." in pab
    assert "before these open" not in pab
    assert "Approved — Stage 9 writes all bands" not in pab
    assert 'data-decide="approved" disabled' in pab
    assert 'data-decide="sent_back">' in pab

    # Previously approved + no open requests: normal Approved note, Approve enabled
    pac = out["prev_approved_clear"]
    assert 'data-feat="open-requests-block"' not in pac
    assert "Approved — Stage 9 writes all bands" in pac
    assert 'data-decide="approved">' in pac
