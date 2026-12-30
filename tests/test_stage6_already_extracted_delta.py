"""#717 — gate@6 subtracts reps a prior PRODUCTION run already bought.

gate@6 composition built from the CURRENT sendable set and never subtracted already-extracted
reps, so re-dispatching a district re-bought the full council on reps production had already
read — spend with zero informational gain, since REQ-160's earliest-wins merge guarantees the
duplicate result cannot change anything. Stage 3 has had this delta for capture since REQ-172
(`seedFromPriorCaptures`); this is its dispatch-layer sibling.

THE PREDICATE IS THE FIX, and it was chosen by measurement, not by intuition
(`docs/technical-notes/production-quality-control-research/2026-08-23-already-extracted-delta-measure.py`).
The obvious rule — "subtract reps from runs that recorded no errors" — is WRONG, because
`extraction.n_errors` is per (district, handoff), not per rep: one errored rep re-admits its whole
run, and district 3904378 went 7 reps -> 0. Measured, that rule needlessly re-buys 32 reps across
11 districts that demonstrably succeeded. The rule that ships uses a `school_fact` row as per-rep
PROOF that THAT rep was read, and re-admits only the 8 reps corpus-wide that both errored and
yielded nothing. `test_errored_run_subtracts_only_the_fact_proven_rep` is the falsifier: it fails
under the run-level rule and under no-rule-at-all alike.

DB-free tests follow test_stage6_production_eligibility's convention (session=None, readers
monkeypatched); the predicate's own tests drive a fake session against real receipts on disk, since
what it must get right is the receipt/DB JOIN rather than any SQL dialect.
"""
import json
from pathlib import Path

import pytest

from infrastructure.acquisition.common import benchmark as BM
from infrastructure.acquisition.common import extraction_delta as XD
from infrastructure.acquisition.process_governance import stage6_dispatch as BR
from infrastructure.acquisition.stage5_filter import release as REL

REASON = BR.ALREADY_EXTRACTED_REASON


# --------------------------------------------------------------------------------------
# the predicate itself — a fake session over real receipts on disk
# --------------------------------------------------------------------------------------
class _FakeSession:
    """Expand the single-run fixtures to include the retry columns."""

    def __init__(self, runs, facts):
        self._runs = [(hh, errors, path, 1, errors, None) for hh, errors, path in runs]
        self._facts = facts

    def execute(self, stmt, params=None):
        return self._runs if stmt is XD._RUNS_SQL else self._facts


def _write_receipt(root, handoff_hash, district_id, reps, decision="send"):
    """A minimal but structurally REAL receipt — same shape `handoff.py` freezes."""
    path = root / f"handoff_{handoff_hash}_20260101T000000Z.json"
    path.write_text(json.dumps({
        "handoff_hash": handoff_hash, "created_at": "2026-01-01T00:00:00Z",
        "districts": [{"district_id": district_id, "records": [
            {"rec_key": rk, "decision": decision, "reps": [{"file": f}]} for rk, f in reps]}]}))
    return path


@pytest.mark.govdb
def test_single_run_delta_matches_92472cc(gov_session, tmp_path):
    from infrastructure.acquisition.process_governance import stage7_run as R7

    for hh, errors in (("clean", 0), ("failed", 1), ("missing", 0)):
        reps = [(hh, "fact.txt"), (hh, "empty.txt")]
        if hh != "missing":
            _write_receipt(tmp_path, hh, "D", reps)
        pd = {"district_id": "D", "telemetry": {"errors": errors},
              "reps": [{"rec_key": hh, "file": "fact.txt"}],
              "skipped_reps": [{"rec_key": hh, "file": "empty.txt"}],
              "accepted": [], "unresolved": [{"rec_key": hh, "source_file": "fact.txt"}]}
        result = {"handoff_hash": hh, "districts": {"D": pd}}
        R7.persist_run_session(gov_session, result, receipt_path=R7.write_receipt(result, root=tmp_path))

    # Canonical bytes from 92472cc, including its credit for a clean single run's skipped page.
    actual = XD.already_extracted_reps(gov_session, "D", root=tmp_path)
    assert json.dumps(sorted(actual)).encode() == (
        b'[["clean", "empty.txt"], ["clean", "fact.txt"], '
        b'["failed", "fact.txt"], ["missing", "fact.txt"]]')


@pytest.mark.govdb
def test_clean_retry_credits_only_processed_reps(gov_session, tmp_path, monkeypatch):
    from infrastructure.acquisition.process_governance import stage7_run as R7
    from tests.test_stage7_mode_stability import MS, _fact, _group, _wire

    groups = [_group(i) for i in range(8)]
    sent = [(g["rec_key"], g["file"]) for g in groups]
    _write_receipt(tmp_path, "retry", "D", sent)
    monkeypatch.setattr(R7, "_stage7_capture_receipt", lambda *a: None)
    monkeypatch.setattr(XD.paths, "DATA_ROOT", tmp_path)

    def attempt(folder):
        pd = R7._run_district("D", "Dville", groups, {}, None, use_judge=False,
                              early_exit_bands={"elementary"}, ms_params=MS)
        path = R7.write_district_receipt(pd, "retry", root=tmp_path / folder)
        R7.persist_run_session(gov_session, {"handoff_hash": "retry", "districts": {"D": pd}},
                               receipt_path=path)
        return pd

    def unreadable(*args):
        raise OSError("before voter call")

    # Page 0 is read and yields nothing: 92472cc cannot credit it (no fact, summed errors > 0) and
    # the rejected latest-run rule would also credit the skipped pages, so both rules fail here.
    _wire(monkeypatch, [[]] + [[_fact(i, 390)] for i in range(1, 8)])
    with monkeypatch.context() as m:
        m.setattr(R7, "resolve_content", unreadable)
        first = attempt("first")
    assert first["telemetry"]["errors"] == 8 and first["telemetry"]["calls"] == 0
    retry = attempt("second")
    read = {(r["rec_key"], r["file"]) for r in retry["reps"]}
    skipped = {(r["rec_key"], r["file"]) for r in retry["skipped_reps"]}
    assert retry["telemetry"]["errors"] == 0 and skipped and sent[0] in read
    assert read | skipped == set(sent) and not read & skipped
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == read


@pytest.mark.govdb
@pytest.mark.parametrize("errors", [0, 1])
def test_zero_yield_retry_uses_page_identity_or_falls_back_to_sum(gov_session, tmp_path, errors):
    from infrastructure.acquisition.process_governance import stage7_run as R7

    sent = [("r", "a"), ("r", "b")]
    _write_receipt(tmp_path, "retry", "D", sent)
    pd = {"district_id": "D", "accepted": [], "unresolved": [], "telemetry": {"errors": errors}}
    result = {"handoff_hash": "retry", "districts": {"D": pd}}
    R7.persist_run_session(gov_session, result)
    pd.update(telemetry={"errors": 0}, reps=[{"rec_key": "r", "file": "b"}],
              skipped_reps=[{"rec_key": "r", "file": "a"}])
    path = R7.write_receipt(result, root=tmp_path)
    R7.persist_run_session(gov_session, result, receipt_path=path)
    R7.persist_run_session(gov_session, dict(result, run_kind="probe"))
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == {("r", "b")}
    baseline = set() if errors else set(sent)
    for bad in ("{", "{}", json.dumps(dict(result, handoff_hash="other"))):
        Path(path).write_text(bad)
        assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == baseline
    Path(path).unlink()
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == baseline


def test_clean_run_subtracts_every_rep_it_sent(tmp_path):
    """A run that recorded no errors read everything it was sent, so all of it is already bought —
    including a rep that yielded no fact (a clean read that simply found no times; re-buying it is
    deterministic waste, which is why the predicate is not just "has facts")."""
    _write_receipt(tmp_path, "h1", "D1", [("D1:a", "p.txt"), ("D1:b", "q.txt")])
    sess = _FakeSession([("h1", 0, None)], [("D1:a", "p.txt")])   # only `a` left a fact
    assert XD.already_extracted_reps(sess, "D1", root=tmp_path) == {
        ("D1:a", "p.txt"), ("D1:b", "q.txt")}


def test_errored_run_subtracts_only_the_fact_proven_rep(tmp_path):
    """THE falsifier (see the module docstring). One run, two reps, an error recorded at the run
    grain and a fact for exactly one rep. `a` provably got read -> already extracted. `b` may never
    have been -> stays sendable, a legitimate retry.

    Fails under the rejected run-level rule (which would subtract NEITHER, re-buying `a`) and under
    today's no-delta behaviour (which subtracts neither and re-buys both)."""
    _write_receipt(tmp_path, "h1", "D1", [("D1:a", "p.txt"), ("D1:b", "q.txt")])
    sess = _FakeSession([("h1", 1, None)], [("D1:a", "p.txt")])
    assert XD.already_extracted_reps(sess, "D1", root=tmp_path) == {("D1:a", "p.txt")}


def test_no_prior_production_run_never_narrows_a_first_dispatch(tmp_path):
    """A district nobody has dispatched must compose exactly as it does today."""
    assert XD.already_extracted_reps(_FakeSession([], []), "D1", root=tmp_path) == set()


def test_unreadable_receipt_degrades_to_fact_evidence_rather_than_stranding(tmp_path):
    """The receipt is the sent-set's only home, so an unreadable one could either strand a district
    (subtract everything) or re-buy it (subtract nothing). It does neither: the run still
    contributes its fact-proven reps. Over-spend is observable and reversible; a district that
    silently sends nothing is neither."""
    (tmp_path / "handoff_h1_20260101T000000Z.json").write_text("{ not json")
    sess = _FakeSession([("h1", 0, None)], [("D1:a", "p.txt")])
    assert XD.already_extracted_reps(sess, "D1", root=tmp_path) == {("D1:a", "p.txt")}


def test_a_composed_but_never_run_handoff_bought_nothing(tmp_path):
    """`_RUNS_SQL` selects from `extraction`, so a draft that was frozen but never extracted has no
    row and cannot suppress anything. Guarded here because the receipt EXISTS on disk for such a
    handoff — reading receipts alone would wrongly subtract it."""
    _write_receipt(tmp_path, "never_ran", "D1", [("D1:a", "p.txt")])
    assert XD.already_extracted_reps(_FakeSession([], []), "D1", root=tmp_path) == set()


def test_only_this_districts_reps_are_returned(tmp_path):
    """One receipt carries many districts (batch_00043's carried 7). A neighbour's reps must never
    suppress this district's — they are different documents that happen to share a dispatch."""
    path = tmp_path / "handoff_h1_20260101T000000Z.json"
    path.write_text(json.dumps({"handoff_hash": "h1", "districts": [
        {"district_id": "D1", "records": [
            {"rec_key": "D1:a", "decision": "send", "reps": [{"file": "p.txt"}]}]},
        {"district_id": "D2", "records": [
            {"rec_key": "D2:z", "decision": "send", "reps": [{"file": "z.txt"}]}]}]}))
    sess = _FakeSession([("h1", 0, None)], [])
    assert XD.already_extracted_reps(sess, "D1", root=tmp_path) == {("D1:a", "p.txt")}


def test_a_held_rep_was_never_bought(tmp_path):
    """Only `decision == "send"` reps cost anything. A record the composer HELD rode in the receipt
    for traceability and must stay sendable — the #679/#691 holds are exactly this shape."""
    _write_receipt(tmp_path, "h1", "D1", [("D1:a", "p.txt")], decision="hold")
    assert XD.already_extracted_reps(_FakeSession([("h1", 0, None)], []), "D1",
                                     root=tmp_path) == set()


# --------------------------------------------------------------------------------------
# composition — the delta as a gate@6 hold pass (readers + predicate monkeypatched)
# --------------------------------------------------------------------------------------
def _rec(rec_key, label="school_bell_table", files=("e.txt",)):
    return {"rec_key": rec_key, "url": f"http://x/{rec_key}", "tier": "A", "category": None,
            "signals": {"content_school_year": None}, "is_emergent": 0, "intended_schools": [],
            "label": label, "facets": {},
            "reps": [{"source": "extracted", "filename": f, "file_kind": "text",
                      "n_chars": 1000, "n_times": 26, "usable": 1} for f in files]}


def _patch(monkeypatch, records, already=frozenset()):
    monkeypatch.setattr(REL, "load_district",
                        lambda s, d: {"district_id": d, "name": "X", "state": "ZZ",
                                      "district_dir": "x", "labeled_topology": "mixed",
                                      "nces_denominator": {"total": 3, "by_level": {}}})
    monkeypatch.setattr(REL, "load_district_records", lambda s, d: records)
    monkeypatch.setattr(BR.BM, "benchmark_provenance_rec_keys", lambda s, keys: set())
    monkeypatch.setattr(BR.XD, "already_extracted_reps",
                        lambda s, d, **kw: set(already))


def test_an_already_bought_rep_is_held_with_a_reason_not_dropped(monkeypatch):
    """THE acceptance case (#717): a district whose sendables were all extracted last week composes
    to an empty send set — and stays VISIBLE, reasoned, so the human sees it was considered. Four
    live specimens in batch_00043 alone (Little Rock, New Haven Unified, Washoe, Sweetwater)."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:a", "e.txt")})
    _, out = BR.district_release_input(None, "D717")
    assert [r["decision"] for r in out] == ["hold"]
    assert out[0]["reason"] == REASON
    assert out[0]["send"] == []


def test_a_rep_never_bought_still_sends(monkeypatch):
    """The delta only ever SUBTRACTS what a prior run bought, so it cannot strand new work."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:other", "e.txt")})
    _, out = BR.district_release_input(None, "D717")
    assert out[0]["decision"] == "send"


def test_a_sent_record_carries_exactly_one_rep_today(monkeypatch):
    """The premise behind the next test, pinned rather than assumed. `release.best_send` elects ONE
    rep per record, and the corpus agrees: 755 of 755 sent records across every frozen receipt
    carry exactly one rep (measured 2026-08-23), batch_00043's 34 included. So the per-rep
    subtraction below is DEFENSIVE, not a live path — stated plainly so a future reader does not
    mistake it for behaviour we have observed."""
    _patch(monkeypatch, [_rec("d:a", files=("one.txt", "two.txt"))])
    _, out = BR.district_release_input(None, "D717")
    assert len(out[0]["send"]) == 1


def test_partial_record_sends_only_the_unread_rep(monkeypatch):
    """DEFENSIVE (see above — no live record sends two reps). Held per REP, not per record: were a
    record ever to carry one rep bought last week beside a raster nobody has read, holding the
    whole record would strand the raster. `decide` is stubbed because no real input produces this
    shape; that stub is the honest way to reach the branch."""
    monkeypatch.setattr(REL, "decide", lambda rec: {
        "decision": "send", "reason": "test",
        "send": [{"file": "bought.txt", "kind": "text"}, {"file": "fresh.txt", "kind": "text"}]})
    _patch(monkeypatch, [_rec("d:a", files=("bought.txt", "fresh.txt"))],
           already={("d:a", "bought.txt")})
    _, out = BR.district_release_input(None, "D717")
    assert out[0]["decision"] == "send"
    assert [rp["file"] for rp in out[0]["send"]] == ["fresh.txt"]


def test_redo_readmits_every_already_extracted_rep(monkeypatch):
    """The declared-redo opt-in (REQ-170 posture) — a deliberate re-extraction must remain
    possible, and must reproduce today's pre-delta composition exactly."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:a", "e.txt")})
    _, out = BR.district_release_input(None, "D717", redo=True)
    assert out[0]["decision"] == "send"
    assert [rp["file"] for rp in out[0]["send"]] == ["e.txt"]


def test_a_benchmark_dispatch_never_subtracts(monkeypatch):
    """The Council Lab exists to re-extract the SAME reps under different councils (#679 already
    walls the two worlds apart); subtracting there would defeat its purpose."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:a", "e.txt")})
    _, out = BR.district_release_input(None, "D717", dispatch_type=BM.DISPATCH_BENCHMARK)
    assert out[0]["decision"] == "send"


def test_the_delta_runs_after_the_ranking_passes(monkeypatch):
    """Ordering is load-bearing, and in the OPPOSITE direction from #679's. The ranking passes
    (prefer-recent / sibling-variant / hub-priority) elect a winner among candidates; if the delta
    ran first it would remove a candidate from that contest and the district could compose a WORSE
    send rather than a cheaper one. Running last, it only ever subtracts from an already-made
    choice — it can change the price, never the choice.

    Here the labeled hub is already bought. Hub-priority must still crown it (holding the sibling
    for the 7->6 back-edge); the delta then holds the hub too. The district composes ZERO sends —
    NOT the sibling promoted in the hub's place, which is what an early delta would produce."""
    _patch(monkeypatch, [_rec("d:hub", label="district_hub_by_band"), _rec("d:sib")],
           already={("d:hub", "e.txt")})
    _, out = BR.district_release_input(None, "D717")
    by = {r["rec_key"]: r for r in out}
    assert by["d:hub"]["reason"] == REASON
    assert by["d:sib"]["decision"] == "hold"
    assert by["d:sib"]["reason"].startswith(BR.HUB_PRIORITY_REASON_PREFIX)
    assert [r["rec_key"] for r in out if r["decision"] == "send"] == []


# --------------------------------------------------------------------------------------
# the gate@6 cost preview — new vs re-extraction (#717 acceptance)
# --------------------------------------------------------------------------------------
def test_preview_separates_new_from_reextraction_spend_and_balances(monkeypatch):
    """The preview must price what you WILL pay separately from what the delta AVOIDED. The two
    are asserted to reconstruct the redo total exactly — a rep can be counted as new or as avoided,
    never as neither (silent loss) nor as both (double-counted savings)."""
    _patch(monkeypatch, [_rec("d:a"), _rec("d:b")], already={("d:a", "e.txt")})
    on = BR.release_bundle(None, ["D717"]).package
    off = BR.release_bundle(None, ["D717"], redo=True).package
    assert on["cost"]["reextraction"]["n_reps"] == 1
    assert on["cost"]["reextraction"]["usd"] > 0
    assert on["cost"]["n_reps"] + on["cost"]["reextraction"]["n_reps"] == off["cost"]["n_reps"]
    assert on["cost"]["total_usd"] + on["cost"]["reextraction"]["usd"] == \
        pytest.approx(off["cost"]["total_usd"])


def test_redo_reports_no_avoided_spend(monkeypatch):
    """Under redo every rep is priced as new, so the avoided figure must be a true zero rather than
    a stale leftover — the preview the human signs off has to mean what it says."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:a", "e.txt")})
    pkg = BR.release_bundle(None, ["D717"], redo=True).package
    assert pkg["cost"]["reextraction"] == {"n_reps": 0, "usd": 0.0}
    assert pkg["redo"] is True


def test_the_transient_delta_key_never_reaches_the_artifact(monkeypatch):
    """`ALREADY_EXTRACTED_KEY` carries the held reps to the pricing pass only. The frozen handoff is
    immutable and auditable; a private bookkeeping key leaking into it would become permanent."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:a", "e.txt")})
    pkg = BR.release_bundle(None, ["D717"]).package
    assert BR.ALREADY_EXTRACTED_KEY not in json.dumps(pkg)


# --------------------------------------------------------------------------------------
# client <-> server rule literals (the arch-manifest boundary)
# --------------------------------------------------------------------------------------
def test_the_console_keys_its_held_row_on_the_servers_spelling():
    """DISPLAY, pinned as #679's and #691's are. The console has NO generic held-record row — it
    renders one block per known reason — so an unpinned reason string is not a cosmetic miss but
    total invisibility: the district would show a bare "no send-eligible records" and the reviewer
    could not tell "nothing found" from "we already have it". That is the state Ian's gate@6 call
    (show them, held, with the reason) exists to prevent, and it is four live districts wide on
    batch_00043."""
    from pathlib import Path
    js = (Path(__file__).resolve().parent.parent
          / "infrastructure/acquisition/process_governance/static/stage6.js").read_text()
    assert 'data-feat="s6-already-extracted"' in js
    assert 'data-feat="s6-already-extracted-summary"' in js
    assert REASON in js                                   # the client keys on the server's spelling
    assert "redo" in js                                   # the affordance is stated where the human acts


def test_the_console_renders_the_reextraction_split_from_server_numbers():
    """#717 acceptance: the preview separates new from re-extraction spend. Pinned on the payload
    key so a server rename cannot silently blank the line — and the client must READ `usd`, never
    re-price, since pricing lives in one place (the assembler)."""
    from pathlib import Path
    js = (Path(__file__).resolve().parent.parent
          / "infrastructure/acquisition/process_governance/static/stage6.js").read_text()
    assert 'data-feat="s6-reextraction-avoided"' in js
    assert "cost.reextraction" in js


def test_redo_is_stamped_so_preview_and_freeze_agree(monkeypatch):
    """Same preview/freeze-parity discipline as `verified_only` and `dispatch_type` (#659): the
    flag rides ON the package, so the artifact records whether the delta applied."""
    _patch(monkeypatch, [_rec("d:a")], already=set())
    assert BR.release_bundle(None, ["D717"]).package["redo"] is False


# --------------------------------------------------------------------------------------
# the 2026-08-23 review round (#903-#914) — each test names the finding it closes
# --------------------------------------------------------------------------------------
def test_wrong_shaped_valid_json_receipt_degrades_not_raises(tmp_path):
    """#907: a syntactically-valid receipt of the wrong SHAPE must degrade exactly like an
    unreadable one (fall back to fact evidence) — never raise through the whole multi-district
    gate@6 preview. Nothing freeze() writes today produces these shapes; nothing here should
    trust that."""
    sess = _FakeSession([("h1", 0, None)], [("D1:a", "p.txt")])
    for bad in ('{"districts": "x"}',
                '{"districts": [{"district_id": "D1", "records": "x"}]}',
                '{"districts": [{"district_id": "D1", "records": [{"decision": "send", "reps": 7}]}]}',
                '[]'):
        (tmp_path / "handoff_h1_20260101T000000Z.json").write_text(bad)
        assert XD.already_extracted_reps(sess, "D1", root=tmp_path) == {("D1:a", "p.txt")}, bad


def test_redo_is_part_of_the_frozen_identity_and_receipt():
    """#905: `dispatch_handoff`'s docstring promises redo is frozen into the identity — a dispatch
    that redoes and one that does not are different artifacts, and the receipt on disk must answer
    "was this a declared redo?" by itself (derive-provenance-from-receipts). Before this test the
    promise was false: two packages differing ONLY in redo hashed identically and the frozen doc
    never recorded the flag."""
    from infrastructure.acquisition.stage6_handoff import handoff as HND
    pkg = {"districts": [], "verified_only": False, "dispatch_type": BM.DISPATCH_PRODUCTION}
    assert HND.package_identity({**pkg, "redo": False}) != HND.package_identity({**pkg, "redo": True})
    assert HND.freeze({**pkg, "redo": True}, {}, {})["redo"] is True
    assert HND.freeze(pkg, {}, {})["redo"] is False           # absent => not a redo, recorded as such


def test_partial_record_surfaces_its_dropped_sibling_in_the_package(monkeypatch):
    """#912: a PARTIALLY-held record keeps decision "send", so the held-reason blocks never show
    the sibling rep the delta dropped. The package carries a server-computed sidecar
    {rec_key: [files]} for the console to badge per-record — the client never re-derives it."""
    monkeypatch.setattr(REL, "decide", lambda rec: {
        "decision": "send", "reason": "test",
        "send": [{"file": "bought.txt", "kind": "text"}, {"file": "fresh.txt", "kind": "text"}]})
    _patch(monkeypatch, [_rec("d:a", files=("bought.txt", "fresh.txt"))],
           already={("d:a", "bought.txt")})
    pkg = BR.release_bundle(None, ["D717"]).package
    assert pkg["already_extracted_partial"] == {"d:a": ["bought.txt"]}


def test_fully_held_records_stay_out_of_the_partial_sidecar(monkeypatch):
    """#912's sidecar is for records that STILL SEND — a fully-held record already renders through
    the reason-keyed held block, and appearing in both places would double-report it."""
    _patch(monkeypatch, [_rec("d:a")], already={("d:a", "e.txt")})
    pkg = BR.release_bundle(None, ["D717"]).package
    assert pkg["already_extracted_partial"] == {}


def test_the_console_renders_the_partial_drop_and_the_redo_toggle():
    """#912/#903 client pins, same discipline as the held-row pins above: the per-record dropped-
    sibling note and the draft redo toggle key on server-computed fields (`already_extracted_partial`,
    the `set_redo` edit op) — a server rename must fail here, not silently blank the console."""
    from pathlib import Path
    js = (Path(__file__).resolve().parent.parent
          / "infrastructure/acquisition/process_governance/static/stage6.js").read_text()
    assert 'data-feat="s6-partial-already-extracted"' in js
    assert "already_extracted_partial" in js
    assert 'data-feat="s6-redo-toggle"' in js
    assert "set_redo" in js


@pytest.mark.govdb
def test_runs_sql_does_not_fan_out_on_a_same_hash_redispatch(gov_session):
    """#908: `handoff_hash` is NOT unique in `handoff` (the PK is handoff_id = hash+timestamp; the
    same content dispatched twice legitimately shares a hash), and `extraction` links by hash only.
    A bare join fans out — one extraction row matched against both handoff rows doubles
    SUM(n_errors). Behaviourally inert today (the only consumer is truthy/falsy), but it corrupts
    the run-grain audit record, so the handoff side is deduped to one row per hash before the join.
    This is the real-SQL test the fake-session ones above cannot be."""
    from sqlalchemy import text as _text
    from infrastructure.acquisition.common import db as gdb
    from tests import benchmark_seed as BSEED
    gdb.init_precious_schema()
    BSEED.seed_handoff(gov_session, "zzh908", handoff_id="handoff_zzh908_t1")
    BSEED.seed_handoff(gov_session, "zzh908", handoff_id="handoff_zzh908_t2")
    eid = BSEED.seed_extraction(gov_session, "zzh908", "ZZ908")
    gov_session.execute(_text("UPDATE extraction SET n_errors = 1 WHERE extraction_id = :e"),
                        {"e": eid})
    rows = list(gov_session.execute(XD._RUNS_SQL, {"d": "ZZ908"}))
    assert len(rows) == 1
    assert rows[0][1] == 1        # a bare join doubles this across the two same-hash handoff rows


def _two_runs(gov_session, tmp_path, first, second, *, sent=(("r", "a"), ("r", "b"))):
    """Two production runs of one handoff: each is (errors, reps read, files that left a fact)."""
    from infrastructure.acquisition.process_governance import stage7_run as R7

    _write_receipt(tmp_path, "h", "D", list(sent))
    paths_ = []
    for n, (errors, read, facts) in enumerate((first, second)):
        pd = {"district_id": "D", "telemetry": {"errors": errors},
              "reps": [{"rec_key": k, "file": f} for k, f in read],
              "skipped_reps": [{"rec_key": k, "file": f} for k, f in sent if (k, f) not in read],
              "accepted": [], "unresolved": [{"rec_key": k, "source_file": f} for k, f in facts]}
        result = {"handoff_hash": "h", "districts": {"D": pd}}
        paths_.append(R7.write_receipt(result, root=tmp_path / str(n)))
        R7.persist_run_session(gov_session, result, receipt_path=paths_[-1])
    return paths_


@pytest.mark.govdb
def test_a_replay_receipt_is_never_read_as_a_clean_retry(gov_session, tmp_path):
    """#716 replays an errored run as a newer production row with zero errors and every rep,
    failed ones included. It is not a run: the summed-error rule must still apply (#1377 review)."""
    a, b = ("r", "a"), ("r", "b")
    _, replay = _two_runs(gov_session, tmp_path, (1, [a, b], [b]), (0, [a, b], []))
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == {a, b}   # a genuine clean retry
    doc = json.loads(Path(replay).read_text())
    doc["districts"]["D"]["reaggregated_from"] = "extraction_h_D_x.json"
    Path(replay).write_text(json.dumps(doc))
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == {b}      # only what left a fact


@pytest.mark.govdb
def test_an_errored_latest_run_keeps_credit_an_earlier_run_earned(gov_session, tmp_path):
    """Run 1 clean with facts on both pages; run 2 errors after reading one. Narrowing to run 2's
    reps would drop a fact-proven page and buy it again (#1377 review)."""
    a, b = ("r", "a"), ("r", "b")
    _two_runs(gov_session, tmp_path, (0, [a, b], [a, b]), (1, [a], []))
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == {a, b}


@pytest.mark.govdb
def test_a_missing_handoff_is_not_replaced_by_the_stage7_receipt(gov_session, tmp_path):
    a, b = ("r", "a"), ("r", "b")
    _two_runs(gov_session, tmp_path, (1, [a, b], [b]), (0, [a, b], []))
    for f in tmp_path.glob("handoff_h_*.json"):
        f.unlink()
    assert XD.already_extracted_reps(gov_session, "D", root=tmp_path) == {b}


# --------------------------------------------------------------------------------------
# #1372 (production-scoped fact evidence) — real SQL on SQLite
# --------------------------------------------------------------------------------------
def _sqlite_session():
    """In-memory SQLite Session with the real ORM tables `_RUNS_SQL` and `_FACTS_SQL` query."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from infrastructure.acquisition.common import db as gdb
    from infrastructure.acquisition.stage6_handoff.models import Handoff
    from infrastructure.acquisition.stage7_extract.models import Extraction, SchoolFact
    eng = create_engine("sqlite:///:memory:")
    gdb.Base.metadata.create_all(
        eng, tables=[Handoff.__table__, Extraction.__table__, SchoolFact.__table__])
    return Session(eng)


def _insert_handoff(sess, handoff_id, handoff_hash, path):
    from infrastructure.acquisition.stage6_handoff.models import Handoff
    sess.add(Handoff(handoff_id=handoff_id, handoff_hash=handoff_hash, path=str(path)))
    sess.flush()


def _insert_run(sess, handoff_hash, district_id, *, run_kind="production", n_errors=0):
    from infrastructure.acquisition.stage7_extract.models import Extraction
    row = Extraction(handoff_hash=handoff_hash, district_id=district_id,
                     run_kind=run_kind, n_errors=n_errors)
    sess.add(row)
    sess.flush()
    return row.extraction_id


def _insert_fact(sess, extraction_id, district_id, rec_key, source_file):
    from infrastructure.acquisition.stage7_extract.models import SchoolFact
    sess.add(SchoolFact(extraction_id=extraction_id, district_id=district_id,
                        band="elementary", school="oak", status="accepted",
                        rec_key=rec_key, source_file=source_file))
    sess.flush()


def test_facts_sql_ignores_benchmark_and_probe_facts(tmp_path):
    """#1372: `_FACTS_SQL` must scope fact evidence to `run_kind='production'` (REQ-186). Without
    the join + filter, an errored production run plus a benchmark fact or a missing receipt plus a
    probe fact treats a non-production read as already extracted and silently skips sending it."""
    con = _sqlite_session()
    try:
        # Case 1: errored production run + benchmark fact for the same rep
        _write_receipt(tmp_path, "ha", "A", [("A:a", "page.txt")])
        _insert_run(con, "ha", "A", run_kind="production", n_errors=1)
        bench_id = _insert_run(con, "ha_bench", "A", run_kind="benchmark", n_errors=0)
        _insert_fact(con, bench_id, "A", "A:a", "page.txt")
        assert XD.already_extracted_reps(con, "A", root=tmp_path) == set()

        # Case 2: missing receipt + probe fact
        _insert_run(con, "hb_missing", "B", run_kind="production", n_errors=0)
        probe_id = _insert_run(con, "hb_probe", "B", run_kind="probe", n_errors=0)
        _insert_fact(con, probe_id, "B", "B:b", "page.txt")
        assert XD.already_extracted_reps(con, "B", root=tmp_path) == set()

        # Control: a production fact on an errored run still counts as fact evidence
        _write_receipt(tmp_path, "hc", "C", [("C:c", "page.txt")])
        prod_id = _insert_run(con, "hc", "C", run_kind="production", n_errors=1)
        _insert_fact(con, prod_id, "C", "C:c", "page.txt")
        assert XD.already_extracted_reps(con, "C", root=tmp_path) == {("C:c", "page.txt")}
    finally:
        con.close()


def test_synthetic_differential_identical_for_production_single_run_inputs(tmp_path, monkeypatch):
    """#1372 is latent on production data today (0 reps differ). A synthetic differential: when
    every fact is a production fact, `already_extracted_reps` gives IDENTICAL output before and
    after the facts query was scoped to production runs."""
    from sqlalchemy import text as _text

    old_facts_sql = _text("""
        SELECT DISTINCT rec_key, source_file FROM school_fact WHERE district_id = :d
    """)

    con = _sqlite_session()
    try:
        # D1: clean single run, 1 fact-proven rep + 1 zero-yield rep
        p1 = _write_receipt(tmp_path, "h1", "D1", [("D1:a", "a.txt"), ("D1:b", "b.txt")])
        _insert_handoff(con, "handoff_h1_t1", "h1", p1)
        e1 = _insert_run(con, "h1", "D1", n_errors=0)
        _insert_fact(con, e1, "D1", "D1:a", "a.txt")

        # D2: errored single run, 1 fact-proven rep + 1 unproven rep
        _write_receipt(tmp_path, "h2", "D2", [("D2:a", "a.txt"), ("D2:b", "b.txt")])
        e2 = _insert_run(con, "h2", "D2", n_errors=2)
        _insert_fact(con, e2, "D2", "D2:a", "a.txt")

        # D3: missing receipt, falls back to production facts
        e3 = _insert_run(con, "h3_missing", "D3", n_errors=0)
        _insert_fact(con, e3, "D3", "D3:a", "a.txt")

        # D4: corrupt receipt, falls back to production facts
        (tmp_path / "handoff_h4_20260101T000000Z.json").write_text("{bad json")
        e4 = _insert_run(con, "h4", "D4", n_errors=0)
        _insert_fact(con, e4, "D4", "D4:a", "a.txt")

        # D5: two same-hash handoff rows (#908) + single errored run
        p5 = _write_receipt(tmp_path, "h5", "D5", [("D5:a", "a.txt"), ("D5:b", "b.txt")])
        _insert_handoff(con, "handoff_h5_t1", "h5", p5)
        _insert_handoff(con, "handoff_h5_t2", "h5", p5)
        e5 = _insert_run(con, "h5", "D5", n_errors=1)
        _insert_fact(con, e5, "D5", "D5:a", "a.txt")

        # D6: two distinct handoffs (one clean, one errored) for the same district
        _write_receipt(tmp_path, "h6a", "D6", [("D6:a", "a.txt")])
        _write_receipt(tmp_path, "h6b", "D6", [("D6:b", "b.txt"), ("D6:c", "c.txt")])
        _insert_run(con, "h6a", "D6", n_errors=0)
        e6b = _insert_run(con, "h6b", "D6", n_errors=1)
        _insert_fact(con, e6b, "D6", "D6:b", "b.txt")

        # D7: composed-but-never-run handoff (no extraction row)
        _write_receipt(tmp_path, "h7", "D7", [("D7:a", "a.txt")])

        # D8: single clean run where the receipt only held reps (nothing sent)
        _write_receipt(tmp_path, "h8", "D8", [("D8:a", "a.txt")], decision="hold")
        _insert_run(con, "h8", "D8", n_errors=0)

        districts = ["D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8"]
        after = {d: XD.already_extracted_reps(con, d, root=tmp_path) for d in districts}

        monkeypatch.setattr(XD, "_FACTS_SQL", old_facts_sql)
        before = {d: XD.already_extracted_reps(con, d, root=tmp_path) for d in districts}

        assert after == before
        # Non-triviality check so the differential cannot pass on all-empty sets
        assert after["D1"] == {("D1:a", "a.txt"), ("D1:b", "b.txt")}
        assert after["D2"] == {("D2:a", "a.txt")}
        assert after["D3"] == {("D3:a", "a.txt")}
        assert after["D4"] == {("D4:a", "a.txt")}
        assert after["D5"] == {("D5:a", "a.txt")}
        assert after["D6"] == {("D6:a", "a.txt"), ("D6:b", "b.txt")}
        assert after["D7"] == set()
        assert after["D8"] == set()
    finally:
        con.close()
