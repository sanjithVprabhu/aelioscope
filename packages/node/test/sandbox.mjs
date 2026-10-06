// Per-file sandbox fixture for integration tests: real provider clients -> mock, real SDK -> collector.
import assert from 'node:assert/strict';
import * as aelio from '@aelio/sdk';
import Anthropic from '@anthropic-ai/sdk';
import OpenAI from 'openai';
import { after, before, beforeEach, afterEach } from 'node:test';
import { AELIO_KEY, PROVIDER_KEY, startSandbox } from './helpers.mjs';

export * as agent from '../../../sandbox/agents/dist/node-agent.mjs';

export function useSandbox() {
  const sb = {
    async init(opts = {}) {
      return aelio.init({
        apiKey: AELIO_KEY,
        endpoint: sb.c.url,
        serviceName: 'node-test',
        environment: 'sandbox',
        compatibleHosts: [sb.m.authority],
        scheduleDelayMs: 20,
        exportTimeoutMs: 2000,
        ...opts,
      });
    },
    scenario: (name, options) => sb.m.scenario(name, options),
    openai: (o = {}) => new OpenAI({ apiKey: PROVIDER_KEY, baseURL: sb.m.baseUrl, maxRetries: 0, ...o }),
    anthropic: (o = {}) => new Anthropic({ apiKey: PROVIDER_KEY, baseURL: sb.m.root, maxRetries: 0, ...o }),
    async flush() {
      const r = await aelio.flush({ timeoutMs: 10000 });
      assert.equal(r.completed, true, JSON.stringify(r));
      return r;
    },
    env: (api, scenario = 'weather-two-cities', stream = false) => ({ api, scenario, stream, historyOut: null }),
    async flow(api, scenario = 'weather-two-cities', stream = false, clientOpts = {}) {
      const env = sb.env(api, scenario, stream);
      if (api === 'anthropic') return sb.agent.anthropicFlow(env, sb.anthropic(clientOpts));
      return api === 'chat' ? sb.agent.chatFlow(env, sb.openai(clientOpts)) : sb.agent.responsesFlow(env, sb.openai(clientOpts));
    },
  };
  before(async () => {
    const s = await startSandbox();
    sb.c = s.collector;
    sb.m = s.mock;
    sb.stop = s.stop;
    sb.agent = await import('../../../sandbox/agents/dist/node-agent.mjs');
  });
  after(async () => {
    await aelio.shutdown({ timeoutMs: 2000 });
    sb.stop();
  });
  beforeEach(async () => {
    await aelio.shutdown({ timeoutMs: 2000 });
    await sb.c.reset();
    await sb.c.faults();
    await sb.m.scenario('weather-two-cities');
  });
  afterEach(async () => {
    await aelio.shutdown({ timeoutMs: 5000 });
  });
  return sb;
}
