// #676 — Stage 5 console renderer-level visual selection tests.
// Kept separate from console_visuals.test.mjs and deliberately never references planVisuals,
// so these tests observe actual DOM rendering, visibility, captions, disclosures, lazy raster
// expansion, reset, and bookmark steering directly through renderCenter() in headless Chromium.
//
// Self-skips cleanly if the Chromium binary isn't installed locally; CI installs it and fails loud.
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { chromium } from 'playwright';

const STATIC_DIR = new URL('../acquisition/process_governance/static/', import.meta.url);
const readStatic = (name) => readFileSync(new URL(name, STATIC_DIR), 'utf8');

const INDEX_HTML = readStatic('index.html')
  .replace(/<script[^>]*>[\s\S]*?<\/script>/g, '')
  .replace(/<link[^>]*>/g, '');
const APP_CSS = readStatic('app.css');
const APP_JS = readStatic('app.js');

// 1x1 transparent PNG so <img> elements load cleanly offline without broken-image sizing.
const PNG_1X1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==',
  'base64',
);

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

async function withConsolePage(t, textBodies, fn) {
  if (skipReason) { t.skip(skipReason); return; }
  const page = await browser.newPage();
  try {
    await page.route('**/*', (route) => {
      const url = route.request().url();
      if (url === 'http://localhost/') {
        return route.fulfill({ contentType: 'text/html', body: INDEX_HTML });
      }
      if (url.endsWith('.png')) {
        return route.fulfill({ contentType: 'image/png', body: PNG_1X1 });
      }
      return route.fulfill({ contentType: 'text/html', body: '<!doctype html><p>stub</p>' });
    });
    await page.goto('http://localhost/', { waitUntil: 'load' });
    await page.addStyleTag({ content: APP_CSS });
    await page.evaluate((bodies) => {
      window.LCT = { currentActor: () => 'test' };
      window.fetch = async (url) => ({
        json: async () => ({ in_window_time: { weight: 1, polarity: 1 } }),
        text: async () => {
          for (const [suffix, body] of Object.entries(bodies)) {
            if (url.endsWith(suffix)) return body;
          }
          return '8:00 am - 3:00 pm';
        },
      });
    }, textBodies || {});
    await page.addScriptTag({ content: APP_JS });
    await page.evaluate(() => {
      const c = document.querySelector('#center');
      for (let el = c; el; el = el.parentElement) {
        el.style.setProperty('display', 'block', 'important');
      }
    });
    await fn(page);
  } finally {
    await page.close();
  }
}

function makeRecord(kind, reps, gap = false) {
  return {
    kind,
    representations: reps,
    signals: { visual_text_gap: gap },
    url: 'http://localhost/schedule',
    district_dir: 'd1',
    hash: 'h1',
    tier: 'B',
  };
}

const rep = (source, filename, file_kind) => ({ source, filename, file_kind, usable: true });

// Snapshot visible visual URLs, primary card captions, and disclosure states in #center.
async function snapshotVisuals(page) {
  return page.evaluate(() => {
    const c = document.querySelector('#center');
    const all = (q) => [...c.querySelectorAll(q)];
    const visibleUrls = all('img, iframe')
      .filter((el) => !el.closest('details:not([open])') && el.checkVisibility())
      .map((el) => el.getAttribute('src'));
    const primaryCards = all('.card').map((card) => {
      const media = card.querySelector('img, iframe');
      const rect = media?.getBoundingClientRect();
      return {
        head: card.querySelector('.card-head > span:first-child')?.textContent || '',
        meta: card.querySelector('.card-head .meta')?.textContent || '',
        src: media?.getAttribute('src') || null,
        height: rect ? Math.round(rect.height) : 0,
        width: rect ? Math.round(rect.width) : 0,
      };
    });
    const visualReps = all('details.visual-rep').map((det) => {
      const media = det.querySelector('img, iframe');
      const rect = media?.getBoundingClientRect();
      return {
        open: det.open,
        defaultOpen: det.dataset.defaultOpen,
        summary: det.querySelector('summary')?.textContent || '',
        src: media?.getAttribute('src') || null,
        visible: media?.checkVisibility() || false,
        height: rect ? Math.round(rect.height) : 0,
        width: rect ? Math.round(rect.width) : 0,
        containerWidth: Math.round(det.clientWidth),
      };
    });
    const gal = c.querySelector('details.raster-gallery');
    const rasterGallery = gal ? {
      open: gal.open,
      defaultOpen: gal.dataset.defaultOpen,
      imgUrls: [...gal.querySelectorAll('.raster-body img')].map((img) => img.getAttribute('src')),
    } : null;
    const showAllBtn = c.querySelector('.show-all-reps');
    return {
      visibleUrls,
      primaryCards,
      visualReps,
      rasterGallery,
      showAllLabel: showAllBtn?.textContent || '',
      showAllHidden: showAllBtn ? showAllBtn.hidden : true,
    };
  });
}

test('html record: renders screenshot by default, demotes print PDF, expands rasters lazily, and resets to defaults', async (t) => {
  await withConsolePage(t, {}, async (page) => {
    const rec = makeRecord('html', [
      rep('capture:pdf', 'page.pdf', 'pdf'),
      rep('capture:png', 'page.png', 'image'),
      rep('raster', 'raster_p-1.png', 'image'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), rec);

    const init = await snapshotVisuals(page);
    assert.deepEqual(init.visibleUrls, ['/files/d1/h1/page.png']);
    assert.equal(init.primaryCards.length, 1);
    assert.match(init.primaryCards[0].meta, /screenshot/i);
    assert.doesNotMatch(init.primaryCards[0].meta, /source PDF/i);

    assert.equal(init.visualReps.length, 1);
    assert.equal(init.visualReps[0].open, false);
    assert.equal(init.visualReps[0].visible, false);
    assert.match(init.visualReps[0].summary, /derived print-to-PDF/i);
    assert.doesNotMatch(init.visualReps[0].summary, /source PDF/i);

    assert.ok(init.rasterGallery);
    assert.equal(init.rasterGallery.open, false);
    assert.deepEqual(init.rasterGallery.imgUrls, []);

    // Lazy raster expansion populates .raster-body only when opened.
    await page.click('#center details.raster-gallery > summary');
    await page.waitForSelector('#center .raster-body img');
    const afterRaster = await snapshotVisuals(page);
    assert.equal(afterRaster.rasterGallery.open, true);
    assert.deepEqual(afterRaster.rasterGallery.imgUrls, ['/files/d1/h1/raster_p-1.png']);

    // Show-all opens the demoted print PDF; clicking again collapses back to defaults.
    await page.click('#center .show-all-reps');
    const allOpen = await snapshotVisuals(page);
    assert.equal(allOpen.visualReps[0].open, true);
    assert.equal(allOpen.visualReps[0].visible, true);
    assert.equal(allOpen.visualReps[0].height, 540);
    assert.equal(allOpen.visualReps[0].width, allOpen.visualReps[0].containerWidth);
    assert.equal(allOpen.showAllLabel, 'collapse to defaults');

    await page.click('#center .show-all-reps');
    const reset = await snapshotVisuals(page);
    assert.equal(reset.visualReps[0].open, false);
    assert.equal(reset.visualReps[0].visible, false);
    assert.equal(reset.rasterGallery.open, false);
    assert.deepEqual(reset.visibleUrls, ['/files/d1/h1/page.png']);

    // Compare demoted PDF viewer sizing with a primary PDF viewer in the same viewport.
    await page.evaluate((d) => window.renderCenter(d), makeRecord('pdf', [
      rep('capture:bin', 'original.pdf', 'pdf'),
    ], false));
    const primaryPdf = await snapshotVisuals(page);
    assert.equal(primaryPdf.primaryCards[0].height, 540);
    assert.equal(allOpen.visualReps[0].height, primaryPdf.primaryCards[0].height);
    assert.ok(allOpen.visualReps[0].width >= primaryPdf.primaryCards[0].width);
    // Card-only layout with no disclosures hides the no-op show-all button.
    assert.equal(primaryPdf.showAllHidden, true);
  });
});

test('html record: prefers capture:png over alternate screenshots and falls back cleanly when no screenshot exists', async (t) => {
  await withConsolePage(t, {}, async (page) => {
    const multi = makeRecord('html', [
      rep('capture:alt', 'other.png', 'image'),
      rep('capture:png', 'page.png', 'image'),
      rep('capture:pdf', 'page.pdf', 'pdf'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), multi);

    const snap = await snapshotVisuals(page);
    assert.deepEqual(snap.visibleUrls, ['/files/d1/h1/page.png']);
    assert.equal(snap.primaryCards.length, 1);
    assert.equal(snap.primaryCards[0].src, '/files/d1/h1/page.png');
    assert.equal(snap.visualReps.length, 2);
    assert.equal(snap.visualReps[0].open, false);
    assert.equal(snap.visualReps[0].src, '/files/d1/h1/other.png');
    assert.match(snap.visualReps[0].summary, /alternative screenshot/);

    const fallback = makeRecord('html', [
      rep('capture:pdf', 'page.pdf', 'pdf'),
      rep('raster', 'raster_p-1.png', 'image'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), fallback);

    const fbSnap = await snapshotVisuals(page);
    assert.deepEqual(fbSnap.visibleUrls, ['/files/d1/h1/page.pdf']);
    assert.equal(fbSnap.primaryCards.length, 1);
    assert.match(fbSnap.primaryCards[0].meta, /derived print-to-PDF/i);
    assert.doesNotMatch(fbSnap.primaryCards[0].meta, /source PDF/i);
    assert.equal(fbSnap.visualReps.length, 0);
  });
});

test('html record: page bookmark opens enclosing details.visual-rep before steering and restoring defaults closes it', async (t) => {
  const longText = 'x\n'.repeat(11000) + '\f8:00 am 9:00 am 10:15 am 2:45 pm ' + 'z '.repeat(2000);
  await withConsolePage(t, { 'long.txt': longText }, async (page) => {
    const rec = makeRecord('html', [
      rep('capture:png', 'page.png', 'image'),
      rep('capture:pdf', 'page.pdf', 'pdf'),
      rep('pdftotext', 'long.txt', 'text'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), rec);

    const beforeClick = await page.evaluate(() => {
      const i = document.querySelector('#center iframe[data-pdf-view]');
      const det = i.closest('details.visual-rep');
      const btn = document.querySelector('#center .show-all-reps');
      return {
        src: i.src,
        open: det.open,
        visible: i.checkVisibility(),
        defaultOpen: det.dataset.defaultOpen,
        showAllLabel: btn.textContent,
        showAllHidden: btn.hidden,
      };
    });
    assert.equal(beforeClick.open, false);
    assert.equal(beforeClick.visible, false);
    assert.equal(beforeClick.defaultOpen, '0');
    assert.equal(beforeClick.showAllLabel, 'show all reps');
    assert.equal(beforeClick.showAllHidden, false);

    await page.click('#center .dn-chip[data-page]');
    const afterClick = await page.evaluate(() => {
      const i = document.querySelector('#center iframe[data-pdf-view]');
      const det = i.closest('details.visual-rep');
      const pre = document.querySelector('#center pre.text');
      const btn = document.querySelector('#center .show-all-reps');
      return {
        src: i.src,
        open: det.open,
        visible: i.checkVisibility(),
        height: Math.round(i.getBoundingClientRect().height),
        defaultOpen: det.dataset.defaultOpen,
        scrollTop: pre.scrollTop,
        showAllLabel: btn.textContent,
        showAllHidden: btn.hidden,
      };
    });
    assert.equal(afterClick.open, true);
    assert.equal(afterClick.visible, true);
    assert.equal(afterClick.height, 540);
    assert.equal(afterClick.defaultOpen, '0');
    assert.match(afterClick.src, /page\.pdf#page=2$/);
    assert.ok(afterClick.scrollTop > 0);
    assert.equal(afterClick.showAllLabel, 'collapse to defaults');
    assert.equal(afterClick.showAllHidden, false);

    // Restoring defaults closes the disclosure again because data-default-open remained "0".
    await page.click('#center .show-all-reps');
    const afterReset = await page.evaluate(() => {
      const i = document.querySelector('#center iframe[data-pdf-view]');
      const det = i.closest('details.visual-rep');
      const btn = document.querySelector('#center .show-all-reps');
      return { open: det.open, visible: i.checkVisibility(), showAllLabel: btn.textContent };
    });
    assert.equal(afterReset.open, false);
    assert.equal(afterReset.visible, false);
    assert.equal(afterReset.showAllLabel, 'show all reps');

    // Manual summary click on the only closed disclosure also syncs the toggle label.
    await page.click('#center details.visual-rep > summary');
    await page.evaluate(() => new Promise((r) => setTimeout(r, 0)));
    const afterManual = await snapshotVisuals(page);
    assert.equal(afterManual.visualReps[0].open, true);
    assert.equal(afterManual.showAllLabel, 'collapse to defaults');

    // With another closed disclosure present, bookmark open keeps "show all reps" until all are open.
    const withRaster = makeRecord('html', [
      rep('capture:png', 'page.png', 'image'),
      rep('capture:pdf', 'page.pdf', 'pdf'),
      rep('raster', 'raster_p-1.png', 'image'),
      rep('pdftotext', 'long.txt', 'text'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), withRaster);
    await page.click('#center .dn-chip[data-page]');
    const bmWithClosed = await snapshotVisuals(page);
    assert.equal(bmWithClosed.visualReps[0].open, true);
    assert.equal(bmWithClosed.rasterGallery.open, false);
    assert.equal(bmWithClosed.showAllLabel, 'show all reps');

    await page.click('#center .show-all-reps');
    const expandedAll = await snapshotVisuals(page);
    assert.equal(expandedAll.visualReps[0].open, true);
    assert.equal(expandedAll.rasterGallery.open, true);
    assert.equal(expandedAll.showAllLabel, 'collapse to defaults');

    await page.click('#center .show-all-reps');
    const collapsedAll = await snapshotVisuals(page);
    assert.equal(collapsedAll.visualReps[0].open, false);
    assert.equal(collapsedAll.rasterGallery.open, false);
    assert.equal(collapsedAll.showAllLabel, 'show all reps');

    // A manual open followed at once by the button: the label is stale ("show all reps" while nothing
    // is closed), so the click must refresh the label and leave the PDF open, not collapse it.
    const twoVisuals = makeRecord('html', [
      rep('capture:png', 'page.png', 'image'),
      rep('capture:pdf', 'page.pdf', 'pdf'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), twoVisuals);
    const backToBack = await page.evaluate(() => {
      const d = document.querySelector('#center iframe[data-pdf-view]').closest('details.visual-rep');
      const b = document.querySelector('#center .show-all-reps');
      d.querySelector('summary').click();
      const before = [b.textContent, d.open];
      b.click();
      return { before, open: d.open, label: b.textContent };
    });
    assert.deepEqual(backToBack.before, ['show all reps', true]);
    assert.equal(backToBack.open, true);
    assert.equal(backToBack.label, 'collapse to defaults');

    // Multiple PDFs: bookmark click must abstain from steering or opening either disclosure.
    const multiPdf = makeRecord('html', [
      rep('capture:png', 'page.png', 'image'),
      rep('capture:pdf', 'a.pdf', 'pdf'),
      rep('capture:pdf', 'b.pdf', 'pdf'),
      rep('pdftotext', 'long.txt', 'text'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), multiPdf);
    await page.click('#center .dn-chip[data-page]');
    const multiState = await page.evaluate(() => [...document.querySelectorAll('#center iframe[data-pdf-view]')].map((i) => ({
      src: i.src,
      open: i.closest('details.visual-rep').open,
    })));
    assert.equal(multiState.length, 2);
    assert.ok(multiState.every((s) => !s.open && !s.src.includes('#page=')));
  });
});

test('pdf record: renders source PDF by default, keeps rasters collapsed and lazy, and resets cleanly', async (t) => {
  await withConsolePage(t, {}, async (page) => {
    const rec = makeRecord('pdf', [
      rep('capture:bin', 'original.pdf', 'pdf'),
      rep('raster', 'raster_p-01.png', 'image'),
      rep('raster', 'raster_p-02.png', 'image'),
    ], false);
    await page.evaluate((d) => window.renderCenter(d), rec);

    const init = await snapshotVisuals(page);
    assert.deepEqual(init.visibleUrls, ['/files/d1/h1/original.pdf']);
    assert.equal(init.primaryCards.length, 1);
    assert.match(init.primaryCards[0].meta, /source PDF/);
    assert.equal(init.visualReps.length, 0);
    assert.equal(init.rasterGallery.open, false);
    assert.deepEqual(init.rasterGallery.imgUrls, []);

    await page.click('#center .show-all-reps');
    await page.waitForSelector('#center .raster-body img');
    const expanded = await snapshotVisuals(page);
    assert.equal(expanded.rasterGallery.open, true);
    assert.deepEqual(expanded.rasterGallery.imgUrls, [
      '/files/d1/h1/raster_p-01.png',
      '/files/d1/h1/raster_p-02.png',
    ]);

    await page.click('#center .show-all-reps');
    const reset = await snapshotVisuals(page);
    assert.equal(reset.rasterGallery.open, false);
    assert.deepEqual(reset.visibleUrls, ['/files/d1/h1/original.pdf']);
  });
});

test('image record: expands source image and companion PDF neutrally, and expands first available visual if source image is missing', async (t) => {
  await withConsolePage(t, {}, async (page) => {
    await page.evaluate((d) => window.renderCenter(d), makeRecord('image', [
      rep('capture:bin', 'original.png', 'image'),
      rep('capture:pdf', 'companion.pdf', 'pdf'),
    ], false));
    const both = await snapshotVisuals(page);
    assert.deepEqual(both.visibleUrls, ['/files/d1/h1/original.png', '/files/d1/h1/companion.pdf']);
    assert.equal(both.primaryCards.length, 2);
    assert.match(both.primaryCards[0].meta, /source image/);
    assert.equal(both.primaryCards[1].meta, 'PDF representation');
    assert.equal(both.visualReps.length, 0);

    await page.evaluate((d) => window.renderCenter(d), makeRecord('image', [
      rep('capture:pdf', 'companion.pdf', 'pdf'),
    ], false));
    const pdfOnly = await snapshotVisuals(page);
    assert.deepEqual(pdfOnly.visibleUrls, ['/files/d1/h1/companion.pdf']);
    assert.equal(pdfOnly.primaryCards.length, 1);
    assert.equal(pdfOnly.primaryCards[0].meta, 'PDF representation');

    await page.evaluate((d) => window.renderCenter(d), makeRecord('image', [
      rep('raster', 'raster_p-01.png', 'image'),
    ], false));
    const rasterOnly = await snapshotVisuals(page);
    assert.equal(rasterOnly.rasterGallery.open, true);
    assert.deepEqual(rasterOnly.visibleUrls, ['/files/d1/h1/raster_p-01.png']);
  });
});

test('visual_text_gap true: opens demoted visuals and eagerly populates the raster gallery for HTML and PDF', async (t) => {
  await withConsolePage(t, {}, async (page) => {
    await page.evaluate((d) => window.renderCenter(d), makeRecord('html', [
      rep('capture:pdf', 'page.pdf', 'pdf'),
      rep('capture:png', 'page.png', 'image'),
      rep('raster', 'raster_p-1.png', 'image'),
    ], true));
    const htmlGap = await snapshotVisuals(page);
    assert.deepEqual(htmlGap.visibleUrls, [
      '/files/d1/h1/page.png',
      '/files/d1/h1/page.pdf',
      '/files/d1/h1/raster_p-1.png',
    ]);
    assert.match(htmlGap.primaryCards[0].meta, /inspect: possible image-only content/);
    assert.equal(htmlGap.visualReps[0].open, true);
    assert.equal(htmlGap.visualReps[0].visible, true);
    assert.match(htmlGap.visualReps[0].summary, /inspect: possible image-only content/);
    assert.equal(htmlGap.rasterGallery.open, true);
    assert.deepEqual(htmlGap.rasterGallery.imgUrls, ['/files/d1/h1/raster_p-1.png']);

    await page.evaluate((d) => window.renderCenter(d), makeRecord('pdf', [
      rep('capture:bin', 'original.pdf', 'pdf'),
      rep('raster', 'raster_p-01.png', 'image'),
    ], true));
    const pdfGap = await snapshotVisuals(page);
    assert.deepEqual(pdfGap.visibleUrls, [
      '/files/d1/h1/original.pdf',
      '/files/d1/h1/raster_p-01.png',
    ]);
    assert.equal(pdfGap.rasterGallery.open, true);
  });
});
