// AC-NOD-04: the packed tarball installs into clean ESM and CommonJS consumers and exports to the local collector.
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, before, test } from 'node:test';
import { AELIO_KEY, PROVIDER_KEY, ROOT, startSandbox } from './helpers.mjs';

const PKG = `${ROOT}packages/node`;
let sbx;
let work;
let tarball;

before(async () => {
  work = mkdtempSync(join(tmpdir(), 'aelio-pack-'));
  const out = execFileSync('npm', ['pack', '--json', '--pack-destination', work], { cwd: PKG, encoding: 'utf8' });
  const [info] = JSON.parse(out);
  tarball = join(work, info.filename);
  sbx = await startSandbox();
});
after(() => {
  sbx?.stop();
  if (work) rmSync(work, { recursive: true, force: true });
});

test('AC-NOD-04 tarball contents are minimal and contain no secrets or sources', () => {
  const list = execFileSync('tar', ['-tzf', tarball], { encoding: 'utf8' }).trim().split('\n').sort();
  for (const f of ['package/package.json', 'package/README.md', 'package/dist/index.mjs', 'package/dist/index.cjs', 'package/dist/worker.cjs', 'package/dist/types/index.d.ts']) assert.ok(list.includes(f), f);
  assert.ok(!list.some((f) => f.includes('/src/') || f.includes('/test/') || f.endsWith('internal.mjs')), list.join(','));
  const blob = execFileSync('tar', ['-xzOf', tarball], { encoding: 'utf8', maxBuffer: 64 << 20 });
  const vectors = JSON.parse(readFileSync(`${ROOT}contracts/fixtures/redaction/default-v1.json`, 'utf8'));
  const synthetic = JSON.stringify(vectors);
  const hits = blob.match(/sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}/g) ?? [];
  assert.deepEqual(hits.filter((h) => !synthetic.includes(h)), [], 'only synthetic policy self-test vectors may look like secrets');
  assert.ok(!blob.includes(ROOT), 'no absolute build paths leaked into package');
});

const CONSUMER = (kind) => `
${kind === 'esm' ? "import * as aelio from '@aelio/sdk';" : "const aelio = require('@aelio/sdk');"}
(async () => {
  const rt = await aelio.init({ apiKey: process.env.AELIO_API_KEY, endpoint: process.env.AELIO_ENDPOINT, serviceName: 'pack-${kind}', compatibleHosts: [process.env.MOCK_AUTHORITY], scheduleDelayMs: 20 });
  const r = await fetch(process.env.MOCK_URL + '/chat/completions', {
    method: 'POST',
    headers: { authorization: 'Bearer ${PROVIDER_KEY}', 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'mock-weather', messages: [{ role: 'user', content: 'packaged ${kind}' }] }),
  });
  const j = await r.json();
  const f = await aelio.flush({ timeoutMs: 5000 });
  const stats = aelio.stats();
  const s = await aelio.shutdown({ timeoutMs: 5000 });
  console.log(JSON.stringify({ text: j.choices[0].message.content, flush: f, shutdown: s, stats, hasRuntime: !!rt }));
})().catch((e) => { console.error(e); process.exit(2); });
`;

for (const kind of ['esm', 'cjs']) {
  test(`AC-NOD-04 clean ${kind.toUpperCase()} consumer`, async () => {
    const dir = join(work, kind);
    execFileSync('mkdir', ['-p', dir]);
    writeFileSync(join(dir, 'package.json'), JSON.stringify({ name: `consumer-${kind}`, private: true, type: kind === 'esm' ? 'module' : 'commonjs' }));
    execFileSync('npm', ['install', '--no-audit', '--no-fund', '--offline', tarball], { cwd: dir, stdio: 'ignore' });
    assert.deepEqual(readdirSync(join(dir, 'node_modules')).filter((n) => !n.startsWith('.')), ['@aelio']);
    const file = join(dir, kind === 'esm' ? 'main.mjs' : 'main.cjs');
    writeFileSync(file, CONSUMER(kind));
    await sbx.collector.reset();
    await sbx.mock.scenario('echo');
    const env = { PATH: process.env.PATH, AELIO_API_KEY: AELIO_KEY, AELIO_ENDPOINT: sbx.collector.url, MOCK_URL: sbx.mock.baseUrl, MOCK_AUTHORITY: sbx.mock.authority };
    const r = spawnSync(process.execPath, [file], { cwd: dir, env, encoding: 'utf8', timeout: 30000 });
    assert.equal(r.status, 0, r.stderr);
    const out = JSON.parse(r.stdout.trim().split('\n').pop());
    assert.equal(out.text, `Echo: packaged ${kind}`);
    assert.equal(out.flush.completed, true);
    assert.equal(out.shutdown.completed, true);
    assert.equal(out.stats.captured, 1);
    const spans = (await sbx.collector.spans()).filter((s) => s.attributes['aelio.span.kind'] === 'llm');
    assert.equal(spans.length, 1);
    assert.equal(spans[0].resource['service.name'], `pack-${kind}`);
    await sbx.collector.assertClean();
  });
}
