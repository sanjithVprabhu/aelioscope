// Shared-fixture conformance: the Node SDK must reproduce the same bytes/hashes/decisions as the contract goldens.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { canonical as C, cases as K, config as CFG, providers as P, redact as R, schema as S } from '../dist/internal.mjs';
import { FIX } from './helpers.mjs';

const load = (p) => JSON.parse(readFileSync(new URL(p, FIX), 'utf8'));
const norm = () => new P.Normalizer(R.makeRedactor('default', null));
const enc = (s) => new TextEncoder().encode(s);

test('AC-CON-02 JCS goldens (17 cases incl. interop-profile errors)', () => {
  const { cases } = load('canonical/jcs.json');
  assert.ok(cases.length >= 15);
  for (const c of cases) {
    if (c.error) {
      assert.throws(() => C.canonicalize(C.strictLoads(c.input)), undefined, c.name);
      continue;
    }
    const out = C.canonicalize(C.strictLoads(c.input));
    assert.equal(out, c.canonical, c.name);
    assert.equal(C.utf8Length(out), c.utf8_bytes, c.name);
    assert.equal(C.contentHash(out), c.hash, c.name);
  }
});

test('AC-CON-02 seed vectors (content, chain, explicit case id)', () => {
  const v = load('canonical/seed-vectors.json');
  for (const c of v.content_vectors) {
    assert.equal(C.canonicalize(c.value), c.canonical);
    assert.equal(C.contentHash(c.canonical), c.hash);
  }
  for (const c of v.chain_vectors) assert.equal(C.chainNext(c.previous, c.content_hash), c.hash);
  const e = v.explicit_case_vector;
  assert.equal(C.explicitCaseId(e.value.case_key, e.value.environment, e.value.service_name), e.trace_id);
});

const PROVIDERS = load('providers/echo-equivalence.json').cases;
for (const c of PROVIDERS) {
  test(`AC-CON-05/06 AC-TOL-02 provider golden + echo equivalence: ${c.name}`, () => {
    const n = norm();
    const req = P.parseRequest(c.api, enc(JSON.stringify(c.request)), n);
    const resp = P.parseResponseObj(c.api, c.response, n);
    const nxt = P.parseRequest(c.api, enc(JSON.stringify(c.next_request)), n);
    const exp = c.expected;
    assert.deepEqual(req.inputs.map((x) => x.body), exp.request_inputs.map((x) => x.body));
    assert.deepEqual(resp.outputs.map((x) => x.hash), exp.outputs.map((x) => x.hash));
    assert.deepEqual(resp.toolCalls, exp.tool_calls);
    assert.deepEqual(nxt.inputs.map((x) => x.hash), exp.next_inputs);
    for (const [o, i] of c.echo) assert.equal(resp.outputs[o].hash, nxt.inputs[i].hash);
  });
}

test('AC-CON-06 anthropic unsafe object input is partial, not rounded', () => {
  const obj = JSON.parse('{"id":"m","content":[{"type":"tool_use","id":"t","name":"f","input":{"n":1152921504606846976}}],"stop_reason":"tool_use"}');
  // JSON.parse already rounded here; the SDK path uses its own lenient parser that keeps the unsafe token.
  const body = enc('{"id":"m","content":[{"type":"tool_use","id":"t","name":"f","input":{"n":1152921504606846976}}],"stop_reason":"tool_use"}');
  const pr = P.parseResponseObj(P.MESSAGES, C.pyLoads(body), norm());
  assert.equal(pr.partial, true);
  assert.equal(pr.reason, 'parse_error');
  assert.deepEqual(pr.outputs, []);
  assert.ok(obj);
});

for (const c of load('usage/usage.json').cases) {
  test(`AC-USG-01..04 usage normalization: ${c.name}`, () => {
    const [normd, errs] = P.normalizeUsage(c.api, C.pyLoads(enc(JSON.stringify(c.usage))));
    assert.deepEqual(normd, c.expected);
    assert.equal(errs, c.errors);
    assert.equal(P.safeRawUsage(C.pyLoads(enc(JSON.stringify(c.usage))), R.makeRedactor('default', null)), c.raw);
  });
}

function assemble(c, chunks) {
  const events = P.parseSse(chunks);
  const sr = c.api === P.CHAT ? P.assembleChat(events, c.n) : c.api === P.RESPONSES ? P.assembleResponses(events) : P.assembleAnthropic(events);
  const pr = sr.obj !== null && sr.terminal && !sr.errorType ? P.parseResponseObj(c.api, sr.obj, norm()) : null;
  return { events, sr, pr };
}

for (const c of load('streams/sse.json').cases) {
  test(`AC-STR-01..09 SSE every split point: ${c.name}`, () => {
    const raw = enc(c.raw);
    const exp = c.expected;
    const splits = [[[1n, raw]]];
    for (let i = 1; i < raw.length; i++) splits.push([[1n, raw.slice(0, i)], [2n, raw.slice(i)]]);
    splits.push([...raw].map((b, i) => [BigInt(i), Uint8Array.of(b)]));
    for (const chunks of splits) {
      const { events, sr, pr } = assemble(c, chunks);
      assert.equal(events.length, exp.events);
      assert.equal(sr.terminal, exp.terminal);
      assert.equal(sr.errorType, exp.error_type);
      assert.equal(sr.malformed, exp.malformed);
      assert.deepEqual(pr === null ? null : pr.outputs.map((x) => x.hash), exp.outputs);
      if (pr !== null) {
        assert.deepEqual(pr.usage, exp.usage);
        assert.equal(pr.finishReason, exp.finish_reason);
      }
    }
  });
}

test('AC-STR-08 TTFT uses first output chunk timestamp', () => {
  const pieces = [
    [10n, enc('data: {"choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}\n\n')],
    [20n, enc(': ping\n\n')],
    [30n, enc('data: {"choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n')],
    [40n, enc('data: {"choices":[{"index":0,"delta":{"content":" there"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')],
  ];
  const sr = P.assembleChat(P.parseSse(pieces), null);
  assert.equal(sr.firstOutputTs, 30n);
  assert.equal(sr.terminal, true);
});

test('AC-PRI-01 redaction policy examples and negatives', () => {
  const pol = load('redaction/default-v1.json');
  for (const ex of pol.examples) assert.equal(R.defaultRedact(ex.input), ex.output, ex.input);
  for (const neg of pol.negative_examples) assert.equal(R.defaultRedact(neg), neg);
});

test('AC-PRI-02 custom redactor failure marker never leaks original', () => {
  const r = R.makeRedactor(() => {
    throw new Error('down');
  }, 'custom-v1');
  const pr = P.parseRequest(P.CHAT, enc(JSON.stringify({ model: 'm', messages: [{ role: 'user', content: 'secret text' }] })), new P.Normalizer(r));
  assert.ok(!pr.inputs[0].body.includes('secret text'));
  assert.ok(pr.inputs[0].body.includes('[REDACTION_FAILED]'));
  assert.equal(r.errors, 1);
});

test('AC-TOL-02 AC-TOL-03 pending tools keyed by case and TTL', () => {
  let now = 1000;
  const t = new K.CaseTracker(() => now, 120, 300);
  const tool = (caseId, spanId, callMessage) => ({ caseId, spanId, callId: 'call_1', name: 'f', callMessage, startNs: 1n, source: 'new', confidence: 1, caseKey: null });
  t.addPending(tool('a'.repeat(32), '1'.repeat(16), 'c_m1'));
  t.addPending(tool('b'.repeat(32), '2'.repeat(16), 'c_m2'));
  const closed = t.matchResults('a'.repeat(32), new Set(['c_m1']), [['call_1', 'c_r', null]]);
  assert.deepEqual(closed.map((c) => c[0].caseId), ['a'.repeat(32)]);
  assert.deepEqual(t.matchResults('a'.repeat(32), new Set(['c_m2']), [['call_1', 'c_r', null]]), []);
  now += 301;
  assert.deepEqual(t.expiredTools().map(([p, why]) => [p.caseId, why]), [['b'.repeat(32), 'ttl_expired']]);
  assert.deepEqual(t.expiredTools(), []);
});

test('AC-LIF-04 shared chain head stays bounded and ambiguous', () => {
  const t = new K.CaseTracker(() => 1000);
  for (let i = 0; i < 5000; i++) t.registerSuccess({ scope: 's', caseId: i.toString(16).padStart(32, '0'), fingerprint: 'fp', chainSelves: ['h_shared'], responseId: 'r_shared' });
  assert.equal(t.chains.get(['s', 'h_shared']).size, 2);
  assert.equal(t.responses.get(['s', 'r_shared']).size, 2);
  assert.equal(t.chains.bytes, 576 + 96 * 2);
  const base = { explicitCaseId: null, scope: 's', fingerprint: 'fp', retryAttempt: null, previousResponseId: null, parent: null };
  assert.equal(t.assign({ ...base, parent: 'h_shared' }).source, 'ambiguous');
  assert.equal(t.assign({ ...base, previousResponseId: 'r_shared' }).source, 'ambiguous');
});

test('AC-LIF-04 redaction memo is byte bounded', () => {
  const calls = [];
  const r = new R.Redactor('t', (s) => (calls.push(s), s.toUpperCase()), 64 << 10);
  for (let i = 0; i < 2000; i++) {
    assert.deepEqual(r.text(`msg ${i} ` + 'x'.repeat(200)), [`MSG ${i} ` + 'X'.repeat(200), true]);
    assert.ok(r.memoBytes <= 64 << 10);
  }
  const memo = r['memo'];
  assert.equal(r.memoBytes, [...memo].reduce((a, [k, v]) => a + k.length + v.length + 200, 0));
  assert.ok(memo.size > 0 && memo.size < 2000 && !memo.has('msg 0 ' + 'x'.repeat(200)));
  const big = 'y'.repeat(R.MEMO_MAX_ITEM_CHARS + 1);
  r.text(big);
  assert.ok(!memo.has(big));
  const n = calls.length;
  r.text('msg 1999 ' + 'x'.repeat(200));
  assert.equal(calls.length, n);
});

test('AC-PRI-04 memo is policy scoped; tool schemas scrubbed', () => {
  const body = enc(JSON.stringify({ model: 'm', messages: [{ role: 'user', content: 'mail bob@example.com' }] }));
  assert.ok(P.parseRequest(P.CHAT, body, new P.Normalizer(R.makeRedactor('default', null))).inputs[0].body.includes('[EMAIL]'));
  assert.ok(P.parseRequest(P.CHAT, body, new P.Normalizer(R.makeRedactor(null, null))).inputs[0].body.includes('bob@example.com'));
  const tools = enc(JSON.stringify({ model: 'm', messages: [{ role: 'user', content: 'x' }], tools: [{ type: 'function', function: { name: 'f', description: 'mail ops@example.com', parameters: { type: 'object', properties: { password: { type: 'string', description: 'key sk-proj-abcdefghijklmnopqrstuv' } } } } }] }));
  const td = P.parseRequest(P.CHAT, tools, norm()).toolDefs.body;
  assert.ok(!td.includes('ops@example.com') && !td.includes('sk-proj'));
  assert.ok(td.includes('"password":{'));
});

test('AC-CAP-04 route detection and exclusions', () => {
  const hosts = new Set(['127.0.0.1:8081']);
  const d = (m, s, h, port, path) => P.detectRoute(m, s, h, port, path, hosts, ['/v1']);
  assert.equal(d('POST', 'https', 'api.openai.com', null, '/v1/chat/completions').provider, 'openai');
  assert.equal(d('POST', 'https', 'api.anthropic.com', 443, '/v1/messages').api, P.MESSAGES);
  assert.equal(d('POST', 'http', '127.0.0.1', 8081, '/v1/responses').provider, 'openai_compatible');
  assert.equal(d('POST', 'http', '127.0.0.1', 8081, '/v1/messages').provider, 'anthropic_compatible');
  for (const args of [
    ['GET', 'http', '127.0.0.1', 8081, '/v1/models'],
    ['POST', 'http', '127.0.0.1', 8081, '/v1/embeddings'],
    ['POST', 'https', 'example.com', null, '/v1/messages'],
    ['POST', 'http', '127.0.0.1', 9999, '/v1/chat/completions'],
    ['POST', 'https', 'api.openai.com', null, '/v1/responses/abc'],
    ['POST', 'https', 'api.openai.com', null, '/v1/messages'],
    ['POST', 'http', '127.0.0.1', 8081, '/v2/chat/completions'],
  ])
    assert.equal(d(...args), null, args.join(' '));
});

const CORPUS = load('envelopes/corpus.json');
const typedAttrs = (attrs) => Object.fromEntries(Object.entries(attrs).map(([k, v]) => [k, S.fromTyped(v)]));
function validate(target, rec) {
  if (target === 'resource') return S.validateResource(typedAttrs(rec));
  if (target === 'span') return S.validateSpan({ ...rec, start_ns: BigInt(rec.start_ns), end_ns: BigInt(rec.end_ns), attributes: typedAttrs(rec.attributes) });
  return S.validateContent(rec.event_name, S.fromTyped(rec.body), typedAttrs(rec.attributes));
}

test('AC-CON-01 valid controls accepted by the Node validator', () => {
  const v = CORPUS.valid;
  const all = [...v.resources.map((r) => ['resource', r]), ...v.spans.map((s) => ['span', s]), ...v.contents.map((c) => ['content', c])];
  for (const [t, r] of all) assert.deepEqual(validate(t, r), [], t);
});

function applyMutation(valid, m) {
  const key = { span: 'spans', content: 'contents', resource: 'resources' }[m.target];
  if (m.op === 'replace') return [m.target, m.value];
  const rec = structuredClone(valid[key][m.index]);
  let node = rec;
  for (const p of m.path.slice(0, -1)) node = node[p];
  const last = m.path[m.path.length - 1];
  if (m.op === 'delete') delete node[last];
  else node[last] = m.value;
  return [m.target, rec];
}

for (const m of CORPUS.mutations) {
  test(`AC-CON-01/03/04 mutation rejected with field diagnostic: ${m.name}`, () => {
    const [t, rec] = applyMutation(CORPUS.valid, m);
    const errs = validate(t, rec);
    assert.ok(errs.length, `${m.name} accepted`);
    assert.ok(errs.some((e) => e.includes(m.field)), `${m.field} not in ${JSON.stringify(errs)}`);
  });
}

test('AC-CFG-01 shared config fixture: defaults and invalid cases', () => {
  const fx = load('config.json');
  const camel = (s) => s.replace(/_([a-z])/g, (_, ch) => ch.toUpperCase());
  const saved = { ...process.env };
  for (const k of Object.values(fx.env)) delete process.env[k];
  try {
    const cfg = CFG.buildConfig({ apiKey: 'k', endpoint: 'http://127.0.0.1:4318' });
    const d = fx.defaults;
    assert.equal(cfg.serviceName, d.service_name);
    assert.equal(cfg.captureContent, d.capture_content);
    assert.equal(cfg.redactionPolicy, d.redaction_policy);
    assert.deepEqual(cfg.pathPrefixes, d.path_prefixes);
    for (const k of ['queue_size', 'queue_bytes', 'max_capture_bytes', 'schedule_delay_ms', 'export_timeout_ms', 'retry_ttl_ms', 'pending_tool_ttl_ms', 'max_export_attempts']) assert.equal(cfg[camel(k)], d[k], k);
    for (const inv of fx.invalid) {
      const opts = Object.fromEntries(Object.entries(inv.options).map(([k, v]) => [camel(k), v]));
      assert.throws(() => CFG.buildConfig(opts), (e) => e instanceof CFG.ConfigError && e.message.toLowerCase().includes(inv.error.toLowerCase()), inv.name);
    }
    process.env.AELIO_CAPTURE_CONTENT = 'yes';
    assert.throws(() => CFG.buildConfig({ apiKey: 'k', endpoint: 'http://127.0.0.1:4318' }), /true\/false/);
    process.env.AELIO_CAPTURE_CONTENT = '0';
    assert.equal(CFG.buildConfig({ apiKey: 'k', endpoint: 'http://127.0.0.1:4318' }).captureContent, false);
    assert.equal(CFG.buildConfig({ apiKey: 'k', endpoint: 'http://127.0.0.1:4318', captureContent: true }).captureContent, true);
    assert.throws(() => CFG.buildConfig({ apiKey: 'k', endpoint: 'http://127.0.0.1:4318', scheduleDelayMs: Number.NaN }), /schedule/);
    assert.throws(() => CFG.buildConfig({ apiKey: 'k', endpoint: 'http://127.0.0.1:4318', redact: { module: '/nope.mjs', exportName: 'redact' } }), /redactionPolicy/);
  } finally {
    process.env = saved;
  }
});
