// Node-specific transport acceptance: init order + explicit adapter (NOD-01), Response facade conformance (NOD-02),
// backpressure / unread streams / abort / event-loop latency (NOD-03).
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'node:fs';
import { monitorEventLoopDelay } from 'node:perf_hooks';
import { setFlagsFromString } from 'node:v8';
import { runInNewContext } from 'node:vm';
import { test } from 'node:test';
import * as aelio from '@aelio/sdk';
import OpenAI from 'openai';
import { useSandbox } from './sandbox.mjs';
import { ROOT } from './helpers.mjs';

setFlagsFromString('--expose-gc');
const gc = runInNewContext('gc');
const sb = useSandbox();
const nativeFetch = globalThis.fetch;
const results = {};

function chatReq(content, extra = {}) {
  return {
    method: 'POST',
    headers: { authorization: 'Bearer sandbox-provider-key', 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'mock-weather', messages: [{ role: 'user', content }], ...extra }),
  };
}
const url = () => `${sb.m.baseUrl}/chat/completions`;

async function settle() {
  await aelio.flush({ timeoutMs: 5000 });
  return aelio.stats();
}

test('AC-NOD-01 init order: saved references are a documented limitation, explicit adapter repairs them', async () => {
  await sb.scenario('echo');
  const savedFetch = globalThis.fetch;
  const early = new OpenAI({ apiKey: 'sandbox-provider-key', baseURL: sb.m.baseUrl, maxRetries: 0 });
  const rt = await sb.init();
  assert.notEqual(globalThis.fetch, savedFetch);
  await early.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'early client' }] });
  await (await savedFetch(url(), chatReq('saved ref'))).text();
  let st = await settle();
  assert.equal(st.captured, 0, 'saved references bypass the global hook (documented limitation)');
  const repaired = new OpenAI({ apiKey: 'sandbox-provider-key', baseURL: sb.m.baseUrl, maxRetries: 0, fetch: aelio.instrumentFetch(savedFetch) });
  await repaired.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'explicit adapter' }] });
  const late = sb.openai();
  await late.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'late client' }] });
  const double = new OpenAI({ apiKey: 'sandbox-provider-key', baseURL: sb.m.baseUrl, maxRetries: 0, fetch: aelio.instrumentFetch(globalThis.fetch) });
  assert.equal(aelio.instrumentFetch(globalThis.fetch), globalThis.fetch, 'already-wrapped fetch is returned unchanged');
  await double.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'double guard' }] });
  st = await settle();
  assert.equal(st.captured, 3);
  const inputs = await Promise.all((await sb.c.llm()).map((s) => sb.c.message(s.attributes['aelio.llm.input.messages'][0])));
  assert.deepEqual(inputs.map((m) => m.parts[0].text).sort(), ['double guard', 'explicit adapter', 'late client']);
  assert.ok(rt);
});

test('AC-NOD-01 instrumentFetch before init is a pass-through until a runtime exists', async () => {
  await sb.scenario('echo');
  const wrapped = aelio.instrumentFetch(nativeFetch);
  assert.equal(await (await wrapped(url(), chatReq('before'))).json().then((j) => j.choices[0].message.content), 'Echo: before');
  await sb.init();
  await (await wrapped(url(), chatReq('after'))).json();
  assert.equal((await settle()).captured, 1);
});

async function describe(resp, mode) {
  const out = {
    status: resp.status, statusText: resp.statusText, ok: resp.ok, url: resp.url, redirected: resp.redirected, type: resp.type,
    headers: [...resp.headers].filter(([k]) => k !== 'date'), bodyUsed: resp.bodyUsed, isResponse: resp instanceof Response, tag: Object.prototype.toString.call(resp),
  };
  if (mode === 'text') out.body = await resp.text();
  else if (mode === 'json') out.body = await resp.json();
  else if (mode === 'arrayBuffer') out.body = Buffer.from(await resp.arrayBuffer()).toString('base64');
  else if (mode === 'blob') out.body = await (await resp.blob()).text();
  else if (mode === 'bytes') out.body = Buffer.from(await resp.bytes()).toString('utf8');
  else if (mode === 'reader') {
    const reader = resp.body.getReader();
    const parts = [];
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      parts.push(Buffer.from(value));
    }
    out.body = Buffer.concat(parts).toString('utf8');
  } else if (mode === 'asyncIter') {
    const parts = [];
    for await (const chunk of resp.body) parts.push(Buffer.from(chunk));
    out.body = Buffer.concat(parts).toString('utf8');
  } else if (mode === 'clone') {
    const c = resp.clone();
    out.body = [await resp.text(), await c.text()];
  } else if (mode === 'formData') {
    out.body = await resp.formData().then(() => 'ok', (e) => e.constructor.name);
  } else if (mode === 'cancel') {
    await resp.body.cancel();
    out.body = 'cancelled';
  }
  out.bodyUsedAfter = resp.bodyUsed;
  out.secondRead = await resp.text().then(() => 'ok', (e) => e.constructor.name);
  return out;
}

const normalize = (d) => JSON.parse(JSON.stringify(d).replace(/"(id|created)":"?[\w-]+"?/g, '"$1":"X"').replace(/\\"(id|created)\\":\\"?[\w-]+\\"?/g, '\\"$1\\":\\"X\\"'));

test('AC-NOD-02 Response facade conformance corpus vs unwrapped baseline', async () => {
  const cases = [];
  for (const scenario of ['echo', 'gzip', 'http-400']) for (const mode of ['text', 'json', 'arrayBuffer', 'blob', 'bytes', 'reader', 'asyncIter', 'clone', 'formData', 'cancel']) cases.push({ scenario, mode, stream: false });
  for (const mode of ['text', 'reader', 'asyncIter', 'clone', 'cancel']) cases.push({ scenario: 'echo', mode, stream: true });
  await sb.init();
  const wrapped = globalThis.fetch;
  let expectedCaptures = 0;
  for (const c of cases) {
    await sb.scenario(c.scenario);
    const req = () => chatReq(`facade ${c.mode}`, c.stream ? { stream: true } : {});
    const base = await describe(await nativeFetch(url(), req()), c.mode);
    await sb.scenario(c.scenario);
    const got = await describe(await wrapped(url(), req()), c.mode);
    expectedCaptures++;
    assert.deepEqual(normalize(got), normalize(base), `${c.scenario}/${c.mode}/${c.stream ? 'sse' : 'json'}`);
  }
  const st = await settle();
  assert.equal(st.captured, expectedCaptures, 'exactly one observation per attempt (clone branches not double-captured)');
  results.facade_cases = cases.length;
});

test('AC-NOD-03 unread stream is not eagerly drained; abandoned response is finalized', async () => {
  await sb.scenario('slow', { delay_chunk_ms: 5 });
  await sb.init();
  let resp = await globalThis.fetch(url(), chatReq('unread', { stream: true }));
  assert.equal(resp.status, 200);
  await new Promise((r) => setTimeout(r, 300));
  let st = aelio.stats();
  assert.equal(st.captured, 0, 'capture not completed while the application has not read');
  assert.ok(st.queue_bytes < 1024, `only request bytes retained (${st.queue_bytes})`);
  resp = null;
  for (let i = 0; i < 20 && aelio.stats().captured === 0; i++) {
    gc();
    await new Promise((r) => setTimeout(r, 50));
  }
  st = await settle();
  assert.equal(st.captured, 1, 'FinalizationRegistry abandons unreferenced responses');
  const [span] = await sb.c.llm();
  assert.equal(span.attributes['aelio.capture.partial'], true);
  assert.equal(span.attributes['aelio.capture.reason'], 'cancelled');
});

test('AC-NOD-03 slow consumer receives all bytes in order with bounded capture', async () => {
  await sb.scenario('weather-two-cities', { split_bytes: 3 });
  await sb.init({ maxCaptureBytes: 64 * 1024 });
  const resp = await globalThis.fetch(url(), chatReq('slow consumer', { stream: true, tools: [{ type: 'function', function: { name: 'get_weather', parameters: {} } }] }));
  const reader = resp.body.getReader();
  const parts = [];
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    parts.push(Buffer.from(value));
    await new Promise((r) => setTimeout(r, 2));
  }
  const text = Buffer.concat(parts).toString('utf8');
  assert.ok(text.includes('[DONE]'));
  await sb.scenario('weather-two-cities', { split_bytes: 3 });
  const base = await (await nativeFetch(url(), chatReq('slow consumer', { stream: true, tools: [{ type: 'function', function: { name: 'get_weather', parameters: {} } }] }))).text();
  assert.equal(text.replace(/"(id|created)":"?[\w-]+"?/g, ''), base.replace(/"(id|created)":"?[\w-]+"?/g, ''));
  const st = await settle();
  assert.equal(st.captured, 1);
  assert.equal(st.queue_bytes, 0);
  const [span] = await sb.c.llm();
  assert.equal(span.attributes['aelio.capture.partial'], false);
  assert.equal(span.attributes['aelio.llm.tool_calls.count'], 2);
});

test('AC-NOD-03 AbortController propagates and is recorded', async () => {
  await sb.scenario('slow', { delay_chunk_ms: 50 });
  await sb.init();
  const ac = new AbortController();
  const resp = await globalThis.fetch(url(), { ...chatReq('abort me', { stream: true }), signal: ac.signal });
  const reader = resp.body.getReader();
  await reader.read();
  ac.abort();
  const err = await reader.read().then(() => null, (e) => e);
  assert.equal(err?.name, 'AbortError');
  await assert.rejects(globalThis.fetch(url(), { ...chatReq('pre-aborted'), signal: AbortSignal.abort() }), { name: 'AbortError' });
  const st = await settle();
  assert.equal(st.observed_requests, 2);
  const spans = await sb.c.llm();
  assert.equal(spans.length, 2);
  for (const s of spans) assert.equal(s.status, 'ERROR');
  assert.ok(spans.every((s) => s.attributes['error.type'] === 'AbortError'));
});

test('AC-NOD-02 cloned responses preserve metadata through repeated cloning', async () => {
  await sb.scenario('echo');
  await sb.init();
  const response = await fetch(url(), chatReq('clone metadata'));
  const clone = response.clone();
  const secondClone = clone.clone();
  for (const copy of [clone, secondClone]) {
    assert.equal(copy.url, response.url);
    assert.equal(copy.type, response.type);
    assert.equal(copy.redirected, response.redirected);
  }
  const texts = await Promise.all([response.text(), clone.text(), secondClone.text()]);
  assert.equal(new Set(texts).size, 1);
  assert.equal((await settle()).captured, 1);
});

test('AC-LIF-04 unread capture expires without closing the host stream', async () => {
  await sb.scenario('echo');
  const rt = await sb.init();
  const response = await fetch(url(), chatReq('unread'));
  rt.expireCaptures(process.hrtime.bigint() + 301_000_000_000n);
  const stats = await settle();
  assert.equal(stats.queue_bytes, 0);
  assert.equal((await response.json()).choices[0].message.content, 'Echo: unread');
  assert.equal((await sb.c.llm())[0].attributes['aelio.capture.reason'], 'limit');
});

test('AC-NOD-03 rapid chunks: event-loop latency with and without the SDK', async () => {
  const run = async (fetchFn) => {
    await sb.scenario('weather-two-cities', { split_bytes: 1 });
    const h = monitorEventLoopDelay({ resolution: 1 });
    h.enable();
    const t0 = performance.now();
    const resps = await Promise.all(Array.from({ length: 8 }, (_, i) => fetchFn(url(), chatReq(`rapid ${i}`, { stream: true }))));
    const texts = await Promise.all(resps.map((r) => r.text()));
    const ms = performance.now() - t0;
    h.disable();
    return { ms, p50: h.percentile(50) / 1e6, p99: h.percentile(99) / 1e6, max: h.max / 1e6, bytes: texts.reduce((n, t) => n + t.length, 0) };
  };
  const baseline = await run(nativeFetch);
  await sb.init();
  const withSdk = await run(globalThis.fetch);
  const st = await settle();
  assert.equal(st.captured, 8);
  assert.equal(withSdk.bytes, baseline.bytes);
  results.event_loop = { baseline, with_sdk: withSdk, chunks_per_stream_approx: Math.round(baseline.bytes / 8) };
  assert.ok(withSdk.p99 < 50, `event-loop p99 ${withSdk.p99}ms`);
  mkdirSync(`${ROOT}artifacts/node`, { recursive: true });
  writeFileSync(`${ROOT}artifacts/node/event-loop.json`, JSON.stringify({ node: process.version, measured_at: new Date().toISOString(), ...results }, null, 2));
});
