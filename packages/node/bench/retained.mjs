// Retained-memory audit: replays the integrated-benchmark workload (unique 10-message histories)
// through one in-process Recorder and compares measured heap retention after GC with the
// byte estimates the bounded caches use for eviction. Run: node --expose-gc bench/retained.mjs [calls]
import * as aelio from '../dist/index.mjs';
import { cases, providers, redact, Recorder, SharedStats, SLOT } from '../dist/internal.mjs';

const calls = Number(process.argv[2] ?? 13000);
const URL_ = 'https://api.openai.com/v1/chat/completions';
const HEADERS = { authorization: 'Bearer sandbox-provider-key', 'content-type': 'application/json' };
const WORDS = 'weather sandbox synthetic deterministic payload chennai pune forecast humidity breeze'.split(' ');
const RESPONSE = JSON.stringify({
  id: 'chatcmpl-bench', object: 'chat.completion', created: 1790000000, model: 'gpt-bench-resolved',
  choices: [{ index: 0, message: { role: 'assistant', content: 'Chennai: 31 C, sunny. Pune: 26 C, cloudy.' }, finish_reason: 'stop' }],
  usage: { prompt_tokens: 5000, completion_tokens: 20, total_tokens: 5020 },
});
function body(n, tag) {
  const out = [{ role: 'system', content: 'You are a sandbox weather agent. ' + WORDS.join(' ').repeat(4) }];
  for (let i = 1; i < n; i++) out.push({ role: i % 2 ? 'user' : 'assistant', content: `turn ${i} ${tag} ` + Array.from({ length: 70 }, (_, j) => WORDS[(i + j) % WORDS.length]).join(' ') });
  return JSON.stringify({ model: 'gpt-bench', messages: out });
}

globalThis.fetch = async () => new Response(RESPONSE, { status: 200, headers: { 'content-type': 'application/json' } });
const rt = aelio.init({ apiKey: 'sandbox-aelio-key', endpoint: 'http://127.0.0.1:9', serviceName: 'retained' });
let job = null;
rt.submit = (cap) => {
  rt.active.delete(cap);
  rt.stats.slotAdd(SLOT.admitted, -1);
  rt.stats.slotAdd(SLOT.bytes, -cap.job.nbytes);
  job = cap.job;
};
async function jobFor(i) {
  await (await globalThis.fetch(URL_, { method: 'POST', headers: HEADERS, body: body(10, String(i)) })).text();
  return job;
}

const heap = async () => {
  for (let i = 0; i < 3; i++) {
    globalThis.gc();
    await new Promise((r) => setTimeout(r, 20));
  }
  return process.memoryUsage().heapUsed;
};
const tracker = new cases.CaseTracker(() => performance.now() / 1000, 120, 300);
const normalizer = new providers.Normalizer(redact.makeRedactor('default', 'default-v1'));
if (process.env.SMALL_CAPS) {
  for (const m of [tracker.chains, tracker.responses, tracker.failed, tracker.pending]) m.maxBytes = 1 << 20;
  Object.assign(normalizer, { maxBytes: 4 << 20 });
}
const rec = new Recorder(tracker, normalizer, 'retained', null, new SharedStats());
const h0 = await heap();
let prev = null;
for (let i = 0; i < calls; i++) {
  const j = await jobFor(i);
  if (j === prev) throw new Error(`capture ${i} was not admitted`);
  prev = j;
  if (!process.env.NO_RECORD) {
    rec.record(j);
    tracker.expiredTools();
  }
}
prev = null;
job = null;
const h1 = await heap();
const est = {
  memo: normalizer.memoBytes,
  redaction_memo: normalizer.r.memoBytes,
  chains: tracker.chains.bytes,
  responses: tracker.responses.bytes,
  failed: tracker.failed.bytes,
  pending: tracker.pending.bytes,
};
const estTotal = Object.values(est).reduce((a, b) => a + b, 0);
const out = {
  calls,
  entries: { memo: normalizer.memoMap.size, chains: tracker.chains.length, responses: tracker.responses.length },
  estimated_bytes: est,
  estimated_total_kib: Math.round(estTotal / 1024),
  measured_retained_kib: Math.round((h1 - h0) / 1024),
  ratio_measured_to_estimate: Math.round(((h1 - h0) / estTotal) * 100) / 100,
};
console.log(JSON.stringify(out, null, 2));
await aelio.shutdown({ timeoutMs: 1000 });
