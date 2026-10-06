// Capture, streaming, errors and case assignment through the real openai / @anthropic-ai/sdk clients on loopback.
import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import { test } from 'node:test';
import * as aelio from '@aelio/sdk';
import OpenAI from 'openai';
import { canonical as C } from '../dist/internal.mjs';
import { useSandbox } from './sandbox.mjs';

const sb = useSandbox();
const APIS = ['chat', 'responses', 'anthropic'];
const API_NAME = { chat: 'openai.chat_completions', responses: 'openai.responses', anthropic: 'anthropic.messages' };
const PROVIDER = { chat: 'openai_compatible', responses: 'openai_compatible', anthropic: 'anthropic_compatible' };
const FINAL = 'Chennai: 31 C, sunny. Pune: 26 C, cloudy.';
const big = (x) => BigInt(x);

function checkTraceIsCase(spans) {
  for (const s of spans) {
    assert.equal(s.trace_id, s.attributes['aelio.case.id']);
    assert.equal(s.parent_span_id, '');
    assert.equal(s.attributes['aelio.capture.layer'], 'wire');
  }
}

for (const api of APIS) {
  for (const stream of [false, true]) {
    test(`AC-CAP-01 plain echo on/off ${api} ${stream ? 'sse' : 'json'}`, async () => {
      await sb.scenario('echo');
      const baseline = await sb.flow(api, 'echo', stream);
      assert.ok((await sb.m.requests()).length);
      assert.equal((await sb.c.summary()).unique_llm_spans, 0);
      await sb.scenario('echo');
      await sb.init();
      const out = await sb.flow(api, 'echo', stream);
      await sb.flush();
      assert.equal(out, baseline);
      assert.equal(out, 'Echo: Hello sandbox');
      const s = await sb.c.assertClean();
      assert.deepEqual([s.unique_llm_spans, s.unique_tool_spans, s.unique_cases], [1, 0, 1]);
      const [span] = await sb.c.llm();
      const a = span.attributes;
      assert.equal(a['aelio.llm.api'], API_NAME[api]);
      assert.equal(a['aelio.llm.provider'], PROVIDER[api]);
      assert.equal(a['aelio.llm.request.model'], 'mock-weather');
      assert.equal(a['aelio.llm.response.model'], 'mock-weather-resolved');
      assert.equal(a['aelio.llm.request.stream'], stream);
      assert.equal(a['aelio.case.source'], 'new');
      assert.equal(a['aelio.usage.status'], 'reported');
      assert.equal('aelio.llm.ttft_ms' in a, stream);
      assert.equal(span.resource['service.name'], 'node-test');
      assert.equal(span.resource['aelio.sdk.name'], 'aelio-node');
      assert.equal(span.resource['aelio.sdk.language'], 'javascript');
      checkTraceIsCase([span]);
    });

    test(`AC-CAP-02 AC-TOL-01 AC-EXP-01 two-city weather loop ${api} ${stream ? 'sse' : 'json'}`, async () => {
      await sb.scenario(stream && api === 'chat' ? 'stream-finish-then-usage' : 'weather-two-cities', { split_bytes: stream ? 7 : 0 });
      await sb.init();
      assert.equal(await sb.flow(api, 'weather-two-cities', stream), FINAL);
      await sb.flush();
      const s = await sb.c.assertClean();
      assert.deepEqual([s.unique_llm_spans, s.unique_tool_spans, s.unique_cases, s.unique_tool_def_records], [2, 2, 1, 1]);
      assert.equal(s.unique_message_records, api === 'anthropic' ? 5 : 6);
      assert.ok(s.auth_valid && s.requests['traces:200'] && s.requests['logs:200']);
      const [first, second] = await sb.c.llm();
      const tools = await sb.c.tools();
      checkTraceIsCase([first, second, ...tools]);
      assert.ok(['prefix_chain', 'response_chain'].includes(second.attributes['aelio.case.source']));
      assert.equal(first.attributes['aelio.llm.finish_reason'], 'tool_calls');
      assert.equal(first.attributes['aelio.llm.tool_calls.count'], 2);
      assert.deepEqual(new Set(tools.map((t) => t.attributes['aelio.tool.call_id'])), new Set(['call_chennai', 'call_pune']));
      for (const t of tools) {
        const a = t.attributes;
        assert.equal(a['aelio.tool.requested_by'], first.span_id);
        assert.equal(a['aelio.tool.result.status'], 'observed');
        assert.equal(a['aelio.timing.source'], 'reconstructed');
        assert.ok(big(first.end_ns) <= big(t.start_ns) && big(t.start_ns) <= big(t.end_ns) && big(t.end_ns) <= big(second.start_ns));
        assert.ok(second.attributes['aelio.llm.input.messages'].includes(a['aelio.tool.result.message']));
        assert.ok(await sb.c.message(a['aelio.tool.result.message']));
      }
      const final = await sb.c.message(second.attributes['aelio.llm.output.messages'][0]);
      assert.equal(final.parts.at(-1).text, FINAL);
    });
  }
}

test('AC-CAP-03 raw fetch to compatible host', async () => {
  await sb.scenario('echo');
  await sb.init();
  const r = await fetch(`${sb.m.baseUrl}/chat/completions`, {
    method: 'POST',
    headers: { authorization: 'Bearer sandbox-provider-key', 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'mock-weather', messages: [{ role: 'user', content: 'Hello sandbox' }] }),
  });
  assert.equal(r.status, 200);
  assert.equal((await r.json()).choices[0].message.content, 'Echo: Hello sandbox');
  await sb.flush();
  const [span] = await sb.c.llm();
  assert.equal(span.attributes['aelio.llm.provider'], 'openai_compatible');
  assert.equal(span.attributes['server.address'], '127.0.0.1');
  assert.deepEqual(await sb.c.message(span.attributes['aelio.llm.input.messages'][0]), { parts: [{ text: 'Hello sandbox', type: 'text' }], role: 'user' });
});

test('AC-CAP-04 excluded routes, other authorities and exporter traffic are not captured', async () => {
  await sb.init();
  const client = sb.openai();
  const models = [];
  for await (const m of client.models.list()) models.push(m.id);
  assert.deepEqual(models, ['mock-weather']);
  assert.deepEqual((await client.embeddings.create({ model: 'mock-embed', input: 'x' })).data[0].embedding, [0, 0.1]);
  const port = sb.m.authority.split(':')[1];
  const r = await fetch(`http://localhost:${port}/v1/messages`, { method: 'POST', headers: { 'x-api-key': 'sandbox-provider-key', 'content-type': 'application/json' }, body: JSON.stringify({ model: 'm', max_tokens: 1, messages: [] }) });
  assert.equal(r.status, 200);
  await r.arrayBuffer();
  await fetch(`${sb.c.url}/healthz`).then((x) => x.text());
  await sb.flush();
  assert.equal((await sb.c.summary()).unique_llm_spans, 0);
  assert.equal(aelio.stats().captured, 0);
});

test('AC-CAP-05 gzip responses and raw-response helpers', async () => {
  await sb.scenario('gzip');
  await sb.init();
  const client = sb.openai();
  const { data, response } = await client.chat.completions
    .create({ model: 'mock-weather', messages: [{ role: 'user', content: sb.agent.QUESTION }], tools: [sb.agent.CHAT_TOOL] })
    .withResponse();
  assert.equal(response.headers.get('content-encoding'), 'gzip');
  assert.deepEqual(data.choices[0].message.tool_calls.map((t) => t.id), ['call_chennai', 'call_pune']);
  const raw = await client.chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'Hello' }] }).asResponse();
  assert.ok(JSON.parse(await raw.text()).choices[0].message.content);
  await sb.flush();
  const llm = await sb.c.llm();
  assert.equal(llm.length, 2);
  const out = await sb.c.message(llm[0].attributes['aelio.llm.output.messages'][0]);
  assert.deepEqual(out.parts.filter((p) => p.type === 'tool_call').map((p) => p.id), ['call_chennai', 'call_pune']);
  await sb.c.assertClean();
});

test('AC-STR-02 stream without usage', async () => {
  await sb.scenario('stream-no-usage');
  await sb.init();
  let text = '';
  for await (const c of await sb.openai().chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'Hello' }], stream: true })) text += c.choices[0]?.delta?.content ?? '';
  assert.ok(text.startsWith('Echo'));
  await sb.flush();
  const [span] = await sb.c.llm();
  assert.equal(span.attributes['aelio.usage.status'], 'absent');
  assert.equal(span.attributes['aelio.capture.partial'], false);
  assert.deepEqual(Object.keys(span.attributes).filter((k) => k.startsWith('aelio.usage.') && k !== 'aelio.usage.status'), []);
});

test('AC-STR-03 stream cutoff and consumer cancel', async () => {
  await sb.scenario('stream-cutoff');
  await sb.init();
  try {
    for await (const _ of await sb.openai().chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'Hello' }], stream: true })) void _;
  } catch {
    /* the client may raise on a truncated stream; host behaviour is the client's */
  }
  await sb.flush();
  let [span] = await sb.c.llm();
  assert.equal(span.attributes['aelio.capture.partial'], true);
  assert.ok(['missing_terminal', 'transport'].includes(span.attributes['aelio.capture.reason']));
  assert.equal(span.attributes['aelio.usage.status'], 'absent');
  await sb.c.reset();
  await sb.scenario('slow');
  const s = await sb.openai().chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'Hello there' }], stream: true });
  for await (const _ of s) break;
  await sb.flush();
  [span] = await sb.c.llm();
  assert.equal(span.attributes['aelio.capture.partial'], true);
  assert.equal(span.attributes['aelio.capture.reason'], 'cancelled');
});

test('AC-STR-09 error event after HTTP 200', async () => {
  await sb.scenario('stream-error');
  await sb.init();
  await assert.rejects(async () => {
    const st = sb.anthropic().messages.stream({ model: 'mock-weather', max_tokens: 10, messages: [{ role: 'user', content: 'Hello' }] });
    for await (const _ of st) void _;
    await st.finalMessage();
  });
  await sb.flush();
  const [span] = await sb.c.llm();
  assert.equal(span.status, 'ERROR');
  assert.ok(span.attributes['error.type']);
});

for (const api of APIS) {
  test(`AC-ERR-01 provider 400 ${api}`, async () => {
    await sb.scenario('http-400');
    const baseline = await sb.flow(api, 'http-400').then(() => null, (e) => e);
    assert.ok(baseline instanceof Error);
    await sb.init();
    const err = await sb.flow(api, 'http-400').then(() => null, (e) => e);
    assert.equal(err?.constructor, baseline.constructor);
    assert.equal(err.status, 400);
    await sb.flush();
    const [span] = await sb.c.llm();
    const a = span.attributes;
    assert.equal(span.status, 'ERROR');
    assert.equal(a['http.response.status_code'], 400);
    assert.ok(a['error.type']);
    assert.ok(!('aelio.llm.output.messages' in a));
    assert.equal(a['aelio.usage.status'], 'absent');
    await sb.c.assertClean();
  });

  test(`AC-ERR-02 AC-CAS-05 429 retry joins case ${api}`, async () => {
    await sb.scenario('retry-429');
    await sb.init();
    assert.equal(await sb.flow(api, 'retry-429', false, { maxRetries: 1 }), 'Echo: Hello sandbox');
    assert.deepEqual((await sb.m.requests()).map((r) => r.status), [429, 200]);
    await sb.flush();
    const [a0, a1] = (await sb.c.llm()).map((s) => s.attributes);
    assert.equal(a0['http.response.status_code'], 429);
    assert.equal(a0['aelio.llm.retry.attempt'], 0);
    assert.equal(a1['aelio.llm.retry.attempt'], 1);
    assert.equal(a1['aelio.case.source'], 'retry');
    assert.equal(a1['aelio.case.id'], a0['aelio.case.id']);
  });
}

async function freePort() {
  return new Promise((resolve) => {
    const s = createServer().listen(0, '127.0.0.1', () => {
      const p = s.address().port;
      s.close(() => resolve(p));
    });
  });
}

test('AC-ERR-03 connection refused and timeout', async () => {
  const port = await freePort();
  await sb.init({ compatibleHosts: [`127.0.0.1:${port}`, sb.m.authority] });
  const dead = new OpenAI({ apiKey: 'sandbox-provider-key', baseURL: `http://127.0.0.1:${port}/v1`, maxRetries: 0 });
  await assert.rejects(dead.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'x' }] }), OpenAI.APIConnectionError);
  await sb.scenario('slow', { delay_headers_ms: 500 });
  await assert.rejects(sb.openai({ timeout: 100 }).chat.completions.create({ model: 'm', messages: [{ role: 'user', content: 'y' }] }), OpenAI.APIConnectionTimeoutError);
  await sb.flush();
  const spans = await sb.c.llm();
  assert.equal(spans.length, 2);
  for (const sp of spans) {
    assert.ok(!('http.response.status_code' in sp.attributes));
    assert.equal(sp.status, 'ERROR');
    assert.ok(['TypeError', 'AbortError', 'TimeoutError'].includes(sp.attributes['error.type']), sp.attributes['error.type']);
  }
});

test('AC-CAS-01 explicit scopes, stable trace and callback identity', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const ret = await aelio.withCase('ticket-42', () => aelio.withSession('conv-1', () => aelio.withPrompt('greeter', 'v3', async () => {
    await c.chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'A' }] });
    return 'value';
  })));
  assert.equal(ret, 'value');
  const boom = new Error('mine');
  await assert.rejects(aelio.withCase('ticket-43', async () => { throw boom; }), (e) => e === boom);
  await c.chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'B' }] });
  await sb.flush();
  const [a, b] = (await sb.c.llm()).map((s) => s.attributes);
  assert.equal(a['aelio.case.id'], C.explicitCaseId('ticket-42', 'sandbox', 'node-test'));
  assert.deepEqual([a['aelio.case.source'], a['aelio.case.key'], a['aelio.session.id'], a['aelio.prompt.id'], a['aelio.prompt.version']], ['explicit', 'ticket-42', 'conv-1', 'greeter', 'v3']);
  assert.equal(b['aelio.case.source'], 'new');
  assert.ok(!('aelio.case.key' in b) && !('aelio.session.id' in b));
  assert.throws(() => aelio.withCase('bob@example.com', () => 1), aelio.ScopeError);
});

test('AC-CAS-02 prefix chain with changed system date', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const r = await c.chat.completions.create({ model: 'mock-weather', messages: [{ role: 'system', content: 'Today is 2026-01-01' }, { role: 'user', content: 'hi' }] });
  await c.chat.completions.create({ model: 'mock-weather', messages: [{ role: 'system', content: 'Today is 2026-01-02' }, { role: 'user', content: 'hi' }, { role: 'assistant', content: r.choices[0].message.content }, { role: 'user', content: 'more' }] });
  await sb.flush();
  const [a, b] = (await sb.c.llm()).map((s) => s.attributes);
  assert.equal(b['aelio.case.id'], a['aelio.case.id']);
  assert.equal(b['aelio.case.source'], 'prefix_chain');
  assert.equal(b['aelio.case.chain.parent'], a['aelio.case.chain.self']);
});

test('AC-CAS-03 previous_response_id known and unknown', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const r1 = await c.responses.create({ model: 'mock-weather', input: 'hello' });
  await c.responses.create({ model: 'mock-weather', input: 'again', previous_response_id: r1.id });
  await c.responses.create({ model: 'mock-weather', input: 'x', previous_response_id: 'resp_unknown_1' });
  await sb.flush();
  const [a, b, cc] = (await sb.c.llm()).map((s) => s.attributes);
  assert.equal(b['aelio.case.source'], 'response_chain');
  assert.equal(b['aelio.case.id'], a['aelio.case.id']);
  assert.equal(cc['aelio.case.source'], 'unmatched_continuation');
  assert.equal(cc['aelio.case.confidence'], 0.6);
  assert.equal(cc['aelio.llm.request.previous_response_id'], 'resp_unknown_1');
});

test('AC-CAS-04 identical first turns then ambiguous continuation', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const first = [{ role: 'user', content: 'same' }];
  const r1 = await c.chat.completions.create({ model: 'mock-weather', messages: first });
  await c.chat.completions.create({ model: 'mock-weather', messages: first });
  await c.chat.completions.create({ model: 'mock-weather', messages: [...first, { role: 'assistant', content: r1.choices[0].message.content }, { role: 'user', content: 'next' }] });
  await sb.flush();
  const [a, b, cc] = (await sb.c.llm()).map((s) => s.attributes);
  assert.notEqual(a['aelio.case.id'], b['aelio.case.id']);
  assert.equal(cc['aelio.case.source'], 'ambiguous');
  assert.equal(cc['aelio.case.confidence'], 0);
  assert.ok(![a['aelio.case.id'], b['aelio.case.id']].includes(cc['aelio.case.id']));
});

test('AC-CAS-06 six concurrent agents stay separate', async () => {
  await sb.init();
  const one = async (i) => {
    const c = sb.openai();
    const msgs = [{ role: 'system', content: sb.agent.SYSTEM }, { role: 'user', content: `${sb.agent.QUESTION} (agent ${i})` }];
    const first = (await c.chat.completions.create({ model: 'mock-weather', messages: msgs, tools: [sb.agent.CHAT_TOOL] })).choices[0].message;
    msgs.push({ role: 'assistant', tool_calls: first.tool_calls });
    for (const tc of first.tool_calls) msgs.push({ role: 'tool', tool_call_id: tc.id, content: sb.agent.runTool(tc.function.name, tc.function.arguments) });
    assert.equal((await c.chat.completions.create({ model: 'mock-weather', messages: msgs, tools: [sb.agent.CHAT_TOOL] })).choices[0].message.content, FINAL);
  };
  await Promise.all([0, 1, 2, 3, 4, 5].map(one));
  await sb.flush();
  const s = await sb.c.assertClean();
  assert.deepEqual([s.unique_cases, s.unique_llm_spans, s.unique_tool_spans], [6, 12, 12]);
  const byId = Object.fromEntries((await sb.c.llm()).map((x) => [x.span_id, x]));
  for (const t of await sb.c.tools()) assert.equal(byId[t.attributes['aelio.tool.requested_by']].trace_id, t.trace_id);
});

test('AC-CAS-07 trimmed/edited/redaction-collapsed history not merged', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const ask = async (messages) => (await c.chat.completions.create({ model: 'mock-weather', messages })).choices[0].message.content;
  const r = await ask([{ role: 'system', content: 'S' }, { role: 'user', content: 'q1' }]);
  await ask([{ role: 'system', content: 'S' }, { role: 'user', content: 'q1 EDITED' }, { role: 'assistant', content: r }, { role: 'user', content: 'q2' }]);
  await ask([{ role: 'system', content: 'S' }, { role: 'assistant', content: r }, { role: 'user', content: 'q1' }, { role: 'user', content: 'q2' }]);
  await ask([{ role: 'system', content: 'S' }, { role: 'assistant', content: r }, { role: 'user', content: 'trimmed' }]);
  const r4 = await ask([{ role: 'user', content: 'mail a@example.com' }]);
  await ask([{ role: 'user', content: 'mail b@example.com' }, { role: 'assistant', content: r4.replace('a@', 'b@') }, { role: 'user', content: 'x' }]);
  await ask([{ role: 'user', content: 'mail a@example.com' }, { role: 'assistant', content: r4 }, { role: 'user', content: 'y' }]);
  await sb.flush();
  const spans = (await sb.c.llm()).map((s) => s.attributes);
  for (const a of spans.slice(1, 4)) {
    assert.equal(a['aelio.case.source'], 'unmatched_continuation');
    assert.notEqual(a['aelio.case.id'], spans[0]['aelio.case.id']);
  }
  const [collapsed, genuine] = [spans[5], spans[6]];
  assert.equal(collapsed['aelio.case.chain.parent'], genuine['aelio.case.chain.parent']);
  assert.equal(collapsed['aelio.case.source'], 'unmatched_continuation');
  assert.notEqual(collapsed['aelio.case.id'], spans[4]['aelio.case.id']);
  assert.equal(genuine['aelio.case.source'], 'prefix_chain');
  assert.equal(genuine['aelio.case.id'], spans[4]['aelio.case.id']);
});

test('AC-TOL-03 unanswered tool: TTL expiry and shutdown', async () => {
  await sb.scenario('unanswered-tool');
  const rt = await sb.init({ pendingToolTtlMs: 60000 });
  assert.equal(await sb.flow('chat', 'unanswered-tool'), 'tool requested; agent stopped');
  await sb.flush();
  assert.deepEqual(await sb.c.tools(), []);
  rt.advanceClock(61000);
  await sb.flush();
  const tools = await sb.c.tools();
  assert.equal(tools.length, 2);
  for (const t of tools) {
    assert.equal(t.attributes['aelio.tool.result.status'], 'not_observed');
    assert.equal(t.attributes['aelio.tool.result.reason'], 'ttl_expired');
    assert.ok(!('aelio.tool.result.message' in t.attributes));
    assert.equal(t.status, 'UNSET');
  }
  await sb.flush();
  assert.equal((await sb.c.tools()).length, 2);
  await sb.c.reset();
  await aelio.shutdown({ timeoutMs: 5000 });
  await sb.init();
  await sb.flow('anthropic', 'unanswered-tool');
  const res = await aelio.shutdown({ timeoutMs: 5000 });
  assert.equal(res.completed, true);
  assert.deepEqual((await sb.c.tools()).map((t) => t.attributes['aelio.tool.result.reason']).sort(), ['shutdown', 'shutdown']);
});

test('AC-TOL-04 anthropic is_error tool result', async () => {
  await sb.init();
  const c = sb.anthropic();
  const msgs = [{ role: 'user', content: sb.agent.QUESTION }];
  const first = await c.messages.create({ model: 'mock-weather', max_tokens: 64, messages: msgs, tools: [sb.agent.ANTH_TOOL] });
  const uses = first.content.filter((b) => b.type === 'tool_use');
  msgs.push({ role: 'assistant', content: first.content });
  msgs.push({ role: 'user', content: [{ type: 'tool_result', tool_use_id: uses[0].id, content: 'lookup failed', is_error: true }, { type: 'tool_result', tool_use_id: uses[1].id, content: sb.agent.runTool(uses[1].name, uses[1].input) }] });
  await c.messages.create({ model: 'mock-weather', max_tokens: 64, messages: msgs, tools: [sb.agent.ANTH_TOOL] });
  await sb.flush();
  const tools = Object.fromEntries((await sb.c.tools()).map((t) => [t.attributes['aelio.tool.call_id'], t]));
  const bad = tools.call_chennai;
  assert.equal(bad.status, 'ERROR');
  assert.equal(bad.attributes['aelio.tool.result.is_error'], true);
  assert.equal(bad.attributes['error.type'], 'tool_result_error');
  assert.equal(tools.call_pune.status, 'UNSET');
  assert.ok(!('aelio.tool.result.is_error' in tools.call_pune.attributes));
  await sb.c.assertClean();
});

test('AC-EXP-06 five-turn echo transcript', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  const msgs = [{ role: 'system', content: 'five-turn system' }];
  for (let i = 0; i < 5; i++) {
    msgs.push({ role: 'user', content: `turn ${i} question` });
    msgs.push({ role: 'assistant', content: (await c.chat.completions.create({ model: 'mock-weather', messages: msgs })).choices[0].message.content });
  }
  await sb.flush();
  const s = await sb.c.assertClean();
  assert.deepEqual([s.unique_llm_spans, s.unique_message_records, s.unique_tool_spans, s.unique_tool_def_records, s.unique_cases], [5, 11, 0, 0, 1]);
});

test('concurrent requests are captured exactly once each', async () => {
  await sb.scenario('echo');
  await sb.init();
  const c = sb.openai();
  await Promise.all(Array.from({ length: 8 }, (_, i) => c.chat.completions.create({ model: 'm', messages: [{ role: 'user', content: `q${i}` }] })));
  await sb.flush();
  assert.equal((await sb.c.summary()).unique_llm_spans, 8);
  assert.equal((await sb.m.requests()).length, 8);
});
