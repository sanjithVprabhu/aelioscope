// Node SDK benchmark (AC-PER-01 / AC-PER-02), methodology from Docs/agent/09-privacy-and-operations.md.
//
//   node bench/benchmark.mjs [--quick] [--duration 60] [--rate 200] [--output ../../artifacts/bench/node.json]
//
// 1. admission: event-loop cost of the wrapped fetch vs the same deterministic fetch fixture, with worker submission
//    replaced by a bounded sink that releases admission slots/bytes. Interleaved trials.
// 2. worker: replay immutable captured jobs through a fresh Recorder (normalize/redact/hash/case/record/validate),
//    cold and warm 50-message histories reported separately.
// 3. integrated: live worker + loopback collector subprocess at --rate attempts/s for --duration seconds after warmup;
//    host latency, event-loop delay vs a no-SDK run of the same load, RSS, queues, exact record/drop counts.
import { spawn } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import { monitorEventLoopDelay } from 'node:perf_hooks';
import { createInterface } from 'node:readline';
import { setFlagsFromString } from 'node:v8';
import { runInNewContext } from 'node:vm';
import { fileURLToPath } from 'node:url';
import { dirname } from 'node:path';
import * as aelio from '@aelio/sdk';
import { cases, providers, redact, schema, Recorder, SharedStats, SLOT } from '../dist/internal.mjs';

const ROOT = fileURLToPath(new URL('../../../', import.meta.url));
const nativeFetch = globalThis.fetch;
const args = process.argv.slice(2);
const flag = (n, d) => (args.includes(n) ? args[args.indexOf(n) + 1] : d);
const QUICK = args.includes('--quick');
const RATE = Number(flag('--rate', 200));
const DURATION = Number(flag('--duration', QUICK ? 5 : 60));
const OUTPUT = flag('--output', `${ROOT}artifacts/bench/node.json`);
const SKIP_INTEGRATED = args.includes('--skip-integrated');
const ONLY_INTEGRATED = args.includes('--only-integrated');
setFlagsFromString('--expose-gc');
const gc = runInNewContext('gc');
const memAfterGc = () => {
  gc();
  gc();
  const m = process.memoryUsage();
  return { rss_kib: Math.round(m.rss / 1024), heap_used_kib: Math.round(m.heapUsed / 1024), external_kib: Math.round(m.external / 1024), array_buffers_kib: Math.round(m.arrayBuffers / 1024) };
};
const PY = process.env.AELIO_PYTHON || `${ROOT}.venv/bin/python`;
const URL_ = 'https://api.openai.com/v1/chat/completions';
const HEADERS = { authorization: 'Bearer sandbox-provider-key', 'content-type': 'application/json' };
const WORDS = 'weather sandbox synthetic deterministic payload chennai pune forecast humidity breeze'.split(' ');

function messages(n, tag = '') {
  const out = [{ role: 'system', content: 'You are a sandbox weather agent. ' + WORDS.join(' ').repeat(4) }];
  for (let i = 1; i < n; i++) {
    const text = `turn ${i} ${tag} ` + Array.from({ length: 70 }, (_, j) => WORDS[(i + j) % WORDS.length]).join(' ');
    out.push({ role: i % 2 ? 'user' : 'assistant', content: text });
  }
  return out;
}
const body = (n, tag = '') => JSON.stringify({ model: 'gpt-bench', messages: messages(n, tag) });
const RESPONSE = JSON.stringify({
  id: 'chatcmpl-bench', object: 'chat.completion', created: 1790000000, model: 'gpt-bench-resolved',
  choices: [{ index: 0, message: { role: 'assistant', content: 'Chennai: 31 C, sunny. Pune: 26 C, cloudy.' }, finish_reason: 'stop' }],
  usage: { prompt_tokens: 5000, completion_tokens: 20, total_tokens: 5020 },
});
const fixtureFetch = async () => new Response(RESPONSE, { status: 200, headers: { 'content-type': 'application/json' } });

const pct = (xs, p) => {
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.round((p / 100) * (s.length - 1)))];
};
const median = (xs) => pct(xs, 50);
const r4 = (x) => Math.round(x * 1e4) / 1e4;
const summarize = (ms) => ({ n: ms.length, median_ms: r4(median(ms)), p95_ms: r4(pct(ms, 95)), p99_ms: r4(pct(ms, 99)), mean_ms: r4(ms.reduce((a, b) => a + b, 0) / ms.length) });

function initSink(extra = {}) {
  globalThis.fetch = fixtureFetch;
  const rt = aelio.init({ apiKey: 'sandbox-aelio-key', endpoint: 'http://127.0.0.1:9', serviceName: 'bench', ...extra });
  const sink = [];
  rt.submit = (cap) => {
    rt.active.delete(cap);
    rt.stats.add('captured', 1);
    sink.push(cap.job);
    if (sink.length > 64) sink.shift();
    rt.stats.slotAdd(SLOT.admitted, -1);
    rt.stats.slotAdd(SLOT.bytes, -cap.job.nbytes);
  };
  return { rt, sink };
}

async function timeOps(fetchFn, payload, n) {
  const out = new Array(n);
  for (let i = 0; i < n; i++) {
    const t0 = process.hrtime.bigint();
    const r = await fetchFn(URL_, { method: 'POST', headers: HEADERS, body: payload });
    await r.text();
    out[i] = Number(process.hrtime.bigint() - t0) / 1e6;
  }
  return out;
}

async function benchAdmission(warmup, ops, trials) {
  const payload = body(42);
  const { rt } = initSink();
  const wrapped = globalThis.fetch;
  await timeOps(fixtureFetch, payload, warmup);
  await timeOps(wrapped, payload, warmup);
  let base = [], on = [];
  const perTrial = [];
  for (let t = 0; t < trials; t++) {
    const b = await timeOps(fixtureFetch, payload, ops / trials);
    const e = await timeOps(wrapped, payload, ops / trials);
    base = base.concat(b);
    on = on.concat(e);
    perTrial.push({ median_delta_ms: r4(median(e) - median(b)), p95_delta_ms: r4(pct(e, 95) - pct(b, 95)) });
  }
  const captured = rt.snapshot().captured;
  await aelio.shutdown({ timeoutMs: 2000 });
  const bs = summarize(base), es = summarize(on);
  const deltas = perTrial.map((t) => t.p95_delta_ms);
  return {
    request_bytes: Buffer.byteLength(payload), response_bytes: Buffer.byteLength(RESPONSE), messages: 42, warmup, ops_per_arm: on.length, trials,
    baseline: bs, enabled: es, added_median_ms: r4(es.median_ms - bs.median_ms), added_p95_ms: r4(es.p95_ms - bs.p95_ms),
    added_p95_trial_spread_ms: [Math.min(...deltas), Math.max(...deltas)], per_trial: perTrial, captured_in_sink: captured,
    target: 'p95 additional caller cost < 0.2 ms',
  };
}

async function collectJobs(turns) {
  const { rt } = initSink();
  const all = [];
  const orig = rt.submit;
  rt.submit = (cap) => {
    all.push(structuredClone(cap.job));
    orig(cap);
  };
  for (let k = 1; k <= turns; k++) await (await globalThis.fetch(URL_, { method: 'POST', headers: HEADERS, body: body(2 * k) })).text();
  await aelio.shutdown({ timeoutMs: 2000 });
  return all;
}

function freshRecorder(stats) {
  const tracker = new cases.CaseTracker(() => performance.now() / 1000, 120, 300);
  return new Recorder(tracker, new providers.Normalizer(redact.makeRedactor('default', 'default-v1')), 'bench', null, stats);
}

async function benchWorker(samples) {
  const jobs = await collectJobs(25);
  const last = jobs.at(-1);
  const stats = new SharedStats();
  const record = (rec, job) => {
    const copy = structuredClone(job);
    const t0 = process.hrtime.bigint();
    const env = rec.record(copy);
    for (const s of env.spans) schema.validateSpan(s);
    return Number(process.hrtime.bigint() - t0) / 1e6;
  };
  const cold = [], warm = [], transfer = [];
  for (let i = 0; i < samples; i++) {
    const t0 = process.hrtime.bigint();
    structuredClone(last);
    transfer.push(Number(process.hrtime.bigint() - t0) / 1e6);
    cold.push(record(freshRecorder(stats), last));
    const rec = freshRecorder(stats);
    for (const j of jobs.slice(0, -1)) rec.record(structuredClone(j));
    warm.push(record(rec, last));
  }
  return {
    history_messages: 50, request_bytes: last.requestBody?.byteLength ?? 0, samples,
    cold_50_message: summarize(cold), warm_50_message: summarize(warm), transfer_structured_clone: summarize(transfer),
    target: 'median worker processing < 0.5 ms per 50-message warm-history call',
  };
}

function startCollector() {
  return new Promise((resolve, reject) => {
    const proc = spawn(PY, ['-m', 'aelio_sandbox.collector', '--host', '127.0.0.1', '--port', '0'], { cwd: ROOT, stdio: ['ignore', 'pipe', 'inherit'] });
    createInterface({ input: proc.stdout }).once('line', (l) => resolve({ proc, url: JSON.parse(l).url }));
    proc.once('exit', (c) => reject(new Error(`collector exited ${c}`)));
  });
}

async function load(fetchFn, rate, seconds, warmupS, onSample) {
  const total = Math.round(rate * (seconds + warmupS));
  const interval = 1000 / rate;
  const h = monitorEventLoopDelay({ resolution: 5 });
  const lat = [];
  const t0 = performance.now();
  let warmDone = false;
  const sampler = setInterval(() => onSample?.((performance.now() - t0) / 1000), 1000);
  const inflight = [];
  for (let i = 0; i < total; i++) {
    const target = t0 + i * interval;
    const wait = target - performance.now();
    if (wait > 0) await new Promise((r) => setTimeout(r, wait));
    if (!warmDone && performance.now() - t0 >= warmupS * 1000) {
      warmDone = true;
      h.enable();
    }
    const start = performance.now();
    const measure = warmDone;
    inflight.push(fetchFn(URL_, { method: 'POST', headers: HEADERS, body: body(10, String(i)) }).then((r) => r.text()).then(() => measure && lat.push(performance.now() - start)));
    if (inflight.length > 256) await Promise.all(inflight.splice(0));
  }
  await Promise.all(inflight);
  h.disable();
  clearInterval(sampler);
  const elapsed = (performance.now() - t0) / 1000;
  return { total, elapsed, lat, eld: { p50_ms: r4(h.percentile(50) / 1e6), p95_ms: r4(h.percentile(95) / 1e6), p99_ms: r4(h.percentile(99) / 1e6), max_ms: r4(h.max / 1e6) } };
}

// Sum of the byte caps in Docs/agent/09 (raw 64, envelopes 32, memo 32, acked 16, pending content 16,
// chain+response 16, pending tools 16, failed 8) plus the 8 MiB redaction memo.
const RETAINED_CAPS_KIB = 208 << 10;
const IDLE_CALLS = 10;
const rssBudget = (noSdk, sdkIdle, peak) => ({
  rss_kib_no_sdk: noSdk, rss_kib_sdk_idle: sdkIdle, runtime_overhead_allowance_kib: sdkIdle - noSdk,
  rss_increase_under_load_kib: peak - sdkIdle, retained_caps_kib: RETAINED_CAPS_KIB, rss_within_caps: peak - sdkIdle <= RETAINED_CAPS_KIB,
});

async function benchIntegrated(rate, duration, warmupS) {
  const { proc, url } = await startCollector();
  try {
    const memStart = memAfterGc();
    const baseline = await load(fixtureFetch, rate, Math.min(duration, 20), warmupS);
    const memAfterBaseline = memAfterGc();
    globalThis.fetch = fixtureFetch;
    const rssNoSdk = memAfterGc().rss_kib;
    const rt = aelio.init({ apiKey: 'sandbox-aelio-key', endpoint: url, serviceName: 'bench-integrated' });
    for (let i = 0; i < IDLE_CALLS; i++) await (await globalThis.fetch(URL_, { method: 'POST', headers: HEADERS, body: body(10, `idle${i}`) })).text();
    await aelio.flush({ timeoutMs: 10000 });
    await new Promise((r) => setTimeout(r, 500));
    const rssSdkIdle = memAfterGc().rss_kib;
    const rss0 = process.memoryUsage().rss;
    const samples = [];
    const workerHeap = [];
    const run = await load(globalThis.fetch, rate, duration, warmupS, (t) => {
      const s = rt.snapshot();
      samples.push({ t: Math.round(t * 100) / 100, rss_kib: Math.round(process.memoryUsage().rss / 1024), pending_jobs: s.pending_jobs, queue_bytes: s.queue_bytes, pending_exports: s.pending_exports });
      if (samples.length % 5 === 0 && typeof rt.worker.getHeapStatistics === 'function') {
        rt.worker.getHeapStatistics().then((h) => workerHeap.push({ t: Math.round(t), used_kib: Math.round(h.used_heap_size / 1024), total_kib: Math.round(h.total_heap_size / 1024) }), () => {});
      }
    });
    const flushed = await aelio.flush({ timeoutMs: 30000 });
    const snap = rt.snapshot();
    let summary;
    const deadline = Date.now() + 10000;
    do {
      summary = await (await nativeFetch(`${url}/debug/summary`)).json();
      if (summary.unique_llm_spans >= run.total + IDLE_CALLS) break;
      await new Promise((r) => setTimeout(r, 200));
    } while (Date.now() < deadline);
    const memAfterSdkLoad = memAfterGc();
    await aelio.shutdown({ timeoutMs: 5000 });
    const memAfterShutdown = memAfterGc();
    const steady = samples.filter((s) => s.t >= warmupS);
    return {
      rate_per_s: rate, duration_s: duration, warmup_s: warmupS, sent: run.total, achieved_rate_per_s: Math.round((run.total / run.elapsed) * 10) / 10,
      host_latency: summarize(run.lat), event_loop_delay: run.eld, baseline_event_loop_delay: baseline.eld, baseline_host_latency: summarize(baseline.lat),
      added_event_loop_p95_ms: r4(run.eld.p95_ms - baseline.eld.p95_ms), flush: flushed,
      captured: snap.captured, dropped: snap.dropped, dropped_by_reason: snap.dropped_by_reason, export_failures: snap.export_failures, internal_errors: snap.internal_errors,
      collector_unique_llm_spans: summary.unique_llm_spans - IDLE_CALLS, idle_calls_excluded: IDLE_CALLS, collector_validation_errors: summary.validation_errors.length,
      rss_kib_start: Math.round(rss0 / 1024), rss_kib_max: Math.max(...samples.map((s) => s.rss_kib)), rss_kib_end: samples.at(-1)?.rss_kib,
      ...rssBudget(rssNoSdk, rssSdkIdle, Math.max(...samples.map((s) => s.rss_kib))),
      memory_after_gc: { start: memStart, after_baseline_load: memAfterBaseline, after_sdk_load: memAfterSdkLoad, after_shutdown: memAfterShutdown },
      rss_timeline_kib: samples.filter((_, k) => k % 5 === 4).map((s) => [Math.round(s.t), s.rss_kib]),
      worker_heap_timeline: workerHeap,
      max_pending_jobs: Math.max(...samples.map((s) => s.pending_jobs)), max_queue_bytes: Math.max(...samples.map((s) => s.queue_bytes)),
      pending_jobs_last_10s: steady.slice(-10).map((s) => s.pending_jobs),
      ok: snap.dropped === 0 && snap.export_failures === 0 && summary.unique_llm_spans === run.total + IDLE_CALLS && flushed.completed,
    };
  } finally {
    proc.kill();
  }
}

const [warmup, ops, trials, samples] = QUICK ? [200, 2000, 4, 50] : [1000, 10000, 10, 500];
const report = {
  sdk: 'aelio-node', sdk_version: aelio.VERSION ?? null, node: process.version, platform: `${os.type()} ${os.release()} ${os.arch()}`,
  cpu: os.cpus()[0]?.model, cpu_count: os.cpus().length, quick: QUICK, measured_at: new Date().toISOString(),
  note: 'shared development machine, not a dedicated qualification runner',
};
if (!ONLY_INTEGRATED) {
  report.admission = await benchAdmission(warmup, ops, trials);
  console.log(`admission: added median ${report.admission.added_median_ms} ms, added p95 ${report.admission.added_p95_ms} ms`);
  report.worker = await benchWorker(samples);
  console.log(`worker: warm 50-msg median ${report.worker.warm_50_message.median_ms} ms, cold ${report.worker.cold_50_message.median_ms} ms`);
}
if (!SKIP_INTEGRATED) {
  report.integrated = await benchIntegrated(RATE, DURATION, QUICK ? 1 : 5);
  const i = report.integrated;
  const m = i.memory_after_gc;
  console.log(`integrated: sent=${i.sent} collector_llm=${i.collector_unique_llm_spans} dropped=${i.dropped} export_failures=${i.export_failures} host p95=${i.host_latency.p95_ms} ms eld p95=${i.event_loop_delay.p95_ms} ms (baseline ${i.baseline_event_loop_delay.p95_ms}) rss_max=${i.rss_kib_max} KiB ok=${i.ok}`);
  console.log(`memory after GC (heap used KiB): start=${m.start.heap_used_kib} after-baseline=${m.after_baseline_load.heap_used_kib} after-sdk-load=${m.after_sdk_load.heap_used_kib} after-shutdown=${m.after_shutdown.heap_used_kib}; rss KiB ${m.start.rss_kib} -> ${m.after_sdk_load.rss_kib}`);
}
mkdirSync(dirname(OUTPUT), { recursive: true });
writeFileSync(OUTPUT, JSON.stringify(report, null, 1));
console.log(`report -> ${OUTPUT}`);
process.exitCode = report.integrated && !report.integrated.ok ? 1 : 0;
