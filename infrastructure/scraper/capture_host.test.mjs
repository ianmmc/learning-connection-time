import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFile, execFileSync } from 'node:child_process';
import { createServer } from 'node:http';
import { promisify } from 'node:util';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { securityHost } from './capture_discovery.mjs';

test('security bar uses the ICANN registered domain (#1400)', () => {
  assert.equal(securityHost('https://a.district.k12.ca.us'), 'district.k12.ca.us');
  assert.equal(securityHost('https://b.district.k12.ca.us'), 'district.k12.ca.us');
  assert.notEqual(securityHost('https://x.k12.ca.us'), securityHost('https://y.k12.ca.us'));
  assert.equal(securityHost('http://www.example.org'), securityHost('https://files.example.org'));
  assert.equal(securityHost('https://tenant.github.io'), 'github.io');
});

test('a stored block stops sibling and apex probes and requests (#1400)', t => {
  const { run, write } = fixture(t);
  write('captures.json', [{ url: 'https://schools.example.org/old', ok: false, err: 'security_block' }]);
  const { requests, records } = run(['https://files.example.org/new', 'https://example.org/new']);
  assert.deepEqual(requests, []);
  assert.equal(records.length, 3);
  for (const record of records) assert.match(record.err, /^security_block/);
});

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'capture-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const dir = join(root, 'd');
  mkdirSync(dir);
  const trace = join(root, 'trace');
  const write = (file, data) => writeFileSync(join(dir, file), JSON.stringify(data));
  function run(urls, mode = 'default', concurrency = 5) {
    write('candidates.json', { candidates: urls.map(url => ({ url })) });
    writeFileSync(trace, '');
    const args = mode === 'default' ? [root, concurrency] : ['district', root, 'd', concurrency, 10, mode];
    const stdout = execFileSync(process.execPath,
      ['--import', './capture_offline.mjs', 'capture_discovery.mjs', ...args],
      { cwd: import.meta.dirname, encoding: 'utf8', env: { ...process.env, TRACE: trace } });
    const records = JSON.parse(readFileSync(join(dir, 'captures.json')));
    const summary = JSON.parse(stdout.match(/^CAPTURE_SUMMARY (.+)$/m)[1]);
    assert.equal(summary.n_records, records.length);
    assert.equal(summary.n_ok, records.filter(r => r.ok).length);
    assert.equal(summary.n_failed, records.filter(r => !r.ok).length);
    assert.equal(summary.n_not_attempted, records.filter(r => r.err?.startsWith('not_attempted')).length);
    return { records, requests: readFileSync(trace, 'utf8').split('\n').filter(Boolean) };
  }
  return { run, write, root, dir, trace };
}

const home = 'https://test.invalid/';
const other = 'https://other.invalid/';

// Real Chromium against loopback stubs: a page-only mock cannot exercise popup or
// worker targets. The probe also stays on loopback (HTTPS port 443).
async function localCapture(t, paths, serve, blocked = false) {
  const { root, dir, write } = fixture(t);
  const hits = [];
  async function listen(host, isFrame = false) {
    const server = createServer((req, res) => {
      hits.push(req.url);
      res.setHeader('content-type', 'text/html');
      if (host === 'localhost') res.end('barred');
      else if (!isFrame) serve(req.url, res, barred, frame);
      else if (req.url === '/redirect') res.writeHead(302, { location: barred + '/indirect' }).end();
      else res.end(`<img src="${barred}/image"><img src="/redirect">`);
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    return `http://${host}:${server.address().port}`;
  }
  const barred = await listen('localhost');
  const frame = await listen('127.0.0.1', true);
  const origin = await listen('127.0.0.1');
  if (blocked) write('captures.json', [{ url: barred + '/old', ok: false, err: 'security_block' }]);
  write('candidates.json', { candidates: paths.map(p => ({ url: origin + p })) });
  const { stdout } = await promisify(execFile)(process.execPath, ['capture_discovery.mjs', root, '5'],
    { cwd: import.meta.dirname, timeout: 30000 });
  const records = JSON.parse(readFileSync(join(dir, 'captures.json')));
  const summary = JSON.parse(stdout.match(/^CAPTURE_SUMMARY (.+)$/m)[1]);
  assert.equal(summary.n_ok, records.filter(r => r.ok).length);
  return { hits, records: blocked ? records.slice(1) : records, barred };
}

test('popup and cross-origin frame cannot contact a barred host', async t => {
  const { hits, records } = await localCapture(t, ['/page'], (_, res, barred, frame) =>
    res.end(`<script>window.open('${barred}/popup')</script><iframe src="${frame}/frame"></iframe>`), true);
  assert.ok(hits.includes('/frame'));
  assert.ok(hits.includes('/redirect'));
  assert.deepEqual(hits.filter(p => ['/image', '/popup', '/indirect'].includes(p)), []);
  assert.equal(records[0].ok, true);
});

test('workers and WebSocket handshakes respect host bars', async t => {
  const { hits, records } = await localCapture(t, ['/page'], (p, res, barred) => {
    if (p.endsWith('.js')) return res.writeHead(200, { 'content-type': 'application/javascript' })
      .end(`fetch('${barred}${p}-direct'); fetch('${p}-redirect');`);
    if (p.endsWith('-redirect')) return res.writeHead(302, { location: barred + '/indirect' }).end();
    res.end(`<script>
      const shared = new SharedWorker('/shared.js');
      const dedicated = new Worker('/worker.js');
      new WebSocket('${barred.replace('http:', 'ws:')}/socket');
      navigator.serviceWorker.register('/service.js');
    </script>`);
  }, true);
  assert.equal(records[0].ok, true);
  for (const p of ['/shared.js-redirect', '/worker.js-redirect']) assert.ok(hits.includes(p), hits);
  assert.deepEqual(hits.filter(p => /-direct$|indirect|socket|service/.test(p)), []);
});

test('delayed JS and meta navigations cannot turn an error page into a success', async t => {
  const { hits, records, barred } = await localCapture(t, ['/js', '/meta'], (p, res, dest) =>
    res.end(p === '/js' ? `<script>setTimeout(() => location.href='${dest}/late', 300)</script>`
      : `<meta http-equiv="refresh" content="1;url=${dest}/late">`), true);
  assert.ok(!hits.includes('/late'));
  assert.equal(records.length, 2);
  for (const r of records) {
    assert.equal(r.ok, false);
    assert.equal(r.final_url, barred + '/late');
    assert.match(r.err, /destination.*barred/);
  }
});

test('unblocked capture keeps popup, cookies, redirects and downloads', async t => {
  const { hits, records } = await localCapture(t, ['/index'], (p, res) => {
    if (p === '/popup') {
      assert.equal(res.req.headers.cookie, 'sid=abc');
      return res.end('Hello');
    }
    if (p === '/go.pdf') return res.writeHead(302, { location: '/hop' }).end();
    if (p === '/hop') return res.writeHead(307, { location: '/file.pdf' }).end();
    if (p === '/file.pdf') return res.writeHead(200, {
      'content-type': 'application/pdf', 'content-disposition': 'attachment; filename=file.pdf',
    }).end('%PDF-1.4');
    res.setHeader('set-cookie', 'sid=abc');
    res.end('<script>window.open("/popup")</script><a href="/go.pdf">Bell schedule</a>');
  });
  assert.deepEqual(hits.filter(p => p !== '/favicon.ico'), ['/index', '/index', '/popup', '/go.pdf', '/hop', '/file.pdf']);
  assert.deepEqual(records.map(r => r.kind), ['html', 'pdf']);
  assert.ok(records[1].final_url.endsWith('/file.pdf'));
});

test('ordinary Cloudflare 200 and hidden spinner are not challenges', async t => {
  const { records } = await localCapture(t, ['/cdn', '/spinner'], (p, res) => {
    res.setHeader('server', 'cloudflare');
    res.setHeader('cf-ray', 'abc-SJC');
    const extra = p === '/cdn' ? '<script>const path="/cdn-cgi/challenge-platform/scripts/jsd/main.js"</script>'
      : '<div style="opacity:0">Just a moment...</div>';
    res.end(extra + '<main>Powered by Cloudflare CDN. Bell schedule 8:00 AM</main>');
  });
  assert.deepEqual(records.map(r => r.ok), [true, true]);
});

for (const hidden of [true, false]) {
  test(`200 uses only ordinary capture CSS (hidden=${hidden})`, async t => {
    const { hits, records } = await localCapture(t, ['/body'], (p, res) => {
      if (p === '/app.css') {
        assert.equal(res.req.headers['user-agent'], 'Mozilla/5.0 (research; bell-schedule discovery)');
        return res.writeHead(200, { 'content-type': 'text/css' }).end(hidden ? '.spin{display:none}' : '');
      }
      res.end('<link rel="stylesheet" href="/app.css"><div class="spin">Just a moment...</div><main>Schedule</main>');
    });
    assert.deepEqual(hits.filter(p => p !== '/favicon.ico'), ['/body', '/body', '/app.css']);
    assert.equal(records[0].ok, hidden);
    if (!hidden) assert.match(records[0].err, /^security_block .*body marker/);
  });
}

test('a challenge header takes precedence over a 200 status', async t => {
  const { hits, records } = await localCapture(t, ['/header'], (_, res) =>
    res.writeHead(200, { 'cf-mitigated': 'challenge' }).end('Please wait'));
  assert.deepEqual(hits, ['/header']);
  assert.match(records[0].err, /^security_block .*cf-mitigated/);
});

test('denials with a challenge title stop after one request', async t => {
  const { hits, records } = await localCapture(t, ['/403', '/429', '/503'], (p, res) =>
    res.writeHead(Number(p.slice(1))).end('<title>Just a moment...</title><noscript>Enable JS</noscript>'));
  assert.deepEqual(hits.sort(), ['/403', '/429', '/503']);
  for (const rec of records) assert.match(rec.err, /^security_block .*body marker/);
});

test('unreadable history fails only its district', t => {
  const { root, dir, trace, write } = fixture(t);
  write('candidates.json', { candidates: [{ url: other + 'ok' }] });
  const bad = join(root, 'bad');
  mkdirSync(bad);
  writeFileSync(join(bad, 'candidates.json'), JSON.stringify({ candidates: [{ url: home }] }));
  writeFileSync(join(bad, 'captures.20260101T000000Z.json'), '{');
  assert.throws(() => execFileSync(process.execPath,
    ['--import', './capture_offline.mjs', 'capture_discovery.mjs', root, '2'],
    { cwd: import.meta.dirname, stdio: 'pipe', env: { ...process.env, TRACE: trace } }), /bad: unreadable/);
  assert.equal(JSON.parse(readFileSync(join(dir, 'captures.json')))[0].ok, true);
  assert.equal(readFileSync(trace, 'utf8'), other + '\n' + other + 'ok\n');
});


for (const emergent of [false, true]) {
  test(`preserve same-host PDF concurrency (emergent=${emergent})`, async t => {
    const pdfs = ['/a.pdf', '/b.pdf', '/c.pdf'];
    let active = 0, peak = 0;
    const { records } = await localCapture(t, emergent ? ['/index'] : pdfs, (p, res) => {
      if (p === '/index') return res.end(pdfs.map(u => `<a href="${u}">Bell Schedule</a>`).join(''));
      res.setHeader('content-type', 'application/pdf');
      peak = Math.max(peak, ++active);
      setTimeout(() => { active--; res.end('%PDF-1.4'); }, 200);
    });
    assert.equal(records.filter(r => r.kind === 'pdf').length, 3);
    assert.equal(peak, emergent ? 1 : 3);
  });
}

for (const mode of ['default', 'follow-up', 'retryable-only']) {
  test(mode + ': respect historical blocks, carry successes and retry elsewhere (#1400)', t => {
    const { run, write } = fixture(t);
    write('captures.20260101T000000Z.json', [{ url: home + 'old', err: 'security_block', ok: false }]);
    const good = { url: home + 'ok', ok: true };
    write('captures.json', [good, { url: other + 'slow', ok: false, err: 'not_attempted' }]);
    const { records, requests } = run([home + 'old', 'http://WWW.Test.invalid/NEW/#f',
      good.url, other + 'slow'], mode);
    assert.deepEqual(requests, [other, other + 'slow']);
    assert.deepEqual(records[0], good);
    assert.equal(records.length, 4);
    assert.equal(records.filter(r => r.ok).length, 2);
    for (const r of records.filter(r => !r.ok)) assert.match(r.err, /^security_block .*host/);
  });
}

for (const path of ['block', 'body', 'deadline']) {
  test(path + ': first challenge wins over siblings, browser and deadline (#1400–1402)', t => {
    const { run } = fixture(t);
    const { records, requests } = run([home + path, home + 'next', 'http://www.test.invalid/x'],
      'follow-up', 1);
    assert.deepEqual(requests, [home, home + path]);
    assert.equal(records.length, 3);
    for (const r of records) assert.match(r.err, /^security_block/);
    assert.match(records[1].err, /host/);
    assert.deepEqual(run([home + 'new'], 'retryable-only').requests, []);
  });
}

test('in-flight HTML cannot start a render or let queued siblings through after a block', t => {
  const { run } = fixture(t);
  const { requests, records } = run([home + 'in-flight', home + 'block', home + 'queued'], 'default', 2);
  assert.deepEqual(requests, [home, home + 'in-flight', home + 'block']);
  assert.equal(records.length, 3);
  for (const r of records) assert.match(r.err, /^security_block/);
});

test('deadline cleanup respects a district halt across hosts (#1401)', t => {
  const { run } = fixture(t);
  const urls = [home + 'block', other + 'block', 'https://third.invalid/deadline', 'https://fourth.invalid/x'];
  const { requests, records } = run(urls, 'follow-up', 1);
  assert.deepEqual(requests, [home, ...urls.slice(0, 3)]);
  assert.match(records[3].err, /^security_block .*district capture halted/);
});

test('a probe redirect to a barred destination does not bar the root', t => {
  const { run, write } = fixture(t);
  write('captures.json', [{ url: home, ok: false, err: 'security_block' }]);
  const root = 'https://redirect.invalid/';
  assert.deepEqual(run([root + 'ok']).requests, [root, root + 'ok']);
});

test('probe challenge persists without barring another host (#1400)', t => {
  const { run } = fixture(t);
  const root = 'https://probe.invalid/';
  const first = run([root + 'a', root + 'b', other + 'ok']);
  assert.deepEqual(first.requests, [root, other + 'ok']);
  const skipped = first.records.find(r => r.url === root + 'a');
  assert.match(skipped.err, /^security_block .*probe/);
  assert.equal(skipped.probe.url, root);
  assert.deepEqual(run([root + 'new']).requests, []);
});

for (const probe of [true, false]) {
  test(`only the responding host is barred across runs (probe=${probe})`, t => {
    const { run } = fixture(t);
    const root = probe ? 'https://live-probe.invalid/' : other;
    const first = run([root + (probe ? 'a' : 'live'), root + 'ok'], 'follow-up', 1);
    assert.deepEqual(first.requests, probe
      ? [root, home + 'block', root + 'a', root + 'ok']
      : [root, root + 'live', home + 'block', root + 'ok']);
    assert.equal(first.records[1].ok, true);
    assert.equal((probe ? first.records[0].probe : first.records[0]).final_url, home + 'block');
    assert.deepEqual(run([root + 'later', home + 'new']).requests, [root, root + 'later']);
  });
}

test('do not follow a redirect to a barred host (#1400)', t => {
  const { run, write } = fixture(t);
  write('captures.json', [{ url: home, err: 'security_block', ok: false }]);
  const urls = ['go?a', 'go?b', 'go?c', 'ok.pdf'].map(p => other + p);
  const { requests, records } = run(urls, 'follow-up', 1);
  assert.deepEqual(requests, [other, ...urls]);
  for (const rec of records.slice(1, 4)) {
    assert.equal(rec.ok, false);
    assert.match(rec.err, /destination.*barred/);
    assert.equal(rec.final_url, 'https://www.test.invalid/new');
  }
  assert.deepEqual(run([other + 'later']).requests, [other, other + 'later']);
});

test('browser interception stops a navigation to a prior final host (#1400)', t => {
  const { run, write } = fixture(t);
  write('captures.json', [{ url: 'https://origin.invalid/', final_url: home, err: 'security_block', ok: false }]);
  const { requests, records } = run([other + 'render']);
  assert.deepEqual(requests, [other, other + 'render', 'browser ' + other + 'render', 'Fetch.failRequest']);
  assert.match(records[1].err, /^security_block/);
});

test('challenge inspection leaves text exports readable (#1402)', t => {
  const { run } = fixture(t);
  const { records } = run(['https://docs.google.com/spreadsheets/d/x/edit']);
  assert.equal(records[0].files.csv, 'csv.csv');
});

test('a generated export cannot retry a carried OAuth failure (#1400)', t => {
  const { run, write } = fixture(t);
  const doc = 'https://docs.google.com/presentation/d/x/';
  const prior = { url: doc + 'export/pdf', ok: false, err: 'needs_oauth_reauth' };
  write('captures.json', [prior]);
  const { requests, records } = run([prior.url, doc + 'edit']);
  assert.deepEqual(requests, ['https://docs.google.com/']);
  assert.deepEqual(records[0], prior);
  assert.equal(records[1].err, 'needs_oauth_reauth');
});
