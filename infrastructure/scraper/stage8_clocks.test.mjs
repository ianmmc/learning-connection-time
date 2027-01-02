import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

for (const kind of ["council", "override", "hand-add"]) {
  test(`gate@8 re-enters the original ${kind} clock`, async () => {
    const hand = kind === "hand-add";
    const invalid = { kind, school: "Oak", band: "high", start_time: "8:00 AM", fact_id: hand ? null : 71 };
    const list = { appendChild(row) { this.row = row; } };
    const button = {};
    const detail = {
      querySelectorAll(selector) {
        const tag = this.innerHTML.match(/<button [^>]*>Re-enter<\/button>/)?.[0];
        if (!tag?.includes(selector.slice(1, -1))) return [];
        button.dataset = Object.fromEntries([...tag.matchAll(/data-(\w+)="([^"]*)"/g)].map(m => m.slice(1)));
        return [button];
      },
    };
    const document = {
      querySelector: s => ({ "#s8-list": list, "#s8-detail": detail })[s] || {},
      createElement: () => ({ dataset: {} }), querySelectorAll: () => [],
    };
    const answers = ["8:00:30", "15:00", ...(hand ? ["citation"] : []), "verified"];
    let post;
    const window = { prompt: () => answers.shift(), LCT: {
      esc: String, currentActor: () => "tester", postJSON: x => x,
      api: async (path, body) => {
        if (body) { post = { path, body }; return; }
        if (path.endsWith("/districts")) return [{ district_id: "D" }];
        if (path.endsWith("/withheld")) return [];
        return { closing_argument: { district_id: "D", negative_space: { invalid_clocks: [invalid] } } };
      },
    } };
    runInNewContext(readFileSync(new URL("../acquisition/process_governance/static/stage8.js",
      import.meta.url), "utf8"), { window, document });
    window.initStage8();
    await new Promise(resolve => setImmediate(resolve));
    await list.row.onclick();
    assert.match(detail.innerHTML, /8:00 AM/);
    await button.onclick();
    assert.equal(post.path, hand ? "/api/aggregate/human-add" : "/api/aggregate/override");
    assert.equal(post.body.start_time, "8:00:30");
    if (hand) {
      assert.equal(post.body.school, "Oak");
      assert.equal(post.body.band, "high");
    } else assert.equal(post.body.fact_id, 71);
  });
}
