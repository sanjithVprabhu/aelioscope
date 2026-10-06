import assert from 'node:assert/strict';
import { test } from 'node:test';
import { gzipSync, deflateSync } from 'node:zlib';
import { ExportCoordinator, SharedStats, Recorder, config as CFG, providers as P,
  redact as R, cases as K, canonical as C } from '../dist/internal.mjs';

const encoder = new TextEncoder();
const config = () => CFG.buildConfig({apiKey: 'sandbox-aelio-key', endpoint: 'http://127.0.0.1:1', scheduleDelayMs: 0});
function envelope(seq) {
  return {seq, contents: [], spans: [{trace_id: '1'.repeat(32), span_id: seq.toString(16).padStart(16, '0'),
    name: 'test', start_ns: 1n, end_ns: 2n, status: 'UNSET', attributes: {}}]};
}

for (const limit of ['entries', 'bytes']) {
  test(`AC-LIF-04 AC-EXP-04 export backlog is bounded including in-flight (${limit})`, {timeout: 5000}, async () => {
    let entered, release;
    const started = new Promise(r => { entered = r; });
    const gate = new Promise(r => { release = r; });
    const stats = new SharedStats();
    const ex = new ExportCoordinator(config(), {}, stats, 'test', {
      async send() { entered(); await gate; return {status: 200, body: new Uint8Array(), retryAfter: null, error: null}; },
    });
    const oldEntries = ExportCoordinator.MAX_ENTRIES, oldBytes = ExportCoordinator.MAX_BYTES;
    ExportCoordinator.MAX_ENTRIES = 2;
    try {
      ex.submit(envelope(1));
      void ex.waitSettled(1);
      await started;
      assert.equal(ex.pending(), 1);
      if (limit === 'bytes') ExportCoordinator.MAX_BYTES = ex.heldBytes;
      for (let seq = 2; seq <= 2001; seq++) ex.submit(envelope(seq));
      assert.ok(ex.heldEntries <= 2);
      assert.ok(ex.heldBytes <= ExportCoordinator.MAX_BYTES);
      assert.ok(ex.q.length <= 2, 'consecutive failure barriers must coalesce');
      assert.ok(stats.snapshot().dropped_by_reason.export_queue_full >= 1999);
      release();
      await ex.waitSettled(2001);
      assert.ok(ex.failedSeqs.length > 0);
      assert.equal(ex.heldBytes, 0);
      assert.equal(ex.heldEntries, 0);
      assert.equal(ex.pending(), 0);
    } finally {
      release();
      await ex.stop();
      ExportCoordinator.MAX_ENTRIES = oldEntries;
      ExportCoordinator.MAX_BYTES = oldBytes;
    }
  });
}

test('AC-ISO-02 failed processing barrier cannot report success', async () => {
  const ex = new ExportCoordinator(config(), {}, new SharedStats(), 'test', {send() {throw new Error('no network expected');}});
  try {
    ex.submit({seq: 1, marker: true, failed: true});
    await ex.waitSettled(1);
    assert.deepEqual(ex.failedSeqs, [1]);
  } finally { await ex.stop(); }
});

for (const [port, prefix] of [[8082, '/v1'], [8081, '/tenant-b']]) {
  test(`AC-CAS-05 retries do not cross port or route prefix ${port}${prefix}`, () => {
    const recorder = new Recorder(new K.CaseTracker(() => 0), new P.Normalizer(R.makeRedactor('default', null)), 'test', null, new SharedStats());
    function attempt(port, prefix, status, retry) {
      const route = P.detectRoute('POST', 'http', 'localhost', port, `${prefix}/chat/completions`, new Set(['localhost:8081','localhost:8082']), ['/v1','/tenant-b']);
      assert.ok(route);
      return {route, startWallNs: 1000n, startMonoNs: 1n, endMonoNs: 2n, retryAttempt: retry,
        requestBody: encoder.encode('{"model":"m","messages":[{"role":"user","content":"same"}]}'),
        scope: {caseKey:null, sessionId:null, promptId:null, promptVersion:null}, status, contentType: '', contentEncoding:null,
        chunks: [[2n, encoder.encode(status === 429 ? '{"error":{"type":"rate_limit_error"}}' : '{"id":"r","choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}')]],
        decoded:true, excType:null, cancelled:false, truncated:false, nbytes:0, seq:1};
    }
    const first = recorder.record(attempt(8081, '/v1', 429, 0)).spans.at(-1);
    const second = recorder.record(attempt(port, prefix, 200, 1)).spans.at(-1);
    assert.notEqual(first.trace_id, second.trace_id);
    assert.equal(second.attributes['aelio.case.source'], 'new');
  });
}

test('AC-PRI-01 constructor is JSON data and cannot bypass redaction', () => {
  for (const parse of [JSON.parse, C.strictLoads, C.pyLoads]) {
    const value = parse('{"constructor":"data","password":"synthetic-private-value","nested":{"constructor":null,"email":"alice@example.com"}}');
    const [out, changed] = R.makeRedactor('default', null).jsonValue(value);
    assert.equal(changed, true);
    assert.equal(out.constructor, 'data');
    assert.equal(out.password, '[SECRET]');
    assert.equal(out.nested.email, '[EMAIL]');
  }
});

test('AC-PRI-01 tool argument normalization redacts constructor-bearing objects', () => {
  const response = {id: 'r', choices: [{message: {role: 'assistant', tool_calls: [{id: 't', type: 'function',
    function: {name: 'lookup', arguments: '{"constructor":0,"password":"synthetic-private-value","email":"alice@example.com"}'}}]}, finish_reason: 'tool_calls'}]};
  const result = P.parseResponseObj(P.CHAT, response, new P.Normalizer(R.makeRedactor('default', null)));
  const bytes = result.outputs.map(c => c.body).join('');
  assert.ok(bytes.includes('[SECRET]') && bytes.includes('[EMAIL]'));
  assert.ok(!bytes.includes('synthetic-private-value') && !bytes.includes('alice@example.com'));
});

test('AC-LIF-04 compressed capture expansion is bounded', () => {
  for (const [encoding, compress] of [['gzip', gzipSync], ['deflate', deflateSync]]) {
    assert.equal(Buffer.from(P.decodeBody(compress(Buffer.from('abc')), encoding, 3)).toString(), 'abc');
    assert.throws(() => P.decodeBody(compress(Buffer.alloc(1_000_000, 'x')), encoding, 1024), P.DecodeLimitError);
  }
});
