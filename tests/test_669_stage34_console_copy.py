"""Regression pins for Issue #669 (Arm 1): Stage 3/4 console copy & cumulative labels.

Arm 1 covers two supervision-instrument defects in `stage3.js` and `stage4.js` (no endpoint or
computation changes):
  1a. The Run confirmation dialog must reflect the server's declared `redo_attempted` attribute
      (holding `batch_type` constant), name the captured batch id, abort if selection changes
      while awaiting batch detail, and fall back to neutral copy (never blocking Run) if batch
      detail fails to load.
  1b. Cumulative, all-time district totals (`n_captures`/`n_docs`, table columns, done-row error
      counts, host/CMS/tool panels) must be separated from batch-scoped progress and explicitly
      labeled cumulative all-time.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from infrastructure.acquisition.common import batch_types as BT

REPO = Path(__file__).resolve().parent.parent
STATIC = REPO / "infrastructure" / "acquisition" / "process_governance" / "static"

# Client JS must never re-derive redo behavior from batch_type or type literals; the server owns
# `BT.redoes_attempted(batch)` and exposes it as `redo_attempted` on `/api/queue/{batch_id}`.
# Built from live BT.BATCH_TYPES so a new batch type is automatically guarded too.
_TYPE_ALT = "|".join(re.escape(t) for t in sorted(BT.BATCH_TYPES))
_FORBIDDEN_REDO_DERIVATION = re.compile(
    rf"""(?:\.batch_type\s*[=!]==?)"""
    rf"""|(?:[=!]==?\s*['"`](?:{_TYPE_ALT})['"`])"""
    rf"""|(?:['"`](?:{_TYPE_ALT})['"`]\s*[=!]==?)"""
    rf"""|(?:\bcase\s+['"`](?:{_TYPE_ALT})['"`])"""
)

# Minimal Node VM harness that loads the real common.js + stage{3,4}.js and exercises click/fetch
# flows without touching the network or a real browser.
_VM_DRIVER = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const cfg = JSON.parse(process.argv[1]);
const staticDir = cfg.staticDir;
const stage = cfg.stage;
const stageEndpoint = stage === 3 ? "capture" : "process";
const viewId = `#stage${stage}view`;
const listId = `#s${stage}-list`;
const detailId = `#s${stage}-detail`;
const runId = `#s${stage}-run`;

const elements = {};
function makeEl(id) {
  return {
    id,
    _html: "",
    children: [],
    dataset: {},
    className: "",
    isConnected: true,
    disabled: false,
    classList: {
      _set: new Set(),
      toggle(c, on) { if (on) this._set.add(c); else this._set.delete(c); },
    },
    onclick: null,
    appendChild(c) { this.children.push(c); return c; },
    querySelector(sel) {
      if (sel === ".q-left") return elements[".q-left"] || (elements[".q-left"] = makeEl(".q-left"));
      return null;
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      if (id === viewId) {
        elements[listId] = makeEl(listId);
        elements[detailId] = makeEl(detailId);
      }
      if (id === detailId) {
        if (elements[runId]) elements[runId].isConnected = false;
        if (this._html.includes(`id="${runId.slice(1)}"`)) {
          const btn = makeEl(runId);
          btn.disabled = new RegExp(`<button[^>]*id="${runId.slice(1)}"[^>]*\\bdisabled\\b`).test(this._html);
          elements[runId] = btn;
        } else {
          delete elements[runId];
        }
      }
    },
  };
}
elements[viewId] = makeEl(viewId);

const trace = [];
const alerts = [];
const confirms = [];
const posts = [];
const queueGets = [];
let signalAborted = false;
let confirmAnswer = cfg.confirmAnswer !== undefined ? cfg.confirmAnswer : true;

function okJson(obj) {
  return Promise.resolve({ ok: true, status: 200, statusText: "OK", json: () => Promise.resolve(obj) });
}
function errJson(status, detail) {
  return Promise.resolve({ ok: false, status, statusText: "Err", json: () => Promise.resolve({ detail }) });
}
function statusPayload(id, completed = false) {
  return {
    batch_id: id,
    batch_status: "approved",
    rollup: {
      total: 3, done: completed ? 3 : 1, todo: completed ? 0 : 1, failed: completed ? 0 : 1, manual_flag_all: 0,
      awaiting_discovery: 0, awaiting_capture: 0,
      captured_all: completed ? 3 : 0, captured_partial: completed ? 0 : 1, capture_failed_all: 0,
      n_captures: 4, n_failed: 3, n_emergent: 0,
      processed_all: completed ? 3 : 1, processed_partial: 0, no_usable_text_any: 0,
      n_docs: 2, n_usable: 2, n_not_usable: 0,
    },
    districts: [
      {
        name: "Done Dist", state: "CA", domain: "done.org", status: "done",
        outcome: stage === 3 ? "captured_partial" : "processed_all",
        n_captures: 4, n_ok: 1, n_failed: 3, n_emergent: 0, errs: { timeout: 3 },
        n_docs: 2, n_usable: 2, n_not_usable: 0,
      },
      {
        name: "Fail Dist", state: "TX", domain: "fail.org", status: completed ? "done" : "failed",
        outcome: completed ? (stage === 3 ? "captured_all" : "processed_all") : "failed",
        error: completed ? null : "playwright crashed on nav",
        n_captures: 0, n_ok: 0, n_failed: 0, n_emergent: 0, errs: {},
        n_docs: 0, n_usable: 0, n_not_usable: 0,
      },
    ],
    hosts: [["example.org", 1]],
    cms: [["finalsite", 1]],
    sources: [["pdftotext", 2]],
    job: null,
  };
}

let releaseQueueA = null;
const queueAReleasers = [];
let releaseStatusA = null;
let releasePostA = null;
let statusACalls = 0;

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  AbortController,
  setInterval: () => 1,
  clearInterval: () => {},
  CSS: { escape: (s) => s },
  alert: (m) => { alerts.push(m); trace.push({ type: "alert", msg: m }); },
  confirm: (m) => { confirms.push(m); trace.push({ type: "confirm", msg: m }); return confirmAnswer; },
  fetch: (url, opts) => {
    const method = (opts && opts.method) || "GET";
    trace.push({ type: "fetch", method, url });
    if (method === "POST") {
      posts.push(url);
      if (cfg.scenario === "post_fail_current") return errJson(500, "boom");
      if (cfg.scenario === "post_fail_stale") {
        return new Promise((r) => { releasePostA = () => r(errJson(500, "boom")); });
      }
      return okJson({ started: true });
    }
    if (url === "/api/queue") {
      // Hold batch_type constant ("first-run") across batches so tests prove JS never infers redo
      // from batch_type.
      return okJson([
        { batch_id: "batch_A", batch_type: "first-run", status: "approved", n_districts: 3, nces_year: "2024-25", progress: {} },
        { batch_id: "batch_B", batch_type: "first-run", status: "approved", n_districts: 3, nces_year: "2024-25", progress: {} },
      ]);
    }
    if (url === `/api/${stageEndpoint}/batch_A`) {
      statusACalls++;
      if (cfg.scenario === "stale_status") {
        return new Promise((r) => { releaseStatusA = () => r(okJson(statusPayload("batch_A"))); });
      }
      if (cfg.scenario === "a_b_completed_a" && statusACalls >= 2) {
        return okJson(statusPayload("batch_A", true));
      }
      return okJson(statusPayload("batch_A"));
    }
    if (url === `/api/${stageEndpoint}/batch_B`) return okJson(statusPayload("batch_B"));
    if (url === "/api/queue/batch_A") {
      queueGets.push(url);
      if (opts && opts.signal && opts.signal.addEventListener) {
        opts.signal.addEventListener("abort", () => { signalAborted = true; }, { once: true });
      }
      if (cfg.scenario === "queue_503") return errJson(503, "offline");
      if (["switch_during_run", "a_b_completed_a", "rerender_during_run", "double_click_held", "timeout_late_response"].includes(cfg.scenario)) {
        return new Promise((r) => {
          const fn = () => r(okJson({ batch_id: "batch_A", batch_type: "first-run", redo_attempted: false }));
          releaseQueueA = fn;
          queueAReleasers.push(fn);
        });
      }
      return okJson({ batch_id: "batch_A", batch_type: "first-run", redo_attempted: cfg.redoAttempted });
    }
    throw new Error("Unexpected fetch: " + method + " " + url);
  },
  document: {
    createElement: () => makeEl("div"),
    querySelector: (sel) => elements[sel] || null,
    querySelectorAll: (sel) => {
      if (sel === `${listId} .q-batch`) return (elements[listId] && elements[listId].children) || [];
      return [];
    },
  },
  window: {},
};
sandbox.window = sandbox;
sandbox.window.fidelityTriagePanel = () => {};
sandbox.window.attributionPanel = () => {};
sandbox.window.progressBadge = () => "<span>prog</span>";
sandbox.window.outcomeBadge = (x) => `<span>${x}</span>`;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(staticDir, "common.js"), "utf8"), sandbox);
vm.runInContext(fs.readFileSync(path.join(staticDir, `stage${stage}.js`), "utf8"), sandbox);

const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms));
const extra = {};

(async () => {
  sandbox[`initStage${stage}`]();
  await tick();
  const rows = elements[listId].children;

  if (cfg.scenario === "stale_status") {
    const pA = rows[0].onclick();
    await tick();
    const pB = rows[1].onclick();
    await pB;
    releaseStatusA();
    await pA;
  } else if (cfg.scenario === "switch_during_run") {
    await rows[0].onclick();
    const runPromise = elements[runId].onclick();
    await tick();
    await rows[1].onclick();
    releaseQueueA();
    await runPromise;
  } else if (cfg.scenario === "a_b_completed_a") {
    await rows[0].onclick();
    const origBtn = elements[runId];
    const runPromise = origBtn.onclick();
    await tick();
    await rows[1].onclick();
    await rows[0].onclick();
    extra.hasRunButton = Boolean(elements[runId]);
    extra.origBtnConnected = origBtn.isConnected;
    extra.origBtnDisabled = origBtn.disabled;
    releaseQueueA();
    await runPromise;
    extra.origBtnDisabledAfter = origBtn.disabled;
  } else if (cfg.scenario === "rerender_during_run") {
    await rows[0].onclick();
    const origBtn = elements[runId];
    const runPromise = origBtn.onclick();
    await tick();
    await rows[0].onclick();   // re-renders A with a fresh Run button
    const newBtn = elements[runId];
    releaseQueueA();
    await runPromise;
    extra.origBtnConnected = origBtn.isConnected;
    extra.origBtnDisabled = origBtn.disabled;
    extra.newBtnDistinct = newBtn !== origBtn;
    extra.newBtnDisabled = newBtn.disabled;
  } else if (cfg.scenario === "double_click_held") {
    await rows[0].onclick();
    const btn = elements[runId];
    const p1 = btn.onclick();
    extra.disabledImmediately = btn.disabled;
    const p2 = btn.onclick();
    await tick();
    extra.queueGetsWhileHeld = queueGets.length;
    queueAReleasers.forEach((fn) => fn());
    await Promise.all([p1, p2]);
  } else if (cfg.scenario === "cancel_then_retry") {
    await rows[0].onclick();
    const btn = elements[runId];
    confirmAnswer = false;
    await btn.onclick();
    extra.disabledAfterCancel = btn.disabled;
    confirmAnswer = true;
    await btn.onclick();
  } else if (cfg.scenario === "post_fail_current") {
    await rows[0].onclick();
    const btn = elements[runId];
    await btn.onclick();
    extra.disabledAfterFail = btn.disabled;
  } else if (cfg.scenario === "post_fail_stale") {
    await rows[0].onclick();
    const origBtn = elements[runId];
    const pRun = origBtn.onclick();
    await tick();
    await rows[1].onclick();
    releasePostA();
    await pRun;
    extra.origBtnDisabledAfterStaleFail = origBtn.disabled;
  } else if (cfg.scenario === "timeout_late_response") {
    await rows[0].onclick();
    const t0 = Date.now();
    await elements[runId].onclick();
    extra.elapsedMs = Date.now() - t0;
    extra.confirmsAfterTimeout = confirms.length;
    extra.postsAfterTimeout = posts.length;
    releaseQueueA();   // late response arrives after timeout
    await tick(50);
  } else {
    await rows[0].onclick();
    if (cfg.clickRun !== false) await elements[runId].onclick();
  }

  process.stdout.write(JSON.stringify({
    alerts,
    confirms,
    posts,
    queueGets,
    signalAborted,
    extra,
    detailHtml: elements[detailId].innerHTML,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _run_pane(stage: int, **kwargs) -> dict:
    payload = {"staticDir": str(STATIC), "stage": stage, **kwargs}
    proc = subprocess.run(
        ["node", "-e", _VM_DRIVER, json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(proc.stdout)


@pytest.mark.parametrize("stage,endpoint", [(3, "capture"), (4, "process")])
def test_confirm_dialog_branches_on_server_redo_attempted(stage, endpoint):
    """Ordinary vs redo copy must track server `redo_attempted` with `batch_type` held constant.
    Swapping the two confirmation texts must fail both assertions."""
    ordinary = _run_pane(stage, redoAttempted=False)
    redo = _run_pane(stage, redoAttempted=True)

    assert len(ordinary["confirms"]) == 1
    assert len(redo["confirms"]) == 1
    ord_msg = ordinary["confirms"][0]
    redo_msg = redo["confirms"][0]

    assert "batch_A" in ord_msg and "batch_A" in redo_msg
    assert ordinary["posts"] == [f"/api/{endpoint}/batch_A/run"]
    assert redo["posts"] == [f"/api/{endpoint}/batch_A/run"]

    if stage == 3:
        assert "Already-captured districts are skipped." in ord_msg
        assert "redo batch" not in ord_msg.lower()
        assert "not skipped" not in ord_msg.lower()

        assert "This is a redo batch:" in redo_msg
        assert "not skipped" in redo_msg
        assert "Already-captured districts are skipped." not in redo_msg
        assert "Previously successful URLs can be reused." in redo_msg
        assert "Fetches and persists every candidate page" not in redo_msg
        assert "Fetches and persists every candidate page" not in ord_msg
    else:
        assert "Already-processed districts are skipped." in ord_msg
        assert "redo batch" not in ord_msg.lower()
        assert "not skipped" not in ord_msg.lower()

        assert "This is a redo batch:" in redo_msg
        assert "re-processed in full (not skipped)" in redo_msg
        assert "Already-processed districts are skipped." not in redo_msg


@pytest.mark.parametrize("stage", [3, 4])
def test_cancel_produces_zero_posts(stage):
    res = _run_pane(stage, redoAttempted=False, confirmAnswer=False)
    assert len(res["confirms"]) == 1
    assert res["posts"] == []


@pytest.mark.parametrize("stage", [3, 4])
def test_selection_switch_during_detail_fetch_aborts_run(stage):
    """Blocker regression: clicking A -> Run -> B before /api/queue/A resolves must never prompt
    for A and start B (nor start A after selection moved to B)."""
    res = _run_pane(stage, scenario="switch_during_run")
    assert res["confirms"] == []
    assert res["posts"] == []
    assert "batch_B" in res["detailHtml"]


@pytest.mark.parametrize("stage", [3, 4])
def test_return_to_completed_a_does_not_revive_superseded_run(stage):
    """Minor (1) regression: A -> Run (held) -> B -> completed A (no Run button) -> release A
    must not prompt or POST, and must never re-enable the detached control."""
    res = _run_pane(stage, scenario="a_b_completed_a")
    assert res["extra"]["hasRunButton"] is False
    assert res["extra"]["origBtnConnected"] is False
    assert res["extra"]["origBtnDisabled"] is True
    assert res["extra"]["origBtnDisabledAfter"] is True
    assert res["confirms"] == []
    assert res["posts"] == []
    expected_note = (
        "All capturable districts captured." if stage == 3 else "All processable districts processed."
    )
    assert expected_note in res["detailHtml"]


@pytest.mark.parametrize("stage", [3, 4])
def test_rerendered_run_control_invalidates_pending_click(stage):
    """Minor (1) regression: re-rendering A replaces its Run button and invalidates the pending
    Run click; releasing the old detail lookup produces zero prompts and zero POSTs."""
    res = _run_pane(stage, scenario="rerender_during_run")
    assert res["extra"]["origBtnConnected"] is False
    assert res["extra"]["origBtnDisabled"] is True
    assert res["extra"]["newBtnDistinct"] is True
    assert res["extra"]["newBtnDisabled"] is False
    assert res["confirms"] == []
    assert res["posts"] == []


@pytest.mark.parametrize("stage,endpoint", [(3, "capture"), (4, "process")])
def test_double_click_run_with_held_responses_sends_one_lookup_and_one_post(stage, endpoint):
    """Minor (2) regression: only one pending confirmation per pane; Run disables immediately on
    click, and two clicks with detail responses held yield one lookup and at most one POST."""
    res = _run_pane(stage, scenario="double_click_held")
    assert res["extra"]["disabledImmediately"] is True
    assert res["extra"]["queueGetsWhileHeld"] == 1
    assert res["queueGets"] == ["/api/queue/batch_A"]
    assert len(res["confirms"]) == 1
    assert res["posts"] == [f"/api/{endpoint}/batch_A/run"]


@pytest.mark.parametrize("stage,endpoint", [(3, "capture"), (4, "process")])
def test_cancel_and_failure_clear_pending_state_without_reenabling_stale_control(stage, endpoint):
    """Minor (2) regression: cancel or POST failure re-enables the active Run button, while a POST
    failure after switching away never re-enables the stale control."""
    cancelled = _run_pane(stage, scenario="cancel_then_retry", redoAttempted=False)
    assert cancelled["extra"]["disabledAfterCancel"] is False
    assert len(cancelled["confirms"]) == 2
    assert cancelled["posts"] == [f"/api/{endpoint}/batch_A/run"]

    failed_current = _run_pane(stage, scenario="post_fail_current", redoAttempted=False)
    assert failed_current["extra"]["disabledAfterFail"] is False
    assert len(failed_current["alerts"]) == 1

    failed_stale = _run_pane(stage, scenario="post_fail_stale", redoAttempted=False)
    assert failed_stale["extra"]["origBtnDisabledAfterStaleFail"] is True
    assert len(failed_stale["alerts"]) == 1


@pytest.mark.parametrize("stage,endpoint", [(3, "capture"), (4, "process")])
def test_stalled_detail_lookup_times_out_to_neutral_copy_and_ignores_late_response(stage, endpoint):
    """Minor (3) regression: a stalled /api/queue/{id} lookup aborts after ~3s, falls back to
    neutral copy, and a late response does not produce a second prompt."""
    res = _run_pane(stage, scenario="timeout_late_response")
    assert res["signalAborted"] is True
    assert 2500 <= res["extra"]["elapsedMs"] <= 5000
    assert res["alerts"] == []
    assert res["extra"]["confirmsAfterTimeout"] == 1
    assert res["extra"]["postsAfterTimeout"] == 1
    assert len(res["confirms"]) == 1
    msg = res["confirms"][0]
    assert "batch_A" in msg
    assert "skip" not in msg.lower(), f"neutral fallback must not claim skipping: {msg!r}"
    assert "redo batch" not in msg.lower(), f"neutral fallback must not claim redo: {msg!r}"
    assert res["posts"] == [f"/api/{endpoint}/batch_A/run"]


@pytest.mark.parametrize("stage", [3, 4])
def test_stale_status_response_does_not_overwrite_current_selection(stage):
    res = _run_pane(stage, scenario="stale_status")
    assert "<h2>batch_B " in res["detailHtml"]
    assert "<h2>batch_A " not in res["detailHtml"]


@pytest.mark.parametrize("stage,endpoint", [(3, "capture"), (4, "process")])
def test_queue_detail_503_falls_back_to_neutral_copy_and_allows_run(stage, endpoint):
    """Major regression: failing GET /api/queue/{id} must not block Run; fall back to neutral
    wording that makes no claim about skipping and allow the user to proceed."""
    res = _run_pane(stage, scenario="queue_503")
    assert res["alerts"] == []
    assert len(res["confirms"]) == 1
    msg = res["confirms"][0]
    assert "batch_A" in msg
    assert "skip" not in msg.lower(), f"neutral fallback must not claim skipping: {msg!r}"
    assert "redo batch" not in msg.lower(), f"neutral fallback must not claim redo: {msg!r}"
    assert res["posts"] == [f"/api/{endpoint}/batch_A/run"]


def test_stage3_cumulative_labels_and_error_scope():
    res = _run_pane(3, clickRun=False)
    html = res["detailHtml"]
    assert 'data-feat="s3-cumulative-rollup"' in html
    assert "Cumulative district totals (all-time, not this run only):" in html
    assert "<b>1/3 captured</b>" in html
    assert "1/3 captured</b>" in html.split('data-feat="s3-cumulative-rollup"')[0]
    assert "Captures (all-time)" in html
    assert "Hosting (final host of OK captures — cumulative all-time)" in html
    assert "CMS hint (cumulative all-time)" in html
    # Done row carries cumulative error counts prefixed with All-time; failed row stays distinct.
    assert '<td class="s3-errs">All-time: 3&nbsp;timeout</td>' in html
    assert '<td class="s3-errs"><span title="playwright crashed on nav">playwright crashed on nav…</span></td>' in html


def test_stage4_cumulative_labels():
    res = _run_pane(4, clickRun=False)
    html = res["detailHtml"]
    assert 'data-feat="s4-cumulative-rollup"' in html
    assert "Cumulative district totals (all-time, not this run only):" in html
    assert "<b>1/3 processed</b>" in html
    assert "1/3 processed</b>" in html.split('data-feat="s4-cumulative-rollup"')[0]
    assert "Docs (all-time)" in html
    assert "Usable representations by tool (cumulative all-time" in html


@pytest.mark.parametrize("filename", ["stage3.js", "stage4.js"])
def test_no_client_side_redo_derivation_from_batch_type(filename):
    js = (STATIC / filename).read_text(encoding="utf-8")
    assert not _FORBIDDEN_REDO_DERIVATION.search(js), (
        f"{filename} must not re-derive redo behavior from batch_type or batch-type literals"
    )


@pytest.mark.parametrize("snippet", [
    'if (q.batch_type === "follow-up") return redo;',
    "const isRedo = b.batch_type !== 'first-run';",
    'const isRedo = "follow-up" === batch.batch_type;',
    'switch (q.batch_type) { case "follow-up": return true; }',
    'if (type === `benchmark`) return true;',
])
def test_redo_derivation_guard_catches_client_side_batch_type_rules(snippet):
    assert _FORBIDDEN_REDO_DERIVATION.search(snippet)
