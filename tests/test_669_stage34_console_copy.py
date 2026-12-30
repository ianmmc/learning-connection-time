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
      contains(c) { return this._set.has(c); },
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
const batchType = cfg.batchType || "first-run";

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
      return okJson([
        { batch_id: "batch_A", batch_type: batchType, status: "approved", n_districts: 3, nces_year: "2024-25", progress: {} },
        { batch_id: "batch_B", batch_type: batchType, status: "approved", n_districts: 3, nces_year: "2024-25", progress: {} },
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
          const fn = () => r(okJson({ batch_id: "batch_A", batch_type: batchType, redo_attempted: false }));
          releaseQueueA = fn;
          queueAReleasers.push(fn);
        });
      }
      return okJson({ batch_id: "batch_A", batch_type: batchType, redo_attempted: cfg.redoAttempted });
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
@pytest.mark.parametrize("batch_type", sorted(BT.BATCH_TYPES))
@pytest.mark.parametrize("redo_attempted", [False, True])
def test_confirm_dialog_branches_on_server_redo_attempted(stage, endpoint, batch_type, redo_attempted):
    """Ordinary vs redo copy must track server `redo_attempted` across every BT.BATCH_TYPES value
    (including follow-up/False and benchmark/False), never deriving redo from batch_type."""
    res = _run_pane(stage, batchType=batch_type, redoAttempted=redo_attempted)

    assert len(res["confirms"]) == 1
    msg = res["confirms"][0]
    assert "batch_A" in msg
    assert res["posts"] == [f"/api/{endpoint}/batch_A/run"]

    if stage == 3:
        assert "Previously successful URLs can be reused." in msg
        assert "Fetches and persists every candidate page" not in msg
        if redo_attempted:
            assert "This is a redo batch:" in msg
            assert "not skipped" in msg
            assert "Already-captured districts are skipped." not in msg
        else:
            assert "Already-captured districts are skipped." in msg
            assert "redo batch" not in msg.lower()
            assert "not skipped" not in msg.lower()
    else:
        assert "Runs local text extraction and OCR where applicable on successful captures." in msg
        assert "Runs every local text harvester" not in msg
        assert "against each captured page" not in msg
        if redo_attempted:
            assert "This is a redo batch:" in msg
            assert "re-processed in full (not skipped)" in msg
            assert "Already-processed districts are skipped." not in msg
        else:
            assert "Already-processed districts are skipped." in msg
            assert "redo batch" not in msg.lower()
            assert "not skipped" not in msg.lower()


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


_VIEW_SWITCH_VM_DRIVER = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const cfg = JSON.parse(process.argv[1]);
const staticDir = cfg.staticDir;
const startStage = cfg.startStage;
const otherStage = startStage === 3 ? 4 : 3;

const elements = {};
function makeEl(id) {
  const listeners = {};
  return {
    id,
    value: "",
    style: {},
    _html: "",
    children: [],
    dataset: {},
    className: "",
    isConnected: true,
    disabled: false,
    classList: {
      _set: new Set(),
      toggle(c, on) { if (on) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    onclick: null,
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent(ev) { (listeners[ev] || []).forEach((fn) => fn()); },
    appendChild(c) { this.children.push(c); return c; },
    querySelector(sel) {
      if (sel === ".q-left") return elements[`${id} .q-left`] || (elements[`${id} .q-left`] = makeEl(`${id} .q-left`));
      return null;
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      for (const st of [3, 4]) {
        if (id === `#stage${st}view`) {
          elements[`#s${st}-list`] = makeEl(`#s${st}-list`);
          elements[`#s${st}-detail`] = makeEl(`#s${st}-detail`);
        }
        if (id === `#s${st}-detail`) {
          const runId = `#s${st}-run`;
          if (elements[runId]) elements[runId].isConnected = false;
          if (this._html.includes(`id="s${st}-run"`)) {
            const btn = makeEl(runId);
            btn.disabled = new RegExp(`<button[^>]*id="s${st}-run"[^>]*\\bdisabled\\b`).test(this._html);
            elements[runId] = btn;
          } else {
            delete elements[runId];
          }
        }
      }
    },
  };
}

const sel = makeEl("#stageSelect");
sel.value = `stage${startStage}`;
elements["#stageSelect"] = sel;
elements["#progress"] = makeEl("#progress");
for (const k of ["stage1", "stage2", "stage3", "stage4", "stage5", "stage6", "stage7", "stage8", "settings"]) {
  elements[`#${k}view`] = makeEl(`#${k}view`);
}

const confirms = [];
const posts = [];
let signalAborted = false;
let releaseFirstQueueA = null;
let queueACalls = 0;

function okJson(obj) {
  return Promise.resolve({ ok: true, status: 200, statusText: "OK", json: () => Promise.resolve(obj) });
}
function statusPayload(id, stage) {
  return {
    batch_id: id, batch_status: "approved",
    rollup: {
      total: 3, done: 1, todo: 1, failed: 0, manual_flag_all: 0, awaiting_discovery: 0, awaiting_capture: 0,
      captured_all: 0, captured_partial: 1, capture_failed_all: 0, n_captures: 2, n_failed: 0, n_emergent: 0,
      processed_all: 1, processed_partial: 0, no_usable_text_any: 0, n_docs: 2, n_usable: 2, n_not_usable: 0,
    },
    districts: [], hosts: [], cms: [], sources: [], job: null,
  };
}

const sandbox = {
  console, setTimeout, clearTimeout, AbortController,
  setInterval: () => 1, clearInterval: () => {},
  CSS: { escape: (s) => s },
  alert: () => {},
  confirm: (m) => { confirms.push(m); return true; },
  fetch: (url, opts) => {
    const method = (opts && opts.method) || "GET";
    if (method === "POST") { posts.push(url); return okJson({ started: true }); }
    if (url === "/api/queue") {
      return okJson([
        { batch_id: "batch_A", batch_type: "first-run", status: "approved", n_districts: 3, nces_year: "2024-25", progress: {} },
        { batch_id: "batch_B", batch_type: "first-run", status: "approved", n_districts: 3, nces_year: "2024-25", progress: {} },
      ]);
    }
    if (url === "/api/queue/batch_A") {
      queueACalls++;
      if (queueACalls === 1) {
        if (opts && opts.signal && opts.signal.addEventListener) {
          opts.signal.addEventListener("abort", () => { signalAborted = true; }, { once: true });
        }
        return new Promise((r) => {
          releaseFirstQueueA = () => r(okJson({ batch_id: "batch_A", batch_type: "first-run", redo_attempted: false }));
        });
      }
      return okJson({ batch_id: "batch_A", batch_type: "first-run", redo_attempted: false });
    }
    if (url.startsWith("/api/capture/")) return okJson(statusPayload(url.split("/").pop(), 3));
    if (url.startsWith("/api/process/")) return okJson(statusPayload(url.split("/").pop(), 4));
    throw new Error("Unexpected fetch: " + method + " " + url);
  },
  document: {
    createElement: () => makeEl("div"),
    querySelector: (s) => elements[s] || null,
    querySelectorAll: (s) => {
      const m = /^#(s[34]-list) \.q-batch$/.exec(s);
      if (m) return (elements[`#${m[1]}`] && elements[`#${m[1]}`].children) || [];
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
vm.runInContext(fs.readFileSync(path.join(staticDir, "gate1.js"), "utf8"), sandbox);
vm.runInContext(fs.readFileSync(path.join(staticDir, "stage3.js"), "utf8"), sandbox);
vm.runInContext(fs.readFileSync(path.join(staticDir, "stage4.js"), "utf8"), sandbox);

const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms));
const extra = {};

(async () => {
  await tick();
  const startRows = elements[`#s${startStage}-list`].children;
  await startRows[0].onclick();
  const origBtn = elements[`#s${startStage}-run`];
  const pRun = origBtn.onclick();
  await tick();

  // Switch away via gate1.js's real #stageSelect change listener
  sel.value = `stage${otherStage}`;
  sel.dispatchEvent("change");
  await tick();
  const otherRows = elements[`#s${otherStage}-list`].children;
  await otherRows[1].onclick();

  if (cfg.mode === "leave_only") {
    releaseFirstQueueA();
    await pRun;
  } else if (cfg.mode === "leave_and_return") {
    // Switch back BEFORE releasing the old lookup
    sel.value = `stage${startStage}`;
    sel.dispatchEvent("change");
    await tick();
    const returnedBtn = elements[`#s${startStage}-run`];
    extra.disabledOnReturn = returnedBtn.disabled;
    releaseFirstQueueA();
    await pRun;
    extra.confirmsAfterOldRelease = confirms.length;
    extra.postsAfterOldRelease = posts.length;
    // Fresh click on the restored control must still work
    await returnedBtn.onclick();
  }

  process.stdout.write(JSON.stringify({ confirms, posts, signalAborted, extra }));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.parametrize("start_stage,endpoint", [(3, "capture"), (4, "process")])
def test_view_exit_invalidates_pending_run_and_restores_control_on_return(start_stage, endpoint):
    """Finding 1 regression: switching stages via gate1.js applyView invalidates a pending Run
    lookup in both directions, prevents revival if the user returns before it settles, and
    restores a still-eligible control on return."""
    leave_only = json.loads(subprocess.run(
        ["node", "-e", _VIEW_SWITCH_VM_DRIVER, json.dumps({
            "staticDir": str(STATIC), "startStage": start_stage, "mode": "leave_only",
        })],
        capture_output=True, text=True, check=True, timeout=15,
    ).stdout)
    assert leave_only["signalAborted"] is True
    assert leave_only["confirms"] == []
    assert leave_only["posts"] == []

    leave_return = json.loads(subprocess.run(
        ["node", "-e", _VIEW_SWITCH_VM_DRIVER, json.dumps({
            "staticDir": str(STATIC), "startStage": start_stage, "mode": "leave_and_return",
        })],
        capture_output=True, text=True, check=True, timeout=15,
    ).stdout)
    assert leave_return["signalAborted"] is True
    assert leave_return["extra"]["disabledOnReturn"] is False
    assert leave_return["extra"]["confirmsAfterOldRelease"] == 0
    assert leave_return["extra"]["postsAfterOldRelease"] == 0
    assert len(leave_return["confirms"]) == 1
    assert leave_return["posts"] == [f"/api/{endpoint}/batch_A/run"]
