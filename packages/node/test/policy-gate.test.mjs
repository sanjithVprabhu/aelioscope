// Policy gate: shared YAML/rule fixtures (must match Python exactly), enforcement in withStep, allowlisted values.
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, utimesSync, statSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import * as aelio from '@aelio/sdk';
import { policy as P } from '../dist/internal.mjs';
import { useSandbox } from './sandbox.mjs';

const sb = useSandbox();
const FIX = new URL('../../../contracts/fixtures/policy/', import.meta.url);
const YAML = JSON.parse(readFileSync(new URL('yaml.json', FIX), 'utf8'));
const RULES = JSON.parse(readFileSync(new URL('rules.json', FIX), 'utf8'));

for (const c of YAML.ok) test(`yaml parses ${c.name}`, () => assert.deepEqual(P.parseYaml(c.yaml), c.value));
for (const c of YAML.errors) test(`yaml rejects ${c.name}`, () => assert.throws(() => P.parseYaml(c.yaml), (e) => e instanceof P.PolicyError && e.message === c.error));
for (const c of RULES.errors) test(`policy rejects ${c.name}`, () => assert.throws(() => P.loadPolicyText(c.yaml), (e) => e instanceof P.PolicyError && e.message === c.error));

test('policy version and statements match Python', () => {
  const p = P.loadPolicyText(RULES.policy_yaml);
  assert.equal(p.version, RULES.policy_version);
  assert.deepEqual(Object.fromEntries(p.rules.map((r) => [r.id, P.statement(r)])), RULES.statements);
});

for (const c of RULES.gate) {
  test(`gate decision ${c.name}`, () => {
    const p = P.loadPolicyText(RULES.policy_yaml);
    assert.deepEqual(P.evaluate(p, { tool: c.tool, values: c.values, history: c.history, now_ms: c.now_ms, tokens: c.tokens }), c.expect);
  });
}

const POLICY = `version: 1
rules:
  - id: R-01
    type: precedence
    require: verify_eligibility
    before: issue_refund
    mode: block
  - id: R-02
    type: prohibition
    tool: issue_refund
    after: close_ticket
    mode: warn
  - id: R-03
    type: value
    tool: issue_refund
    field: amount
    op: "<="
    value: 500
    mode: block
  - id: C-01
    type: cost
    metric: tokens
    max: 10
`;

function writePolicy(text = POLICY) {
  const p = join(mkdtempSync(join(tmpdir(), 'aelio-policy-')), 'constraints.yaml');
  writeFileSync(p, text);
  return p;
}

const toolSpans = async () => (await sb.c.tools()).sort((x, y) => Number(BigInt(x.start_ns) - BigInt(y.start_ns)));

test('gate blocks, warns and allows', async () => {
  await sb.scenario('echo');
  await sb.init({ policy: writePolicy(), toolValues: { issue_refund: ['amount', 'currency'] } });
  await aelio.withCase('ticket-77', async () => {
    await sb.openai().chat.completions.create({ model: 'mock-weather', messages: [{ role: 'user', content: 'refund please' }] });
    await sb.flush(); // token counts reach the gate once the worker has processed the call
    let blocked;
    try {
      aelio.withStep('tool', 'issue_refund', () => assert.fail('a blocked tool must not run'), { values: { amount: 120, currency: 'USD', card: '4111 1111 1111 1111' } });
    } catch (e) {
      blocked = e;
    }
    assert.ok(blocked instanceof aelio.Blocked);
    assert.equal(blocked.ruleId, 'R-01');
    assert.deepEqual(blocked.payload, { error: 'blocked_by_policy', rule_id: 'R-01', message: 'Blocked by policy rule R-01: verify_eligibility must run before issue_refund' });
    await aelio.withStep('tool', 'verify_eligibility', async () => {});
    assert.throws(() => aelio.withStep('tool', 'issue_refund', () => {}, { values: { amount: 900 } }), (e) => e instanceof aelio.Blocked && e.ruleId === 'R-03');
    aelio.withStep('tool', 'issue_refund', (s) => { s.values({ amount: 200 }); assert.equal(s.warning, null); });
    aelio.withStep('tool', 'close_ticket', () => {});
    aelio.withStep('tool', 'issue_refund', (s) => assert.equal(s.warning, 'Policy rule R-02: issue_refund must never run after close_ticket'), { values: { amount: 50 } });
  });
  aelio.withStep('tool', 'issue_refund', () => {}, { values: { amount: 50 } }); // no case: case rules are not evaluated
  await sb.flush();
  await sb.c.assertClean();
  const spans = await toolSpans();
  const got = spans.map((s) => [s.attributes['aelio.tool.name'], s.attributes['aelio.gate.decision'], s.attributes['aelio.gate.rule_id'] ?? null,
    JSON.parse(s.attributes['aelio.gate.violations']), s.status, s.attributes['aelio.tool.values'] ?? null]);
  assert.deepEqual(got, [
    ['issue_refund', 'block', 'R-01', ['R-01', 'C-01'], 'ERROR', '{"amount":120,"currency":"USD"}'],
    ['verify_eligibility', 'allow', null, ['C-01'], 'UNSET', null],
    ['issue_refund', 'block', 'R-03', ['R-03', 'C-01'], 'ERROR', '{"amount":900}'],
    ['issue_refund', 'allow', null, ['C-01'], 'UNSET', '{"amount":200}'],
    ['close_ticket', 'allow', null, ['C-01'], 'UNSET', null],
    ['issue_refund', 'warn', 'R-02', ['R-02', 'C-01'], 'UNSET', '{"amount":50}'],
    ['issue_refund', 'allow', null, [], 'UNSET', '{"amount":50}'],
  ]);
  assert.equal(spans[0].attributes['error.type'], 'gate_blocked');
  assert.equal(spans.at(-1).attributes['aelio.gate.unscoped'], true);
  assert.equal('aelio.gate.unscoped' in spans[0].attributes, false);
  assert.deepEqual([...new Set(spans.map((s) => s.attributes['aelio.gate.policy_version']))], [P.loadPolicyText(POLICY).version]);
  assert.equal(spans[0].resource['aelio.sdk.gate'], true);
  assert.equal(JSON.stringify(spans).includes('4111'), false);
});

test('policy reloads when the file changes; an invalid edit keeps the last valid policy', async () => {
  {
    const path = writePolicy();
    await sb.init({ policy: path });
    aelio.getRuntime().gate.reloadEveryS = 0;
    const bump = (ms) => { const st = statSync(path); utimesSync(path, st.atime, new Date(st.mtimeMs + ms)); };
    await aelio.withCase('ticket-reload', async () => {
      assert.throws(() => aelio.withStep('tool', 'issue_refund', () => {}), aelio.Blocked);
      writeFileSync(path, POLICY.replace('    mode: block\n  - id: R-02', '    mode: observe\n  - id: R-02'));
      bump(1000);
      aelio.withStep('tool', 'issue_refund', () => {});
      writeFileSync(path, 'version: 1\nrules: [oops\n');
      bump(2000);
      aelio.withStep('tool', 'issue_refund', () => {});
    });
    await sb.flush();
    assert.deepEqual((await toolSpans()).map((s) => s.attributes['aelio.gate.decision']), ['block', 'allow', 'allow']);
    assert.ok(aelio.stats().internal_errors >= 1);
  }
});

test('invalid policy and toolValues fail init', async () => {
  await assert.rejects(async () => sb.init({ policy: writePolicy('version: 1\nrules:\n  - id: R-04\n    type: freshness\n    tool: a\n    source: b\n    max_age: 120\n') }), (e) => e instanceof aelio.ConfigError && /max_age needs a unit/.test(e.message));
  await assert.rejects(async () => sb.init({ policy: '/nope/missing.yaml' }), (e) => e instanceof aelio.ConfigError && /existing constraints.yaml/.test(e.message));
  await assert.rejects(async () => sb.init({ toolValues: { issue_refund: ['amount', 'bad-field'] } }), (e) => e instanceof aelio.ConfigError && /toolValues/.test(e.message));
});

for (const captureContent of [true, false]) {
  test(`model-called tool values from arguments (content capture ${captureContent ? 'on' : 'off'})`, async () => {
    await sb.init({ toolValues: { get_weather: ['city', 'units'] }, captureContent });
    await sb.flow('chat');
    await sb.flush();
    assert.deepEqual((await sb.c.tools()).map((t) => t.attributes['aelio.tool.values']).sort(), ['{"city":"Chennai"}', '{"city":"Pune"}']);
  });
}
