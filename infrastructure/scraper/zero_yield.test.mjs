import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

test("gate@5: individual and bulk actions use the actor and skip queued/exhausted districts", async () => {
  const src = readFileSync(new URL("../acquisition/process_governance/static/app.js", import.meta.url), "utf8");
  assert.match(src, /refreshZeroYield\(\);/);
  const fn = src.match(/async function refreshZeroYield\([\s\S]*?\n}/)[0];
  const rows = ["ZZ917A", "ZZ917B", "ZZ917C", "ZZ917D"].map((district_id, i) =>
    ({ district_id, name: "Fixture", pending: i === 2, status: ["", "", "Queued", "Exhausted"][i] }));
  const element = () => ({ children: [], appendChild(el) { this.children.push(el); return el; } });
  const queue = { ...element(), isConnected: true }, bulk = {};
  const head = { ...element(), dataset: { did: rows[0].district_id } };
  const document = { createElement: element, querySelectorAll: () => [] };
  const posts = [];
  const window = { LCT: { currentActor: () => "A & B", postJSON: ids => ids, api: async (url, ids) => {
    assert.equal(url, "/api/stage5/zero-yield" + (ids ? "?actor=A%20%26%20B" : ""));
    if (!ids) return rows;
    posts.push([...ids]);
    return {};
  } } };
  await runInNewContext(fn + "\nrefreshZeroYield(queue)", {
    queue, window, document, CSS: { escape: String }, alert: msg => assert.equal(msg, ""),
    $: selector => selector === "button" ? bulk : selector.includes("ZZ917A") ? head : null
  });
  assert.equal(queue.children.length, 4);
  assert.equal(queue.children[2].children[0].disabled, true);
  assert.equal(queue.children[3].children[0].disabled, true);
  assert.equal(queue.children[3].children[0].textContent, "Exhausted");
  const event = { stopPropagation() {} };
  head.children[0].onclick(event);
  queue.children[1].children[0].onclick(event);
  bulk.onclick();
  assert.deepEqual(posts, [["ZZ917A"], ["ZZ917B"], ["ZZ917A", "ZZ917B"]]);
});
