"""Stage 4 (Process) batch runner -- the console's orchestration + observability entry.

Stage 4 is UNGATED: the console surfaces it as STATUS/observability (a processing-health + tool-
effectiveness readout) plus a run trigger. `run_batch()` itself does the work IN-PROCESS and
sequentially (pdftotext / pdfplumber / camelot / tesseract -- fast local subprocess calls inside
process_stage4) -- a district is processed by a plain Python function call (`C4.finish_district`); a
crash mid-district simply leaves processed.json unwritten, so reconcile re-runs that district next time
(idempotent). The Stage-3 deadline/partial-manifest pattern does NOT transfer.

**Issue #608:** camelot's table extraction is backed by native code (pypdfium2/PDFium + OpenCV) that
can segfault -- a crash that bypasses Python's exception handling entirely. `run_batch()` itself stays
single-process/sequential (unchanged), but the CONSOLE now launches this module's CLI as an isolated OS
subprocess per batch (`server._run_stage4_subprocess`) rather than an in-process thread, so two batches'
concurrent Stage-4 runs can no longer segfault each other -- or the console -- by both touching
PDFium/OpenCV in the same process at once. `main()`'s `run` subcommand is that subprocess's entry point:
it prints one JSON line per event (`[kind] {...}`) and a final `[summary] {...}` / `[control_failure]
{...}` / `[error] {...}` line, all flushed immediately, for the parent to parse as it streams.

After each district's processed.json lands, `process_stage4.finish_district` records the state_event AND
projects the processed-doc rows into the live DB cache (common/cache_ingest) -- which is what the console
reads. The DB is the working store; processed.json on disk is the regenerable, authoritative source.

Driven by `run_batch()` (the console's POST /api/process/{batch_id}/run trigger, via the isolated
subprocess above) or directly as a CLI:
  python3 -m infrastructure.acquisition.stage4_process.headless run <batch_id|path>
  python3 -m infrastructure.acquisition.stage4_process.headless run <batch_id> --batch-file <path>
    (--batch-file feeds a pre-resolved batch dict, e.g. straight from the governance DB, bypassing the
    on-disk receipt lookup -- the console's own subprocess call always uses this form, per #526's "the
    on-disk receipt is never the transport" rule: the DB-resolved dict crosses the process boundary as
    plain IPC, not as a disk-receipt fallback.)
"""
import argparse
import json
from collections import Counter
from pathlib import Path

from sqlalchemy import text

from infrastructure.acquisition.common import batch_guard as BG
from infrastructure.acquisition.common import batch_types as BT
from infrastructure.acquisition.common import cache_ingest as CI
from infrastructure.acquisition.common import db as gdb
from infrastructure.acquisition.common import district_status as DS
from infrastructure.acquisition.common import paths
from infrastructure.acquisition.stage4_process import process_stage4 as C4

RAW_DIR = paths.RAW_CAPTURES


def stage2_complete(root: Path) -> list:
    """Every dir under root that is Stage-2-complete -- discovery.json (header fields: name/state/domain)
    AND candidates.json (the capture plan; an empty one means a no-link `manual_flag_all` district). The
    pre-capture universe the Stage-4 status view classifies against -- deliberately a LOCAL scan, not an
    import of the Stage-3 module (the stages stay independent; the import-linter contract enforces it)."""
    out = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir()):
        disc_path, cand_path = d / "discovery.json", d / "candidates.json"
        if not (d.is_dir() and disc_path.exists() and cand_path.exists()):
            continue
        disc = json.loads(disc_path.read_text())
        out.append({"district_id": disc["district_id"], "name": disc["name"],
                    "state": disc["state"], "domain": disc.get("domain", ""), "dir": d})
    return out


def load_batch_any(batch_ref: str) -> dict:
    """Accept either a batch receipt path or a bare batch_id (resolved under paths.QUEUE_DIR)."""
    p = Path(batch_ref)
    if not p.exists():
        p = paths.QUEUE_DIR / (batch_ref if batch_ref.endswith(".json") else f"{batch_ref}.json")
    if not p.exists():
        raise SystemExit(f"batch not found: {batch_ref} (looked at {p})")
    return json.loads(p.read_text())


def find_batch_districts(batch: dict) -> list:
    """The batch's districts READY for processing -- on disk with captures.json + discovery.json
    (C4.find_districts requires both). Districts still awaiting capture naturally drop out here (and
    show as `awaiting_capture` in status)."""
    ids = {d["district_id"] for d in batch["districts"]}
    return [d for d in C4.find_districts(RAW_DIR) if d["district_id"] in ids]


def candidate_count(ddir: Path) -> int:
    """Number of capture-plan URLs in a district's candidates.json (0 if empty/absent/unreadable).
    Zero == Stage 2 found no links (district_outcome `manual_flag_all`) == nothing was ever captured ==
    nothing for Stage 4 to process. The authoritative terminal signal: a no-link district never reaches
    Stage 4 and is denominator-excluded (processable = total - no-links)."""
    cf = ddir / "candidates.json"
    try:
        return len(json.loads(cf.read_text()).get("candidates", []))
    except (json.JSONDecodeError, OSError, AttributeError, TypeError):
        return 0


def _load_processed(ddir: Path) -> list:
    """One parse of a district's processed.json ([] if absent/unreadable/not-a-list) -- the
    single reader the count and winning-sources derivations share, so status_for_batch reads
    the file once per district instead of twice (#347/#348 review)."""
    try:
        docs = json.loads((ddir / "processed.json").read_text())
    except (json.JSONDecodeError, OSError, TypeError):
        return []
    return docs if isinstance(docs, list) else []


def _winning_from(docs: list) -> list:
    """Sources of every USABLE representation -- the tool-effectiveness signal (which
    harvesters/OCR are yielding usable text; governance §11f / STAGE4 §4 user story).
    #348 (review-completed): tolerate a malformed TOP-LEVEL entry (null / non-dict) as well
    as a malformed texts[] entry -- either can 500 the batch status endpoint otherwise."""
    return [t["source"] for doc in docs if isinstance(doc, dict)
            for t in (doc.get("texts") or [])
            if isinstance(t, dict) and t.get("usable") and t.get("source")]


def _disk_doc_count(ddir: Path) -> int:
    """Record count in a district's processed.json (0 if absent/unreadable) -- the freshness
    signal the #347 self-heal compares against the processed_doc cache row count."""
    return len(_load_processed(ddir))


def winning_sources(ddir: Path) -> list:
    """Read-off-disk convenience wrapper (the per-text `source` is NOT in the live
    processed_doc cache, which carries only n_texts + the doc-level usable flag)."""
    return _winning_from(_load_processed(ddir))


# ----------------------------------------------------------------- status / observability (reads the DB)
def status_for_batch(batch: dict) -> dict:
    """Read-only Stage-4 observability for a batch, FROM THE DB cross-stage cache (the working store the
    Stage-4 finish hook keeps fresh). Per district, one of these states:
      - `awaiting_discovery` — no discovery yet (not Stage-2-complete on disk)
      - `manual_flag_all`    — discovered but ZERO links (terminal at Stage 2; never captured/processed)
                               — the SAME label every stage uses, sourced from the candidate count
      - `awaiting_capture`   — has links, captured? no — Stage 3 not done yet (the upstream gate here)
      - `todo`               — captured, not processed yet
      - `failed`             — a process error left no processed.json (retriable; re-run)
      - `done`               — processed; outcome (processed_all/partial/no_usable_text_any) + doc counts
    Batch-level: a rollup + the usable-representations-by-tool distribution. SELF-HEALING like Stage 3: a
    processed district whose rows aren't in the cache yet (pre-hook / DB-down run) is ingested on view."""
    ids = [d["district_id"] for d in batch["districts"]]
    ondisk = {d["district_id"]: d for d in stage2_complete(RAW_DIR)}   # Stage-2-complete: id -> {dir,...}
    cand_n = {did: candidate_count(dk["dir"]) for did, dk in ondisk.items()}
    # A REDO BATCH IS BATCH-SCOPED (#647) — see the Stage-3 twin for the full reasoning. `stage4.js`
    # gates its Run control on `retriable > 0` exactly as Stage 3 does, so the same disk rule hid the
    # same button. Ordinary batches keep the disk rule byte-for-byte.
    #
    # BOTH sets are scoped, not just `processed`. `captured` is this stage's UPSTREAM GATE (Stage 3
    # still owes the district), so leaving it on disk state would tell a redo district it is ready to
    # process while its re-capture has not happened — reading `todo` when the honest answer is
    # `awaiting_capture`. As at Stage 3, one variable feeds both the loop and `done_ids`.
    #
    # #671: the helper asks for a stage OUTCOME after this batch's dispatch, not merely the dispatch.
    # THIS STAGE CARRIED THE WHOLE MEASURED FOOTPRINT — 7 districts across batch_00024/26/27/29 were
    # dispatched to Stage 4 on 2026-07-22, never completed, and had been rendering `done` with a prior
    # run's doc counts ever since (`3805460`'s dated 2026-06-24). With `todo == failed == 0`,
    # stage4.js:87 replaces the Run control with "All processable districts processed." — so the false
    # `done` also removed the means of correcting it. They now read `todo` and are runnable again.
    captured = {did for did, dk in ondisk.items() if (dk["dir"] / "captures.json").exists()}
    processed = {did for did, dk in ondisk.items() if (dk["dir"] / "processed.json").exists()}
    #
    # #886 asked for these two calls to be merged into one query. MEASURED AND DECLINED: one call
    # is 1.5ms at 9 districts and 2.0ms at all 175 (the window subquery scales flat), against a
    # ~43ms full status render — the second call is ~3% of the request. Merging costs more than it
    # saves: `completed_by_batch` would have to return per-stage sets, so the ONE home for the rule
    # (REQ-182) grows a polymorphic return or a second entry point, and the two calls answer
    # genuinely different questions — the UPSTREAM GATE vs. this stage's own done-ness — which
    # merging would couple. Re-open if the render itself becomes slow; the predicate is not why.
    if BT.redoes_attempted(batch):
        captured &= DS.completed_by_batch(batch["batch_id"], "capture", ids)
        processed &= DS.completed_by_batch(batch["batch_id"], "process", ids)

    # Process FAILURES (a tool/IO crash) write a `failed` process event with no stage number — so
    # without this they read as `todo`, indistinguishable from "not attempted". This comment used to
    # assert a failure "leaves NO processed.json" — the exact claim #670 falsified at Stage 3 (a late
    # kill can land after the artifact write), and the seeded twin test proved this stage carried the
    # same latent bug. The rule is now a VETO on every batch type, applied to BOTH sets: a
    # failed-latest `process` event withdraws `done` (retriable), and a failed-latest `capture` event
    # withdraws the UPSTREAM GATE (`awaiting_capture`, never a Run button over a known-bad capture).
    # gov_db outranks the artifact (epic #723's frame); no-events districts keep the disk rule
    # byte-for-byte. Pin: test_670_failed_latest_events_veto_disk_state_on_an_ordinary_batch.
    failed_procs: dict = {}
    failed_caps: set = set()
    with gdb.session_scope() as con:
        CI.ensure_cache_schema(con)
        for r in con.execute(text(
                """SELECT DISTINCT ON (district_id) district_id, event_type, note
                   FROM state_event WHERE stage_name = 'process' AND district_id = ANY(:ids)
                   ORDER BY district_id, event_id DESC"""), {"ids": ids or [""]}).mappings():
            if r["event_type"] == "failed":
                failed_procs[r["district_id"]] = r["note"]
        for r in con.execute(text(
                """SELECT DISTINCT ON (district_id) district_id, event_type
                   FROM state_event WHERE stage_name = 'capture' AND district_id = ANY(:ids)
                   ORDER BY district_id, event_id DESC"""), {"ids": ids or [""]}).mappings():
            if r["event_type"] == "failed":
                failed_caps.add(r["district_id"])
    processed -= set(failed_procs)
    captured -= failed_caps
    done_ids = [d["district_id"] for d in batch["districts"] if d["district_id"] in processed]

    with gdb.session_scope() as con:
        cached_counts = {r[0]: r[1] for r in con.execute(text(
            "SELECT district_id, COUNT(*) FROM processed_doc WHERE district_id = ANY(:ids) "
            "GROUP BY district_id"), {"ids": done_ids or [""]})}
    # ONE processed.json parse per done district, shared by the self-heal count check and the
    # winning-sources rollup below (review: the two used to each read the same file).
    disk_docs = {did: _load_processed(ondisk[did]["dir"]) for did in done_ids}
    for did in done_ids:
        # self-heal (#347): ingest when the cache row count doesn't MATCH disk, not only when it's
        # zero -- a follow-up redo that rewrote processed.json while the best-effort finish-hook
        # ingest failed used to leave stale prior-run rows the existence check skipped forever.
        if cached_counts.get(did, 0) != len(disk_docs[did]):
            CI.cache_processed(ondisk[did]["dir"], did)

    rows_by_did: dict = {}
    with gdb.session_scope() as con:
        for r in con.execute(text(
                "SELECT district_id, hash, url, usable FROM processed_doc WHERE district_id = ANY(:ids)"),
                {"ids": done_ids or [""]}).mappings():
            rows_by_did.setdefault(r["district_id"], []).append(dict(r))

    districts, sources = [], Counter()
    for d in batch["districts"]:
        did = d["district_id"]
        row = {"district_id": did, "name": d["name"], "state": d.get("state", ""),
               "domain": d.get("domain", ""), "outcome": None, "n_docs": 0, "n_usable": 0,
               "n_not_usable": 0}
        if did not in ondisk:
            districts.append({**row, "status": "awaiting_discovery"})
            continue
        if cand_n.get(did, 0) == 0:          # discovered, no links -> terminal manual_flag_all
            districts.append({**row, "status": "manual_flag_all", "outcome": "manual_flag_all"})
            continue
        if did not in captured:              # has links but not captured yet -> Stage 3 still owes it
            districts.append({**row, "status": "awaiting_capture"})
            continue
        if did not in processed:
            if did in failed_procs:          # process errored -> failed (retriable), not todo
                districts.append({**row, "status": "failed", "outcome": "failed",
                                  "error": (failed_procs[did] or "")[:300]})
            else:
                districts.append({**row, "status": "todo"})
            continue
        docs = rows_by_did.get(did, [])
        n_usable = sum(1 for c in docs if c["usable"])
        # Same three-way rollup shape as compute_outcome(): zero docs (all captures were ok:false) reads
        # as no_usable_text_any, matching process_stage4.
        outcome = ("no_usable_text_any" if n_usable == 0 else
                   "processed_all" if n_usable == len(docs) else "processed_partial")
        for src in _winning_from(disk_docs.get(did) or []):
            sources[src] += 1
        districts.append({**row, "status": "done", "outcome": outcome, "n_docs": len(docs),
                          "n_usable": n_usable, "n_not_usable": len(docs) - n_usable})

    return {"districts": districts, "rollup": _rollup(districts), "sources": sources.most_common()}


def _rollup(districts: list) -> dict:
    done = [d for d in districts if d["status"] == "done"]
    flagged = sum(1 for d in districts if d["status"] == "manual_flag_all")
    total = len(districts)
    return {
        "total": total,
        "done": len(done),
        "manual_flag_all": flagged,
        "todo": sum(1 for d in districts if d["status"] == "todo"),
        # process failures — retriable; NOT counted as resolved
        "failed": sum(1 for d in districts if d["status"] == "failed"),
        "awaiting_capture": sum(1 for d in districts if d["status"] == "awaiting_capture"),
        "awaiting_discovery": sum(1 for d in districts if d["status"] == "awaiting_discovery"),
        # resolved = processed OR terminally flagged; the batch's Stage-4 is complete when resolved==total
        "resolved": len(done) + flagged,
        "processed_all": sum(1 for d in done if d["outcome"] == "processed_all"),
        "processed_partial": sum(1 for d in done if d["outcome"] == "processed_partial"),
        "no_usable_text_any": sum(1 for d in done if d["outcome"] == "no_usable_text_any"),
        "n_docs": sum(d["n_docs"] for d in done),
        "n_usable": sum(d["n_usable"] for d in done),
        "n_not_usable": sum(d["n_not_usable"] for d in done),
    }


# ----------------------------------------------------------------------------------- the batch run
def run_batch(batch: dict, *, actor: str = "auto:stage4", on_event=None) -> dict:
    """Deterministic Stage 4 (Process) for a batch: reconcile (filesystem is truth; a
    registry-ahead-of-disk CONTROL FAILURE -- or a captures.json file-existence mismatch -- raises
    SystemExit and halts), then per todo district run the local harvesters IN-PROCESS via
    `C4.finish_district` (process records -> write processed.json -> state_event + DB cache upsert).
    SEQUENTIAL (one registry writer, no race). `on_event(kind, payload)` feeds the console job board.

    Unlike Stage 2/3 there is no injectable `_run`: the work is plain in-process Python, so tests drive
    `run_batch` against real (tiny) on-disk captures rather than a fake subprocess.

    `batch` is the resolved working-store dict ({batch_id, districts:[{district_id,name,state,...}]}) —
    the caller passes it from the DB (the console) or the receipt (the CLI)."""
    batch_id = batch["batch_id"]
    with gdb.session_scope() as _con:      # #168: never run a stage on a terminal abandoned batch
        BG.assert_runnable(_con, batch_id)

    def emit(kind, **payload):
        if on_event:
            on_event(kind, {"batch_id": batch_id, **payload})

    # Per-district saves defer the district_status.json regeneration (export=False; issue #49) — one
    # explicit DS.export() at run end (in a finally, so a crash still exports the committed events).
    try:
        districts = find_batch_districts(batch)
        registry = DS.load()
        # Filesystem truth. Registry-ahead-of-disk = CONTROL FAILURE -> SystemExit (unchanged);
        # a captures.json/disk mismatch quarantines JUST that district (#78) -- recorded as a
        # `failed` process event (so status shows it, retriable after investigation) with a
        # distinct `inconsistent` outcome in the results, while the rest of the batch runs.
        todo, skipped, quarantined = C4.reconcile(districts, registry,
                                                  redo=BT.redoes_attempted(batch), batch_id=batch_id)
        results = []
        for q in quarantined:
            problems = "; ".join(q.get("inconsistency") or [])
            DS.record_stage(registry, q["district_id"], q["name"], q["state"], stage_name="process",
                            event_type="failed", actor=actor, batch_id=batch_id,
                            notes=f"inconsistent: {problems[:200]}")
            results.append({"district_id": q["district_id"], "name": q["name"],
                            "outcome": "inconsistent", "error": problems[:200]})
            emit("failed", district_id=q["district_id"], name=q["name"],
                 error=f"inconsistent: {problems[:200]}")
        DS.save(registry, export=False)
        emit("reconciled", todo=[d["district_id"] for d in todo],
             skipped=[d["district_id"] for d in skipped],
             quarantined=[d["district_id"] for d in quarantined])
        if not todo:
            return {"batch_id": batch_id, "todo": 0, "skipped": len(skipped), "results": results}

        registry = DS.load()
        for d in todo:
            DS.record_stage(registry, d["district_id"], d["name"], d["state"], stage_name="process",
                            event_type="dispatched", actor=actor, batch_id=batch_id)
            emit("dispatched", district_id=d["district_id"], name=d["name"])
        DS.save(registry, export=False)

        for d in todo:
            did = d["district_id"]
            try:
                registry = DS.load()
                # batch_id stamps the stage=4 completion event (#647) — see the Stage-3 twin.
                outcome = C4.finish_district(d, registry, batch_id)   # + processed.json + DB cache
                DS.save(registry, export=False)
                results.append({"district_id": did, "name": d["name"], "outcome": outcome})
                emit("completed", district_id=did, name=d["name"], outcome=outcome)
            except SystemExit:
                raise   # CONTROL FAILURE -- never swallow
            except Exception as e:
                registry = DS.load()
                DS.record_stage(registry, did, d["name"], d["state"], stage_name="process",
                                event_type="failed", actor=actor, batch_id=batch_id,
                                notes=f"{type(e).__name__}: {str(e)[:200]}")
                DS.save(registry, export=False)
                results.append({"district_id": did, "name": d["name"], "outcome": "error",
                                "error": f"{type(e).__name__}: {str(e)[:200]}"})
                emit("failed", district_id=did, name=d["name"], error=str(e)[:200])
        return {"batch_id": batch_id, "todo": len(todo), "skipped": len(skipped), "results": results}
    finally:
        DS.export()   # one full district_status.json regeneration per run (issue #49)


def main():
    ap = argparse.ArgumentParser(description="Stage 4 (Process) batch runner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="process an approved+captured batch (in-process local harvesters)")
    p.add_argument("batch", help="batch_id or path to batch_NNNNN.json receipt")
    p.add_argument("--actor", default="ian")
    p.add_argument("--batch-file",
                    help="path to a JSON file holding the already-resolved batch dict — used by the "
                         "console's isolated-subprocess call (#608); skips load_batch_any entirely")
    a = ap.parse_args()
    if a.cmd == "run":
        if a.batch_file:
            batch = json.loads(Path(a.batch_file).read_text())
        else:
            batch = load_batch_any(a.batch)   # CLI loads the receipt; the console passes a DB-resolved dict
        # One JSON line per event/outcome, flushed immediately -- the console parent (#608) parses this
        # stream live rather than waiting for the process to exit. `[kind] {...}` for progress events;
        # exactly one terminal line ([summary]/[control_failure]/[error]) is printed before this
        # process ends, so the parent always has a clear, single place to look for the final outcome.
        try:
            summary = run_batch(batch, actor=a.actor,
                                on_event=lambda k, p: print(f"[{k}] " + json.dumps(p), flush=True))
        except SystemExit as e:
            print("[control_failure] " + json.dumps({"detail": str(e)}), flush=True)
            raise
        except Exception as e:
            print("[error] " + json.dumps({"detail": f"{type(e).__name__}: {e}"}), flush=True)
            raise SystemExit(1)
        print("[summary] " + json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
