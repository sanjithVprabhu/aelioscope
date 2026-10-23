// Manual steps (agent, retrieval, app-run tools...), declared workflows and their terminal outcome, sampling rate.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import * as aelio from '@aelio/sdk';
import { canonical as C } from '../dist/internal.mjs';
import { useSandbox } from './sandbox.mjs';

const sb = useSandbox();
const WORKFLOW = { name: 'skills_roadmap', tools: ['skills_roadmap_generate', 'skills_roadmap_build'], terminal: 'skills_roadmap_build' };

async function chat(text = 'Hello sandbox') {
  const r = await sb.openai().chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: text }] });
  return r.choices[0].message.content;
}

function byKind(spans) {
  const out = {};
  for (const s of spans) (out[s.attributes['aelio.span.kind']] ??= []).push(s);
  return out;
}

test('app-run tools form a workflow with an outcome', async () => {
  await sb.scenario('echo');
  await sb.init({ workflows: [WORKFLOW] });
  await aelio.withCase('conv-42', () => aelio.withSession('sess-7', () => aelio.withWorkflow('skills_roadmap', async () => {
    await chat();
    await aelio.withStep('tool', 'skills_roadmap_generate', async () => {});
    aelio.withStep('tool', 'skills_roadmap_build', () => 'sync result');
  })));
  await sb.flush();
  await sb.c.assertClean();
  const kinds = byKind(await sb.c.spans());
  const [llm] = kinds.llm;
  const [gen, build] = kinds.tool.sort((x, y) => Number(BigInt(x.start_ns) - BigInt(y.start_ns)));
  const caseId = C.explicitCaseId('conv-42', 'sandbox', 'node-test');
  for (const s of [llm, gen, build]) {
    assert.equal(s.trace_id, caseId);
    assert.equal(s.attributes['aelio.case.source'], 'explicit');
    assert.equal(s.attributes['aelio.workflow.name'], 'skills_roadmap');
    assert.equal(s.attributes['aelio.session.id'], 'sess-7');
  }
  assert.equal('aelio.workflow.role' in llm.attributes, false);
  assert.deepEqual([gen.attributes['aelio.capture.layer'], gen.attributes['aelio.timing.source'], gen.attributes['aelio.workflow.role']], ['manual', 'measured', 'step']);
  assert.equal('aelio.workflow.outcome' in gen.attributes, false);
  assert.deepEqual([build.attributes['aelio.tool.name'], build.attributes['aelio.workflow.role'], build.attributes['aelio.workflow.outcome']], ['skills_roadmap_build', 'terminal', 'delivered']);
  assert.equal(llm.resource['aelio.sampling.rate'], 1);
});

test('failed terminal tool: thrown, rejected and marked', async () => {
  await sb.init({ workflows: [WORKFLOW] });
  await aelio.withCase('conv-fail', async () => {
    assert.throws(() => aelio.withStep('tool', 'skills_roadmap_build', () => { throw new RangeError('bad intake'); }), RangeError);
    await assert.rejects(aelio.withStep('tool', 'skills_roadmap_build', async () => { throw new TypeError('pipeline down'); }), TypeError);
    aelio.withStep('tool', 'skills_roadmap_build', (step) => step.fail('build_rejected'));
  });
  await sb.flush();
  await sb.c.assertClean();
  const errs = (await sb.c.tools()).map((s) => {
    assert.equal(s.status, 'ERROR');
    assert.equal(s.attributes['aelio.workflow.outcome'], 'failed');
    return s.attributes['error.type'];
  });
  assert.deepEqual(errs.sort(), ['RangeError', 'TypeError', 'build_rejected']);
});

test('steps nest and join the case of the calls inside them', async () => {
  await sb.scenario('echo');
  await sb.init();
  let agentStep;
  let retrieval;
  await aelio.withStep('agent', 'planner', async (a) => {
    agentStep = a;
    await aelio.withStep('retrieval', 'vector_search', async (r) => {
      retrieval = r;
      await chat();
    });
    aelio.withStep('guardrail', 'pii_check', () => {});
  });
  await sb.flush();
  await sb.c.assertClean();
  const kinds = byKind(await sb.c.spans());
  const [llm] = kinds.llm;
  const [ag] = kinds.agent;
  const [retr] = kinds.retrieval;
  const [guard] = kinds.guardrail;
  assert.equal(ag.span_id, agentStep.spanId);
  assert.equal(retr.span_id, retrieval.spanId);
  assert.equal(llm.attributes['aelio.step.parent'], retrieval.spanId);
  assert.equal(retr.attributes['aelio.step.parent'], agentStep.spanId);
  assert.equal(guard.attributes['aelio.step.parent'], agentStep.spanId);
  assert.equal(retr.trace_id, llm.trace_id);
  assert.equal(ag.trace_id, llm.trace_id);
  assert.equal(ag.attributes['aelio.step.name'], 'planner');
  assert.ok(BigInt(retr.start_ns) <= BigInt(llm.start_ns) && BigInt(llm.end_ns) <= BigInt(retr.end_ns));
});

test('model tool calls carry the declared workflow', async () => {
  await sb.init({ workflows: [{ name: 'weather_report', tools: ['get_weather'], terminal: 'get_weather' }] });
  await sb.flow('chat');
  await sb.flush();
  await sb.c.assertClean();
  const tools = await sb.c.tools();
  assert.equal(tools.length, 2);
  for (const t of tools) {
    const a = t.attributes;
    assert.equal(a['aelio.capture.layer'], 'wire');
    assert.deepEqual([a['aelio.workflow.name'], a['aelio.workflow.role'], a['aelio.workflow.outcome']], ['weather_report', 'terminal', 'delivered']);
  }
});

const SHARED = [
  { name: 'skills_roadmap', tools: ['profile_lookup', 'skills_roadmap_build'], terminal: 'skills_roadmap_build' },
  { name: 'upskilling', tools: ['profile_lookup', 'upskilling_build'], terminal: 'upskilling_build' },
  { name: 'resume_review', tools: ['resume_parse', 'profile_lookup'], terminal: 'profile_lookup' },
];

test('shared tool resolves by scope or stays ambiguous', async () => {
  await sb.init({ workflows: SHARED });
  await aelio.withCase('conv-shared', async () => {
    aelio.withWorkflow('upskilling', () => aelio.withStep('tool', 'profile_lookup', () => {}));
    await aelio.withWorkflow('resume_review', () => aelio.withStep('tool', 'profile_lookup', async () => {}));
    aelio.withStep('tool', 'profile_lookup', () => {});
    aelio.withWorkflow('not_declared', () => aelio.withStep('tool', 'profile_lookup', () => {}));
    aelio.withStep('tool', 'upskilling_build', () => {});
  });
  await sb.flush();
  await sb.c.assertClean();
  const spans = (await sb.c.tools()).sort((x, y) => Number(BigInt(x.start_ns) - BigInt(y.start_ns)));
  const got = spans.map((s) => ['aelio.workflow.name', 'aelio.workflow.role', 'aelio.workflow.outcome'].map((k) => s.attributes[k] ?? null));
  assert.deepEqual(got, [
    ['upskilling', 'step', null],
    ['resume_review', 'terminal', 'delivered'],
    [null, null, null],
    ['not_declared', null, null],
    ['upskilling', 'terminal', 'delivered'],
  ]);
  assert.deepEqual(JSON.parse(spans[0].resource['aelio.workflows']).workflows, SHARED.map((w) => ({ name: w.name, terminal: w.terminal, tools: w.tools })));
});

test('steps are no-ops before init and validate their input', () => {
  assert.equal(aelio.withStep('retrieval', 'lookup', (s) => typeof s.spanId), 'string');
  assert.throws(() => aelio.withStep('llm', 'manual_llm', () => {}), aelio.ScopeError);
  assert.throws(() => aelio.withStep('planner', 'x', () => {}), aelio.ScopeError);
  assert.throws(() => aelio.withStep('tool', 'jane@example.com', () => {}), aelio.ScopeError);
});

for (const [workflows, message] of [
  [[{ name: 'w', tools: ['a'], terminal: 'b' }], /terminal must be one of its tools/],
  [[{ name: 'w', tools: ['a'], terminal: 'a' }, { name: 'w', tools: ['b'], terminal: 'b' }], /declared twice/],
  [[{ name: 'w', tools: ['a', 'a'], terminal: 'a' }], /distinct/],
  [[{ name: 'w', tools: [], terminal: 'a' }], /non-empty/],
  [[{ name: 'w', tools: ['a'] }], /name, tools, terminal and optionally reply/],
  [[{ name: 'w', tools: ['a'], terminal: 'a', reply: ['b'] }], /reply must be/],
  [{ name: 'w' }, /must be an array/],
]) {
  test(`workflow config error ${message}`, async () => {
    await assert.rejects(async () => sb.init({ workflows }), (e) => e instanceof aelio.ConfigError && message.test(e.message));
  });
}

test('tool charge, call id and link to the triggering LLM call', async () => {
  await sb.scenario('echo');
  await sb.init();
  await aelio.withCase('conv-cost', async () => {
    await chat();
    aelio.withStep('tool', 'get_weather', (s) => { s.charge(0.0015); s.charge(0.0005); }, { callId: 'call_pune' });
    await aelio.withStep('retrieval', 'paid_search', async (r) => r.charge(0.01));
  });
  await sb.flush();
  await sb.c.assertClean();
  const kinds = byKind(await sb.c.spans());
  const [llm] = kinds.llm;
  const [tool] = kinds.tool;
  const [retr] = kinds.retrieval;
  assert.equal(tool.attributes['aelio.tool.requested_by'], llm.span_id);
  assert.equal(tool.attributes['aelio.tool.call_id'], 'call_pune');
  assert.ok(Math.abs(tool.attributes['aelio.step.charge_usd'] - 0.002) < 1e-12);
  assert.equal(retr.attributes['aelio.step.charge_usd'], 0.01);
  assert.equal('aelio.tool.requested_by' in retr.attributes, false);
});

test('charge and callId validation', () => {
  aelio.withStep('tool', 'x', (s) => {
    for (const bad of [-1, NaN, Infinity, true, '0.1']) assert.throws(() => s.charge(bad), aelio.ScopeError);
  });
  assert.throws(() => aelio.withStep('retrieval', 'x', () => {}, { callId: 'call_1' }), aelio.ScopeError);
});

test('service tier and built-in tool calls parsed from responses', async () => {
  const { providers: P, redact: R } = await import('../dist/internal.mjs');
  const norm = new P.Normalizer(R.makeRedactor('default', 'default-v1'));
  const chat = P.parseResponseObj(P.CHAT, { id: 'c', model: 'm', service_tier: 'flex', choices: [{ index: 0, finish_reason: 'stop', message: { role: 'assistant', content: 'hi' } }] }, norm);
  assert.deepEqual([chat.serviceTier, chat.builtinCalls], ['flex', {}]);
  const resp = P.parseResponseObj(P.RESPONSES, { id: 'r', model: 'm', status: 'completed', service_tier: 'priority', output: [
    { type: 'web_search_call', id: 'ws1', status: 'completed' }, { type: 'web_search_call', id: 'ws2', status: 'completed' },
    { type: 'file_search_call', id: 'fs1', status: 'completed' }, { type: 'function_call', call_id: 'c1', name: 'f', arguments: '{}' },
    { type: 'message', role: 'assistant', content: [{ type: 'output_text', text: 'ok' }] }] }, norm);
  assert.equal(resp.serviceTier, 'priority');
  assert.deepEqual(resp.builtinCalls, { web_search: 2, file_search: 1 });
  const anth = P.parseResponseObj(P.MESSAGES, { id: 'a', model: 'm', stop_reason: 'end_turn', usage: { input_tokens: 1, output_tokens: 1, service_tier: 'standard' }, content: [
    { type: 'server_tool_use', id: 's1', name: 'web_search', input: { query: 'x' } }, { type: 'text', text: 'ok' }] }, norm);
  assert.equal(anth.serviceTier, 'standard');
  assert.deepEqual(anth.builtinCalls, { web_search: 1 });
});

const USER_KEY = '0123456789abcdef-test-key';

test('user hash vector matches Python', async () => {
  const { userHash } = (await import('../dist/internal.mjs')).user;
  assert.equal(userHash(USER_KEY, 'whatsapp:+919900000000'), 'u_ec6032d4cda5bce96e1c6f83f19afb5e');
});

test('user scope, turn and reply', async () => {
  await sb.scenario('echo');
  await sb.init({ userHashKey: USER_KEY, workflows: [{ name: 'support', tools: ['send_reply', 'close_ticket'], terminal: 'close_ticket', reply: ['send_reply'] }] });
  await aelio.withCase('ticket-9', () => aelio.withUser('whatsapp:+919900000000', () => aelio.withStep('turn', 'user_message', async () => {
    await chat();
    aelio.withStep('reply', 'whatsapp_send', () => {});
    aelio.withStep('tool', 'send_reply', () => {});
    aelio.withStep('tool', 'close_ticket', () => {});
  })));
  await sb.flush();
  await sb.c.assertClean();
  const spans = await sb.c.spans();
  assert.deepEqual([...new Set(spans.map((s) => s.attributes['aelio.user.hash']))], ['u_ec6032d4cda5bce96e1c6f83f19afb5e']);
  assert.equal(JSON.stringify(spans).includes('919900000000'), false);
  const kinds = byKind(spans);
  const [turn] = kinds.turn;
  const [reply] = kinds.reply;
  assert.equal(reply.attributes['aelio.step.parent'], turn.span_id);
  assert.equal(reply.trace_id, turn.trace_id);
  const roles = Object.fromEntries(kinds.tool.map((t) => [t.attributes['aelio.tool.name'], t.attributes['aelio.workflow.role']]));
  assert.deepEqual(roles, { send_reply: 'reply', close_ticket: 'terminal' });
  assert.deepEqual(JSON.parse(spans[0].resource['aelio.workflows']).workflows, [{ name: 'support', reply: ['send_reply'], terminal: 'close_ticket', tools: ['send_reply', 'close_ticket'] }]);
});

test('withUser requires a hash key', async () => {
  assert.throws(() => aelio.withUser('u1', () => {}), (e) => e instanceof aelio.ConfigError && /userHashKey/.test(e.message));
  await sb.init();
  assert.throws(() => aelio.withUser('u1', () => {}), (e) => e instanceof aelio.ConfigError && /userHashKey/.test(e.message));
  await aelio.shutdown({ timeoutMs: 2000 });
  await assert.rejects(async () => sb.init({ userHashKey: 'short' }), (e) => e instanceof aelio.ConfigError && /at least 16/.test(e.message));
});
