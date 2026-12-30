// #676 — Stage 5 console default visual selection: decided from the RECORD's kind
// (primary form of the captured resource), never from a representation's file_kind.
// Loads the real static/app.js into a minimal vm context so planVisuals is tested
// directly against the shipped client code, with zero duplicated logic.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const APP_JS_URL = new URL('../acquisition/process_governance/static/app.js', import.meta.url);
const APP_JS_SRC = readFileSync(APP_JS_URL, 'utf8');

function loadPlanVisuals() {
  const noopEl = () => ({
    innerHTML: '',
    textContent: '',
    value: '',
    checked: false,
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {},
    querySelector: () => noopEl(),
    querySelectorAll: () => [],
    appendChild() {},
  });
  const ctx = {
    window: { LCT: { currentActor: () => 'test' }, addEventListener() {} },
    document: {
      querySelector: () => noopEl(),
      querySelectorAll: () => [],
      createElement: () => noopEl(),
      addEventListener() {},
    },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    location: { search: '' },
    URLSearchParams,
    encodeURIComponent,
    setTimeout,
    clearTimeout,
    console,
  };
  vm.createContext(ctx);
  vm.runInContext(APP_JS_SRC, ctx, { filename: 'static/app.js' });
  assert.equal(typeof ctx.planVisuals, 'function', 'static/app.js must define planVisuals');
  return ctx.planVisuals;
}

const planVisuals = loadPlanVisuals();

const rep = (source, filename, file_kind) => ({ source, filename, file_kind });

test('pdf record: original.pdf is the expanded default visual and rasters stay collapsed', () => {
  const reps = [
    rep('capture:bin', 'original.pdf', 'pdf'),
    rep('raster', 'raster_p-01.png', 'image'),
    rep('raster', 'raster_p-02.png', 'image'),
    rep('pdftotext', 'pdftotext.txt', 'text'),
  ];
  const vp = planVisuals('pdf', reps, false);
  assert.equal(vp.primary.length, 1);
  assert.equal(vp.primary[0].rep.filename, 'original.pdf');
  assert.equal(vp.primary[0].render, 'pdf');
  assert.match(vp.primary[0].caption, /source PDF/);
  assert.equal(vp.demoted.length, 0);
  assert.equal(vp.rasters.length, 2);
  assert.equal(vp.rastersOpen, false);
});

test('html record with page.pdf + page.png: page.png is default, page.pdf is demoted and not captioned source PDF', () => {
  const reps = [
    rep('capture:pdf', 'page.pdf', 'pdf'),
    rep('capture:png', 'page.png', 'image'),
    rep('raster', 'raster_p-1.png', 'image'),
    rep('segment:main', 'page.main.txt', 'text'),
  ];
  const vp = planVisuals('html', reps, false);
  assert.equal(vp.primary.length, 1);
  assert.equal(vp.primary[0].rep.filename, 'page.png');
  assert.equal(vp.primary[0].render, 'image');
  assert.match(vp.primary[0].caption, /screenshot/i);

  assert.equal(vp.demoted.length, 1);
  assert.equal(vp.demoted[0].rep.filename, 'page.pdf');
  assert.equal(vp.demoted[0].render, 'pdf');
  assert.equal(vp.demoted[0].open, false);
  assert.doesNotMatch(vp.demoted[0].caption, /source PDF/i);
  assert.match(vp.demoted[0].caption, /derived print-to-PDF/i);

  assert.equal(vp.rasters.length, 1);
  assert.equal(vp.rastersOpen, false);
});

test('html record with no screenshot: falls back to page.pdf with a truthful derived-print caption', () => {
  const reps = [
    rep('capture:pdf', 'page.pdf', 'pdf'),
    rep('raster', 'raster_p-1.png', 'image'),
  ];
  const vp = planVisuals('html', reps, false);
  assert.equal(vp.primary.length, 1);
  assert.equal(vp.primary[0].rep.filename, 'page.pdf');
  assert.equal(vp.primary[0].render, 'pdf');
  assert.doesNotMatch(vp.primary[0].caption, /source PDF/i);
  assert.match(vp.primary[0].caption, /derived print-to-PDF/i);
  assert.equal(vp.demoted.length, 0);
  assert.equal(vp.rasters.length, 1);
  assert.equal(vp.rastersOpen, false);
});

test('html record with several non-raster images: prefers capture:png and labels others alternative screenshot', () => {
  const reps = [
    rep('capture:alt', 'other.png', 'image'),
    rep('capture:png', 'page.png', 'image'),
    rep('capture:pdf', 'page.pdf', 'pdf'),
  ];
  const vp = planVisuals('html', reps, false);
  assert.equal(vp.primary.length, 1);
  assert.equal(vp.primary[0].rep.filename, 'page.png');
  assert.match(vp.primary[0].caption, /screenshot/i);

  assert.equal(vp.demoted.length, 2);
  assert.equal(vp.demoted[0].rep.filename, 'other.png');
  assert.equal(vp.demoted[0].render, 'image');
  assert.equal(vp.demoted[0].open, false);
  assert.equal(vp.demoted[0].caption, 'alternative screenshot');
  assert.equal(vp.demoted[1].rep.filename, 'page.pdf');

  // Duplicate object references preserve multiplicity (second copy demoted as alternative).
  const dup = rep('capture:png', 'page.png', 'image');
  const vpDup = planVisuals('html', [dup, dup], false);
  assert.equal(vpDup.primary.length, 1);
  assert.equal(vpDup.demoted.length, 1);
  assert.equal(vpDup.demoted[0].caption, 'alternative screenshot');
});

test('image record: source image is default, companion PDF stays expanded with neutral caption, and fallback opens when no source image exists', () => {
  const imgOnly = planVisuals('image', [
    rep('capture:bin', 'original.png', 'image'),
  ], false);
  assert.equal(imgOnly.primary.length, 1);
  assert.equal(imgOnly.primary[0].rep.filename, 'original.png');
  assert.equal(imgOnly.primary[0].render, 'image');
  assert.equal(imgOnly.demoted.length, 0);
  assert.equal(imgOnly.rasters.length, 0);
  assert.equal(imgOnly.rastersOpen, false);

  const imgWithPdf = planVisuals('image', [
    rep('capture:bin', 'original.png', 'image'),
    rep('capture:pdf', 'companion.pdf', 'pdf'),
  ], false);
  assert.equal(imgWithPdf.primary.length, 2);
  assert.equal(imgWithPdf.primary[0].rep.filename, 'original.png');
  assert.equal(imgWithPdf.primary[1].rep.filename, 'companion.pdf');
  assert.equal(imgWithPdf.primary[1].render, 'pdf');
  assert.equal(imgWithPdf.primary[1].caption, 'PDF representation');
  assert.equal(imgWithPdf.demoted.length, 0);

  const pdfOnly = planVisuals('image', [
    rep('capture:pdf', 'companion.pdf', 'pdf'),
  ], false);
  assert.equal(pdfOnly.primary.length, 1);
  assert.equal(pdfOnly.primary[0].rep.filename, 'companion.pdf');
  assert.equal(pdfOnly.primary[0].caption, 'PDF representation');
  assert.equal(pdfOnly.demoted.length, 0);

  const rasterOnly = planVisuals('image', [
    rep('raster', 'raster_p-01.png', 'image'),
  ], false);
  assert.equal(rasterOnly.primary.length, 0);
  assert.equal(rasterOnly.rasters.length, 1);
  assert.equal(rasterOnly.rastersOpen, true);
});

test('drive_export record: exported PDF is default when present; Drive image is default otherwise', () => {
  const pdfExport = planVisuals('drive_export', [
    rep('capture:pdf', 'pdf.pdf', 'pdf'),
    rep('raster', 'raster_p-01.png', 'image'),
    rep('capture:md', 'md.md', 'text'),
  ], false);
  assert.equal(pdfExport.primary.length, 1);
  assert.equal(pdfExport.primary[0].rep.filename, 'pdf.pdf');
  assert.equal(pdfExport.primary[0].render, 'pdf');
  assert.equal(pdfExport.demoted.length, 0);
  assert.equal(pdfExport.rastersOpen, false);

  const imgDownload = planVisuals('drive_export', [
    rep('capture:bin', 'file.png', 'image'),
  ], false);
  assert.equal(imgDownload.primary.length, 1);
  assert.equal(imgDownload.primary[0].rep.filename, 'file.png');
  assert.equal(imgDownload.primary[0].render, 'image');
});

test('visual_text_gap flag forces demoted visuals and the raster gallery open', () => {
  const htmlGap = planVisuals('html', [
    rep('capture:pdf', 'page.pdf', 'pdf'),
    rep('capture:png', 'page.png', 'image'),
    rep('raster', 'raster_p-1.png', 'image'),
  ], true);
  assert.equal(htmlGap.primary[0].rep.filename, 'page.png');
  assert.match(htmlGap.primary[0].caption, /inspect: possible image-only content/);
  assert.equal(htmlGap.demoted[0].rep.filename, 'page.pdf');
  assert.equal(htmlGap.demoted[0].open, true);
  assert.equal(htmlGap.rastersOpen, true);

  const pdfGap = planVisuals('pdf', [
    rep('capture:bin', 'original.pdf', 'pdf'),
    rep('raster', 'raster_p-01.png', 'image'),
  ], true);
  assert.equal(pdfGap.primary[0].rep.filename, 'original.pdf');
  assert.equal(pdfGap.rastersOpen, true);
});

test('source pin: renderCenter delegates visual selection to planVisuals', () => {
  assert.match(APP_JS_SRC, /const vp = planVisuals\(d\.kind,\s*reps,\s*s\.visual_text_gap\);/);
});
