// Deterministic Node dummy agent driving real provider clients against the sandbox mock.
//
// Environment (validated before init): AELIO_ENDPOINT, MOCK_BASE_URL, MOCK_AUTHORITY, AGENT_API, AGENT_SCENARIO.
// Optional: AGENT_STREAM=1, AGENT_PROVIDER_MAX_RETRIES, AGENT_CAPTURE_CONTENT=false, AGENT_EXPECT_EXPORT_FAILURE=1,
// AGENT_HISTORY_OUT/AGENT_HISTORY_IN, AGENT_FETCH_MODE=global|explicit.
// Prints one JSON line: answer, stats, flush and shutdown results.
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import * as aelio from '@aelio/sdk';
import Anthropic from '@anthropic-ai/sdk';
import OpenAI from 'openai';

type Weather = { city: string; condition: string; temp_c: number };
// Keys ordered to match Python's sort_keys JSON text, so tool-result content hashes agree across languages.
export const WEATHER: Record<string, Weather> = {
  Chennai: { city: 'Chennai', condition: 'sunny', temp_c: 31 },
  Pune: { city: 'Pune', condition: 'cloudy', temp_c: 26 },
};
export const FINAL = 'Chennai: 31 C, sunny. Pune: 26 C, cloudy.';
export const SYSTEM = 'You are a sandbox weather agent.';
export const QUESTION = 'What is the weather in Chennai and Pune?';
const PII_QUESTION = 'What is the weather in Chennai and Pune? I am alice@example.com, call +14155552671, card 4111 1111 1111 1111.';
const ECHO_SCENARIOS = new Set(['echo', 'retry-429', 'http-400']);
const PARAMS = {
  type: 'object',
  properties: { city: { type: 'string', enum: Object.keys(WEATHER) } },
  required: ['city'],
  additionalProperties: false,
} as const;
export const CHAT_TOOL: OpenAI.Chat.Completions.ChatCompletionTool = {
  type: 'function',
  function: { name: 'get_weather', description: 'Return deterministic sandbox weather', parameters: PARAMS as unknown as Record<string, unknown> },
};
export const RESP_TOOL: OpenAI.Responses.FunctionTool = {
  type: 'function',
  name: 'get_weather',
  description: 'Return deterministic sandbox weather',
  parameters: PARAMS as unknown as Record<string, unknown>,
  strict: null,
};
export const ANTH_TOOL: Anthropic.Tool = {
  name: 'get_weather',
  description: 'Return deterministic sandbox weather',
  input_schema: PARAMS as unknown as Anthropic.Tool.InputSchema,
};

/** Allowlisted constant lookup; never executes model-selected code. */
export function runTool(name: string, args: string | Record<string, unknown>): string {
  if (name !== 'get_weather') throw new Error(`unknown tool ${JSON.stringify(name)}`);
  const parsed = (typeof args === 'string' ? JSON.parse(args) : args) as Record<string, unknown>;
  const keys = Object.keys(parsed);
  if (keys.length !== 1 || keys[0] !== 'city' || typeof parsed.city !== 'string' || !Object.hasOwn(WEATHER, parsed.city)) throw new Error('unsupported tool arguments');
  return JSON.stringify(WEATHER[parsed.city]);
}

export interface Env {
  endpoint: string;
  baseUrl: string;
  authority: string;
  api: 'chat' | 'responses' | 'anthropic';
  scenario: string;
  stream: boolean;
  retries: number;
  capture: boolean;
  expectExportFailure: boolean;
  historyOut: string | null;
  historyIn: string | null;
  fetchMode: 'global' | 'explicit';
}

export function envFrom(e: NodeJS.ProcessEnv): Env {
  const missing = ['AELIO_ENDPOINT', 'MOCK_BASE_URL', 'MOCK_AUTHORITY', 'AGENT_API', 'AGENT_SCENARIO'].filter((k) => !e[k]);
  if (missing.length) throw new Error(`missing environment: ${missing.join(', ')}`);
  const api = e.AGENT_API!;
  if (api !== 'chat' && api !== 'responses' && api !== 'anthropic') throw new Error(`unsupported AGENT_API ${api}`);
  return {
    endpoint: e.AELIO_ENDPOINT!,
    baseUrl: e.MOCK_BASE_URL!,
    authority: e.MOCK_AUTHORITY!,
    api,
    scenario: e.AGENT_SCENARIO!,
    stream: e.AGENT_STREAM === '1',
    retries: Number(e.AGENT_PROVIDER_MAX_RETRIES ?? '0'),
    capture: (e.AGENT_CAPTURE_CONTENT ?? 'true') !== 'false',
    expectExportFailure: e.AGENT_EXPECT_EXPORT_FAILURE === '1',
    historyOut: e.AGENT_HISTORY_OUT || null,
    historyIn: e.AGENT_HISTORY_IN || null,
    fetchMode: e.AGENT_FETCH_MODE === 'explicit' ? 'explicit' : 'global',
  };
}

const question = (env: Pick<Env, 'scenario'>): string => (env.scenario === 'pii' ? PII_QUESTION : QUESTION);

// -- Chat Completions ----------------------------------------------------------

type ChatMsg = OpenAI.Chat.Completions.ChatCompletionMessageParam;
type ChatToolCall = { id: string; type: 'function'; function: { name: string; arguments: string } };

async function chatCall(env: Pick<Env, 'stream'>, client: OpenAI, messages: ChatMsg[], tools: boolean): Promise<{ content: string | null; toolCalls: ChatToolCall[] }> {
  const base = { model: 'mock-weather', messages, ...(tools ? { tools: [CHAT_TOOL] } : {}) };
  if (!env.stream) {
    const m = (await client.chat.completions.create(base)).choices[0]!.message;
    return { content: m.content, toolCalls: (m.tool_calls ?? []).map((tc) => tc as ChatToolCall) };
  }
  const stream = await client.chat.completions.create({ ...base, stream: true, stream_options: { include_usage: true } });
  let content = '';
  const calls = new Map<number, { id: string | null; name: string; arguments: string }>();
  for await (const chunk of stream) {
    for (const ch of chunk.choices) {
      const d = ch.delta;
      if (d.content) content += d.content;
      for (const tc of d.tool_calls ?? []) {
        const c = calls.get(tc.index) ?? { id: null, name: '', arguments: '' };
        c.id = tc.id ?? c.id;
        if (tc.function?.name) c.name += tc.function.name;
        if (tc.function?.arguments) c.arguments += tc.function.arguments;
        calls.set(tc.index, c);
      }
    }
  }
  const toolCalls = [...calls.entries()].sort(([a], [b]) => a - b).map(([, c]) => ({ id: c.id!, type: 'function' as const, function: { name: c.name, arguments: c.arguments } }));
  return { content: content || null, toolCalls };
}

export async function chatFlow(env: Pick<Env, 'stream' | 'scenario' | 'historyOut'>, client: OpenAI): Promise<string> {
  if (ECHO_SCENARIOS.has(env.scenario)) {
    return (await chatCall(env, client, [{ role: 'system', content: SYSTEM }, { role: 'user', content: 'Hello sandbox' }], false)).content!;
  }
  const messages: ChatMsg[] = [{ role: 'system', content: SYSTEM }, { role: 'user', content: question(env) }];
  const first = await chatCall(env, client, messages, true);
  assert.equal(first.toolCalls.length, 2);
  if (env.scenario === 'unanswered-tool') return 'tool requested; agent stopped';
  const assistant: Record<string, unknown> = { role: 'assistant', tool_calls: first.toolCalls };
  if (first.content !== null) assistant.content = first.content;
  messages.push(assistant as unknown as ChatMsg);
  for (const tc of first.toolCalls) {
    assert.equal(tc.function.name, 'get_weather');
    messages.push({ role: 'tool', tool_call_id: tc.id, content: runTool(tc.function.name, tc.function.arguments) });
  }
  if (env.historyOut) {
    writeFileSync(env.historyOut, JSON.stringify(messages));
    return 'history exported';
  }
  return (await chatCall(env, client, messages, true)).content!;
}

export async function chatContinue(historyIn: string, client: OpenAI): Promise<string> {
  const messages = JSON.parse(readFileSync(historyIn, 'utf8')) as ChatMsg[];
  return (await client.chat.completions.create({ model: 'mock-weather', messages, tools: [CHAT_TOOL] })).choices[0]!.message.content!;
}

// -- Responses ------------------------------------------------------------------

type RespOut = { output: Array<Record<string, unknown>> };

function outputText(r: RespOut): string {
  return r.output
    .filter((o) => o.type === 'message')
    .flatMap((o) => (o.content as Array<Record<string, unknown>>) ?? [])
    .filter((c) => c.type === 'output_text')
    .map((c) => c.text as string)
    .join('');
}

function stripNulls(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(stripNulls);
  if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v).filter(([, x]) => x !== null && x !== undefined).map(([k, x]) => [k, stripNulls(x)]));
  return v;
}

export async function responsesFlow(env: Pick<Env, 'stream' | 'scenario'>, client: OpenAI): Promise<string> {
  const call = async (input: unknown[], tools: boolean): Promise<RespOut> => {
    const args = { model: 'mock-weather', instructions: SYSTEM, input: input as OpenAI.Responses.ResponseInput, ...(tools ? { tools: [RESP_TOOL] } : {}) };
    if (!env.stream) return (await client.responses.create(args)) as unknown as RespOut;
    let final: RespOut | null = null;
    for await (const ev of await client.responses.create({ ...args, stream: true })) if (ev.type === 'response.completed') final = ev.response as unknown as RespOut;
    return final!;
  };
  if (ECHO_SCENARIOS.has(env.scenario)) return outputText(await call([{ role: 'user', content: 'Hello sandbox' }], false));
  const items: unknown[] = [{ role: 'user', content: question(env) }];
  const first = await call(items, true);
  const calls = first.output.filter((o) => o.type === 'function_call');
  assert.equal(calls.length, 2);
  if (env.scenario === 'unanswered-tool') return 'tool requested; agent stopped';
  items.push(...first.output.map(stripNulls));
  for (const c of calls) items.push({ type: 'function_call_output', call_id: c.call_id, output: runTool(c.name as string, c.arguments as string) });
  return outputText(await call(items, true));
}

// -- Anthropic --------------------------------------------------------------------

export async function anthropicFlow(env: Pick<Env, 'stream' | 'scenario'>, client: Anthropic): Promise<string> {
  const call = async (messages: Anthropic.MessageParam[], tools: boolean): Promise<Anthropic.Message> => {
    const args = { model: 'mock-weather', max_tokens: 256, system: SYSTEM, messages, ...(tools ? { tools: [ANTH_TOOL] } : {}) };
    if (env.stream) return client.messages.stream(args).finalMessage();
    return client.messages.create(args);
  };
  if (ECHO_SCENARIOS.has(env.scenario)) {
    const r = await call([{ role: 'user', content: 'Hello sandbox' }], false);
    return (r.content[0] as Anthropic.TextBlock).text;
  }
  const messages: Anthropic.MessageParam[] = [{ role: 'user', content: question(env) }];
  const first = await call(messages, true);
  const uses = first.content.filter((b): b is Anthropic.ToolUseBlock => b.type === 'tool_use');
  assert.equal(uses.length, 2);
  if (env.scenario === 'unanswered-tool') return 'tool requested; agent stopped';
  messages.push({ role: 'assistant', content: first.content.map((b) => stripNulls(b)) as Anthropic.ContentBlockParam[] });
  messages.push({ role: 'user', content: uses.map((b) => ({ type: 'tool_result' as const, tool_use_id: b.id, content: runTool(b.name, b.input as Record<string, unknown>) })) });
  const final = await call(messages, true);
  return final.content
    .filter((b): b is Anthropic.TextBlock => b.type === 'text')
    .map((b) => b.text)
    .join('');
}

// -- entry point ----------------------------------------------------------------------

export function clients(env: Pick<Env, 'baseUrl' | 'retries' | 'fetchMode'>): { openai: () => OpenAI; anthropic: () => Anthropic } {
  const fetchOpt = env.fetchMode === 'explicit' ? { fetch: aelio.instrumentFetch(globalThis.fetch) } : {};
  return {
    openai: () => new OpenAI({ apiKey: 'sandbox-provider-key', baseURL: env.baseUrl, maxRetries: env.retries, ...fetchOpt }),
    anthropic: () => new Anthropic({ apiKey: 'sandbox-provider-key', baseURL: env.baseUrl.replace(/\/v1$/, ''), maxRetries: env.retries, ...fetchOpt }),
  };
}

export async function run(env: Env): Promise<string> {
  const c = clients(env);
  if (env.api === 'anthropic') return anthropicFlow(env, c.anthropic());
  if (env.historyIn) return chatContinue(env.historyIn, c.openai());
  return env.api === 'chat' ? chatFlow(env, c.openai()) : responsesFlow(env, c.openai());
}

export async function main(): Promise<number> {
  const env = envFrom(process.env);
  aelio.init({
    apiKey: 'sandbox-aelio-key',
    endpoint: env.endpoint,
    serviceName: 'sandbox-node',
    environment: 'sandbox',
    captureContent: env.capture,
    compatibleHosts: [env.authority],
    exportTimeoutMs: env.expectExportFailure ? 1000 : 5000,
    maxExportAttempts: env.expectExportFailure ? 2 : 3,
  });
  const result: Record<string, unknown> = { language: 'node', api: env.api, scenario: env.scenario };
  let exitCode = 0;
  try {
    try {
      result.answer = await run(env);
    } catch (e) {
      result.host_exception = (e as Error)?.constructor?.name ?? 'Error';
    }
    const flushed = await aelio.flush({ timeoutMs: 10000 });
    result.flush = flushed;
    result.stats = aelio.stats();
    if (!env.expectExportFailure && !flushed.completed) exitCode = 1;
  } finally {
    result.shutdown = await aelio.shutdown({ timeoutMs: 5000 });
  }
  process.stdout.write(JSON.stringify(result) + '\n');
  return exitCode;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().then(
    (code) => (process.exitCode = code),
    (e) => {
      process.stderr.write(`agent setup failure: ${(e as Error).message}\n`);
      process.exitCode = 2;
    },
  );
}
