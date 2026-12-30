// Unit tests for the pure record-bookkeeping helpers in capture_discovery.mjs:
//   noteFileResult (#18: no phantom files{} entries when a write/screenshot fails)
//   noteFinalUrl   (#44: emergent dedup includes the post-redirect final_url)
//   stripFragment  (exported for parity with capture_stage3.py's _strip_fragment, #43)
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { noteFileResult, noteFinalUrl, stripFragment, seedFromPriorCaptures, isRetryableErr, planSha256 } from './capture_discovery.mjs';

test('noteFileResult records a files{} entry only on success (#18)', () => {
  const rec = { files: {} };
  noteFileResult(rec, 'pdf', 'page.pdf');
  assert.deepEqual(rec.files, { pdf: 'page.pdf' });
  assert.equal(rec.pdf_err, undefined);
});

test('noteFileResult on failure records <key>_err and NO phantom files{} entry (#18)', () => {
  const rec = { files: { txt: 'page.txt' } };
  noteFileResult(rec, 'png', 'page.png', new Error('screenshot timed out after 45000ms'));
  assert.equal('png' in rec.files, false); // the phantom files.png of issue #18
  assert.match(rec.png_err, /screenshot timed out/);
  assert.ok(rec.png_err.length <= 80); // same truncation as the pdf_err precedent
  assert.deepEqual(rec.files, { txt: 'page.txt' }); // other entries untouched
});

test('noteFinalUrl adds the fragment-stripped final_url to the seen set (#44)', () => {
  const district = { seen: new Set(['https://x.org/start']) };
  // capture of /start redirected here:
  noteFinalUrl(district, 'https://x.org/bell-schedules/#top');
  assert.ok(district.seen.has('https://x.org/bell-schedules/'));
  // an emergent anchor pointing straight at the redirect target now dedups:
  assert.ok(district.seen.has(stripFragment('https://x.org/bell-schedules/#middle')));
});

test('noteFinalUrl ignores a missing final_url (#44)', () => {
  const district = { seen: new Set() };
  noteFinalUrl(district, undefined);
  noteFinalUrl(district, '');
  assert.equal(district.seen.size, 0);
});

test('seedFromPriorCaptures carries prior records + seeds seen/emergent (#174)', () => {
  const district = { records: [], seen: new Set(), emergent: 0 };
  const prior = [
    { url: 'https://x.org/bell', final_url: 'https://x.org/bell-final', ok: true,
      source: 'discovered', files: { txt: 'page.txt' } },
    { url: 'https://x.org/found-link', ok: true, source: 'emergent', files: { txt: 'page.txt' } },
  ];
  seedFromPriorCaptures(district, prior, new Set(['https://x.org/new-this-round']));
  assert.equal(district.records.length, 2);           // both carried into the new manifest
  assert.ok(district.seen.has('https://x.org/bell')); // never re-hit (one-attempt rule)
  assert.ok(district.seen.has('https://x.org/bell-final')); // redirect target seeded too
  assert.equal(district.emergent, 1);                 // emergent budget resumes, not doubled
});

test('seedFromPriorCaptures drops a FAILED prior record whose url is retried this round (#174)', () => {
  const district = { records: [], seen: new Set(), emergent: 0 };
  const prior = [
    { url: 'https://x.org/slow', ok: false, source: 'discovered', files: {},
      err: 'not_attempted (capture deadline reached)' },
  ];
  seedFromPriorCaptures(district, prior, new Set(['https://x.org/slow']));
  assert.equal(district.records.length, 0);            // replaced by the retry's fresh record
  assert.equal(district.seen.has('https://x.org/slow'), false); // retry NOT blocked
});

test('seedFromPriorCaptures keeps a FAILED prior record whose url is NOT retried (#174)', () => {
  const district = { records: [], seen: new Set(), emergent: 0 };
  const prior = [
    { url: 'https://x.org/dead', ok: false, source: 'discovered', files: {}, err: 'nav timeout' },
  ];
  seedFromPriorCaptures(district, prior, new Set(['https://x.org/other']));
  assert.equal(district.records.length, 1);            // manifest completeness preserved
  assert.ok(district.seen.has('https://x.org/dead'));
});

test('stripFragment normalizes like new URL(): case, default port, empty path (#43 parity)', () => {
  assert.equal(stripFragment('HTTPS://X.Org:443/a#f'), 'https://x.org/a');
  assert.equal(stripFragment('http://x.org:80/p?q=1#z'), 'http://x.org/p?q=1');
  assert.equal(stripFragment('https://x.org'), 'https://x.org/');
  assert.equal(stripFragment('https://x.org:8080/a'), 'https://x.org:8080/a');
  assert.equal(stripFragment('https://x.org/a b'), 'https://x.org/a%20b');
  assert.equal(stripFragment('https://x.org/a/../b'), 'https://x.org/b');
  assert.equal(stripFragment('not a url#frag'), 'not a url'); // catch branch: raw split
});

test('isRetryableErr: crash/deadline remnants retry; one-attempt classes do not (#116)', () => {
  assert.equal(isRetryableErr('not_attempted (capture deadline reached)'), true);
  assert.equal(isRetryableErr('not_recovered (capture interrupted before completion)'), true);
  assert.equal(isRetryableErr('security_block'), false);      // one-attempt WAF rule
  assert.equal(isRetryableErr('needs_oauth_reauth'), false);  // fails identically until #115
  assert.equal(isRetryableErr('binary_fetch_403'), false);    // the origin already answered
  assert.equal(isRetryableErr(null), false);
});

test('seedFromPriorCaptures retryable-only mode: retryable failures retry, one-attempt failures carry (#116)', () => {
  const district = { records: [], seen: new Set(), emergent: 0 };
  const prior = [
    { url: 'https://x.org/slow', ok: false, source: 'discovered', files: {},
      err: 'not_attempted (capture deadline reached)' },                      // retryable -> dropped
    { url: 'https://x.org/waf', ok: false, source: 'discovered', files: {},
      err: 'security_block' },                                                // one-attempt -> carried
    { url: 'https://x.org/good', ok: true, source: 'discovered', files: { txt: 'page.txt' } },
  ];
  const candidates = new Set(['https://x.org/slow', 'https://x.org/waf', 'https://x.org/good']);
  seedFromPriorCaptures(district, prior, candidates, true);
  assert.deepEqual(district.records.map((r) => r.url).sort(),
    ['https://x.org/good', 'https://x.org/waf']);              // waf + good carried
  assert.equal(district.seen.has('https://x.org/slow'), false); // retry NOT blocked
  assert.equal(district.seen.has('https://x.org/waf'), true);   // never re-hit (one-attempt)
});

test('default redo carries one-attempt failures but still replaces ordinary failures (#1400)', () => {
  const district = { records: [], seen: new Set(), emergent: 0 };
  const prior = ['security_block', 'security_block (district capture halted)', 'needs_oauth_reauth',
    'binary_fetch_403'].map((err, i) => ({ url: 'https://x.org/' + i, ok: false, err }));
  seedFromPriorCaptures(district, prior, new Set(prior.map(r => r.url)));
  assert.deepEqual(district.records, prior.slice(0, 3));
});

for (const [mode, args] of [
  ['default', root => [root, '1']],
  ['follow-up', root => ['district', root, 'd', '1', '0']],
  ['retryable-only', root => ['district', root, 'd', '1', '0', 'retryable-only']],
]) {
  test(mode + ': second capture requests only the deadline remnant (#1400)', t => {
    const root = mkdtempSync(join(tmpdir(), 'redo-'));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const dir = join(root, 'd');
    mkdirSync(dir);
    const trace = join(root, 'trace');
    const manifest = join(dir, 'captures.json');
    const home = 'https://test.invalid/';
    const slide = 'https://docs.google.com/presentation/d/x/';
    const urls = [home + '1', home + 'ok.pdf', slide + 'export/pdf', home, home + 'slow.pdf', slide + 'edit'];
    writeFileSync(join(dir, 'candidates.json'), JSON.stringify({ candidates: urls.map(url => ({ url })) }));
    const run = () => execFileSync(process.execPath,
      ['--import', './capture_offline.mjs', 'capture_discovery.mjs', ...args(root)],
      { cwd: import.meta.dirname, encoding: 'utf8', env: { ...process.env, TRACE: trace } });
    run();
    const prior = JSON.parse(readFileSync(manifest));
    assert.match(prior[0].err, /^security_block/);
    assert.equal(prior[1].ok, true);
    assert.equal(prior[2].err, 'needs_oauth_reauth');
    // Seed a blocked probe root and a deadline remnant without timing a worker race.
    prior[3] = { url: home, ok: false, err: 'security_block' };
    prior[4] = { url: urls[4], ok: false, err: 'not_attempted (capture deadline reached)' };
    // This distinct candidate would generate the protected export URL.
    prior[5] = { url: urls[5], ok: false, err: 'not_recovered' };
    writeFileSync(manifest, JSON.stringify(prior));
    writeFileSync(trace, '');
    const stdout = run();
    assert.equal(readFileSync(trace, 'utf8'), urls[4] + '\n');
    const records = JSON.parse(readFileSync(manifest));
    assert.deepEqual(records.slice(0, 4), prior.slice(0, 4));
    assert.equal(records[4].ok, true);
    assert.equal(records[5].err, 'needs_oauth_reauth');
    assert.deepEqual(JSON.parse(stdout.match(/^CAPTURE_SUMMARY (.+)$/m)[1]), {
      dir: 'd', intended: 6, planned_this_run: 2, n_records: 6, n_ok: 2, n_failed: 4,
      n_not_attempted: 0, deadline_hit: false,
    });
  });
}

test('#117 pins: the per-task journal is appended per record, renamed aside at start, deleted after the manifest', () => {
  // The journal write sites live in the browser-driving loop (uncovered by convention, REQ-079);
  // pin the three load-bearing behaviors as source shapes instead.
  const src = readFileSync(new URL('./capture_discovery.mjs', import.meta.url), 'utf8');
  // 1. appended in processTask's finally, best-effort (a journal failure must not fail the task)
  assert.match(src, /appendFileSync\(byDistrict\[t\.did\]\.journalPath, `\$\{JSON\.stringify\(rec\)\}\\n`\)/,
    'each completed record must be journaled');
  // 2. a crash leftover is renamed aside (uniqueness-guarded), never clobbered
  assert.match(src, /let aside = path\.join\(ROOT, did, `captures\.journal\.\$\{tsSuffix\(\)\}\.jsonl`\);[\s\S]{0,300}?renameSync\(journalPath, aside\)/,
    'a leftover journal must be preserved aside with a uniqueness guard');
  // 3. ALL journals (live + renamed-aside leftovers) are swept only after the manifest write
  // LANDED (inside the same try, after writeVersioned) -- a landed manifest supersedes them,
  // and sweeping leftovers is what stops a future reconstruct resurrecting a defunct round.
  assert.match(src, /writeVersioned\(path\.join\(ROOT, did, 'captures\.json'\)[\s\S]{0,900}?f\.startsWith\('captures\.journal\.'\)[\s\S]{0,200}?unlinkSync/,
    'every journal is swept only once captures.json supersedes it');
});

test('planSha256 is order/fragment/duplicate-invariant and matches the Python mirror shape (#116 review)', () => {
  const a = planSha256([{ url: 'https://x.org/b#frag' }, { url: 'https://x.org/a' }]);
  const b = planSha256([{ url: 'https://x.org/a' }, { url: 'https://x.org/b' }, { url: 'https://x.org/b#other' }]);
  assert.equal(a, b);                                          // same plan -> same fingerprint
  const c = planSha256([{ url: 'https://x.org/a' }]);
  assert.notEqual(a, c);                                       // a rewritten plan is detectable
  // cross-language parity pin: headless._plan_sha256 (Python) asserts this same literal —
  // if either side's normalization drifts, one of the two suites breaks.
  assert.equal(b, '048ef948ceafd914c4c1fbbb1ca2f55820564573dfa5a5e2a19fe3914e216cef');
  // pin the runCapture wiring: retryable-only + a mismatched plan sha must abort loudly (a
  // concurrent Stage-2 rewrite between selection and this read), never conflate two plans.
  const src = readFileSync(new URL('./capture_discovery.mjs', import.meta.url), 'utf8');
  assert.match(src, /retryableOnly && planSha && planSha !== planSha256\(meta\.candidates\)[\s\S]{0,400}?process\.exit\(3\)/,
    'a plan fingerprint mismatch in retryable-only mode must abort the run');
});

// REQ-172 wiring pin: the seedFromPriorCaptures unit tests above prove the helper works, but the
// load-bearing call sites live in un-exported main() — a refactor could drop the delta guard and
// every unit test would stay green while follow-ups silently re-capture (duplicate spend, duplicate
// records under new hashes, orphaned gate@5 labels at the next ingest). Same closure-pin posture as
// tests/test_684_staff_day_confusable.py's STRONG_STRUCTURAL pin: iterate/inspect the real wiring,
// not a copy.
test('REQ-172 wiring pin: main() seeds from the prior manifest BEFORE the candidate loop, which consults seen', () => {
  const src = readFileSync(new URL('./capture_discovery.mjs', import.meta.url), 'utf8');
  const seedCall = src.indexOf('seedFromPriorCaptures(byDistrict[did]');
  const enqueue = src.indexOf("source: 'discovered'");   // the one live candidate-task push
  assert.ok(seedCall > -1, 'main() must seed bookkeeping from the prior captures.json (#174)');
  assert.ok(enqueue > -1, 'the discovered-candidate enqueue must exist');
  assert.ok(seedCall < enqueue, 'seeding must happen before candidates are enqueued');
  const between = src.slice(seedCall, enqueue);
  assert.ok(between.includes('.seen.has('),
    'the candidate loop must skip already-captured URLs (the delta guard) before enqueueing');
});
