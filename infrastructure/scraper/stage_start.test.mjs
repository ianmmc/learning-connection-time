import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const flush = () => new Promise(setImmediate);
const reply = (body, status = 200) => ({ ok: status === 200, status, json: async () => body });
const status = (id, running = false, todo = 1) => reply({
  batch_id: id, batch_status: "approved", districts: [], run_in_flight: running,
  rollup: { total: 1, todo, done: 1 - todo, manual_flag_all: 0 },
});

async function consoleFor(...stages) {
  const elements = {}, timers = new Map(), posts = [], gets = [], alerts = [], confirms = [];
  const window = { fidelityTriagePanel() {}, attributionPanel() {}, progressBadge: () => "" };
  let queueError;
  const globals = {
    window, CSS: { escape: String }, AbortController,
    alert: msg => alerts.push(msg), confirm: msg => !!confirms.push(msg),
    document: { querySelector: sel => elements[sel], querySelectorAll: () => [],
      createElement: () => ({ dataset: {} }) },
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; }, clearTimeout: fn => timers.delete(fn),
    fetch(url, opts) {
      if (url === "/api/queue" && queueError) return Promise.reject(queueError);
      if (url === "/api/queue") return Promise.resolve(reply(["A", "B"].map(batch_id => ({ batch_id, status: "approved" }))));
      if (url.startsWith("/api/queue/")) return Promise.resolve(reply({ redo_attempted: false }));
      return new Promise((resolve, reject) => {
        (opts?.method === "POST" ? posts : gets).push({ url, resolve, reject });
      });
    },
  };
  const load = name => runInNewContext(readFileSync(new URL(
    `../acquisition/process_governance/static/${name}.js`, import.meta.url), "utf8"), globals);
  load("common");
  const panes = {};
  for (const n of stages) {
    const prefix = "#s" + n + "-", rows = {};
    elements[`#stage${n}view`] = { querySelector() {} };
    elements[prefix + "list"] = { appendChild(row) { rows[row.dataset.id] = row; } };
    const detail = elements[prefix + "detail"] = {
      querySelectorAll: () => [],
      insertAdjacentHTML(where, html) {
        this.html = html + this.html;
        if (html.includes("Check status")) {
          elements[prefix + "check"] = { parentElement: { remove: () => {
            this.html = this.html.replace(html, "");
            delete elements[prefix + "check"];
          } } };
        }
      },
      set innerHTML(html) {
        this.html = html;
        for (const key of ["run", "check"]) {
          const sel = prefix + key;
          if (elements[sel]) elements[sel].isConnected = false;
          const tag = html.match(new RegExp('<button id="' + sel.slice(1) + '"[^>]*>'));
          elements[sel] = tag && { dataset: {}, isConnected: true, disabled: tag[0].includes("disabled") };
        }
      },
    };
    load("stage" + n);
    const pane = panes[n] = {
      select(id) { rows[id].onclick(); return gets.at(-1); },
      get run() { return elements[prefix + "run"]; },
      get check() { return elements[prefix + "check"]; },
      get html() { return detail.html; },
      async start() { if (!this.run.disabled) this.run.onclick(); await flush(); },
      leave: window["leaveStage" + n], show: window["initStage" + n],
    };
    pane.show();
    await flush();
    pane.select("A").resolve(status("A"));
    await flush();
  }
  async function advance(ms) {
    for (const [fn, delay] of [...timers]) {
      if (delay > ms) timers.set(fn, delay - ms);
      else { timers.delete(fn); fn(); }
    }
    await flush();
  }
  return { panes, posts, gets, alerts, confirms, advance, failQueue() { queueError = new Error("offline"); } };
}

for (const n of [2, 3, 4]) {
  test(`Stage ${n}: Check status works after re-entry even if the queue fails`, async () => {
    const { panes, gets, advance, failQueue } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    await advance(30000);
    p.leave();
    failQueue();
    p.show();
    await flush();
    p.check.onclick();
    assert.equal(gets.length, 2);
    gets[1].resolve(status("A"));
    await flush();
    assert.equal(p.run.disabled, false);
  });

  test(`Stage ${n}: returning to an unknown start clears another batch's error`, async () => {
    const { panes, posts } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    p.select("B").resolve(reply({ detail: "B failed" }, 500));
    await flush();
    assert.match(p.html, /B failed/);
    posts[0].reject(new TypeError("offline"));
    await flush();
    p.select("A");
    assert.match(p.html, /Start outcome unknown/);
    assert.doesNotMatch(p.html, /B failed/);
  });

  test(`Stage ${n}: unreadable 200 start response keeps Run locked until checked`, async () => {
    const { panes, posts, gets } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    posts[0].resolve({ ...reply({}), async json() { throw new SyntaxError("Truncated JSON"); } });
    await flush();
    assert.ok(p.run.disabled);
    assert.match(p.html, /Start outcome unknown/);
    assert.equal(gets.length, 1);
    p.check.onclick();
    gets[1].resolve(status("A"));
    await flush();
    assert.equal(p.run.disabled, false);
  });

  test(`Stage ${n}: a completed batch after timeout reports only current activity`, async () => {
    const { panes, gets, advance } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    await advance(30000);
    p.check.onclick();
    gets[1].resolve(status("A", false, 0));
    await flush();
    assert.ok(!p.run);
    assert.doesNotMatch(p.html, /did not register/);
    assert.match(p.html, /No run is currently in flight\./);
  });

  test(`Stage ${n}: old status success and error cannot undo completion`, async () => {
    const p = (await consoleFor(n)).panes[n];
    const first = p.select("A"), second = p.select("A");
    p.select("B").resolve(status("B"));
    p.select("A").resolve(status("A", false, 0));
    await flush();
    assert.ok(!p.run);
    const completed = p.html;
    first.resolve(status("A"));
    second.resolve(reply({ detail: "late error" }, 500));
    await flush();
    assert.equal(p.html, completed);
  });

  test(`Stage ${n}: slow polls serialize and a hung GET is visible`, async () => {
    const { panes, gets, advance } = await consoleFor(n);
    const p = panes[n];
    p.select("A").resolve(status("A", true));
    await flush();
    for (let i = 3; i <= 5; i++) {
      await advance(3500);
      await advance(5000);
      assert.equal(gets.length, i);
      gets.at(-1).resolve(status("A", true));
      await flush();
    }
    await advance(3500);
    await advance(30000);
    assert.match(p.html, /timed out/i);
  });

  test(`Stage ${n}: held start survives redraw and pane exit; only fresh idle unlocks`, async () => {
    const { panes, posts, gets, confirms, advance } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    p.select("A").resolve(status("A"));
    await flush();
    assert.ok(p.run.disabled);
    await p.start();
    p.leave();
    p.show();
    await flush();
    gets.at(-1).resolve(status("A"));
    await flush();
    assert.ok(p.run.disabled);
    await advance(1000);
    const old = p.select("A");
    await advance(29000);
    old.resolve(status("A"));
    await flush();
    assert.match(p.html, /Start outcome unknown/);
    assert.ok(p.run.disabled);
    p.check.onclick();
    gets.at(-1).resolve(reply({}, 500));
    await flush();
    assert.match(p.html, /Start outcome unknown/);
    assert.match(p.html, /500/);
    assert.ok(p.run.disabled);
    p.check.onclick();
    gets.at(-1).resolve(status("A"));
    await flush();
    assert.match(p.html, /No run is currently in flight\./);
    assert.doesNotMatch(p.html, /unknown/);
    assert.equal(p.run.disabled, false);
    assert.equal(posts.length, 1);
    await p.start();
    assert.equal(confirms.length, 2);
    assert.equal(posts.length, 2);
  });

  test(`Stage ${n}: timeout then running; late POST only refreshes`, async () => {
    const { panes, posts, gets, advance } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    await advance(30000);
    assert.match(p.html, /Check status/);
    p.check.onclick();
    gets.at(-1).resolve(status("A", true));
    await flush();
    assert.match(p.html, /run-anim/);
    assert.doesNotMatch(p.html, /unknown|No run is currently in flight/);
    posts[0].resolve(reply({}));
    await flush();
    assert.equal(gets.length, 3);
    assert.equal(posts.length, 1);
  });

  test(`Stage ${n}: late success checks status without another click or POST`, async () => {
    const { panes, posts, gets, advance } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    await advance(30000);
    assert.equal(gets.length, 1);
    posts[0].resolve(reply({}));
    await flush();
    assert.equal(gets.length, 2);
    assert.ok(p.run.disabled);
    gets[1].resolve(status("A", true));
    await flush();
    assert.match(p.html, /run-anim/);
    assert.doesNotMatch(p.html, /unknown/);
    assert.equal(posts.length, 1);
  });

  test(`Stage ${n}: a delayed list cannot poll a hidden pane; re-entry checks a lost start`, async () => {
    const { panes, posts, gets, advance } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    p.leave();
    p.show();
    p.leave();
    await advance(30000);
    assert.equal(gets.length, 1);
    p.show();
    await flush();
    assert.equal(gets.length, 2);
    assert.match(p.html, /Start outcome unknown/);
    gets[1].resolve(status("A"));
    await flush();
    assert.match(p.html, /No run is currently in flight\./);
    assert.equal(posts.length, 1);
  });

  test(`Stage ${n}: network failure follows A, HTTP rejection stays ordinary`, async () => {
    const { panes, posts, alerts } = await consoleFor(n);
    const p = panes[n];
    await p.start();
    p.select("B").resolve(status("B"));
    posts[0].reject(new TypeError("offline"));
    await flush();
    assert.doesNotMatch(p.html, /unknown/);
    await p.start();
    posts[1].resolve(reply({ detail: "busy" }, 409));
    await flush();
    assert.match(alerts[0], /409.*busy/);
    assert.equal(p.run.disabled, false);
    p.select("A").resolve(status("A"));
    await flush();
    assert.match(p.html, /No run is currently in flight\./);
  });
}

test("Two panes in one document keep independent start state", async () => {
  const { panes, posts, gets } = await consoleFor(3, 4);
  await panes[3].start();
  posts[0].reject(new TypeError("offline"));
  await flush();
  await panes[4].start();
  posts[1].resolve(reply({}));
  await flush();
  assert.equal(gets.at(-1).url, "/api/process/A");
  assert.match(panes[3].html, /Start outcome unknown/);
  assert.equal(posts.length, 2);
});
