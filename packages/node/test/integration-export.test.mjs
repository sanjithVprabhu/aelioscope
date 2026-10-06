// Export faults, privacy, isolation, configuration and lifecycle for the Node SDK on loopback.
import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import * as aelio from '@aelio/sdk';
import { useSandbox } from './sandbox.mjs';
import { FIX } from './helpers.mjs';

const sb = useSandbox();
const FINAL = 'Chennai: 31 C, sunny. Pune: 26 C, cloudy.';
const SECRETS = ['alice@example.com', '+14155552671', '4111 1111 1111 1111', 'sk-proj-abcdefghijklmnopqrstuvwx', 'hunter2'];
const REDACT_MODULE = fileURLToPath(new URL('./redact-module.mjs', import.meta.url));

async function freePort() {
  return new Promise((resolve) => {
    const s = createServer().listen(0, '127.0.0.1', () => {
      const p = s.address().port;
      s.close(() => resolve(p));
    });
  });
}

const echo = (c, content) => c.chat.completions.create({ model: 'm', messages: [{ role: 'user', content }] });

test('AC-EXP-02 logs 503 once then recover', async () => {
  await sb.c.faults({ route: 'logs', kind: 'status', status: 503, count: 1 });
  await sb.init();
  assert.equal(await sb.flow('chat'), FINAL);
  await sb.flush();
  const s = await sb.c.assertClean();
  assert.equal(s.requests['logs:503'], 1);
  assert.equal(s.fault_hits, 1);
  assert.deepEqual([s.unique_llm_spans, s.unique_tool_spans], [2, 2]);
  assert.ok(aelio.stats().export_retries >= 1);
});

test('AC-EXP-02 Retry-After honoured on 429', async () => {
  await sb.c.faults({ route: 'traces', kind: 'status', status: 429, count: 1, retry_after: 0.3 });
  await sb.scenario('echo');
  await sb.init();
  await echo(sb.openai(), 'retry-after');
  const t0 = performance.now();
  await sb.flush();
  assert.ok(performance.now() - t0 >= 250, 'waited for Retry-After');
  assert.equal((await sb.c.summary()).unique_llm_spans, 1);
});

test('AC-EXP-03 disconnect after accept dedups', async () => {
  await sb.c.faults({ route: '*', kind: 'disconnect_after_accept', count: 2 });
  await sb.init();
  assert.equal(await sb.flow('chat'), FINAL);
  await sb.flush();
  const s = await sb.c.assertClean();
  assert.ok(s.duplicate_span_deliveries + s.duplicate_content_deliveries > 0);
  assert.deepEqual([s.hash_conflicts, s.span_conflicts], [[], []]);
  assert.deepEqual([s.unique_llm_spans, s.unique_tool_spans, s.unique_cases], [2, 2, 1]);
});

test('AC-EXP-04 collector unavailable is bounded and reported', async () => {
  await sb.init({ endpoint: `http://127.0.0.1:${await freePort()}`, exportTimeoutMs: 300, maxExportAttempts: 2 });
  assert.equal(await sb.flow('chat'), FINAL);
  let t0 = performance.now();
  const res = await aelio.flush({ timeoutMs: 3000 });
  assert.ok(performance.now() - t0 < 4000);
  assert.equal(res.completed, false);
  assert.ok(res.failedExports > 0, JSON.stringify(res));
  const st = aelio.stats();
  assert.ok(st.export_failures > 0);
  assert.equal(st.exported_spans, 0);
  assert.equal(st.exported_contents, 0);
  t0 = performance.now();
  await aelio.shutdown({ timeoutMs: 2000 });
  assert.ok(performance.now() - t0 < 3000);
});

test('AC-EXP-05 partial success counted and not retried', async () => {
  await sb.c.faults({ route: 'traces', kind: 'partial_success', count: 1 });
  await sb.scenario('echo');
  await sb.init();
  await echo(sb.openai(), 'hi');
  const res = await aelio.flush({ timeoutMs: 5000 });
  assert.equal(res.completed, false);
  assert.ok(res.failedExports >= 1);
  const s = await sb.c.summary();
  assert.equal(s.requests['traces:200-partial'], 1);
  assert.ok(!('traces:200' in s.requests));
  const st = aelio.stats();
  assert.ok(st.rejected_records >= 1 && st.export_failures >= 1);
});

test('AC-EXP-05 auth failure does not tight-loop', async () => {
  await sb.init({ apiKey: 'wrong-key-for-sandbox' });
  await sb.scenario('echo');
  const c = sb.openai();
  for (let i = 0; i < 3; i++) {
    await echo(c, `hi ${i}`);
    await aelio.flush({ timeoutMs: 2000 });
  }
  const s = await sb.c.summary();
  assert.ok(s.auth_failures <= 2, String(s.auth_failures));
  assert.equal(s.unique_llm_spans, 0);
  assert.ok(aelio.stats().export_failures >= 3);
});

test('AC-EXP-05 malformed ack leaves content unacknowledged', async () => {
  await sb.c.faults({ route: 'logs', kind: 'malformed_ack', count: 1 });
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const sys = { role: 'system', content: 'shared system' };
  await c.chat.completions.create({ model: 'm', messages: [sys, { role: 'user', content: 'first' }] });
  assert.equal((await aelio.flush({ timeoutMs: 5000 })).completed, false);
  await c.chat.completions.create({ model: 'm', messages: [sys, { role: 'user', content: 'second' }] });
  await sb.flush();
  const s = await sb.c.assertClean();
  assert.equal(s.requests['logs:200-malformed'], 1);
  assert.ok(s.duplicate_content_deliveries >= 1);
});

// -- privacy --------------------------------------------------------------------

for (const api of ['chat', 'responses', 'anthropic']) {
  test(`AC-PRI-01 PII absent from exported records and stats (${api})`, async () => {
    await sb.scenario('pii');
    await sb.init();
    const out = await sb.flow(api, 'pii');
    assert.ok(out.includes('alice@example.com'));
    await sb.flush();
    const raw = JSON.stringify(await sb.c.spans()) + JSON.stringify(await sb.c.contents());
    for (const m of ['[EMAIL]', '[CARD]', '[PHONE]', '[SECRET]']) assert.ok(raw.includes(m), m);
    for (const s of SECRETS) assert.ok(!raw.includes(s), s);
    assert.ok(!SECRETS.some((s) => JSON.stringify(aelio.stats()).includes(s)));
    const reqs = JSON.stringify(await sb.m.requests());
    assert.ok(!reqs.includes('sandbox-aelio-key'));
  });
}

test('AC-PRI-01 negatives kept, secrets removed', async () => {
  const negatives = JSON.parse(readFileSync(new URL('redaction/default-v1.json', FIX), 'utf8')).negative_examples;
  await sb.scenario('echo');
  await sb.init();
  await echo(sb.openai(), `token sk-proj-abcdefghijklmnopqrstuvwx ${negatives.join(' | ')}`);
  await sb.flush();
  await sb.c.assertClean();
  const bodies = (await sb.c.contents()).map((x) => x.body).join(' ');
  assert.ok(!bodies.includes('sk-proj-abcdefghijklmnopqrstuvwx'));
  for (const n of negatives) assert.ok(bodies.includes(JSON.stringify(n).slice(1, -1)), n);
});

test('AC-PRI-02 AC-ISO-02 custom redactor that throws fails closed', async () => {
  await sb.scenario('echo');
  await sb.init({ redact: { module: REDACT_MODULE, exportName: 'boom' }, redactionPolicy: 'custom-throwing-v1' });
  const r = await echo(sb.openai(), 'private words');
  assert.equal(r.choices[0].message.content, 'Echo: private words');
  await sb.flush();
  const bodies = (await sb.c.contents()).map((x) => x.body).join(' ');
  assert.ok(!bodies.includes('private words'));
  assert.ok(bodies.includes('[REDACTION_FAILED]'));
  const st = aelio.stats();
  assert.ok(st.redaction_errors >= 2);
  assert.ok(!JSON.stringify(st).includes('private words'));
  assert.equal((await sb.c.llm())[0].resource['aelio.redaction.policy'], 'custom-throwing-v1');
});

test('AC-PRI-02 unloadable redaction module fails closed (never unredacted)', async () => {
  await sb.scenario('echo');
  await sb.init({ redact: { module: REDACT_MODULE, exportName: 'doesNotExist' }, redactionPolicy: 'custom-missing-v1' });
  await echo(sb.openai(), 'private words');
  await sb.flush();
  const bodies = (await sb.c.contents()).map((x) => x.body).join(' ');
  assert.ok(!bodies.includes('private words') && bodies.includes('[REDACTION_FAILED]'));
  assert.ok(aelio.stats().internal_errors >= 1);
});

test('AC-PRI-03 hashes-only mode', async () => {
  await sb.init({ captureContent: false });
  assert.equal(await sb.flow('chat'), FINAL);
  await sb.flush();
  const s = await sb.c.summary();
  assert.equal(s.requests['logs:200'], undefined);
  assert.deepEqual(await sb.c.contents(), []);
  assert.ok(s.intentionally_suppressed.length && !s.missing_content.length && !s.link_errors.length);
  assert.deepEqual([s.unique_llm_spans, s.unique_tool_spans], [2, 2]);
  const llm = await sb.c.llm();
  assert.ok(llm.every((x) => x.resource['aelio.content.capture'] === false && x.attributes['aelio.llm.input.messages'].length));
  assert.equal(aelio.stats().exported_contents, 0);
});

test('AC-PRI-04 policy change on re-init does not reuse memo', async () => {
  await sb.scenario('echo');
  const msg = [{ role: 'user', content: 'contact bob@example.com' }];
  await sb.init();
  await sb.openai().chat.completions.create({ model: 'm', messages: msg });
  await sb.flush();
  const first = new Set((await sb.c.contents()).map((x) => x.body));
  await aelio.shutdown({ timeoutMs: 5000 });
  await sb.c.reset();
  await sb.init({ redact: { module: REDACT_MODULE, exportName: 'redact' }, redactionPolicy: 'names-only-v1' });
  await sb.openai().chat.completions.create({ model: 'm', messages: msg });
  await sb.flush();
  const second = new Set((await sb.c.contents()).map((x) => x.body));
  assert.ok([...first].some((b) => b.includes('[EMAIL]')));
  assert.ok([...second].some((b) => b.includes('[NAME]@example.com')));
  assert.ok([...first].every((b) => !second.has(b)));
});

// -- isolation -------------------------------------------------------------------

test('AC-ISO-01 no trace headers injected; Aelio spans are roots', async () => {
  await sb.scenario('echo');
  await sb.init();
  await echo(sb.openai(), 'hi');
  await sb.flush();
  const [span] = await sb.c.llm();
  assert.equal(span.parent_span_id, '');
  assert.equal(span.trace_id, span.attributes['aelio.case.id']);
  assert.deepEqual((await sb.m.requests()).at(-1).trace_headers, []);
});

test('AC-ISO-02 instrumentation failures never reach the host', async () => {
  await sb.scenario('echo');
  const rt = await sb.init();
  rt.testControl('fail_records', 2);
  const c = sb.openai();
  const r = await echo(c, 'still works');
  let text = '';
  for await (const ch of await c.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'stream' }], stream: true })) text += ch.choices[0]?.delta?.content ?? '';
  assert.equal(r.choices[0].message.content, 'Echo: still works');
  assert.equal(text, 'Echo: stream');
  const res = await aelio.flush({ timeoutMs: 5000 });
  assert.equal(res.completed, false);
  assert.ok(res.failedExports > 0);
  assert.ok(aelio.stats().internal_errors >= 2);
});

// -- configuration -----------------------------------------------------------------

test('AC-CFG-01 config errors before patching; explicit beats env', async () => {
  const before = globalThis.fetch;
  const saved = { ...process.env };
  try {
    delete process.env.AELIO_ENDPOINT;
    assert.throws(() => aelio.init({ apiKey: 'sandbox-aelio-key' }), /endpoint/);
    assert.throws(() => aelio.init({ apiKey: 'sandbox-aelio-key', endpoint: 'https://ingest.example.com' }), (e) => e instanceof aelio.ConfigError && !e.message.includes('sandbox-aelio-key'));
    assert.throws(() => aelio.init({ apiKey: 'k', endpoint: 'http://ingest.example.com' }), aelio.ConfigError);
    assert.throws(() => aelio.init({ apiKey: 'k', endpoint: 'http://127.0.0.1:1/v1/traces' }), aelio.ConfigError);
    assert.throws(() => aelio.init({ apiKey: 'k', endpoint: 'http://127.0.0.1:1', queueSize: 0 }), aelio.ConfigError);
    assert.equal(globalThis.fetch, before);
    assert.equal(aelio.getRuntime(), null);
    process.env.AELIO_ENDPOINT = 'http://127.0.0.1:9';
    process.env.AELIO_SERVICE_NAME = 'from-env';
    const rt = await sb.init({ serviceName: 'explicit' });
    assert.equal(rt.cfg.endpoint, sb.c.url);
    assert.equal(rt.cfg.serviceName, 'explicit');
  } finally {
    process.env = saved;
  }
});

// -- lifecycle -----------------------------------------------------------------------

test('AC-LIF-01 init twice, conflict, shutdown twice, re-init', async () => {
  await sb.scenario('echo');
  const original = globalThis.fetch;
  const a = await sb.init();
  assert.equal(await sb.init(), a);
  assert.throws(() => aelio.init({ apiKey: 'sandbox-aelio-key', endpoint: sb.c.url, serviceName: 'other', compatibleHosts: [sb.m.authority] }), aelio.ConfigError);
  assert.notEqual(globalThis.fetch, original);
  await echo(sb.openai(), 'x');
  const r1 = await aelio.shutdown({ timeoutMs: 5000 });
  const r2 = await aelio.shutdown({ timeoutMs: 5000 });
  assert.equal(r1.completed, true);
  assert.deepEqual(r1, r2);
  assert.equal(globalThis.fetch, original);
  assert.equal((await sb.c.summary()).unique_llm_spans, 1);
  const b = await sb.init({ serviceName: 'node-test-2' });
  assert.notEqual(b, a);
  assert.notEqual(b.instanceId, a.instanceId);
  await echo(sb.openai(), 'y');
  await sb.flush();
  assert.equal((await sb.c.summary()).unique_llm_spans, 2);
  const spans = await sb.c.llm();
  assert.equal(new Set(spans.map((s) => s.resource['service.instance.id'])).size, 2);
});

test('AC-LIF-02 concurrent flush and bounded shutdown under load', async () => {
  await sb.scenario('slow', { delay_headers_ms: 20 });
  await sb.init();
  let stop = false;
  let count = 0;
  const caller = async () => {
    const c = sb.openai();
    while (!stop) {
      try {
        await echo(c, `q${count}`);
        count++;
      } catch {
        /* calls may race with shutdown restoring fetch; host errors are the client's */
      }
    }
  };
  const callers = [caller(), caller(), caller()];
  await new Promise((r) => setTimeout(r, 200));
  let t0 = performance.now();
  const res = await aelio.flush({ timeoutMs: 2000 });
  assert.ok(performance.now() - t0 < 2500);
  assert.ok(res.completed || res.timedOut);
  t0 = performance.now();
  const res2 = await aelio.shutdown({ timeoutMs: 1000 });
  assert.ok(performance.now() - t0 < 2000);
  stop = true;
  await Promise.all(callers);
  assert.ok(Number.isInteger(res2.pendingJobs) && Number.isInteger(res2.pendingExports));
  assert.ok(count > 0 && (await sb.c.summary()).unique_llm_spans >= 1);
});

test('AC-LIF-02 overlapping flushes both report preceding processing failures', async () => {
  await sb.scenario('echo');
  const rt = await sb.init();
  rt.testControl('fail_records', 1);
  assert.equal((await echo(sb.openai(), 'still works')).choices[0].message.content, 'Echo: still works');
  const results = await Promise.all([aelio.flush(), aelio.flush()]);
  assert.ok(results.every(r => !r.completed && r.failedExports > 0), JSON.stringify(results));
});

test('AC-LIF-03 shutdown does not overwrite a newer fetch wrapper', async () => {
  const original = globalThis.fetch;
  await sb.init();
  const ours = globalThis.fetch;
  const theirs = (...a) => ours(...a);
  globalThis.fetch = theirs;
  try {
    await aelio.shutdown({ timeoutMs: 5000 });
    assert.equal(globalThis.fetch, theirs);
  } finally {
    globalThis.fetch = original;
  }
});

test('AC-LIF-04 capture byte limit marks partial and releases bytes', async () => {
  await sb.init({ maxCaptureBytes: 400 });
  assert.equal(await sb.flow('chat', 'weather-two-cities', true), FINAL);
  await sb.flush();
  const llm = await sb.c.llm();
  assert.equal(llm.length, 2);
  const limited = llm.filter((x) => x.attributes['aelio.capture.reason'] === 'limit');
  assert.ok(limited.length);
  for (const x of limited) {
    assert.equal(x.attributes['aelio.capture.partial'], true);
    assert.equal(x.attributes['aelio.usage.status'], 'absent');
  }
  assert.equal(aelio.stats().queue_bytes, 0);
});

test('AC-LIF-04 queue full drops with reason, host unaffected', async () => {
  await sb.scenario('echo');
  const rt = await sb.init({ queueSize: 2 });
  rt.testControl('pause');
  const c = sb.openai();
  const answers = [];
  for (let i = 0; i < 5; i++) answers.push((await echo(c, `q${i}`)).choices[0].message.content);
  assert.deepEqual(answers, [0, 1, 2, 3, 4].map((i) => `Echo: q${i}`));
  rt.testControl('resume');
  await sb.flush();
  const st = aelio.stats();
  assert.equal(st.dropped_by_reason.queue_full, 3);
  assert.equal(st.captured, 2);
  assert.equal((await sb.c.summary()).unique_llm_spans, 2);
});

test('AC-LIF-04 AC-TOL-03 pending tool capacity eviction', async () => {
  await sb.scenario('unanswered-tool');
  const rt = await sb.init();
  rt.testControl('max_pending', 1);
  await sb.flow('chat', 'unanswered-tool');
  await sb.flush();
  assert.deepEqual((await sb.c.tools()).map((t) => t.attributes['aelio.tool.result.reason']), ['capacity']);
  await aelio.shutdown({ timeoutMs: 5000 });
  assert.deepEqual((await sb.c.tools()).map((t) => t.attributes['aelio.tool.result.reason']).sort(), ['capacity', 'shutdown']);
});

test('lifecycle results before init / after shutdown use camelCase shape', async () => {
  const r = await aelio.flush({ timeoutMs: 10 });
  assert.deepEqual(Object.keys(r).sort(), ['completed', 'failedExports', 'pendingExports', 'pendingJobs', 'timedOut']);
  await assert.rejects(aelio.flush({ timeoutMs: -1 }), aelio.ConfigError);
  const st = aelio.stats();
  assert.equal(st.captured, 0);
  assert.deepEqual(st.dropped_by_reason, {});
});
