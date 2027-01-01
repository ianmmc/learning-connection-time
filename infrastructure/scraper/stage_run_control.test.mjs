import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

for (const [stage, label] of [[2, "Discovery running…"], [3, "Capture running…"], [4, "Processing…"]]) {
  test(`Stage ${stage} obeys the server's batch run flag and polls the live feed`, async () => {
    const list = { appendChild(row) { this.row = row; } };
    const detail = { querySelectorAll: () => [] };
    const chip = {};
    const batch = { batch_id: "batch_915", status: "approved", progress: { total: 2 },
      run_in_flight: true };
    const job = { state: "running", events: [{ kind: "completed", name: "Fixture district" }] };
    const status = { batch_id: batch.batch_id, batch_status: batch.status, districts: [],
      rollup: { todo: 2, done: 0, total: 2, manual_flag_all: 0 }, job, run_in_flight: true };
    let poll, fail = false;
    const window = {
      LCT: { esc: String, api: async (path) => {
        if (path === "/api/queue") return [batch];
        if (fail) throw new Error("HTTP 500");
        return status;
      } },
    };
    const document = {
      querySelector: (sel) => ({
        [`#stage${stage}view`]: { querySelector: () => ({}) },
        [`#s${stage}-list`]: list, [`#s${stage}-detail`]: detail,
        [`#s${stage}-list .q-batch[data-id="${batch.batch_id}"] .q-batch-top .badge`]: chip,
      })[sel],
      querySelectorAll: () => [],
      createElement: () => ({ dataset: {} }),
    };
    const globals = { document, window, CSS: { escape: String },
      setTimeout(fn, ms) { if (ms === 3500) poll = fn; return fn; },
      clearTimeout(fn) { if (fn === poll) poll = null; } };
    const load = (name) => runInNewContext(readFileSync(new URL(
      `../acquisition/process_governance/static/${name}.js`, import.meta.url), "utf8"), globals);
    const { api } = window.LCT;
    load("common");
    window.LCT.api = api;
    load("outcomes");
    const progressBadge = window.progressBadge;
    const badgeFlags = [];
    window.progressBadge = (progress, name, running) => {
      badgeFlags.push(running);
      return progressBadge(progress, name, running);
    };
    window.attributionPanel = window.fidelityTriagePanel = () => {};
    load(`stage${stage}`);
    const flush = () => new Promise(setImmediate);
    const button = () => detail.innerHTML.match(new RegExp(`<button id="s${stage}-run"[^>]*>[^<]*`))[0];
    window[`initStage${stage}`]();
    await flush();
    const runningBadge = '<span class="badge badge-lavender">RUNNING</span>';
    assert.ok(list.row.innerHTML.includes(runningBadge), list.row.innerHTML);
    list.row.onclick();
    await flush();
    assert.match(button(), /run-anim" disabled/);
    assert.ok(button().endsWith(label));
    assert.match(detail.innerHTML, /Fixture district/);
    assert.ok(detail.innerHTML.includes(`<h2>${batch.batch_id} ${runningBadge}</h2>`));
    assert.deepEqual(badgeFlags, [true, true]);
    assert.equal(chip.outerHTML, runningBadge);

    // The lock still spans the other stages even when this pane no longer has a live feed.
    status.job = null;
    status.rollup.done = 1;
    poll();
    await flush();
    assert.match(button(), /run-anim" disabled>Batch running…/);
    assert.match(detail.innerHTML, /<b>1\/2/);

    status.run_in_flight = false;
    poll();
    await flush();
    assert.doesNotMatch(button(), /disabled|run-anim/);
    assert.match(chip.outerHTML, /1\/2/);
    assert.ok(detail.innerHTML.includes(`<h2>${batch.batch_id} ${chip.outerHTML}</h2>`));
    assert.equal(poll, null);

    status.run_in_flight = true;
    list.row.onclick();
    await flush();
    fail = true;
    poll();
    await flush();
    assert.match(detail.innerHTML, /HTTP 500/);
    assert.equal(poll, null);

    // A hidden pane does not poll; showing it again resumes polling for a batch still in flight.
    fail = false;
    list.row.onclick();
    await flush();
    assert.ok(poll);
    window[`leaveStage${stage}`]();
    assert.equal(poll, null);
    window[`initStage${stage}`]();
    await flush();
    assert.ok(poll);
  });

  test(`Stage ${stage}: a late failure for a batch no longer selected leaves the current batch polling`, async () => {
    const rows = [];
    const list = { appendChild(row) { rows.push(row); } };
    const detail = { querySelectorAll: () => [] };
    const mk = (id) => ({ batch_id: id, batch_status: "approved", districts: [],
      rollup: { todo: 2, done: 0, total: 2, manual_flag_all: 0 }, job: null, run_in_flight: true });
    let poll = null, rejectA;
    const window = {
      LCT: { esc: String, api: (path) => {
        if (path === "/api/queue") return Promise.resolve(["batch_A", "batch_B"].map((id) => (
          { batch_id: id, status: "approved", progress: { total: 2 }, run_in_flight: true })));
        if (path.endsWith("/batch_A")) return new Promise((_, rej) => { rejectA = () => rej(new Error("late A failure")); });
        return Promise.resolve(mk("batch_B"));
      } },
    };
    const document = {
      querySelector: (sel) => ({
        [`#stage${stage}view`]: { querySelector: () => ({}) },
        [`#s${stage}-list`]: list, [`#s${stage}-detail`]: detail,
      })[sel],
      querySelectorAll: () => [],
      createElement: () => ({ dataset: {} }),
    };
    const globals = { document, window, CSS: { escape: String },
      setTimeout(fn, ms) { if (ms === 3500) poll = fn; return fn; },
      clearTimeout(fn) { if (fn === poll) poll = null; } };
    const load = (name) => runInNewContext(readFileSync(new URL(
      `../acquisition/process_governance/static/${name}.js`, import.meta.url), "utf8"), globals);
    const { api } = window.LCT;
    load("common");
    window.LCT.api = api;
    load("outcomes");
    window.attributionPanel = window.fidelityTriagePanel = () => {};
    load(`stage${stage}`);
    const flush = () => new Promise(setImmediate);
    window[`initStage${stage}`]();
    await flush();
    rows[0].onclick();          // A: status request held
    await flush();
    rows[1].onclick();          // B: in flight, so the pane polls
    await flush();
    assert.ok(poll);
    rejectA();
    await flush();
    assert.ok(poll, "a failure for A must not stop polling for B");
    assert.doesNotMatch(detail.innerHTML, /late A failure/);
    assert.match(detail.innerHTML, /batch_B/);
  });
}
