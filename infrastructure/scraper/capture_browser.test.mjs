// #127 / REQ-079: the browser-driving harness. Drives a REAL headless Chromium (the same
// `playwright` the capture uses) against in-memory HTML fixtures served via page.route().fulfill()
// -- no fixture HTTP server, no network, fully offline and deterministic. This is the idiomatic
// Playwright approach ("prefer the browser model Playwright already knows how to drive"): the four
// smoke-only behaviors named in #127 -- modal dismissal, the emergent scan's DOM read, page.pdf(),
// and (bonus) the DOM fingerprint + de-chrome segmentation -- run against actual DOM, not a fake page.
//
// Self-skips cleanly if the Chromium binary isn't installed (so `npm test` on a bare checkout stays
// green); CI installs it. Install locally with:  npx playwright install chromium
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdtempSync, rmSync, writeFileSync, readdirSync } from 'fs';
import * as capture from './capture_discovery.mjs';
import os from 'os';
import path from 'path';
import { chromium } from 'playwright';
import {
  dismissModals, findEmergentLinks, readAnchors, domFingerprint, segmentChrome,
  withTimeout, noteFileResult, DE_CHROME_LANDMARKS, readFrameText,
} from './capture_discovery.mjs';

// Serve one HTML string for every request this page makes (main doc + any subresource), so the test
// is fully offline. Mirrors how captureInto navigates, minus the network. Favicon gets an explicit
// 404 -- without it, the browser's automatic /favicon.ico request would be mis-served the fixture
// HTML as text/html (harmless today, but a surprise for any future subresource-sensitive fixture).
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
    // In CI, an unlaunchable Chromium is a broken environment, not an optional feature: fail LOUD.
    // Skipped tests exit 0 (`node --test` passes on all-skip), so a silent skip here would let an
    // environment regression quietly disable this whole file while the job stays green.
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

// #685: the same late read and post-read panel pass used by captureInto, with no URL fetch.
async function widget(t, html, check, wrap = true) {
  await withPage(t, async page => {
    const dir = mkdtempSync(path.join(os.tmpdir(), 'panels-'));
    try {
      await loadFixture(page, wrap ? '<main>' + html + '</main>' : html);
      const panelDeadline = Date.now() + 15000;
      const { seg, panels } = await capture.lateDomRead(page, { panelDeadline });
      const rec = { files: { txt: 'page.txt' }, ok: true };
      writeFileSync(path.join(dir, 'page.txt'), seg.full);
      const run = (deadline = panelDeadline, blocked = () => false) =>
        capture.capturePanels(page, panels, dir, rec, deadline, blocked);
      const read = file => readFileSync(path.join(dir, file), 'utf8');
      await check({ dir, read, rec, page, run, panels, seg });
    } finally { rmSync(dir, { recursive: true, force: true }); }
  });
}

const tabPair = id => `<div role="tablist"><button role="tab" aria-controls="${id}1">High</button>
  <button role="tab" aria-controls="${id}2" onclick="document.getElementById('${id}2').hidden=false">Middle</button></div>
  <section role="tabpanel" id="${id}1">High 7:15</section>
  <section role="tabpanel" id="${id}2" hidden>${id} recovered 7:50</section>`;

for (const [name, html, ids] of [
  ['root classes', `<html class="cc-consent-accepted"><body class="cookie-notice-dismissed">
    <div class="overlay"><main>${tabPair('regular')}</main></div></body></html>`, ['regular']],
  ['no main', `<body class="cookie-notice-dismissed">
    ${['nav','header','footer','aside','dialog open'].map(tag =>
      '<'+tag+'><details><summary>Show</summary>Ignore</details></'+tag.split(' ')[0]+'>').join('')}
    <div id="fsPageContent">${tabPair('regular')}</div></body>`, ['regular']],
  ['jump link', `<main><a href="#regular2">Jump</a>${tabPair('regular')}</main>`, ['regular']],
  ['shared parent', `<main>${tabPair('regular')}${tabPair('early')}</main>`, ['regular','early']],
]) test('#685 revision: ' + name, t => widget(t, html, async ({ panels, run, read }) => {
  assert.equal(panels.length, ids.length);
  await run();
  ids.forEach((id, i) => assert.match(read('panel-' + (i + 1) + '.txt'), new RegExp(id + ' recovered 7:50')));
}, false));

for (const [name, before, attr] of [
  ['hidden mobile', '<button hidden data-bs-target="#hours">Mobile</button>', 'data-bs-target'],
  ['disabled', '<button disabled aria-controls="hours">Mobile</button>', 'data-target'],
  ['aria disabled', '<button aria-disabled="true" aria-controls="hours">Mobile</button>', 'href'],
  ['invisible', '<button style="visibility:hidden" aria-controls="hours">Mobile</button>', 'aria-controls'],
  ['aria priority', '<button data-bs-target="#hours">Other</button>', 'aria-controls'],
  ['target priority', '<a href="#hours">Jump</a>', 'data-target'],
  ['group boundary', '</section><button aria-controls="hours">Other</button><section>', 'data-bs-target'],
]) test('#685 revision: ' + name, t => widget(t, `<section>${before}
  <${attr === 'href' ? 'a' : 'button'} ${attr}="${attr === 'aria-controls' ? '' : '#'}hours"
    onclick="hours.hidden=false">Desktop</${attr === 'href' ? 'a' : 'button'}>
  <div class="collapse" hidden id="hours">Late start 9:30</div></section>`,
async ({ panels, run, read }) => {
  assert.equal(panels.length, 1);
  assert.equal(await panels[0].evaluate(({ control }) => control.innerText), 'Desktop');
  await run();
  assert.match(read('panel-1.txt'), /Late start 9:30/);
}));

test('#685 revision: explicit disclosure control precedes native summary', t => widget(t,
  `<button aria-controls="hours" onclick="hours.open=true">Hours</button>
  <details id="hours"><summary>Other</summary>Late start 9:30</details>`, async ({ panels, run, read }) => {
    assert.equal(await panels[0].evaluate(({ control }) => control.innerText), 'Hours');
    await run();
    assert.match(read('panel-1.txt'), /Late start 9:30/);
  }));

test('#685: class-driven tabs yield independent HTML, visible text, screenshot and PDF', async t => {
  await widget(t, `<header>Visitor header</header>
    <style>[role=tabpanel]{display:none;max-height:0;overflow:hidden}
      [role=tabpanel].fsStateOpen{display:block;max-height:500px}</style>
    <div role="tablist"><button role="tab" aria-controls="high">High</button>
    <button role="tab" aria-controls="middle">Middle</button>
    <button role="tab" aria-controls="elem">Elementary</button></div>
    <section role="tabpanel" id="high" class="fsStateOpen">High starts 7:15</section>
    <section role="tabpanel" id="middle">6th Grade Schedule 7:50-8:47</section>
    <section role="tabpanel" id="elem">8:50 School begins 3:50 Students dismissed</section>
    <script>for (const tab of document.querySelectorAll('button')) tab.onclick = () => {
      document.querySelector('.fsStateOpen').classList.remove('fsStateOpen');
      setTimeout(() => document.getElementById(tab.getAttribute('aria-controls')).classList.add('fsStateOpen'), 50);
    }</script>`, async ({ run, read, rec, seg, panels, page }) => {
    assert.equal(panels.length, 2);
    assert.doesNotMatch(seg.main, /Visitor header/);
    assert.equal(await page.locator('.fsStateOpen').getAttribute('id'), 'high');
    await run();
    assert.match(read('page.txt'), /High starts/);
    assert.doesNotMatch(read('page.txt'), /6th Grade|School begins/);
    assert.match(read('panel-1.txt'), /6th Grade Schedule/);
    assert.doesNotMatch(read('panel-1.txt'), /High starts|School begins/);
    assert.match(read('panel-2.txt'), /School begins 3:50 Students dismissed/);
    assert.doesNotMatch(read('panel-2.txt'), /6th Grade|High starts/);
    assert.equal('panel_text_times' in rec, false);
    assert.equal(read('panel-2.html'), await page.content());
    for (const [i, id] of [[1, 'middle'], [2, 'elem']]) {
      const stem = 'panel-' + i;
      assert.match(read(stem + '.html'), new RegExp('id="' + id + '" class="fsStateOpen"'));
      assert.match(read(stem + '.txt'), /Visitor header/);
      assert.match(read(stem + '.png').slice(1, 4), /^PNG/);
      assert.match(read(stem + '.pdf'), /^%PDF/);
      for (const ext of ['txt', 'html', 'png', 'pdf']) assert.equal(rec.files[stem + '_' + ext], stem + '.' + ext);
    }
  });
});

test('#685: native disclosure and controlled accordion open through their controls', async t => {
  await widget(t, `<details><summary>Hours</summary>Doors open 7:00</details>
    <button aria-expanded="false" aria-controls="hours" onclick="document.getElementById('hours').hidden=false">More</button>
    <div class="accordion-collapse" hidden id="hours">Late start 9:30</div>`, async ({ run, panels, read }) => {
    assert.equal(panels.length, 2);
    await run();
    assert.doesNotMatch(read('page.txt'), /Doors open|Late start/);
    assert.match(read('panel-1.txt'), /Doors open/);
    assert.doesNotMatch(read('panel-1.txt'), /Late start/);
    assert.match(read('panel-2.txt'), /Late start/);
  });
});

test('#685: carousel waits for aria-hidden to clear; a failed PNG does not invent a file', async t => {
  await widget(t, `<button aria-controls="slide" onclick="setTimeout(()=>slide.setAttribute('aria-hidden','false'),80)">Next</button>
    <div class="carousel"><div aria-hidden="false">One</div><div aria-hidden="true" id="slide">Two</div></div>`,
  async ({ run, panels, read, rec, page }) => {
    assert.equal(panels.length, 1);
    page.screenshot = async () => { throw Error('image failed'); };
    await run();
    assert.match(read('panel-1.html'), /aria-hidden="false" id="slide"/);
    assert.equal(rec.files['panel-1_png'], undefined);
    assert.match(rec['panel-1_png_err'], /image failed/);
    assert.equal(rec.files['panel-1_pdf'], 'panel-1.pdf');
  });
});

test('#685: hidden menu, modal, JSON-LD and a lone tab do not trigger', async t => {
  await widget(t, `<div>${'Visible '.repeat(375)}</div>
    <button aria-expanded="false" aria-controls="menu">Menu</button><nav id="menu" hidden>8:30</nav>
    <button aria-expanded="false" aria-controls="pop">Open</button><div role="dialog" hidden id="pop">7:50</div>
    <button aria-controls="lone" role="tab">Only</button><div hidden role="tabpanel" id="lone">7:00</div>
    <script type="application/ld+json">"${'9:15 '.repeat(19600)}"</script>`, async ({ run, panels, rec, dir, read }) => {
    assert.deepEqual(panels, []);
    await run();
    assert.deepEqual(readdirSync(dir), ['page.txt']);
    assert.deepEqual(rec.files, { txt: 'page.txt' });
    assert.equal(read('page.txt'), 'Visible '.repeat(375).trim() + '\nMenu Open Only');
  });
});

for (const [name, html] of Object.entries({
  'mega-menu': '<header><button aria-expanded="false" aria-controls="x">Menu</button><div id="x" hidden class="mega-menu"><nav>Links</nav></div></header>',
  'mobile drawer': '<header><button data-bs-toggle="collapse" aria-expanded="false" aria-controls="x">Menu</button><div class="navbar-collapse collapse" hidden id="x">Links</div></header>',
  'cookie preferences': '<div class="cookie-banner"><button aria-expanded="false" aria-controls="onetrust-pc-sdk">Settings</button><div hidden id="onetrust-pc-sdk" class="collapse">Options</div></div>',
  'outside main': '</main><details><summary>Open</summary>Outside</details><main>',
  'nav inside collapse': '<button data-bs-toggle="collapse" aria-controls="x">Menu</button><div id="x" hidden><nav>Links</nav></div>',
  'external control': '<a href="/elsewhere" aria-controls="x">Go</a><div class="collapse" id="x" hidden>Other</div>',
  'tabs without tablist': '<button role="tab" aria-controls="b">Open</button><div role="tabpanel">A</div><div role="tabpanel" id="b" hidden>B</div>',
  'unrecognised drawer': '<button aria-expanded="false" aria-controls="x">Open</button><div hidden id="x">Not a panel</div>',
  'excluded disclosures': ['footer','nav','dialog open','div role="navigation"','div aria-modal="true"',
    'div class="preferences-drawer"','div id="consent-settings"','div id="onetrust-pc-sdk"'].map(tag =>
    '<'+tag+'><details><summary>Open</summary>Hidden</details></'+tag.split(' ')[0]+'>').join(''),
})) test('#685: ignore ' + name, t => widget(t, html, async ({ panels, run, rec }) => {
  assert.equal(panels.length, 0);
  await run();
  assert.deepEqual(rec.files, { txt: 'page.txt' });
}));

for (const [name, html] of Object.entries({
  'selected-only tabs': `<div role="tablist"><button role="tab" aria-selected="true">One</button>
    <button role="tab" aria-selected="false" onclick="this.parentNode.nextElementSibling.nextElementSibling.hidden=false">Two</button></div>
    <div role="tabpanel">First</div><div role="tabpanel" hidden>Recovered</div>`,
  'wrapped tabs': `<div role="tablist"><button role="tab" aria-controls="a">One</button>
    <button role="tab" aria-controls="b" onclick="b.hidden=false">Two</button></div>
    <div><div role="tabpanel" id="a">First</div></div><div><div role="tabpanel" id="b" hidden>Recovered</div></div>`,
  'implicit summary': '<details>Recovered</details>',
  'Bootstrap target': '<button data-bs-toggle="collapse" data-bs-target="#b" onclick="b.hidden=false">Open</button><div hidden class="collapse" id="b">Recovered</div>',
  'Bootstrap aria-controls': '<button data-bs-toggle="collapse" aria-controls="b" onclick="b.hidden=false">Open</button><div hidden class="collapse" id="b">Recovered</div>',
  'unmarked active slide': `<button aria-controls="b" onclick="b.removeAttribute('aria-hidden');b.hidden=false">Next</button>
    <div aria-roledescription="carousel"><div>First</div><div id="b" hidden aria-hidden="true">Recovered</div></div>`,
})) test('#685: reveal ' + name, t => widget(t, html, async ({ panels, run, read }) => {
  assert.equal(panels.length, 1);
  assert.doesNotMatch(read('page.txt'), /Recovered/);
  await run();
  assert.match(read('panel-1.txt'), /Recovered/);
}));

test('#685: a broken disclosure leaves time for the next panel', t => widget(t,
  '<details><summary onclick="event.preventDefault()">Broken</summary>Missing</details><details><summary>Working</summary>Recovered</details>',
  async ({ run, read, rec }) => {
    await run(Date.now() + 2400);
    assert.match(rec['panel-1_err'], /timeout|timed out/i);
    assert.match(read('panel-2.txt'), /Recovered/);
    assert.equal(rec.files['panel-2_pdf'], 'panel-2.pdf');
  }));

test('#685: main-only read does not detach a live header frame on a panel page', async t => {
  await withPage(t, async page => {
    await loadFixture(page, '<header><iframe srcdoc="Header"></iframe></header><main role="main"><details><summary>Show</summary>Hours</details></main>');
    const frame = page.frames()[1];
    const { panels } = await capture.lateDomRead(page, { panelDeadline: Date.now() + 5000 });
    assert.equal(panels.length, 1);
    assert.equal(frame.isDetached(), false);
  });
});

test('#685: 12 attempts per page, never click after a bar or expired budget', async t => {
  const config = new URL('../acquisition/common/config/de_chrome_landmarks.json', import.meta.url);
  assert.equal(JSON.parse(readFileSync(config)).panel_cap, 12);
  await widget(t, '<details><summary>Show</summary>8:00</details>'.repeat(15), async ({ run, panels, page }) => {
    assert.equal(panels.length, 12);
    await run(Date.now() - 1);
    await run(undefined, () => true);
    assert.equal(await page.locator('details[open]').count(), 0);
  });
});

test('#685: a revealed challenge stops all remaining clicks before any panel write', async t => {
  await widget(t, '<details><summary>Show</summary>Verify you are human</details>'.repeat(2),
    async ({ run, panels, page, rec }) => {
      assert.equal(panels.length, 2);
      await run();
      assert.match(rec['panel-1_err'], /verify you are human/);
      assert.equal(rec.err, undefined);
      assert.equal(rec.ok, true);
      assert.equal(await page.locator('details[open]').count(), 1);
      assert.deepEqual(rec.files, { txt: 'page.txt' });
    });
});

test('#685: a hung PDF spends only its slice; no late writes', async t => {
  await widget(t, '<details><summary>Show</summary>8:00</details>'.repeat(2), async ({ run, panels, page, rec }) => {
    assert.equal(panels.length, 2);
    let finish;
    page.pdf = () => finish ? Buffer.from('second') : new Promise(resolve => { finish = resolve; });
    await run(Date.now() + 2400);
    assert.match(rec['panel-1_pdf_err'], /timed out/);
    finish(Buffer.from('late'));
    assert.equal(await page.locator('details[open]').count(), 2);
    assert.equal(rec.files['panel-2_pdf'], 'panel-2.pdf');
    assert.equal(rec.files['panel-1_pdf'], undefined);
  });
});

// ----------------------------- modal dismissal -----------------------------
test('dismissModals fires the CLICK path: an Accept button removes its banner', async (t) => {
  await withPage(t, async (page) => {
    // #banner has no modal/overlay class and no high z-index, so neither the CSS-hide nor the
    // DOM-removal path touches it -- only clicking "Accept" (via DISMISS_SELECTORS) removes it.
    await loadFixture(page, `<!doctype html><html><body>
      <div id="banner">We use cookies.
        <button onclick="document.getElementById('banner').remove()">Accept</button></div>
      <main>Real page content</main></body></html>`);
    const dismissed = await dismissModals(page);
    assert.equal(dismissed, true, 'a landed click reports dismissed (#953)');
    assert.equal(await page.locator('#banner').count(), 0, 'the Accept click removed the banner');
    assert.equal(await page.locator('main').count(), 1, 'real content is untouched');
  });
});

test('dismissModals fires the DOM-REMOVAL path: a .cookie-banner with no button is stripped', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <div class="cookie-banner">We use cookies.</div>
      <main>Real page content</main></body></html>`);
    const dismissed = await dismissModals(page);
    assert.equal(dismissed, true, 'a DOM removal reports dismissed');
    assert.equal(await page.locator('.cookie-banner').count(), 0, 'the consent banner was removed');
    assert.equal(await page.locator('main').count(), 1);
  });
});

test('dismissModals is non-destructive on a page with no modal at all', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <main>Just the bell schedule, no modal.</main></body></html>`);
    const dismissed = await dismissModals(page);
    assert.equal(dismissed, false, 'the hide-CSS injection alone is not a dismissal (#953)');
    assert.match(await page.locator('main').innerText(), /bell schedule/i, 'real content survives');
  });
});

test('dismissModals returns false when the only dismiss button is visible but its click times out (#953)', async (t) => {
  await withPage(t, async (page) => {
    // The Accept button is visible, but a pointer-intercepting shield (z-index below the DOM-removal
    // path's >100 threshold, no modal/overlay class) sits on top of it, so Playwright's actionability
    // retry runs out the click budget. Before #953 this still returned true via the CSS injection.
    await loadFixture(page, `<!doctype html><html><body>
      <div id="banner">We use cookies.
        <button onclick="document.getElementById('banner').remove()">Accept</button></div>
      <div id="shield" style="position:fixed;inset:0;z-index:50;background:transparent"></div>
      <main>Real page content</main></body></html>`);
    const dismissed = await dismissModals(page, { clickTimeoutMs: 400 });
    assert.equal(dismissed, false, 'a timed-out click is not a dismissal');
    assert.equal(await page.locator('#banner').count(), 1, 'the banner was never clicked away');
  });
});

// ----------------------------- emergent scan (DOM read + pure match) -----------------------------
test('the emergent scan reads anchors off a real DOM and keeps only schedule-bearing links', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <a href="/bell-schedule.pdf">Bell Schedule</a>
      <a href="/athletics">Athletics</a>
      <a href="/office-hours">Office Hours</a>
      <a href="https://other.org/schedule">External Schedule</a></body></html>`);
    // THE production DOM read (readAnchors), not a hand-copied evaluate -- an edit to the
    // production selector/fields is caught here (PR #239 review).
    const anchors = await readAnchors(page);
    assert.deepEqual(findEmergentLinks(anchors), [
      'https://fixture.test/bell-schedule.pdf',
      'https://fixture.test/office-hours',
      'https://other.org/schedule',
    ], 'Athletics (no keyword) is dropped; hrefs are resolved absolute in DOM order');
  });
});

// ----------------------------- page.pdf() (the unconditional render-to-PDF path) -----------------------------
test('page.pdf() writes a real PDF and noteFileResult records it only on success', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, '<!doctype html><html><body><main>Print me to PDF</main></body></html>');
    const tmp = mkdtempSync(path.join(os.tmpdir(), 'lct-pdf-'));
    const pdfPath = path.join(tmp, 'page.pdf');
    const rec = { files: {} };
    try {
      await withTimeout(page.pdf({ path: pdfPath, format: 'Letter', printBackground: true }), 45_000, 'pdf')
        .then(() => noteFileResult(rec, 'pdf', 'page.pdf'))
        .catch((e) => noteFileResult(rec, 'pdf', 'page.pdf', e));
      assert.equal(rec.files.pdf, 'page.pdf', 'the manifest records the file only after a successful write');
      assert.equal(rec.pdf_err, undefined, 'no error note on the success path');
      assert.equal(readFileSync(pdfPath).subarray(0, 5).toString(), '%PDF-', 'a valid PDF landed on disk');
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

// ----------------------------- DOM fingerprint + de-chrome segmentation (bonus coverage) -----------------------------
test('domFingerprint extracts the <meta generator> and off-domain iframe hosts', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><head>
      <meta name="generator" content="Finalsite"></head><body>
      <iframe src="https://cdn.example.net/calendar-widget"></iframe></body></html>`);
    const dom = await domFingerprint(page);
    assert.equal(dom.meta_generator, 'Finalsite');
    assert.ok(dom.iframe_hosts.includes('cdn.example.net'), 'the embed host is captured as a structural signal');
  });
});

test('segmentChrome captures header/footer/nav and excludes them from main', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <header>District Home Banner</header>
      <nav>Menu Home About Athletics</nav>
      <main>First bell 8:05 AM dismissal 3:10 PM UNIQUEBODY</main>
      <footer>Copyright 2026 Example USD</footer></body></html>`);
    const seg = await segmentChrome(page, DE_CHROME_LANDMARKS);
    assert.match(seg.header, /District Home Banner/);
    assert.match(seg.nav, /Menu Home About/);
    assert.match(seg.footer, /Copyright 2026/);
    assert.match(seg.main, /UNIQUEBODY/, 'the body content is in main');
    assert.doesNotMatch(seg.main, /Copyright 2026/, 'chrome (footer) is stripped from main -- no false Stage-5 signal');
  });
});

test('segmentChrome honors a WIDENED landmarks list -- new chrome leaves main AND lands in its segment', async (t) => {
  // PR #239 review: header/footer/nav grabs used to be hardcoded, so the old test passed only
  // because the config coincidentally matched. This widened list diverges from the defaults on
  // purpose: .site-footer must flow through to BOTH main-exclusion and the footer segment.
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <div class="site-footer">District Office Hours 8:00-4:30 WIDEFOOTER</div>
      <main>First bell 8:05 AM UNIQUEBODY</main></body></html>`);
    const seg = await segmentChrome(page, [...DE_CHROME_LANDMARKS, '.site-footer']);
    assert.match(seg.footer, /WIDEFOOTER/, 'the widened selector is attributed to the footer segment');
    assert.doesNotMatch(seg.main, /WIDEFOOTER/, 'and stripped from main');
    assert.match(seg.main, /UNIQUEBODY/);
  });
});

// ----------------------------- #863: the read-timing split -----------------------------
// page.txt used to be read at domcontentloaded+2.5s and the DOM segments at end-of-capture. On a
// lazily-rendering page the later read sees content the earlier one never did, so `page.main.txt`
// -- nominally `page.txt` minus chrome -- could be a strict SUPERSET of it. Measured on the live
// corpus (2026-08-21-read-timing-split-measure.py): 104 records where main has MORE chars than
// page.txt, 17 of them with 0 clock times in page.txt and >0 in main. These tests pin the fix:
// `full` is read in the SAME evaluate as `main`, one statement before the chrome removal.

// A page whose bell table arrives AFTER first render -- the shape the corpus actually failed on
// (Finalsite tab/accordion widgets that hydrate late). LATEBELL is absent at load, present later.
const LAZY_FIXTURE = `<!doctype html><html><body>
  <header>District Home Banner CHROMEHEAD</header>
  <main id="m">Bell Schedule</main>
  <footer>Copyright 2026 Example USD CHROMEFOOT</footer>
  <script>
    setTimeout(function () {
      var d = document.createElement('div');
      d.textContent = 'LATEBELL First bell 8:05 AM dismissal 3:10 PM';
      document.getElementById('m').appendChild(d);
    }, 400);
  </script></body></html>`;

test('#863: segmentChrome.full is read PRE-removal, so main is a subset of it by construction', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>
      <header>District Home Banner CHROMEHEAD</header>
      <main>First bell 8:05 AM UNIQUEBODY</main>
      <footer>Copyright 2026 CHROMEFOOT</footer></body></html>`);
    const seg = await segmentChrome(page, DE_CHROME_LANDMARKS);
    // full carries the chrome (it is the whole visible body); main does not.
    assert.match(seg.full, /CHROMEHEAD/, 'full is the WHOLE body, chrome included -- that is page.txt');
    assert.match(seg.full, /CHROMEFOOT/);
    assert.match(seg.full, /UNIQUEBODY/);
    assert.doesNotMatch(seg.main, /CHROMEHEAD/);
    assert.ok(seg.main.length <= seg.full.length,
      'main <= full: the acceptance property of #863, and it holds BY CONSTRUCTION here because '
      + 'both reads happen in one evaluate with only the removal between them');
    // Every non-empty line of main must exist in full. A length comparison alone would pass for
    // two unrelated strings of the right sizes -- the repo's "a measurement that cannot fail" rule.
    for (const line of seg.main.split('\n').map((l) => l.trim()).filter(Boolean)) {
      assert.ok(seg.full.includes(line), `main line absent from full: ${line}`);
    }
  });
});

test('#863: content that renders LATE is missed by the early read and captured by the late one', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, LAZY_FIXTURE);
    // The early read: exactly what captureInto does before the screenshot/pdf.
    const early = await readFrameText(page);
    assert.doesNotMatch(early.text, /LATEBELL/,
      'precondition: the bell table has not rendered yet -- if this fires, the fixture stopped '
      + 'being lazy and the rest of the test proves nothing');
    assert.equal((early.text.match(/\d{1,2}:\d{2}/g) || []).length, 0,
      'and the early read therefore holds ZERO clock times -- the 17-record case from the corpus');

    await page.waitForTimeout(700);        // stand in for the screenshot + page.pdf() interval
    const seg = await segmentChrome(page, DE_CHROME_LANDMARKS);

    assert.match(seg.full, /LATEBELL/, 'the late read -- what page.txt now persists -- has it');
    assert.match(seg.main, /LATEBELL/);
    assert.ok(seg.full.length >= seg.main.length, 'and main is still a subset of what page.txt holds');
    // The defect, stated as the thing that must NOT be true again: main must never carry clock
    // times that the persisted page.txt lacks.
    const timesIn = (s) => (s.match(/\d{1,2}:\d{2}/g) || []).length;
    assert.ok(timesIn(seg.full) >= timesIn(seg.main),
      'page.txt must never hold fewer clock times than page.main.txt -- that inversion IS #863');
    assert.ok(timesIn(seg.full) > 0, 'and the late read recovered the times the early read missed');
  });
});

test('#863: readFrameText(skipMainFrame) drops the main frame so the late read cannot double-count it', async (t) => {
  await withPage(t, async (page) => {
    await loadFixture(page, `<!doctype html><html><body>MAINFRAMEONLY</body></html>`);
    const all = await readFrameText(page);
    const others = await readFrameText(page, { skipMainFrame: true });
    assert.match(all.text, /MAINFRAMEONLY/);
    assert.doesNotMatch(others.text, /MAINFRAMEONLY/,
      'the main frame is excluded -- captureInto takes it from segmentChrome.full instead, which '
      + 'is what makes the subset relation constructive rather than coincidental');
  });
});
