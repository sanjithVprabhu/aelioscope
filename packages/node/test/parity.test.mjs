// Cross-language golden parity: the Node SDK must produce byte-identical normalized content to the Python SDK.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { canonical as C, providers as P, redact as R } from '../dist/internal.mjs';
import { pythonGolden } from './helpers.mjs';

const enc = (s) => new TextEncoder().encode(s);
const content = (c) => ({ kind: c.kind, body: c.body, hash: c.hash, redacted: c.redacted, role: c.role, match: c.match });

const REDACT = [
  'mail alice@example.com and BOB.SMITH+tag@Sub.Example.co.uk now',
  'card 4111 1111 1111 1111 vs 4111-1111-1111-1112 (bad luhn) vs 4111111111111111',
  'phone +14155552671 or (415) 555-2671 or 415.555.2671 and id 1234567890123',
  'keys sk-proj-abcdefghijklmnopqrstuv sk-ant-api03-abcdefghijklmnopqrstuvwx AKIAABCDEFGHIJKLMNOP',
  'ghp_abcdefghijklmnopqrstuvwxyz0123456789 xoxb-123456789012-abcdefghij',
  'Authorization: Bearer abc.def.ghi and bearer    token123456789',
  'jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U',
  'password=hunter2; passwd: s3cr3t pwd=abc api_key="zzz" secret: \'x y\'',
  'ssn 123-45-6789 and 000-12-3456 ip 192.168.1.10 2001:db8::1',
  'unicode digits ４１１１ １１１１ １１１１ １１１１ and arabic ٤١١١١١١١١١١١١١١١',
  'tabs\tand\u00a0nbsp\u2003spaces alice@example.com\u3000x',
  'emoji ☀️🌧 café naïve 東京 alice@例え.jp',
  'IBAN GB82WEST12345698765432 and DE89370400440532013000',
  '',
  'nothing sensitive here at all, 42 apples and 3.14 pies',
  '-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----',
  'multi\nline\r\nmail\ra@b.co',
];

const chat = (o) => JSON.stringify({ model: 'mock-weather', ...o });
const REQUESTS = [
  { api: P.CHAT, body: chat({ messages: [{ role: 'system', content: 'S' }, { role: 'user', content: 'hi alice@example.com' }], temperature: 0.7, top_p: 1, max_tokens: 64, n: 2, stream: true, tool_choice: 'auto' }) },
  { api: P.CHAT, body: chat({ messages: [{ role: 'user', content: [{ type: 'text', text: 'look' }, { type: 'image_url', image_url: { url: 'data:image/png;base64,iVBORw0KGgo=' } }, { type: 'input_audio', input_audio: { data: 'AAAA', format: 'wav' } }] }] }) },
  { api: P.CHAT, body: chat({ messages: [{ role: 'assistant', content: null, tool_calls: [{ id: 'c1', type: 'function', function: { name: 'f', arguments: '{"b":1.0,"a":[1e21,-0,0.1]}' } }] }, { role: 'tool', tool_call_id: 'c1', content: '{"ok":true}' }] }) },
  { api: P.CHAT, body: chat({ messages: [{ role: 'developer', content: 'dev' }, { role: 'user', content: 'x', name: 'n' }], tools: [{ type: 'function', function: { name: 'g', description: 'mail ops@example.com', parameters: { type: 'object', properties: { password: { type: 'string' } } } } }], tool_choice: { type: 'function', function: { name: 'g' } } }) },
  { api: P.CHAT, body: '{"model":"m","messages":[{"role":"user","content":"dup"},{"role":"user","content":"a"}],"model":"m2","temperature":NaN}' },
  { api: P.CHAT, body: '{"model":"m","messages":[{"role":"user","content":"big"}],"max_tokens":123456789012345678901}' },
  { api: P.CHAT, body: '{"model":"m","messages":[{"role":"assistant","tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":"{\\"n\\":123456789012345678901,\\"a\\":1,\\"a\\":2}"}}]}]}' },
  { api: P.CHAT, body: 'not json' },
  { api: P.CHAT, body: '{"model":"m","messages":"oops"}' },
  { api: P.CHAT, body: '{"model":"m","messages":{}}' },
  { api: P.CHAT, body: '{"model":"m","messages":false,"n":-1,"max_completion_tokens":5,"max_tokens":9}' },
  { api: P.MESSAGES, body: '{"model":"m","messages":"x","max_tokens":1}' },
  { api: P.CHAT, body: '{"model":7,"messages":[{"role":"user","content":""}],"temperature":"0.5","stream":1,"tool_choice":"required"}' },
  { api: P.CHAT, body: '{"model":7.0,"messages":[{"role":"user","content":"f"}],"max_tokens":5.0,"n":1.0,"temperature":1e0}' },
  { api: P.CHAT, body: '{"model":1e16,"messages":[{"role":"user","content":"f"}],"top_p":0.00001}' },
  { api: P.CHAT, body: '{"model":0.00001,"messages":[{"role":"assistant","tool_calls":[{"id":"c","type":"function","function":{"name":"f","arguments":"{\\"t\\":31.0,\\"u\\":1e-7,\\"v\\":-0.0}"}}]}]}' },
  { api: P.CHAT, body: '{"model":-2.5e-5,"messages":[{"role":"user","content":[{"type":"text","text":"x"},{"type":"text","text":5.0}]}]}' },
  { api: P.RESPONSES, body: '{"model":null,"input":[{"role":"user","content":"x"}],"instructions":"","previous_response_id":5}' },
  { api: P.RESPONSES, body: JSON.stringify({ model: 'mock-weather', instructions: 'be nice', input: 'hello bob@example.com', previous_response_id: 'resp_1', max_output_tokens: 10, tools: [{ type: 'web_search' }, { type: 'function', name: 'f', parameters: {} }] }) },
  { api: P.RESPONSES, body: JSON.stringify({ model: 'm', input: [{ role: 'user', content: [{ type: 'input_text', text: 'a' }, { type: 'input_image', image_url: 'https://x/y.png' }] }, { type: 'function_call', call_id: 'c1', name: 'f', arguments: '{}' }, { type: 'function_call_output', call_id: 'c1', output: 'r' }, { type: 'reasoning', id: 'rs', summary: [{ type: 'summary_text', text: 'think' }] }, { type: 'message', role: 'assistant', content: [{ type: 'output_text', text: 'prev' }] }] }) },
  { api: P.MESSAGES, body: JSON.stringify({ model: 'm', max_tokens: 5, system: [{ type: 'text', text: 'sys' }], messages: [{ role: 'user', content: 'u' }, { role: 'assistant', content: [{ type: 'thinking', thinking: 't', signature: 'sig' }, { type: 'redacted_thinking', data: 'zz' }, { type: 'tool_use', id: 't1', name: 'f', input: { x: 1 } }] }, { role: 'user', content: [{ type: 'tool_result', tool_use_id: 't1', content: [{ type: 'text', text: 'res' }], is_error: true }, { type: 'image', source: { type: 'base64', media_type: 'image/png', data: 'iVBO' } }] }], tools: [{ name: 'f', input_schema: { type: 'object' } }, { type: 'web_search_20250305', name: 'web_search' }], stream: true, temperature: 1 }) },
];

const RESPONSES = [
  { api: P.CHAT, obj: { id: 'x', model: 'mr', choices: [{ index: 0, message: { role: 'assistant', content: 'hi alice@example.com', tool_calls: [{ id: 'c', type: 'function', function: { name: 'f', arguments: '{"z":1,"a":2}' } }] }, finish_reason: 'tool_calls' }, { index: 1, message: { role: 'assistant', content: 'alt' }, finish_reason: 'length' }], usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15, prompt_tokens_details: { cached_tokens: 2 }, completion_tokens_details: { reasoning_tokens: 1 } } } },
  { api: P.CHAT, obj: { id: 'x', choices: [{ index: 0, message: { role: 'assistant', content: null, refusal: 'no' }, finish_reason: 'content_filter' }] } },
  { api: P.RESPONSES, obj: { id: 'resp_2', model: 'mr', status: 'completed', output: [{ type: 'reasoning', id: 'r', summary: [] }, { type: 'message', role: 'assistant', content: [{ type: 'output_text', text: 'out' }] }, { type: 'function_call', call_id: 'c9', name: 'f', arguments: '{}' }], usage: { input_tokens: 3, output_tokens: 4, input_tokens_details: { cached_tokens: 1 }, output_tokens_details: { reasoning_tokens: 2 } } } },
  { api: P.RESPONSES, obj: { id: 'resp_3', status: 'incomplete', incomplete_details: { reason: 'max_output_tokens' }, output: [] } },
  { api: P.MESSAGES, obj: { id: 'msg', model: 'mr', role: 'assistant', content: [{ type: 'thinking', thinking: 'hm', signature: 's' }, { type: 'text', text: 'ok' }, { type: 'tool_use', id: 'tu', name: 'f', input: { city: 'Pune' } }], stop_reason: 'tool_use', usage: { input_tokens: 7, output_tokens: 3, cache_read_input_tokens: 2, cache_creation_input_tokens: 1, server_tool_use: { web_search_requests: 1 } } } },
  { api: P.MESSAGES, obj: { id: 'msg', content: [], stop_reason: 'pause_turn' } },
  { api: P.CHAT, obj: { id: 'x', choices: [{ index: 0, message: { role: 'assistant', content: 'a' }, finish_reason: 'stop' }], usage: { prompt_tokens: 1e300, completion_tokens: -1, prompt_tokens_details: { cached_tokens: 5 } } } },
  { api: P.CHAT, obj: { id: 'x', choices: [{ index: 0, message: { role: 'assistant', content: 'a' }, finish_reason: 'weird_reason' }], usage: { prompt_tokens: 3, completion_tokens: 2, extra: { email: 'a@b.co' } } } },
];

const CANON = ['{"a":1.0}', '[1e21,1e-7,-0,0.000001]', '{"\\u00e9":1,"e\\u0301":2}', '"\\ud800"', '[9007199254740993]', '{"a":1,"a":2}', '[NaN]', '{"z":{"y":[true,false,null]}}', '[123456789012345678901234567890]', '"\\u2028\\u2029"'];

RESPONSES.push({ api: P.CHAT, text: '{"id":"x","choices":[{"index":0.0,"message":{"role":"assistant","content":"a"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5.0,"completion_tokens":2}}' });

// Seeded fuzz corpus for the lenient parser: numbers at every precision/edge, duplicate keys, escapes, NaN.
const ATOMS = ['0', '-0', '1', '-1', '1.5', '-0.5', '1.0', '2.50', '1e3', '1E-2', '-0.0', '0.1', '9007199254740991', '9007199254740993', '-9007199254740993',
  '123456789012345', '1234567890123456', '100000000000000.001', '0.30000000000000004', '1.00000000000000001', '5e-324', '1e400', '-1e400', '1e21', '123456789012345678901234567890',
  'NaN', 'Infinity', '-Infinity', '"a"', '"\\u00e9"', '"\\ud800"', '"x\\"y"', '"-0 1e5 3.0"', '"9007199254740993"', 'true', 'false', 'null', '[]', '{}', '"__proto__"'];
function* fuzz(seed, n) {
  let s = seed;
  const rnd = () => ((s = (s * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff);
  const gen = (d) => {
    if (d > 3 || rnd() < 0.4) return ATOMS[Math.floor(rnd() * ATOMS.length)];
    const k = Math.floor(rnd() * 4);
    if (rnd() < 0.5) return `[${Array.from({ length: k }, () => gen(d + 1)).join(rnd() < 0.5 ? ',' : ' , ')}]`;
    return `{${Array.from({ length: k }, (_, i) => `"${['k0', 'k1', '__proto__', '1', '0'][(i + Math.floor(rnd() * 5)) % 5]}":${gen(d + 1)}`).join(',')}}`;
  };
  for (let i = 0; i < n; i++) yield gen(0);
  yield '{"a":1,} ';
  yield '[1,]';
  yield ' {"a" : [1 , 2.0 ]} ';
}
const LOADS = [...fuzz(20261005, 3000)];
const golden = pythonGolden({ redact: REDACT, requests: REQUESTS, responses: RESPONSES.map((r) => ({ api: r.api, obj: r.text ? JSON.parse(r.text) : r.obj, text: r.text })), canonical: CANON, loads: LOADS });
const norm = () => new P.Normalizer(R.makeRedactor('default', null));

test('AC-PRI-01 redaction parity with Python default-v1 on tricky inputs', () => {
  REDACT.forEach((s, i) => assert.equal(R.defaultRedact(s), golden.redact[i], JSON.stringify(s)));
});

test('AC-CON-02 canonicalization parity (incl. errors) with Python', () => {
  CANON.forEach((s, i) => {
    let out;
    try {
      out = C.canonicalize(C.strictLoads(s));
    } catch {
      out = null;
    }
    assert.equal(out, golden.canonical[i], s);
  });
});

function typed(v) {
  if (v === null || typeof v === 'boolean' || typeof v === 'string') return v;
  if (v instanceof C.UnsafeInteger) return { int: v.text.replace(/^(-?)0*(?=\d)/, '$1') };
  if (v instanceof C.PyFloat) return { float: P.pyFloatRepr(v.v) };
  if (typeof v === 'number') return Number.isInteger(v) && !Object.is(v, -0) ? { int: String(v) } : { float: P.pyFloatRepr(v) };
  if (Array.isArray(v)) return v.map(typed);
  return { obj: Object.entries(v).map(([k, x]) => [k, typed(x)]).sort(byKey) };
}
// JS objects enumerate integer-like keys first; Python dicts keep insertion order. Exported content is RFC 8785
// (sorted keys), so only the key set and last-wins values are compared.
const byKey = (a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
const sortObjs = (v) => (Array.isArray(v) ? v.map(sortObjs) : v && typeof v === 'object' ? (v.obj ? { obj: v.obj.map(([k, x]) => [k, sortObjs(x)]).sort(byKey) } : Object.fromEntries(Object.entries(v).map(([k, x]) => [k, sortObjs(x)]))) : v);

test('AC-CON-05 lenient JSON parse parity with Python json.loads (3000 seeded fuzz texts)', () => {
  let fast = 0;
  LOADS.forEach((t, i) => {
    let got;
    try {
      got = { ok: typed(C.pyLoads(t)) };
    } catch {
      got = { error: true };
    }
    if (!/[0-9][0-9.]{15,}|[0-9][eE]|\.[0-9]*0(?![0-9])|-0(?![.0-9])|NaN|Infinity/.test(t)) fast++;
    assert.deepEqual(got, sortObjs(golden.loads[i]), `#${i}: ${t}`);
  });
  assert.ok(fast > 300, `native fast path exercised (${fast} texts)`);
});

test('AC-CON-05 request normalization parity with Python', () => {
  REQUESTS.forEach((r, i) => {
    const pr = P.parseRequest(r.api, enc(r.body), norm());
    const g = golden.requests[i];
    const got = {
      ok: pr.ok, reason: pr.reason, model: pr.model, stream: pr.stream, n: pr.n, temperature: pr.temperature, top_p: pr.topP, max_tokens: pr.maxTokens,
      tool_choice: pr.toolChoice, previous_response_id: pr.previousResponseId, inputs: pr.inputs.map(content), tool_defs: pr.toolDefs ? content(pr.toolDefs) : null,
    };
    assert.deepEqual(got, g, `request #${i}: ${r.body.slice(0, 80)}`);
  });
});

test('AC-CON-05 response normalization parity with Python', () => {
  RESPONSES.forEach((r, i) => {
    const pr = P.parseResponseObj(r.api, C.pyLoads(enc(r.text ?? JSON.stringify(r.obj))), norm());
    const g = golden.responses[i];
    const got = {
      outputs: pr.outputs.map(content), alternatives: pr.alternatives.map(content), tool_calls: pr.toolCalls, tool_call_count: pr.toolCallCount,
      finish_reason: pr.finishReason, finish_raw: pr.finishRaw, usage: pr.usage, usage_raw: pr.usageRaw, partial: pr.partial, reason: pr.reason,
      response_id: pr.responseId, response_model: pr.responseModel, status: pr.status,
    };
    assert.deepEqual(got, g, `response #${i}`);
  });
});
