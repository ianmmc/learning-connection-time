// #864 DOM sidecar (page.dom.json.gz) + #1126 anchors-before-removal. Drives a real headless Chromium
// against in-memory HTML (page.route().fulfill(), no network), through the PRODUCTION late read
// (lateDomRead -> buildDomSidecar), the same sequence captureInto runs.
//
// The parity table lives at tests/fixtures/dom_sidecar/parity_cases.json, shared with
// tests/test_dom_sidecar.py. For each case this suite checks that the sidecar's stored strings equal
// the flat files written from the same read, and that the sidecar matches the committed capture dir
// tests/fixtures/dom_sidecar/<name>/ (which the Python suite reads). Regenerate the committed dirs with
//   UPDATE_DOM_SIDECAR_FIXTURES=1 npm test
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, mkdirSync, mkdtempSync, rmSync, existsSync, readdirSync } from 'fs';
import { gunzipSync } from 'zlib';
import os from 'os';
import path from 'path';
import { fileURLToPath } from 'url';
import { chromium } from 'playwright';
import {
  lateDomRead, buildDomSidecar, writeDomSidecar, writeSegments, resolvePersistedText, segmentChrome,
  readAnchors, findEmergentLinks, DE_CHROME_LANDMARKS, DOM_SIDECAR_FILE, DOM_SIDECAR_VERSION,
  backfillSegmentsInto,
} from './capture_discovery.mjs';

const FIXTURES = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'tests', 'fixtures', 'dom_sidecar');
const { cases: CASES } = JSON.parse(readFileSync(path.join(FIXTURES, 'parity_cases.json'), 'utf8'));
const UPDATE = process.env.UPDATE_DOM_SIDECAR_FIXTURES === '1';
const FLAT = ['page.txt', 'page.main.txt', 'page.header.txt', 'page.footer.txt', 'page.nav.txt'];

async function loadFixture(page, html) {
  await page.route('**/*', (route) => {
    if (route.request().url().endsWith('/favicon.ico')) return route.fulfill({ status: 404 });
    return route.fulfill({ contentType: 'text/html', body: html });
  });
  await page.goto('https://fixture.test/', { waitUntil: 'load' });
}

let browser = null;
let skipReason = null;
before(async () => {
  try {
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  } catch (e) {
    if (process.env.CI) throw e;
    skipReason = `Chromium unavailable (${String(e).split('\n')[0]}); run: npx playwright install chromium`;
  }
});
after(async () => { if (browser) await browser.close(); });

async function withPage(t, fn) {
  if (!browser) return t.skip(skipReason);
  const page = await browser.newPage();
  try { await fn(page); } finally { await page.close(); }
}

// What captureInto writes for one capture, into `dir`: page.txt from the resolved late read, the
// segment files, and the sidecar. Returns the sidecar document.
async function captureLike(page, dir, { anchors = false } = {}) {
  const { lateOther, seg, segErr, anchors: a } = await lateDomRead(page, { anchors });
  const resolved = resolvePersistedText({ seg, lateOtherText: lateOther.text, earlyText: '' });
  writeFileSync(path.join(dir, 'page.txt'), resolved.text);
  writeSegments(dir, seg);
  const sidecar = buildDomSidecar({ seg, segErr, frames: lateOther.frames, textPhase: resolved.phase,
    finalUrl: page.url() });
  writeDomSidecar(dir, sidecar);
  return { sidecar, seg, anchors: a };
}

const readSidecar = (dir) => JSON.parse(gunzipSync(readFileSync(path.join(dir, DOM_SIDECAR_FILE))).toString('utf8'));
const readFlat = (dir) => Object.fromEntries(FLAT.filter((f) => existsSync(path.join(dir, f)))
  .map((f) => [f, readFileSync(path.join(dir, f), 'utf8')]));
// y is layout geometry and depends on the host's fonts, so it is left out of the fixture comparison.
const stable = (sc) => JSON.parse(JSON.stringify(sc, (k, v) => (k === 'y' ? undefined : v)));
const allNodes = (sc) => [sc.main_frame, ...sc.frames.map((f) => f.dom || {})].flatMap((d) => d.nodes || []);

for (const c of CASES) {
  test(`#864 parity [${c.name}]: sidecar strings equal the flat files and the committed capture dir`, async (t) => {
    await withPage(t, async (page) => {
      await loadFixture(page, c.html);
      const tmp = mkdtempSync(path.join(os.tmpdir(), 'lct-dom-'));
      try {
        const { sidecar } = await captureLike(page, tmp);
        const flat = readFlat(tmp);
        assert.equal(sidecar.status, 'ok');
        assert.equal(sidecar.version, DOM_SIDECAR_VERSION);
        // Property 8: the sidecar's full IS the persisted late read; main is a subset of full.
        const derivedPage = `\n${sidecar.main_frame.full}${sidecar.frames.map((f) => (f.absent ? '' : `\n${f.text}`)).join('')}`;
        assert.equal(derivedPage, flat['page.txt'], 'page.txt == "\\n" + full + frame texts');
        assert.equal(sidecar.main_frame.main, flat['page.main.txt'] || '');
        for (const line of sidecar.main_frame.main.split('\n').map((l) => l.trim()).filter(Boolean)) {
          assert.ok(sidecar.main_frame.full.includes(line), `main line absent from full: ${line}`);
        }
        for (const seg of ['header', 'footer', 'nav']) {
          assert.equal(sidecar.main_frame[seg], flat[`page.${seg}.txt`] || '');
        }
        // Visible nodes in a chrome landmark carry text the matching chrome string holds.
        const norm = (s) => s.replace(/\s+/g, ' ').toLowerCase();
        const lm = { header: 'header', banner: 'header', footer: 'footer', contentinfo: 'footer', nav: 'nav', navigation: 'nav' };
        for (const n of sidecar.main_frame.nodes.filter((x) => x.visible && lm[x.landmark])) {
          assert.ok(norm(sidecar.main_frame[lm[n.landmark]]).includes(norm(n.text)), `${n.text} not in ${lm[n.landmark]}`);
        }
        const hiddenText = allNodes(sidecar).filter((n) => !n.visible).map((n) => n.text).join('\n');
        for (const s of c.expect.hidden_panel_contains) {
          assert.ok(hiddenText.includes(s), `expected hidden text "${s}" recorded as a hidden node`);
          assert.ok(!flat['page.txt'].includes(s), `"${s}" must be absent from page.txt (innerText cannot see it)`);
        }
        const dir = path.join(FIXTURES, c.name);
        if (UPDATE) {
          rmSync(dir, { recursive: true, force: true });
          mkdirSync(dir, { recursive: true });
          for (const f of readdirSync(tmp)) writeFileSync(path.join(dir, f), readFileSync(path.join(tmp, f)));
        }
        assert.deepEqual(readFlat(dir), flat, `committed flat files for ${c.name} are stale (regenerate)`);
        assert.deepEqual(stable(readSidecar(dir)), stable(sidecar), `committed sidecar for ${c.name} is stale (regenerate)`);
      } finally {
        rmSync(tmp, { recursive: true, force: true });
      }
    });
  });
}

test('#864: hidden nodes carry their mechanism, text-transform and <option> are recorded per node', async (t) => {
  await withPage(t, async (page) => {
    const c = CASES.find((x) => x.name === 'hidden_panels');
    await loadFixture(page, c.html);
    const { seg } = await lateDomRead(page);
    const hiddenHow = (s) => seg.dom.hiders[seg.dom.nodes.find((n) => n.text.includes(s)).hidden];
    assert.equal(hiddenHow('Middle begins').how, 'display:none');
    assert.equal(hiddenHow('Middle begins').role, 'tabpanel');
    assert.equal(hiddenHow('Middle begins').controlled_by, 'tab');
    assert.equal(hiddenHow('Elementary School').how, 'display:none', 'plain display:none, not a tabpanel (P0: 56 of 177)');
    assert.equal(hiddenHow('Early release dismissal').how, 'details-closed');
    assert.equal(hiddenHow('Preschool').how, 'visibility');
    assert.equal(hiddenHow('Archived note').how, 'hidden-attr');
    assert.equal(seg.dom.nodes.find((n) => n.text.includes('High begins')).visible, true);
    assert.equal(seg.dom.paths[hiddenHow('Middle begins').path].endsWith('main:1>div:3'), true, 'paths are interned indices');

    const c2 = CASES.find((x) => x.name === 'transform_select_split');
    await loadFixture(page, c2.html);
    const r2 = await lateDomRead(page);
    const bell = r2.seg.dom.nodes.find((n) => n.text === 'bell schedule');
    assert.equal(bell.transform, 'uppercase', 'innerText says BELL SCHEDULE; the node keeps its source text + transform');
    assert.match(r2.seg.full, /BELL SCHEDULE/);
    assert.equal(r2.seg.dom.nodes.find((n) => n.text.startsWith('Late start')).option, true);
  });
});

test('#864: render facts record containers (repeated siblings, link density, iframe hosts)', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body><main>
      <ul class="feed"><li class="item"><a href="/a">News A</a></li><li class="item"><a href="/b">News B</a></li>
      <li class="item"><a href="/c">News C</a> <time>May 1</time></li></ul>
      <div class="grid"><div class="cell">x</div><div class="cell">y</div><div class="cell">z
      <iframe src="https://www.youtube.com/embed/1"></iframe></div></div></main></body></html>`);
    const { seg } = await lateDomRead(page);
    const ul = seg.dom.containers.find((k) => k.item_tag === 'li');
    assert.equal(ul.repeated, 3);
    assert.equal(ul.has_time, true);
    assert.ok(ul.link_density > 0.5, 'a link list is link-dense');
    const grid = seg.dom.containers.find((k) => k.item_tag === 'div');
    assert.deepEqual(grid.iframe_hosts, ['www.youtube.com']);
    assert.ok(seg.dom.iframes.some((f) => f.host === 'www.youtube.com'));
    assert.equal(seg.dom.nodes.find((n) => n.text === 'News A').container, seg.dom.containers.indexOf(ul));
  });
});

test('#864: three-valued absence -- a failed or timed-out read writes an explicit absent sidecar', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, '<!doctype html><html><body><main>Bell 8:00</main></body></html>');
    const hung = await lateDomRead(page, { segment: () => Promise.reject(new Error('segment timed out after 45000ms')) });
    assert.equal(hung.seg, null);
    const sc = buildDomSidecar({ seg: hung.seg, segErr: hung.segErr, frames: hung.lateOther.frames, textPhase: 'early' });
    assert.equal(sc.status, 'absent');
    assert.match(sc.reason, /timed out/);
    assert.equal(sc.main_frame, undefined, 'never a substitute: no early text is dressed up as the late read');
    const rejected = await lateDomRead(page, { segment: async () => null });
    assert.equal(buildDomSidecar({ seg: rejected.seg, segErr: rejected.segErr }).reason, 'segment read failed: segment evaluate rejected');
    const noFacts = buildDomSidecar({ seg: { full: 'x', main: 'x', header: '', footer: '', nav: '', dom: { error: 'boom' } } });
    assert.equal(noFacts.status, 'absent');
    assert.match(noFacts.reason, /render facts read failed: boom/);
  });
});

test('#864: the sidecar strings and the render facts come from ONE evaluate (same instant)', async (t) => {
  // A page that mutates itself on every animation frame / microtask: if the facts and innerText were
  // separate evaluates, the counter text in `full` and in the nodes could differ. Inside one
  // synchronous evaluate no page script runs between them, so they must agree.
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body><main><span id="c">TICK0</span></main><script>
      let i = 0; setInterval(() => { document.getElementById('c').textContent = 'TICK' + (++i); }, 1);
    </script></body></html>`);
    for (let k = 0; k < 5; k++) {
      const seg = await segmentChrome(page, DE_CHROME_LANDMARKS);
      const tick = seg.dom.nodes.find((n) => n.text.startsWith('TICK')).text;
      assert.ok(seg.full.includes(tick), `facts ${tick} vs full ${seg.full}`);
      assert.ok(seg.main.includes(tick), `facts ${tick} vs main ${seg.main}`);
    }
  });
});

test('#1126: a schedule link in the nav/footer reaches the emergent scan (anchors read before chrome removal)', async (t) => {
  await withPage(t, async (page) => {
    const html = `<!doctype html><html><body>
      <nav><a href="/bell-schedules">Bell Schedules</a></nav>
      <main><a href="/athletics">Athletics</a></main>
      <footer><a href="/daily-schedule">Daily Schedule</a></footer></body></html>`;
    await loadFixture(page, html);
    const { anchors, seg } = await lateDomRead(page, { anchors: true });
    assert.ok(seg, 'segmentation ran (and removed the chrome from the live DOM)');
    assert.deepEqual(findEmergentLinks(anchors), [
      'https://fixture.test/bell-schedules', 'https://fixture.test/daily-schedule']);
    // The defect, pinned: after segmentation the chrome links are gone from the live DOM, which is
    // what the scan used to read.
    assert.deepEqual(findEmergentLinks(await readAnchors(page)), []);
  });
});

// ----------------------------- PR #1166 review findings -----------------------------
const hiderOf = (dom, s) => {
  const n = dom.nodes.find((x) => x.text.includes(s));
  assert.ok(n, `no node with "${s}"`);
  return n.hidden === undefined ? null : dom.hiders[n.hidden];
};

test('#1167: a 25,000-node hidden subtree with aria-controls tabs reads fast (was 24.4 s)', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <div role="tablist"><button role="tab" aria-controls="big">Big</button></div>
      <main><p>Visible 8:00 AM</p><ul id="big" role="tabpanel" style="display:none"></ul></main>
      <script>
        const ul = document.getElementById('big');
        for (let i = 0; i < 25000; i++) {
          const li = document.createElement('li'); li.id = 'li' + i;
          const a = document.createElement('a'); a.href = '/p' + i; a.textContent = 'Item ' + i;
          li.appendChild(a); ul.appendChild(li);
        }
      </script></body></html>`);
    const t0 = Date.now();
    const { seg } = await lateDomRead(page);
    const ms = Date.now() - t0;
    assert.ok(seg, 'the segment read survived');
    assert.match(seg.full, /Visible 8:00 AM/);
    assert.ok(ms < 8000, `read took ${ms} ms`);
    const h = hiderOf(seg.dom, 'Item 24999');
    assert.equal(h.how, 'display:none');
    assert.equal(h.controlled_by, 'tab', 'the aria-controls lookup still resolves');
    assert.equal(seg.dom.hiders.length, 1, 'one hider for the whole subtree');
  });
});

test('#1167: an exhausted facts budget truncates the facts, never full/main (same evaluate)', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body><header>HEAD</header><main>
      ${Array.from({ length: 2000 }, (_, i) => `<p>Row ${i} 8:${String(i % 60).padStart(2, '0')}</p>`).join('')}
      </main></body></html>`);
    const seg = await segmentChrome(page, DE_CHROME_LANDMARKS, { factsBudgetMs: 0 });
    assert.equal(seg.dom.budget_exhausted, true);
    assert.ok(seg.dom.nodes.length < 2000, 'the facts stopped early');
    assert.match(seg.full, /Row 1999/, 'full is complete');
    assert.match(seg.main, /Row 1999/, 'main is complete');
    assert.doesNotMatch(seg.main, /HEAD/);
    const sc = buildDomSidecar({ seg });
    assert.equal(sc.status, 'ok', 'a budget-truncated read is still a measured sidecar');
  });
});

test('#1168: text inside a closed <details> child or a content-visibility:hidden subtree is hidden', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, CASES.find((x) => x.name === 'details_and_skipped_subtrees').html);
    const { seg } = await lateDomRead(page);
    assert.equal(hiderOf(seg.dom, 'Early release dismissal').how, 'details-closed');
    assert.equal(hiderOf(seg.dom, 'Skipped block').how, 'content-visibility');
    assert.equal(seg.dom.nodes.find((n) => n.text === 'Early release').visible, true, 'the summary renders');
  });
});

test('#1170: hidden text groups on the OUTERMOST hiding ancestor', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, CASES.find((x) => x.name === 'hidden_table').html);
    const { seg } = await lateDomRead(page);
    const e = seg.dom.nodes.find((n) => n.text === 'Elementary').hidden;
    assert.equal(e, seg.dom.nodes.find((n) => n.text === '8:50').hidden, 'cell label and cell time share one hider');
    assert.equal(seg.dom.paths[seg.dom.hiders[e].path], 'html:1>body:1>main:1>div:1');
    const m = seg.dom.nodes.find((n) => n.text === 'Middle').hidden;
    assert.equal(m, seg.dom.nodes.find((n) => n.text === '8:20').hidden, 'visibility: the hidden div, not each span');
    assert.equal(seg.dom.hiders[m].how, 'visibility');
  });
});

test('#1171: display:contents keeps its own landmark and visibility', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, CASES.find((x) => x.name === 'display_contents').html);
    const { seg } = await lateDomRead(page);
    assert.equal(seg.dom.nodes.find((n) => n.text === 'Menu link').landmark, 'nav');
    const ghost = seg.dom.nodes.find((n) => n.text.startsWith('Ghost'));
    assert.equal(ghost.visible, false);
    assert.equal(seg.dom.hiders[ghost.hidden].how, 'visibility');
  });
});

test('#1174 + #1180: <title>/<noscript> are non-body; media/canvas/object fallback is not visible', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, CASES.find((x) => x.name === 'non_body_and_fallback').html);
    const { seg } = await lateDomRead(page);
    assert.equal(hiderOf(seg.dom, 'Bell 8:00').how, 'non-body');
    assert.equal(hiderOf(seg.dom, 'Enable JS').how, 'non-body');
    for (const s of ['Video fallback', 'Canvas fallback', 'Textarea', 'Iframe fallback']) {
      assert.equal(hiderOf(seg.dom, s).how, 'replaced-content', s);
      assert.doesNotMatch(seg.full, new RegExp(s), `${s} is not in innerText`);
    }
    // <object> with no data renders its fallback, and innerText has it: it stays visible
    assert.match(seg.full, /Object fallback/);
    assert.equal(seg.dom.nodes.find((n) => n.text.startsWith('Object fallback')).visible, true);
    assert.equal(seg.dom.nodes.find((n) => n.text.startsWith('Visible')).visible, true);
  });
});

test('#1175: hitting the container cap is recorded', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body><nav>${
      Array.from({ length: 400 }, () => '<ul><li>a</li><li>b</li><li>c</li></ul>').join('')}</nav>
      <main><table><tr><td>1</td></tr><tr><td>2</td></tr><tr><td>3</td></tr></table></main></body></html>`);
    const { seg } = await lateDomRead(page);
    assert.equal(seg.dom.containers.length, 300);
    assert.equal(seg.dom.containers_truncated, true);
    await loadFixture(page, '<!doctype html><html><body><ul><li>a</li><li>b</li><li>c</li></ul></body></html>');
    assert.equal((await lateDomRead(page)).seg.dom.containers_truncated, false);
  });
});

test('#1179: an iframe with no src has an empty host, not the page host', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, CASES.find((x) => x.name === 'srcdoc_frame').html);
    const { seg } = await lateDomRead(page);
    assert.deepEqual(seg.dom.iframes.map((f) => f.host), ['']);
  });
});

test('#1178: readAnchors gives up on a wedged main thread instead of hanging the worker', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, '<!doctype html><html><body><a href="/bell">Bell</a></body></html>');
    await page.evaluate(() => { setTimeout(() => { const end = Date.now() + 3000; while (Date.now() < end) { /* wedge */ } }, 0); });
    const t0 = Date.now();
    assert.deepEqual(await readAnchors(page, { timeoutMs: 300 }), []);
    assert.ok(Date.now() - t0 < 2000, 'returned at the deadline, not after the wedge');
  });
});

test('#1173: backfill-segments re-reads segments without facts and marks an existing sidecar stale', async (t) => {
  await withPage(t, async (page) => {
    const html = CASES.find((x) => x.name === 'chrome_basic').html;
    const dir = mkdtempSync(path.join(os.tmpdir(), 'lct-bf-'));
    const fresh = mkdtempSync(path.join(os.tmpdir(), 'lct-bf-'));
    try {
      await loadFixture(page, html);
      await captureLike(page, dir);
      assert.equal(readSidecar(dir).status, 'ok');
      await loadFixture(page, html.replace('First bell 8:05 AM', 'First bell 8:15 AM'));
      const rec = { files: {} };
      await backfillSegmentsInto(page, dir, rec);
      assert.match(readFileSync(path.join(dir, 'page.main.txt'), 'utf8'), /8:15/);
      const sc = readSidecar(dir);
      assert.equal(sc.status, 'absent');
      assert.match(sc.reason, /superseded by backfill-segments/);
      assert.equal(rec.dom_sidecar, 'absent');
      assert.equal(rec.segmented, true);
      await loadFixture(page, html);
      const rec2 = { files: {} };
      await backfillSegmentsInto(page, fresh, rec2);
      assert.equal(existsSync(path.join(fresh, DOM_SIDECAR_FILE)), false, 'no sidecar is invented where none existed');
      assert.equal(rec2.dom_sidecar, undefined);
    } finally {
      rmSync(dir, { recursive: true, force: true });
      rmSync(fresh, { recursive: true, force: true });
    }
  });
});
