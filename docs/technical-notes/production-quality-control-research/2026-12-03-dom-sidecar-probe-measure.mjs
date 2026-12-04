#!/usr/bin/env node
// #864 Stage-3 DOM sidecar -- Step 0 cost/fidelity probe (read-only measurement; no model spend).
//
//   node <this file>            reproduce every table from the cache, NO network
//   node <this file> --fetch    load the sample pages (<=60, polite) into the cache, then report
//
// Standalone prototype of the "render facts" read that would live inside segmentChrome's evaluate.
// It never touches existing files, the DB, or a pipeline stage. Reads: labels.json twin, per-district
// captures.json, page.txt sizes. Writes ONLY data/cache/dom-sidecar-probe/ (gitignored).
//
// Mirrored from capture_discovery.mjs (parsed from the file at runtime, not copied): user agent, goto
// waitUntil, OP_TIMEOUT_MS, TIME regex; imported: detectChallenge, DE_CHROME_LANDMARKS,
// categorizeEmbedHost, withTimeout.
// NOT mirrored: modal dismissal, the 500 ms post-dismiss wait, dialog handler, screenshot/pdf (which
// happen before the late segment read in production), captureInto's early readFrameText. Goto timeout
// is 20 s (brief) rather than the file's 15 s.
import { readFileSync, writeFileSync, mkdirSync, existsSync, readdirSync, statSync } from 'fs';
import path from 'path';
import zlib from 'zlib';
import { pathToFileURL, fileURLToPath } from 'url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..', '..', '..');
const SCRAPER = path.join(REPO, 'infrastructure', 'scraper');
const CAPTURE_SRC = path.join(SCRAPER, 'capture_discovery.mjs');
const CAP_ROOT = path.join(REPO, 'data', 'raw', 'lea-website-captures');
const LABELS = path.join(REPO, 'data', 'acquisition', 'stage5_review', 'labels.json');
const CACHE = path.join(REPO, 'data', 'cache', 'dom-sidecar-probe');
const PAGES = path.join(CACHE, 'pages');
const SEED = 20261203;
const MAX_PAGES = 60;
const HOST_GAP_MS = 2000;
const NAV_TIMEOUT_MS = 20000;
const REPS = 3;
const CORPUS_N = 5193;

// ---- constants parsed from the capture file (single source of truth) ----
const SRC = readFileSync(CAPTURE_SRC, 'utf8');
const UA = (SRC.match(/userAgent:\s*'([^']+)'/) || [])[1];
const OP_TIMEOUT_MS = Number((SRC.match(/const OP_TIMEOUT_MS = (\d+)/) || [])[1]);
const GOTO_WAIT = Function('return ' + (SRC.match(/const GOTO_WAIT = (\{[^}]*\})/) || [])[1])();
const SETTLE_MS = Number((SRC.match(/waitForTimeout\((\d+)\);\s*\n\s*rec\.final_url/) || [])[1] || 2500);
const TIME_RE_SRC = (SRC.match(/const TIME = \/(.*)\/g;/) || [])[1];
const TIME = () => new RegExp(TIME_RE_SRC, 'g');
if (!UA || !OP_TIMEOUT_MS || !TIME_RE_SRC) throw new Error('could not parse capture constants');

// ---- helpers ----
const rng = (a) => () => { a |= 0; a = (a + 0x6D2B79F5) | 0; let t = Math.imul(a ^ (a >>> 15), 1 | a);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
const shuffle = (arr, r) => { const a = arr.slice(); for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(r() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const pct = (a, q) => { if (!a.length) return NaN; const s = a.slice().sort((x, y) => x - y); return s[Math.max(0, Math.ceil(q * s.length) - 1)]; };
const med = (a) => pct(a, 0.5);
const mean = (a) => a.length ? a.reduce((x, y) => x + y, 0) / a.length : NaN;
const f = (x, d = 1) => (Number.isFinite(x) ? x.toFixed(d) : 'n/a');
const hostOfUrl = (u) => { try { return new URL(u).hostname.toLowerCase(); } catch { return ''; } };
const keyFile = (k) => k.replace(/[^A-Za-z0-9_-]/g, '_');
const normT = (s) => s.toLowerCase().replace(/[\s.]/g, '');

// ---- in-page prototype read (generic render facts, no policy) ----
const PROBE = (arg) => {
  const { LM, MAXDEPTH } = arg;
  const t0 = performance.now();
  const root = document.documentElement;
  const SKIP = new Set(['SCRIPT', 'STYLE', 'TEMPLATE']);
  const chainC = new Map(), pathC = new Map();
  const seg = (el) => {
    let n = 1; for (let s = el.previousElementSibling; s; s = s.previousElementSibling) if (s.tagName === el.tagName) n++;
    return el.tagName.toLowerCase() + ':' + n;
  };
  const chain = (el) => {
    let c = chainC.get(el); if (c) return c;
    c = (el.parentElement ? chain(el.parentElement) : []).concat(seg(el)); chainC.set(el, c); return c;
  };
  const pathOf = (el) => {
    let p = pathC.get(el); if (p !== undefined) return p;
    const c = chain(el); p = (c.length > MAXDEPTH ? '…>' : '') + c.slice(-MAXDEPTH).join('>'); pathC.set(el, p); return p;
  };
  const infoC = new Map();
  const describe = (a, how) => ({
    p: pathOf(a), tag: a.tagName.toLowerCase(), role: a.getAttribute('role') || '',
    cls: (typeof a.className === 'string' ? a.className : '').slice(0, 60), how,
    ctl: (() => { try { if (!a.id) return ''; const c = document.querySelector('[aria-controls~="' + CSS.escape(a.id) + '"]');
      if (!c) return ''; return c.getAttribute('role') === 'tab' ? 'tab' : (c.hasAttribute('aria-expanded') ? 'expanded' : 'other'); } catch { return ''; } })(),
  });
  const info = (el) => {
    let i = infoC.get(el); if (i) return i;
    const cs = getComputedStyle(el);
    if (cs.display === 'contents' && el.parentElement) {
      const pi = info(el.parentElement); i = Object.assign({}, pi, { fs: parseFloat(cs.fontSize) || 0, fw: cs.fontWeight });
      infoC.set(el, i); return i;
    }
    let v = true, hider = null;
    if (cs.visibility === 'hidden' || cs.visibility === 'collapse') { v = false; hider = describe(el, 'visibility'); }
    else if (el.getClientRects().length === 0) {
      v = false;
      for (let a = el; a; a = a.parentElement) {
        const c2 = getComputedStyle(a);
        if (c2.display === 'none') { hider = describe(a, a.tagName === 'HEAD' || a.tagName === 'NOSCRIPT' ? 'non-body' : 'display:none'); break; }
        if (a.hidden) { hider = describe(a, 'hidden-attr'); break; }
        if (c2.contentVisibility === 'hidden') { hider = describe(a, 'content-visibility'); break; }
        if (a.tagName === 'DETAILS' && !a.open) { hider = describe(a, 'details-closed'); break; }
      }
      if (!hider) hider = describe(el, 'zero-box');
    }
    const lm = el.closest(LM);
    const r = v ? el.getBoundingClientRect() : null;
    i = {
      p: pathOf(el), v, hider,
      l: lm ? (lm.getAttribute('role') || lm.tagName.toLowerCase()) : '',
      fs: parseFloat(cs.fontSize) || 0, fw: cs.fontWeight,
      y: r ? Math.round(r.top + window.scrollY) : 0,
      aria: !!el.closest('[aria-hidden="true"]'),
      ft: (el.closest('time') ? 't' : '') + (el.closest('article') ? 'a' : '') + (el.closest('[role=feed]') ? 'f' : ''),
    };
    infoC.set(el, i); return i;
  };

  // containers: element with >=3 same-tag children sharing a class signature
  const NOITEM = new Set(['SCRIPT', 'STYLE', 'OPTION', 'BR', 'META', 'LINK', 'SOURCE', 'TD', 'TH']);
  const containers = []; const cmap = new Map();
  for (const el of root.querySelectorAll('*')) {
    const ch = el.children; if (ch.length < 3 || containers.length >= 300) continue;
    const g = new Map();
    for (const c of ch) { if (NOITEM.has(c.tagName)) continue; const k = c.tagName + '|' + Array.from(c.classList).sort().join('.'); g.set(k, (g.get(k) || 0) + 1); }
    let bk = null, bn = 0; for (const [k, n] of g) if (n > bn) { bn = n; bk = k; }
    if (bn < 3) continue;
    const tot = (el.textContent || '').length; let lk = 0; for (const a of el.querySelectorAll('a')) lk += (a.textContent || '').length;
    cmap.set(el, containers.length);
    containers.push({ p: pathOf(el), item: bk.split('|')[0].toLowerCase(), n: bn, hasTimeTag: !!el.querySelector('time'),
      hasArticle: bk.startsWith('ARTICLE|') || !!el.querySelector('article'), role: el.getAttribute('role') || '',
      linkDensity: tot ? Math.round((lk / tot) * 100) / 100 : 0 });
  }
  const cidC = new Map();
  const cidx = (el) => {
    const stack = []; let a = el, res = -1;
    while (a) { if (cidC.has(a)) { res = cidC.get(a); break; } if (cmap.has(a)) { res = cmap.get(a); cidC.set(a, res); break; } stack.push(a); a = a.parentElement; }
    for (const s of stack) cidC.set(s, res); return res;
  };

  const nodes = [];
  const tw = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let n = tw.nextNode(); n; n = tw.nextNode()) {
    const par = n.parentElement; if (!par || SKIP.has(par.tagName)) continue;
    const t = n.nodeValue.trim(); if (!t) continue;
    const i = info(par);
    const o = { t, p: i.p, l: i.l, v: i.v, fs: i.fs, fw: i.fw, y: i.y, c: cidx(par) };
    if (!i.v) o.h = i.hider; if (i.aria) o.aria = 1; if (i.ft) o.ft = i.ft;
    nodes.push(o);
  }
  const structural = Array.from(root.querySelectorAll('[role=feed],[role=tabpanel],[role=tablist],details')).slice(0, 300).map((e) => ({
    tag: e.tagName.toLowerCase(), role: e.getAttribute('role') || '', p: pathOf(e), open: e.tagName === 'DETAILS' ? e.open : undefined,
    rendered: e.getClientRects().length > 0 }));
  const iframes = Array.from(root.querySelectorAll('iframe')).map((e) => {
    let host = ''; try { host = new URL(e.getAttribute('src') || '', location.href).hostname; } catch { /* */ }
    const cs = getComputedStyle(e);
    return { host, srcdoc: e.hasAttribute('srcdoc'), width: e.getAttribute('width') || '', height: e.getAttribute('height') || '',
      visible: e.getClientRects().length > 0 && cs.visibility === 'visible' && cs.display !== 'none' };
  });
  let shadowHosts = 0; for (const e of root.querySelectorAll('*')) if (e.shadowRoot) shadowHosts++;
  const counts = { shadowHosts, canvas: root.querySelectorAll('canvas').length, noscript: root.querySelectorAll('noscript').length,
    select: root.querySelectorAll('select').length, textarea: root.querySelectorAll('textarea').length,
    input: root.querySelectorAll('input').length, timeEls: root.querySelectorAll('time').length,
    articles: root.querySelectorAll('article').length, feedRoles: root.querySelectorAll('[role=feed]').length };
  return { innerText: document.body && document.body.innerText ? document.body.innerText : '', nodes, containers, structural, iframes, counts,
    inPageMs: performance.now() - t0 };
};

const PSEUDO = () => {
  let n = 0, chars = 0; const els = document.querySelectorAll('*');
  for (let k = 0; k < els.length && k < 20000; k++) for (const ps of ['::before', '::after']) {
    const c = getComputedStyle(els[k], ps).content;
    if (c && c !== 'none' && c !== 'normal' && c !== '""' && c !== "''") { n++; chars += c.length; }
  }
  return { n, chars };
};

// ---- sample selection ----
function loadPool() {
  const labels = JSON.parse(readFileSync(LABELS, 'utf8'));
  const lab = new Map(labels.map((l) => [l.rec_key, l]));
  const dirs = readdirSync(CAP_ROOT).filter((d) => /^\d{7}_/.test(d));
  const pool = [];
  for (const d of dirs) {
    const did = d.slice(0, 7); let caps;
    try { caps = JSON.parse(readFileSync(path.join(CAP_ROOT, d, 'captures.json'), 'utf8')); } catch { continue; }
    for (const r of caps) {
      if (r.kind !== 'html' || !r.ok || !r.hash || !/^https?:/.test(r.url || '')) continue;
      const dir = path.join(CAP_ROOT, d, 'captures', r.hash); const txt = path.join(dir, 'page.txt');
      if (!existsSync(txt)) continue;
      const key = `${did}:${r.hash}`; const l = lab.get(key);
      const fac = l ? JSON.parse(l.facets_json || '{}') : {};
      let pth = ''; try { pth = new URL(r.url).pathname; } catch { /* */ }
      pool.push({ key, did, dir, url: r.url, host: hostOfUrl(r.url), cms: (r.fingerprint && r.fingerprint.cms_hint) || 'none',
        label: l ? l.primary_label : null, facets: fac, txtBytes: statSync(txt).size, textTimes: r.text_times, home: pth === '/' || pth === '' });
    }
  }
  return pool;
}
const POS = new Set(['school_start_end_list', 'school_bell_table', 'school_start_end_prose', 'district_hub_by_band', 'district_hub_by_school', 'explicit_instructional_time', 'target_other_shape']);

function selectSample(pool) {
  const r = rng(SEED); const used = new Set(); const hostN = {}; const vendN = {}; const out = [];
  const take = (stratum, cands, want, prefer = []) => {
    let got = 0;
    for (const c of prefer) { if (got >= want) break; if (used.has(c.key) || (hostN[c.host] || 0) >= 3) continue; used.add(c.key); hostN[c.host] = (hostN[c.host] || 0) + 1; vendN[c.cms] = (vendN[c.cms] || 0) + 1; out.push({ ...c, stratum }); got++; }
    let rest = shuffle(cands.filter((c) => !used.has(c.key)), r);
    while (got < want && rest.length) {
      rest.sort((a, b) => (vendN[a.cms] || 0) - (vendN[b.cms] || 0) || (hostN[a.host] || 0) - (hostN[b.host] || 0));
      const c = rest.shift(); if ((hostN[c.host] || 0) >= 3) continue;
      used.add(c.key); hostN[c.host] = (hostN[c.host] || 0) + 1; vendN[c.cms] = (vendN[c.cms] || 0) + 1; out.push({ ...c, stratum }); got++;
    }
  };
  const cedar = pool.filter((p) => p.key === '1906540:98be08e574');
  const fs = pool.filter((p) => /finalsite/i.test(p.cms) && p.textTimes > 0);
  take('hidden_panel', fs, 10, cedar);
  take('positive', pool.filter((p) => POS.has(p.label)), 15);
  take('feed_calendar', pool.filter((p) => !POS.has(p.label) && (p.facets.news_feed === 'yes' || p.facets.community_calendar === 'yes')), 10);
  const sizes = pool.map((p) => p.txtBytes).sort((a, b) => a - b); const p90 = sizes[Math.floor(sizes.length * 0.9)];
  take('large', pool.filter((p) => p.txtBytes >= p90), 10);
  take('home', pool.filter((p) => p.home), 5);
  return { seed: SEED, poolSize: pool.length, p90TxtBytes: p90, pages: out };
}

// ---- fetch ----
async function doFetch() {
  mkdirSync(PAGES, { recursive: true });
  const pool = loadPool(); const sample = selectSample(pool);
  sample.pages = sample.pages.slice(0, MAX_PAGES);
  writeFileSync(path.join(CACHE, 'sample.json'), JSON.stringify(sample, null, 1));
  const cap = await import(pathToFileURL(CAPTURE_SRC).href);
  const { chromium } = await import(pathToFileURL(path.join(SCRAPER, 'node_modules', 'playwright', 'index.mjs')).href);
  const LM = cap.DE_CHROME_LANDMARKS.concat(['main', '[role="main"]', 'aside', '[role="complementary"]']).join(',');
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  const ctx = await browser.newContext({ ignoreHTTPSErrors: true, userAgent: UA });
  const lastHit = {}; const blocked = new Set(); let n = 0;
  for (const s of sample.pages) {
    n++; const out = { key: s.key, stratum: s.stratum, url: s.url, host: s.host, cms: s.cms, label: s.label, facets: s.facets, txtBytes: s.txtBytes,
      textTimesProd: s.textTimes, disk: {}, fetchedAt: new Date().toISOString() };
    for (const [k, fn] of [['txt', 'page.txt'], ['png', 'page.png'], ['pdf', 'page.pdf']]) { try { out.disk[k] = statSync(path.join(s.dir, fn)).size; } catch { out.disk[k] = null; } }
    if (blocked.has(s.host)) { out.outcome = 'skipped_host_challenged'; writeFileSync(path.join(PAGES, keyFile(s.key) + '.json'), JSON.stringify(out)); continue; }
    const wait = (lastHit[s.host] || 0) + HOST_GAP_MS - Date.now(); if (wait > 0) await sleep(wait);
    const page = await ctx.newPage();
    try {
      const tg = Date.now();
      const resp = await page.goto(s.url, { ...GOTO_WAIT, timeout: NAV_TIMEOUT_MS }).catch((e) => { out.gotoErr = String(e.message).slice(0, 120); return null; });
      await page.waitForTimeout(SETTLE_MS);
      out.gotoMs = Date.now() - tg; out.status = resp ? resp.status() : null; out.finalUrl = page.url();
      if (!resp && page.url() === 'about:blank') { out.outcome = 'failed'; continue; }
      let base0;
      try { base0 = await cap.withTimeout(page.evaluate(() => document.body ? document.body.innerText : ''), OP_TIMEOUT_MS, 'baseline'); } catch (e) { out.outcome = 'failed'; out.err = String(e.message).slice(0, 120); continue; }
      const ch = cap.detectChallenge(resp ? resp.headers() : {}, base0);
      if (ch) { out.outcome = 'challenge'; out.challenge = ch; blocked.add(s.host); continue; }
      out.baselineMs = []; out.probeMs = [];
      let res = null;
      for (let k = 0; k < REPS; k++) {
        let t = process.hrtime.bigint(); await page.evaluate(() => document.body ? document.body.innerText : '');
        out.baselineMs.push(Number(process.hrtime.bigint() - t) / 1e6);
        t = process.hrtime.bigint();
        const r = await cap.withTimeout(page.evaluate(PROBE, { LM, MAXDEPTH: 10 }), OP_TIMEOUT_MS, 'probe');
        out.probeMs.push(Number(process.hrtime.bigint() - t) / 1e6);
        if (!res) res = r;
      }
      out.main = res;
      const mainOrigin = (() => { try { return new URL(page.url()).origin; } catch { return ''; } })();
      out.frames = []; out.crossOriginFrames = []; out.frameMs = [];
      for (const fr of page.frames()) {
        if (fr === page.mainFrame()) continue;
        const fu = fr.url(); let same = false;
        try { same = fu === 'about:blank' || fu === 'about:srcdoc' || new URL(fu).origin === mainOrigin; } catch { /* */ }
        if (!same) { out.crossOriginFrames.push(hostOfUrl(fu) || fu.slice(0, 40)); continue; }
        try { const t = process.hrtime.bigint();
          const r = await cap.withTimeout(fr.evaluate(PROBE, { LM, MAXDEPTH: 10 }), OP_TIMEOUT_MS, 'frame');
          out.frameMs.push(Number(process.hrtime.bigint() - t) / 1e6); out.frames.push({ url: fu.slice(0, 120), ...r });
        } catch (e) { out.frames.push({ url: fu.slice(0, 120), err: String(e.message).slice(0, 80) }); }
      }
      out.pseudo = await page.evaluate(PSEUDO).catch(() => null);
      out.outcome = 'ok';
    } catch (e) { out.outcome = out.outcome || 'failed'; out.err = String(e.message).slice(0, 120); }
    finally { await page.close().catch(() => {}); lastHit[s.host] = Date.now();
      writeFileSync(path.join(PAGES, keyFile(s.key) + '.json'), JSON.stringify(out));
      console.error(`[${n}/${sample.pages.length}] ${out.outcome} ${s.stratum} ${s.host}`); }
  }
  await browser.close();
}

// ---- report ----
const timesOf = (s) => (s.match(TIME()) || []).map(normT);
const msetAdd = (m, k) => m.set(k, (m.get(k) || 0) + 1);
function mechanism(h) {
  if (!h) return 'visible';
  const c = `${h.cls} ${h.tag}`.toLowerCase();
  if (h.how === 'non-body') return 'non-body(head/noscript)';
  if (h.how === 'details-closed') return 'details';
  if (h.role === 'tabpanel' || h.ctl === 'tab' || /tab/.test(c)) return 'tabpanel';
  if (h.ctl === 'expanded' || /accordion|collaps|toggle|expand/.test(c)) return 'accordion';
  if (/carousel|slick|swiper|slide|gallery/.test(c)) return 'carousel';
  if (h.how === 'hidden-attr') return 'hidden-attr(other)';
  if (h.how === 'visibility') return 'visibility:hidden';
  if (h.how === 'zero-box') return 'zero-box(other)';
  return 'display:none(other)';
}
const lmName = (l) => ({ banner: 'header', header: 'header', contentinfo: 'footer', footer: 'footer', navigation: 'nav', nav: 'nav', main: 'main', aside: 'aside', complementary: 'aside' }[l] || 'none');
const row = (cols) => cols.join(' | ');

function report() {
  if (!existsSync(PAGES)) { console.log('NOTHING MEASURED: no cache. Run with --fetch.'); return; }
  const sample = JSON.parse(readFileSync(path.join(CACHE, 'sample.json'), 'utf8'));
  const recs = readdirSync(PAGES).filter((x) => x.endsWith('.json')).map((x) => JSON.parse(readFileSync(path.join(PAGES, x), 'utf8')));
  const ok = recs.filter((r) => r.outcome === 'ok');
  if (!ok.length) { console.log('NOTHING MEASURED: no loaded pages in cache.'); return; }
  const strata = ['positive', 'feed_calendar', 'hidden_panel', 'large', 'home'];
  console.log(`# DOM sidecar probe -- seed ${sample.seed}, pool ${sample.poolSize} captures, page.txt p90 = ${sample.p90TxtBytes} B`);
  console.log(`Constants from capture_discovery.mjs: UA="${UA}" OP_TIMEOUT_MS=${OP_TIMEOUT_MS} goto=${JSON.stringify(GOTO_WAIT)} (probe used ${NAV_TIMEOUT_MS} ms) settle=${SETTLE_MS} ms TIME=/${TIME_RE_SRC}/g`);

  console.log('\n## C1 sample');
  console.log(row(['stratum', 'selected', 'ok', 'failed', 'challenge', 'skipped']));
  for (const s of strata) { const a = recs.filter((r) => r.stratum === s);
    console.log(row([s, a.length, a.filter((r) => r.outcome === 'ok').length, a.filter((r) => r.outcome === 'failed').length, a.filter((r) => r.outcome === 'challenge').length, a.filter((r) => /^skipped/.test(r.outcome)).length])); }
  console.log(`attempted=${recs.filter((r) => r.outcome !== 'skipped_host_challenged').length} loaded=${ok.length} blocked(challenge)=${recs.filter((r) => r.outcome === 'challenge').length} skipped=${recs.filter((r) => /^skipped/.test(r.outcome)).length} hosts=${new Set(recs.map((r) => r.host)).size}`);
  const vc = {}; for (const r of recs) vc[r.cms] = (vc[r.cms] || 0) + 1;
  console.log('vendors (cms_hint):', Object.entries(vc).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k}=${v}`).join(', '));
  for (const r of recs) console.log(`  ${r.outcome.padEnd(8)} ${r.stratum.padEnd(13)} ${r.key.padEnd(18)} ${r.cms.padEnd(16)} ${r.host}${r.err ? ' ERR ' + r.err : ''}${r.challenge ? ' CH ' + r.challenge : ''}`);

  console.log('\n## C2 cost (ms are node-side round trips, incl. serialisation; first run = cold)');
  const P = ok.map((r) => {
    const side = { nodes: r.main.nodes, containers: r.main.containers, structural: r.main.structural, iframes: r.main.iframes, counts: r.main.counts,
      frames: r.frames.map((f) => ({ url: f.url, nodes: f.nodes, containers: f.containers, structural: f.structural, iframes: f.iframes, counts: f.counts })), crossOriginFrames: r.crossOriginFrames };
    const raw = Buffer.from(JSON.stringify(side)); return { r, raw: raw.length, gz: zlib.gzipSync(raw).length,
      nodesN: r.main.nodes.length + r.frames.reduce((a, f) => a + (f.nodes ? f.nodes.length : 0), 0), contN: r.main.containers.length };
  });
  const st = (name, a, d = 1) => console.log(row([name.padEnd(34), 'median ' + f(med(a), d), 'p90 ' + f(pct(a, 0.9), d), 'max ' + f(Math.max(...a), d), 'n=' + a.length]));
  st('baseline innerText ms (cold)', ok.map((r) => r.baselineMs[0]));
  st('probe evaluate ms (cold)', ok.map((r) => r.probeMs[0]));
  st('probe evaluate ms (min of reps)', ok.map((r) => Math.min(...r.probeMs)));
  st('probe in-page ms (cold)', ok.map((r) => r.main.inPageMs));
  st('frame probes total ms', ok.map((r) => r.frameMs.reduce((a, b) => a + b, 0)));
  st('probe cold as % of OP_TIMEOUT', ok.map((r) => 100 * r.probeMs[0] / OP_TIMEOUT_MS), 3);
  st('text nodes (main+frames)', P.map((p) => p.nodesN), 0);
  st('containers (main)', P.map((p) => p.contN), 0);
  st('sidecar raw bytes', P.map((p) => p.raw), 0);
  st('sidecar gzip bytes', P.map((p) => p.gz), 0);
  st('page.txt bytes (disk)', ok.map((r) => r.disk.txt).filter((x) => x != null), 0);
  st('page.png bytes (disk)', ok.map((r) => r.disk.png).filter((x) => x != null), 0);
  st('page.pdf bytes (disk)', ok.map((r) => r.disk.pdf).filter((x) => x != null), 0);
  st('gzip / page.txt ratio', P.filter((p) => p.r.disk.txt).map((p) => p.gz / p.r.disk.txt), 2);
  st('raw / page.txt ratio', P.filter((p) => p.r.disk.txt).map((p) => p.raw / p.r.disk.txt), 2);
  const diskAll = ok.map((r) => (r.disk.txt || 0) + (r.disk.png || 0) + (r.disk.pdf || 0));
  const gzs = P.map((p) => p.gz);
  console.log(`ESTIMATE ${CORPUS_N} captures: gz sidecar = ${f(CORPUS_N * med(gzs) / 1e6)} MB (median-based) .. ${f(CORPUS_N * mean(gzs) / 1e6)} MB (sample-mean-based; sample over-weights large pages); existing txt+png+pdf per capture in sample mean ${f(mean(diskAll) / 1e6, 2)} MB => ${f(CORPUS_N * mean(diskAll) / 1e9, 1)} GB`);
  console.log(`gotoMs median ${f(med(ok.map((r) => r.gotoMs)), 0)}`);

  console.log('\n## C3 fidelity (main frame; visible nodes joined by " " vs innerText from the SAME evaluate)');
  const collapse = (s) => s.replace(/\s+/g, ' ').trim(); const strip = (s) => s.replace(/\s+/g, '');
  let e1 = 0, e2 = 0, e3 = 0; const mism = [];
  for (const r of ok) {
    const vis = r.main.nodes.filter((n) => n.v).map((n) => n.t).join(' '); const it = r.main.innerText;
    const a = collapse(vis), b = collapse(it);
    const x1 = a === b, x2 = strip(vis) === strip(it), x3 = strip(vis).toLowerCase() === strip(it).toLowerCase();
    if (x1) e1++; if (x2) e2++; if (x3) e3++;
    if (!x2) {
      const wa = new Map(), wb = new Map(); for (const w of a.toLowerCase().split(' ')) msetAdd(wa, w); for (const w of b.toLowerCase().split(' ')) msetAdd(wb, w);
      let missing = 0, extra = 0; const ms = [], ex = [];
      for (const [w, c] of wb) { const d = c - (wa.get(w) || 0); if (d > 0) { missing += d; if (ms.length < 6) ms.push(w); } }
      for (const [w, c] of wa) { const d = c - (wb.get(w) || 0); if (d > 0) { extra += d; if (ex.length < 6) ex.push(w); } }
      const ctr = r.main.counts; const cause = [];
      if (x3 === false && strip(vis).toLowerCase() === strip(it).toLowerCase()) cause.push('case');
      if (r.pseudo && r.pseudo.n) cause.push(`pseudo-content(${r.pseudo.n})`);
      if (ctr.shadowHosts) cause.push(`shadow(${ctr.shadowHosts})`);
      if (ctr.canvas) cause.push(`canvas(${ctr.canvas})`);
      if (ctr.select || ctr.textarea || ctr.input) cause.push('form-controls');
      mism.push({ key: r.key, stratum: r.stratum, itLen: it.length, visLen: vis.length, missingWords: missing, extraWords: extra, causeSignals: cause.join(',') || 'none', missingEx: ms.join('|'), extraEx: ex.join('|') });
    }
  }
  console.log(`exact match, collapsed whitespace: ${e1}/${ok.length}; whitespace-stripped: ${e2}/${ok.length}; whitespace-stripped + case-insens: ${e3}/${ok.length}`);
  console.log('mismatches (whitespace-stripped): key | stratum | innerText chars | visible-node chars | words in innerText not in nodes | words in nodes not in innerText | cause signals on page | examples');
  for (const m of mism) console.log(`  ${m.key} | ${m.stratum} | ${m.itLen} | ${m.visLen} | ${m.missingWords} | ${m.extraWords} | ${m.causeSignals} | miss[${m.missingEx}] extra[${m.extraEx}]`);
  if (mism.length) console.log(`  diff size (words) median missing ${f(med(mism.map((m) => m.missingWords)), 0)} extra ${f(med(mism.map((m) => m.extraWords)), 0)}; relative to innerText chars median ${f(100 * med(mism.map((m) => (m.missingWords + m.extraWords) / Math.max(1, m.itLen / 6))), 1)}% (words approximated as chars/6)`);
  let tot = 0, hitS = 0, hitCore = 0, totCore = 0; const perPageShare = [];
  for (const r of ok) {
    const it = timesOf(r.main.innerText); const sc = new Map(); const sc2 = new Map();
    for (const n of r.main.nodes) for (const t of timesOf(n.t)) { msetAdd(sc, t); msetAdd(sc2, t.replace(/[ap]m$/, '')); }
    let h = 0; for (const t of it) { if ((sc.get(t) || 0) > 0) { sc.set(t, sc.get(t) - 1); h++; } }
    let h2 = 0; for (const t of it.map((x) => x.replace(/[ap]m$/, ''))) { if ((sc2.get(t) || 0) > 0) { sc2.set(t, sc2.get(t) - 1); h2++; } }
    tot += it.length; hitS += h; hitCore += h2; if (it.length) perPageShare.push(h / it.length);
  }
  console.log(`clock-time strings in innerText found inside sidecar text nodes (multiset): strict ${hitS}/${tot} = ${f(100 * hitS / tot, 1)}%; digits-only (meridian ignored) ${hitCore}/${tot} = ${f(100 * hitCore / tot, 1)}%; per-page median ${f(100 * med(perPageShare), 1)}%`);

  console.log('\n## C4 what the sidecar sees that flat text does not');
  console.log(row(['key', 'stratum', 'innerText times', 'times in hidden nodes', 'hidden w/ string absent from visible', 'mechanisms (hidden-time count)', 'frames(same-origin) nodes/times', 'cross-origin iframe hosts']));
  const mechTot = {}; const hs = [];
  for (const r of ok) {
    const vis = new Set(timesOf(r.main.innerText)); const it = timesOf(r.main.innerText).length;
    let ht = 0, hnew = 0; const mech = {};
    for (const n of r.main.nodes) if (!n.v) { const ts = timesOf(n.t); if (!ts.length) continue; const m = mechanism(n.h); if (m === 'non-body(head/noscript)') continue;
      ht += ts.length; mech[m] = (mech[m] || 0) + ts.length; mechTot[m] = (mechTot[m] || 0) + ts.length; for (const t of ts) if (!vis.has(t)) hnew++; }
    const fn = r.frames.reduce((a, fr) => a + (fr.nodes ? fr.nodes.length : 0), 0);
    const ft = r.frames.reduce((a, fr) => a + (fr.nodes || []).filter((n) => n.v).reduce((b, n) => b + timesOf(n.t).length, 0), 0);
    const xo = {}; for (const h of r.crossOriginFrames) xo[h] = (xo[h] || 0) + 1;
    hs.push({ r, ht, it });
    console.log(row([r.key, r.stratum, it, ht, hnew, Object.entries(mech).map(([k, v]) => `${k}=${v}`).join(';') || '-', `${r.frames.length}f ${fn}/${ft}`, Object.keys(xo).join(',') || '-']));
  }
  console.log('hidden-time mechanisms pooled:', Object.entries(mechTot).map(([k, v]) => `${k}=${v}`).join(', ') || 'none');
  const hp = hs.filter((x) => x.r.stratum === 'hidden_panel');
  console.log(`hidden-panel stratum: pages ${hp.length}, innerText times ${hp.reduce((a, x) => a + x.it, 0)}, hidden-node times ${hp.reduce((a, x) => a + x.ht, 0)}; pages with hidden>0: ${hp.filter((x) => x.ht > 0).length}`);
  const cr = hs.find((x) => x.r.key === '1906540:98be08e574'); console.log(cr ? `Cedar Rapids live: innerText times ${cr.it}, hidden-node times ${cr.ht} (production capture saw 54 of 110)` : 'Cedar Rapids page not in loaded set');
  const sp = ok.map((r) => r.main.structural.map((s) => s.role || s.tag)); const sc = {}; for (const a of sp) for (const k of a) sc[k] = (sc[k] || 0) + 1; console.log('structural elements pooled:', JSON.stringify(sc));

  console.log('\n## C5 region-tagging feasibility (descriptive)');
  console.log(row(['stratum', 'pages', '%repeated container', '%<time> el', '%role=feed', '%article list', '%calendar/social iframe', '%times in any container (pooled)', '%times in feed-like region', '%times in landmark main']));
  for (const s of ['positive', 'feed_calendar', 'hidden_panel', 'large', 'home']) {
    const a = ok.filter((r) => r.stratum === s); if (!a.length) continue; const sh = (fn) => f(100 * a.filter(fn).length / a.length, 0);
    let tt = 0, inC = 0, inF = 0, inMain = 0;
    for (const r of a) for (const n of r.main.nodes) { if (!n.v) continue; const k = timesOf(n.t).length; if (!k) continue; tt += k;
      if (n.c >= 0) inC += k;
      const c = n.c >= 0 ? r.main.containers[n.c] : null;
      if ((c && (c.hasTimeTag || c.hasArticle || c.role === 'feed')) || n.ft) inF += k;
      if (lmName(n.l) === 'main') inMain += k; }
    console.log(row([s, a.length, sh((r) => r.main.containers.length > 0), sh((r) => r.main.counts.timeEls > 0), sh((r) => r.main.counts.feedRoles > 0),
      sh((r) => r.main.containers.some((c) => c.hasArticle)), sh((r) => r.main.iframes.some((i) => ['social', 'calendar'].includes(cap_categorize(i.host)))),
      f(100 * inC / (tt || 1), 0) + ` (of ${tt})`, f(100 * inF / (tt || 1), 0), f(100 * inMain / (tt || 1), 0)]));
  }

  console.log('\n## C6 landmark coverage');
  const names = ['header', 'footer', 'nav', 'main', 'aside'];
  console.log(row(['landmark', '% pages present', '% visible text chars (pooled)', '% visible clock times (pooled)']));
  let tc = 0, tt2 = 0; const lc = {}, lt = {}, lp = {};
  for (const r of ok) { const seen = new Set(); for (const n of r.main.nodes) { if (!n.v) continue; const nm = lmName(n.l); const k = timesOf(n.t).length;
    tc += n.t.length; tt2 += k; lc[nm] = (lc[nm] || 0) + n.t.length; lt[nm] = (lt[nm] || 0) + k; seen.add(nm); } for (const nm of seen) lp[nm] = (lp[nm] || 0) + 1; }
  for (const nm of names.concat('none')) console.log(row([nm, f(100 * (lp[nm] || 0) / ok.length, 0), f(100 * (lc[nm] || 0) / tc, 1), f(100 * (lt[nm] || 0) / (tt2 || 1), 1)]));

  console.log('\n## C7 caveats');
  console.log('- Live pages differ from the mid-2026 captures (content, CMS widgets, cookie banners may have changed).');
  console.log(`- ${recs.length} pages is a small sample; stratum sizes are 5-15; the large stratum is selected by page.txt size so size stats over-weight big pages.`);
  console.log('- Standalone read, not the in-pipeline read: MIRRORED = UA, domcontentloaded goto, fixed settle wait, ignoreHTTPSErrors, challenge detection, OP_TIMEOUT wrap. NOT MIRRORED = modal dismissal (and its 500 ms wait), dialog handler, screenshot + pdf before the late read, early readFrameText, removal of landmarks after the read, 15 s goto (used 20 s), per-district concurrency/contention (probe is serial, so timings are optimistic).');
  console.log('- Scripts/styles/templates skipped; aria-hidden text is rendered so counted visible (flagged separately); frames are read only if same-origin (Playwright could read cross-origin frames; capture_discovery tries all).');
  console.log('- #685 hidden-panel stratum = Cedar Rapids + Finalsite-hosted pages with prod text_times>0 (role=tabpanel evidence is not persisted, so not identifiable offline).');
}
let cap_categorize = (h) => { h = (h || '').toLowerCase();
  if (/facebook|twitter|x\.com|instagram|tiktok|youtube|linkedin|juicer|curator|elfsight|sociablekit|livewhale/.test(h)) return 'social';
  if (/calendar|(?:^|\.)cal\.|teamup|localist|trumba|helloasso|fullcalendar|google\.com\/calendar/.test(h)) return 'calendar'; return 'other'; };
// use the pipeline's own categoriser when importable (identical regexes; the fallback above is a verbatim copy)
try { const m = await import(pathToFileURL(CAPTURE_SRC).href); cap_categorize = m.categorizeEmbedHost; } catch { /* keep copy */ }

if (process.argv.includes('--fetch')) await doFetch();
report();
