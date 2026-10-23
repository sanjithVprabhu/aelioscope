// Provider route detection and wire-format normalization (pure functions, no export).
// Mirrors packages/python/src/aelio/providers.py; Python truthiness/str() semantics are reproduced
// via small helpers so both SDKs produce byte-identical canonical content.
import { createHash } from 'node:crypto';
import { gunzipSync, inflateRawSync, inflateSync } from 'node:zlib';
import { CanonicalError, PyFloat, UnsafeInteger, canonicalize, contentHash, mediaRef, pyLoads, strictLoads, type Json } from './canonical.js';
import { Redactor } from './redact.js';
import { SSEParser, type SSEEvent } from './sse.js';

export const CHAT = 'openai.chat_completions';
export const RESPONSES = 'openai.responses';
export const MESSAGES = 'anthropic.messages';

const ROUTES: Record<string, string> = { '/chat/completions': CHAT, '/responses': RESPONSES, '/messages': MESSAGES };
const OFFICIAL: Record<string, [string, Set<string>]> = {
  'api.openai.com': ['openai', new Set([CHAT, RESPONSES])],
  'api.anthropic.com': ['anthropic', new Set([MESSAGES])],
};
const SAFE_TOKEN = /^[A-Za-z0-9_.:-]{1,64}$/;

export interface Route {
  provider: string;
  api: string;
  host: string;
  endpoint?: string;
}

export function detectRoute(method: string, scheme: string, host: string, port: number | null, path: string, compatibleHosts: Set<string>, pathPrefixes: string[]): Route | null {
  if (method.toUpperCase() !== 'POST') return null;
  host = host.toLowerCase();
  const defPort = scheme === 'https' ? 443 : 80;
  const isDefault = port === null || port === defPort;
  const authority = isDefault ? host : `${host}:${port}`;
  const official = isDefault && scheme === 'https' ? OFFICIAL[host] : undefined;
  const compatible = compatibleHosts.has(authority) || (isDefault && compatibleHosts.has(host));
  if (!official && !compatible) return null;
  for (const prefix of pathPrefixes) {
    const pre = prefix.replace(/\/+$/, '');
    if (!path.startsWith(pre + '/')) continue;
    const api = ROUTES[path.slice(pre.length)];
    if (!api) continue;
    const endpoint = `${scheme}://${authority}${path}`;
    if (official && official[1].has(api)) return { provider: official[0], api, host, endpoint };
    if (compatible) return { provider: api === MESSAGES ? 'anthropic_compatible' : 'openai_compatible', api, host, endpoint };
  }
  return null;
}

// ---------------------------------------------------------------------------
// Python-semantics helpers

type Obj = Record<string, Json>;

export function isObj(v: unknown): v is Obj {
  return v !== null && typeof v === 'object' && !Array.isArray(v) && !(v instanceof UnsafeInteger) && !(v instanceof PyFloat);
}

function truthy(v: unknown): boolean {
  if (v === null || v === undefined || v === false || v === 0 || v === '') return false;
  if (v instanceof PyFloat) return v.v !== 0;
  if (Array.isArray(v)) return v.length > 0;
  if (isObj(v)) return Object.keys(v).length > 0;
  return true;
}

function get(o: unknown, k: string): Json | undefined {
  return isObj(o) && Object.prototype.hasOwnProperty.call(o, k) ? o[k] : undefined;
}

function or<T>(v: Json | undefined, d: T): Json | T {
  return truthy(v) ? (v as Json) : d;
}

export function pyStr(v: unknown): string {
  if (typeof v === 'string') return v;
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (v instanceof UnsafeInteger) return v.text;
  if (v instanceof PyFloat) return pyFloatRepr(v.v);
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : pyFloatRepr(v);
  return JSON.stringify(v);
}

function pyTypeName(v: unknown): string {
  if (typeof v === 'string') return 'str';
  if (typeof v === 'boolean') return 'bool';
  if (v === null || v === undefined) return 'NoneType';
  if (v instanceof UnsafeInteger) return 'int';
  if (v instanceof PyFloat) return 'float';
  if (typeof v === 'number') return Number.isInteger(v) ? 'int' : 'float';
  if (Array.isArray(v)) return 'list';
  return 'dict';
}

/** Python float repr (shortest round-trip digits; scientific outside 1e-4 <= |x| < 1e16). */
export function pyFloatRepr(x: number): string {
  if (Number.isNaN(x)) return 'nan';
  if (!Number.isFinite(x)) return x > 0 ? 'inf' : '-inf';
  if (x === 0) return Object.is(x, -0) ? '-0.0' : '0.0';
  const [mant, e] = x.toExponential().split('e') as [string, string];
  const exp = Number(e);
  const sign = x < 0 ? '-' : '';
  const digits = mant.replace('-', '').replace('.', '');
  if (exp < -4 || exp >= 16) {
    const m = digits.length > 1 ? `${digits[0]}.${digits.slice(1)}` : digits;
    return `${sign}${m}e${exp < 0 ? '-' : '+'}${String(Math.abs(exp)).padStart(2, '0')}`;
  }
  if (exp >= 0) return `${sign}${digits.slice(0, exp + 1).padEnd(exp + 1, '0')}.${digits.slice(exp + 1) || '0'}`;
  return `${sign}0.${'0'.repeat(-exp - 1)}${digits}`;
}

/** Python dict-key equality: 1 == 1.0 == True. */
function pyKey(v: unknown): unknown {
  if (v instanceof PyFloat) return v.v;
  if (v === true) return 1;
  if (v === false) return 0;
  return v;
}

function list(v: unknown): Json[] {
  return Array.isArray(v) ? v : [];
}

// ---------------------------------------------------------------------------
// Canonical content

export interface Content {
  kind: string;
  body: string;
  hash: string;
  redacted: boolean;
  role: string | null;
  /** Private in-process correlation key; differs from `hash` only when redaction changed text. */
  match: string;
  /** [call id, is_error] for each tool_result part, computed once per canonical message. */
  toolResults: [string, boolean | null][];
}

export function contentBytes(c: Content): number {
  return Buffer.byteLength(c.body, 'utf8');
}

export class UnsupportedContent extends Error {}

type Part = Record<string, unknown>;
type Msg = { parts: Part[]; role: string };

function stableKey(v: unknown): string {
  return JSON.stringify(v, (_k, x) => {
    if (x instanceof UnsafeInteger) return { $big: x.text };
    if (x instanceof PyFloat) return { $float: x.v };
    if (typeof x === 'number' && !Number.isFinite(x)) return { $num: String(x) };
    if (isObj(x)) return Object.fromEntries(Object.keys(x).sort().map((k) => [k, x[k]]));
    return x;
  });
}

export class Builder {
  changed = false;
  originals: string[] = [];
  constructor(readonly r: Redactor) {}

  text(value: unknown): string {
    const s = pyStr(value);
    const [out, c] = this.r.text(s);
    if (c) {
      this.changed = true;
      this.originals.push(s);
    }
    return out;
  }

  jsonChanged(original: unknown): void {
    this.changed = true;
    this.originals.push(stableKey(original));
  }

  textPart(value: unknown): Part | null {
    if (value === null || value === undefined || value === '') return null;
    return { type: 'text', text: this.text(value) };
  }

  args(raw: unknown): string {
    if (typeof raw === 'string') {
      let parsed: Json;
      try {
        parsed = strictLoads(raw);
      } catch {
        return this.text(raw);
      }
      const [red, c] = this.r.jsonValue(parsed);
      let out: string;
      try {
        out = canonicalize(red);
      } catch {
        return this.text(raw);
      }
      if (c) this.jsonChanged(parsed);
      return out;
    }
    if (raw === null || raw === undefined) raw = {};
    const [red, c] = this.r.jsonValue(raw);
    let out: string;
    try {
      out = canonicalize(red);
    } catch (e) {
      throw new UnsupportedContent('tool input not canonicalizable');
    }
    if (c) this.jsonChanged(raw);
    return out;
  }

  media(ref: unknown): Part {
    return { type: 'image', ref: mediaRef(this.text(pyStr(or(ref as Json, '')))) };
  }

  other(rawType: unknown): Part {
    return { type: 'other', raw_type: pyStr(or(rawType as Json, 'unknown')) };
  }
}

function finalize(role: string, parts: Part[]): Msg {
  if (role === 'system' || role === 'developer') role = 'system';
  else if (role !== 'user' && role !== 'assistant' && role !== 'tool') role = 'user';
  if (parts.length && parts.every((p) => p.type === 'tool_result')) role = 'tool';
  return { parts, role };
}

export class Normalizer {
  private memoMap = new Map<string, Content>();
  private memoBytes = 0;
  constructor(readonly r: Redactor, readonly maxEntries = 100_000, readonly maxBytes = 32 << 20) {}

  content(kind: string, value: Record<string, unknown>, redacted: boolean, originals?: string[]): Content {
    const body = canonicalize(value);
    const h = contentHash(body);
    let match = h;
    if (originals && originals.length) {
      const digest = createHash('sha256').update(originals.join('\x00'), 'utf8').digest('hex');
      match = 'm_' + createHash('sha256').update(`${h}:${digest}`).digest('hex').slice(0, 32);
    }
    const toolResults: [string, boolean | null][] = [];
    for (const p of Array.isArray(value.parts) ? (value.parts as Record<string, unknown>[]) : []) {
      if (p && p.type === 'tool_result' && p.id) toolResults.push([p.id as string, typeof p.is_error === 'boolean' ? p.is_error : null]);
    }
    return { kind, body, hash: h, redacted, role: typeof value.role === 'string' ? value.role : null, match, toolResults };
  }

  memo(tag: string, raw: unknown, fn: (b: Builder, raw: any) => Record<string, unknown> | null): Content | null {
    let key: string | null;
    try {
      key = tag + '\x00' + stableKey(raw);
    } catch {
      key = null;
    }
    if (key !== null) {
      const hit = this.memoMap.get(key);
      if (hit) {
        this.memoMap.delete(key);
        this.memoMap.set(key, hit);
        return hit;
      }
    }
    const b = new Builder(this.r);
    let value: Record<string, unknown> | null;
    try {
      value = fn(b, raw);
    } catch (e) {
      if (e instanceof CanonicalError) throw new UnsupportedContent(e.message);
      throw e;
    }
    if (value === null) return null;
    let c: Content;
    try {
      c = this.content(tag !== 'tool_defs' ? 'message' : 'tool_defs', value, b.changed, b.originals);
    } catch (e) {
      if (e instanceof CanonicalError) throw new UnsupportedContent(e.message);
      throw e;
    }
    if (key !== null) {
      this.memoMap.set(key, c);
      this.memoBytes += key.length + c.body.length + 200;
      while (this.memoMap.size && (this.memoMap.size > this.maxEntries || this.memoBytes > this.maxBytes)) {
        const [k, old] = this.memoMap.entries().next().value as [string, Content];
        this.memoMap.delete(k);
        this.memoBytes -= k.length + old.body.length + 200;
      }
    }
    return c;
  }
}

// --- Chat Completions ------------------------------------------------------

function chatParts(b: Builder, content: unknown): Part[] {
  if (content === null || content === undefined) return [];
  if (typeof content === 'string') {
    const p = b.textPart(content);
    return p ? [p] : [];
  }
  const parts: Part[] = [];
  for (const item of list(content)) {
    if (!isObj(item)) continue;
    const t = get(item, 'type');
    if (t === 'text') {
      const p = b.textPart(get(item, 'text'));
      if (p) parts.push(p);
    } else if (t === 'refusal') {
      const p = b.textPart(get(item, 'refusal'));
      if (p) parts.push(p);
    } else if (t === 'image_url') {
      const img = get(item, 'image_url');
      parts.push(b.media(isObj(img) ? get(img, 'url') : img));
    } else {
      parts.push(b.other(t));
    }
  }
  return parts;
}

function chatMessage(b: Builder, raw: unknown): Msg {
  if (!isObj(raw)) return finalize('user', [b.other(pyTypeName(raw))]);
  const role = pyStr(or(get(raw, 'role'), 'user'));
  if (role === 'tool' || role === 'function') {
    const cid = role === 'tool' ? get(raw, 'tool_call_id') : get(raw, 'name');
    return finalize('tool', [{ content: chatParts(b, get(raw, 'content')), id: pyStr(or(cid, '')), type: 'tool_result' }]);
  }
  const parts = chatParts(b, get(raw, 'content'));
  if (truthy(get(raw, 'refusal'))) {
    const p = b.textPart(get(raw, 'refusal'));
    if (p) parts.push(p);
  }
  for (const tc of list(or(get(raw, 'tool_calls'), []))) {
    if (!isObj(tc)) continue;
    const ty = get(tc, 'type') ?? 'function';
    if (ty === 'function') {
      const fn = or(get(tc, 'function'), {});
      parts.push({ args: b.args(get(fn, 'arguments')), id: pyStr(or(get(tc, 'id'), '')), name: pyStr(or(get(fn, 'name'), '')), type: 'tool_call' });
    } else {
      parts.push(b.other(ty));
    }
  }
  return finalize(role, parts);
}

function toolDef(b: Builder, name: unknown, spec: Obj, paramsKey: string): Part {
  const d: Part = { name: pyStr(or(name as Json, '')) };
  const desc = get(spec, 'description');
  if (typeof desc === 'string') d.description = b.text(desc);
  const params = get(spec, paramsKey);
  if (isObj(params)) {
    const [red, c] = b.r.jsonValue(params, false);
    if (c) b.jsonChanged(params);
    d.parameters = red;
  }
  return d;
}

function chatTools(b: Builder, tools: unknown): Record<string, unknown> | null {
  const out: Part[] = [];
  for (const t of list(or(tools as Json, []))) {
    if (!isObj(t)) continue;
    const ty = get(t, 'type') ?? 'function';
    const fn = get(t, 'function');
    if (ty === 'function' && isObj(fn)) {
      out.push(toolDef(b, get(fn, 'name'), fn, 'parameters'));
    } else {
      const sub = get(t, pyStr(or(get(t, 'type'), '')));
      const name = isObj(sub) ? get(sub, 'name') : null;
      out.push({ builtin: true, name: pyStr(or(name ?? null, or(get(t, 'type'), 'unknown'))) });
    }
  }
  return out.length ? { tools: out } : null;
}

// --- Responses -------------------------------------------------------------

const ASSISTANT_ITEM_TYPES = new Set(['function_call', 'reasoning', 'web_search_call', 'file_search_call', 'computer_call', 'custom_tool_call', 'image_generation_call', 'code_interpreter_call', 'local_shell_call', 'mcp_call']);

function respContentParts(b: Builder, content: unknown): Part[] {
  if (typeof content === 'string') {
    const p = b.textPart(content);
    return p ? [p] : [];
  }
  const parts: Part[] = [];
  for (const item of list(or(content as Json, []))) {
    if (!isObj(item)) continue;
    const t = get(item, 'type');
    if (t === 'input_text' || t === 'output_text' || t === 'text') {
      const p = b.textPart(get(item, 'text'));
      if (p) parts.push(p);
    } else if (t === 'refusal') {
      const p = b.textPart(get(item, 'refusal'));
      if (p) parts.push(p);
    } else if (t === 'input_image') {
      parts.push(b.media(or(get(item, 'image_url'), get(item, 'file_id') ?? null)));
    } else {
      parts.push(b.other(t));
    }
  }
  return parts;
}

function itemType(item: Obj): Json | undefined {
  return or(get(item, 'type'), Object.prototype.hasOwnProperty.call(item, 'role') ? 'message' : null) as Json | undefined;
}

function respAssistantParts(b: Builder, item: Obj): Part[] {
  const t = or(get(item, 'type'), 'message');
  if (t === 'message') return respContentParts(b, get(item, 'content'));
  if (t === 'function_call') {
    return [{ args: b.args(get(item, 'arguments')), id: pyStr(or(get(item, 'call_id'), '')), name: pyStr(or(get(item, 'name'), '')), type: 'tool_call' }];
  }
  if (t === 'reasoning') {
    const parts: Part[] = [];
    for (const s of list(or(get(item, 'summary'), []))) {
      if (isObj(s) && truthy(get(s, 'text'))) parts.push({ text: b.text(get(s, 'text')), type: 'reasoning' });
    }
    for (const s of list(or(get(item, 'content'), []))) {
      if (isObj(s) && get(s, 'type') === 'reasoning_text' && truthy(get(s, 'text'))) parts.push({ text: b.text(get(s, 'text')), type: 'reasoning' });
    }
    if (!parts.length && truthy(get(item, 'encrypted_content'))) parts.push({ redacted: true, type: 'reasoning' });
    return parts;
  }
  return [b.other(t)];
}

function isAssistantItem(item: unknown): boolean {
  if (!isObj(item)) return false;
  const t = itemType(item);
  if (t === 'message') return get(item, 'role') === 'assistant';
  return typeof t === 'string' && ASSISTANT_ITEM_TYPES.has(t);
}

function respGroup(b: Builder, items: Obj[]): Msg | null {
  const parts: Part[] = [];
  for (const item of items) parts.push(...respAssistantParts(b, item));
  return parts.length ? finalize('assistant', parts) : null;
}

function respSingle(b: Builder, item: unknown): Msg | null {
  if (!isObj(item)) return finalize('user', [b.other(pyTypeName(item))]);
  const t = itemType(item);
  if (t === 'message') return finalize(pyStr(or(get(item, 'role'), 'user')), respContentParts(b, get(item, 'content')));
  if (t === 'function_call_output') {
    const out = get(item, 'output');
    let content: Part[];
    if (typeof out !== 'string') content = respContentParts(b, out);
    else {
      const p = b.textPart(out);
      content = p ? [p] : [];
    }
    return finalize('tool', [{ content, id: pyStr(or(get(item, 'call_id'), '')), type: 'tool_result' }]);
  }
  if (typeof t === 'string' && t.endsWith('_output')) {
    return finalize('tool', [{ content: [b.other(t)], id: pyStr(or(get(item, 'call_id'), '')), type: 'tool_result' }]);
  }
  return finalize('user', [b.other(t)]);
}

function respItems(norm: Normalizer, items: Json[]): Content[] {
  const out: Content[] = [];
  let group: Obj[] = [];
  const flush = (): void => {
    if (group.length) {
      const c = norm.memo('responses.group', [...group], respGroup);
      if (c) out.push(c);
      group = [];
    }
  };
  for (const item of items) {
    if (isAssistantItem(item)) {
      group.push(item as Obj);
      continue;
    }
    flush();
    const c = norm.memo('responses.item', item, respSingle);
    if (c) out.push(c);
  }
  flush();
  return out;
}

function respTools(b: Builder, tools: unknown): Record<string, unknown> | null {
  const out: Part[] = [];
  for (const t of list(or(tools as Json, []))) {
    if (!isObj(t)) continue;
    if (get(t, 'type') === 'function') out.push(toolDef(b, get(t, 'name'), t, 'parameters'));
    else out.push({ builtin: true, name: pyStr(or(get(t, 'name'), or(get(t, 'type'), 'unknown'))) });
  }
  return out.length ? { tools: out } : null;
}

// --- Anthropic -------------------------------------------------------------

function anthBlocks(b: Builder, content: unknown): Part[] {
  if (typeof content === 'string') {
    const p = b.textPart(content);
    return p ? [p] : [];
  }
  const parts: Part[] = [];
  for (const blk of list(or(content as Json, []))) {
    if (!isObj(blk)) continue;
    const t = get(blk, 'type');
    if (t === 'text') {
      const p = b.textPart(get(blk, 'text'));
      if (p) parts.push(p);
    } else if (t === 'image') {
      const src = or(get(blk, 'source'), {});
      parts.push(b.media(or(get(src, 'data'), or(get(src, 'url'), get(src, 'file_id') ?? null))));
    } else if (t === 'tool_use') {
      const rawArgs = get(blk, '_raw_args');
      const args = typeof rawArgs === 'string' ? b.args(rawArgs) : b.args(get(blk, 'input'));
      parts.push({ args, id: pyStr(or(get(blk, 'id'), '')), name: pyStr(or(get(blk, 'name'), '')), type: 'tool_call' });
    } else if (t === 'tool_result') {
      const p2: Part = { content: anthBlocks(b, get(blk, 'content')), id: pyStr(or(get(blk, 'tool_use_id'), '')), type: 'tool_result' };
      const ie = get(blk, 'is_error');
      if (typeof ie === 'boolean') p2.is_error = ie;
      parts.push(p2);
    } else if (t === 'thinking') {
      if (truthy(get(blk, 'thinking'))) parts.push({ text: b.text(get(blk, 'thinking')), type: 'reasoning' });
    } else if (t === 'redacted_thinking') {
      parts.push({ redacted: true, type: 'reasoning' });
    } else {
      parts.push(b.other(t));
    }
  }
  return parts;
}

function anthMessage(b: Builder, raw: unknown): Msg {
  if (!isObj(raw)) return finalize('user', [b.other(pyTypeName(raw))]);
  return finalize(pyStr(or(get(raw, 'role'), 'user')), anthBlocks(b, get(raw, 'content')));
}

function anthSystem(b: Builder, raw: unknown): Msg | null {
  const parts = anthBlocks(b, raw);
  return parts.length ? { parts, role: 'system' } : null;
}

function anthTools(b: Builder, tools: unknown): Record<string, unknown> | null {
  const out: Part[] = [];
  for (const t of list(or(tools as Json, []))) {
    if (!isObj(t)) continue;
    const ty = get(t, 'type');
    if ((ty === undefined || ty === null || ty === 'custom') && Object.prototype.hasOwnProperty.call(t, 'input_schema')) out.push(toolDef(b, get(t, 'name'), t, 'input_schema'));
    else out.push({ builtin: true, name: pyStr(or(get(t, 'name'), or(ty, 'unknown'))) });
  }
  return out.length ? { tools: out } : null;
}

// ---------------------------------------------------------------------------
// Parsed call model

export interface ParsedRequest {
  model: string;
  stream: boolean;
  temperature: number | null;
  topP: number | null;
  maxTokens: number | null;
  toolChoice: string | null;
  previousResponseId: string | null;
  n: number | null;
  inputs: Content[];
  toolDefs: Content | null;
  ok: boolean;
  reason: string | null;
}

export interface ParsedResponse {
  outputs: Content[];
  alternatives: Content[];
  toolCalls: [string, string, string][];
  toolCallCount: number | null;
  responseId: string | null;
  responseModel: string | null;
  finishReason: string | null;
  finishRaw: string | null;
  status: string | null;
  usage: Record<string, number> | null;
  usageRaw: string | null;
  errorType: string | null;
  failed: boolean;
  partial: boolean;
  reason: string | null;
  ttft: bigint | null;
  normalizationErrors: number;
  serviceTier: string | null;
  builtinCalls: Record<string, number>;
}

export function newResponse(over: Partial<ParsedResponse> = {}): ParsedResponse {
  return {
    outputs: [], alternatives: [], toolCalls: [], toolCallCount: null, responseId: null, responseModel: null,
    finishReason: null, finishRaw: null, status: null, usage: null, usageRaw: null, errorType: null,
    failed: false, partial: false, reason: null, ttft: null, normalizationErrors: 0, serviceTier: null, builtinCalls: {}, ...over,
  };
}

function num(v: unknown): number | null {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  if (v instanceof PyFloat) return Number.isFinite(v.v) ? v.v : null;
  if (v instanceof UnsafeInteger) return Number(v.text);
  return null;
}

function nonnegInt(v: unknown): number | null {
  return typeof v === 'number' && Number.isInteger(v) && v >= 0 ? v : null;
}

function toolChoice(api: string, tc: unknown): string | null {
  if (tc === null || tc === undefined) return null;
  if (typeof tc === 'string') return tc === 'auto' || tc === 'none' || tc === 'required' ? tc : 'other';
  if (isObj(tc)) {
    const t = get(tc, 'type');
    if (api === MESSAGES) {
      if (t === 'auto' || t === 'none') return t;
      if (t === 'any') return 'required';
      if (t === 'tool' && truthy(get(tc, 'name'))) return `function:${pyStr(get(tc, 'name'))}`;
      return 'other';
    }
    if (t === 'function') {
      const name = or(get(tc, 'name'), get(or(get(tc, 'function'), {}), 'name') ?? null);
      if (truthy(name)) return `function:${pyStr(name)}`;
    }
    if (t === 'auto' || t === 'none' || t === 'required') return t;
  }
  return 'other';
}

function messagesOf(req: Json): Json[] {
  const msgs = get(req, 'messages');
  if (msgs === undefined || msgs === null) return [];
  if (!Array.isArray(msgs)) throw new UnsupportedContent('messages must be a list');
  return msgs;
}

export function parseRequest(api: string, body: Uint8Array | null, norm: Normalizer): ParsedRequest {
  const pr: ParsedRequest = { model: 'unknown', stream: false, temperature: null, topP: null, maxTokens: null, toolChoice: null, previousResponseId: null, n: null, inputs: [], toolDefs: null, ok: true, reason: null };
  if (body === null) {
    pr.ok = false;
    pr.reason = 'unsupported_body';
    return pr;
  }
  let req: Json;
  try {
    req = pyLoads(body);
  } catch {
    pr.ok = false;
    pr.reason = 'parse_error';
    return pr;
  }
  if (!isObj(req)) {
    pr.ok = false;
    pr.reason = 'parse_error';
    return pr;
  }
  pr.model = pyStr(or(get(req, 'model'), 'unknown'));
  pr.stream = get(req, 'stream') === true;
  pr.temperature = num(get(req, 'temperature'));
  pr.topP = num(get(req, 'top_p'));
  pr.toolChoice = toolChoice(api, get(req, 'tool_choice'));
  try {
    if (api === CHAT) {
      const mct = Object.prototype.hasOwnProperty.call(req, 'max_completion_tokens') ? get(req, 'max_completion_tokens') : get(req, 'max_tokens');
      pr.maxTokens = nonnegInt(mct);
      pr.n = nonnegInt(get(req, 'n'));
      for (const m of messagesOf(req)) {
        const c = norm.memo('chat', m, chatMessage);
        if (c) pr.inputs.push(c);
      }
      pr.toolDefs = norm.memo('tool_defs', ['chat', get(req, 'tools') ?? null], (b, r) => chatTools(b, r[1]));
    } else if (api === RESPONSES) {
      pr.maxTokens = nonnegInt(get(req, 'max_output_tokens'));
      const prev = get(req, 'previous_response_id');
      if (typeof prev === 'string') pr.previousResponseId = prev;
      const instr = get(req, 'instructions');
      if (typeof instr === 'string' && instr) {
        const c = norm.memo('responses.instructions', instr, (b, r) => ({ parts: [{ text: b.text(r), type: 'text' }], role: 'system' }));
        if (c) pr.inputs.push(c);
      }
      const inp = get(req, 'input');
      if (typeof inp === 'string') {
        const c = norm.memo('responses.input_text', inp, (b, r) => {
          const p = b.textPart(r);
          return finalize('user', p ? [p] : []);
        });
        if (c) pr.inputs.push(c);
      } else if (Array.isArray(inp)) {
        pr.inputs.push(...respItems(norm, inp));
      }
      pr.toolDefs = norm.memo('tool_defs', ['responses', get(req, 'tools') ?? null], (b, r) => respTools(b, r[1]));
    } else if (api === MESSAGES) {
      pr.maxTokens = nonnegInt(get(req, 'max_tokens'));
      if (truthy(get(req, 'system'))) {
        const c = norm.memo('anthropic.system', get(req, 'system'), anthSystem);
        if (c) pr.inputs.push(c);
      }
      for (const m of messagesOf(req)) {
        const c = norm.memo('anthropic', m, anthMessage);
        if (c) pr.inputs.push(c);
      }
      pr.toolDefs = norm.memo('tool_defs', ['anthropic', get(req, 'tools') ?? null], (b, r) => anthTools(b, r[1]));
    }
  } catch (e) {
    if (!(e instanceof UnsupportedContent)) throw e;
    pr.ok = false;
    pr.reason = 'parse_error';
    pr.inputs = [];
    pr.toolDefs = null;
  }
  return pr;
}

// --- usage ------------------------------------------------------------------

export function safeRawUsage(u: Obj, r: Redactor): string | null {
  const clean = (v: unknown): unknown => {
    if (typeof v === 'string') return r.text(v)[0];
    if (isObj(v)) {
      const o: Record<string, unknown> = {};
      for (const [k, x] of Object.entries(v)) Object.defineProperty(o, k, { value: clean(x), enumerable: true, writable: true, configurable: true });
      return o;
    }
    if (Array.isArray(v)) return v.map(clean);
    return v;
  };
  try {
    return canonicalize(clean(u));
  } catch {
    return null;
  }
}

export function normalizeUsage(api: string, u: unknown): [Record<string, number>, number] {
  const out: Record<string, number> = {};
  let errors = 0;
  if (!isObj(u)) return [out, 1];
  const take = (src: unknown, key: string): number | null => {
    const v0 = get(src, key);
    if (v0 === undefined || v0 === null) return null;
    const v = nonnegInt(v0);
    if (v === null) errors++;
    return v;
  };
  if (api === MESSAGES) {
    for (const [src, dst] of [['input_tokens', 'input_tokens'], ['cache_read_input_tokens', 'cache_read_tokens'], ['cache_creation_input_tokens', 'cache_write_tokens'], ['output_tokens', 'output_tokens']] as const) {
      const v = take(u, src);
      if (v !== null) out[dst] = v;
    }
    const details = get(u, 'output_tokens_details');
    if (isObj(details)) {
      const v = take(details, 'reasoning_tokens');
      if (v !== null) out.reasoning_tokens = v;
    }
    return [out, errors];
  }
  const [inKey, outKey, inDet, outDet] = api === CHAT
    ? ['prompt_tokens', 'completion_tokens', 'prompt_tokens_details', 'completion_tokens_details']
    : ['input_tokens', 'output_tokens', 'input_tokens_details', 'output_tokens_details'];
  const total = take(u, inKey);
  const det = isObj(get(u, inDet)) ? get(u, inDet) : {};
  const cached = take(det, 'cached_tokens');
  if (total !== null && cached !== null) {
    if (cached <= total) {
      out.input_tokens = total - cached;
      out.cache_read_tokens = cached;
    } else {
      errors++;
    }
  } else if (cached !== null) {
    out.cache_read_tokens = cached;
  }
  const v = take(u, outKey);
  if (v !== null) out.output_tokens = v;
  const odet = isObj(get(u, outDet)) ? get(u, outDet) : {};
  const rv = take(odet, 'reasoning_tokens');
  if (rv !== null) out.reasoning_tokens = rv;
  return [out, errors];
}

// --- responses ----------------------------------------------------------------

const CHAT_FINISH: Record<string, string> = { stop: 'stop', length: 'length', tool_calls: 'tool_calls', function_call: 'tool_calls', content_filter: 'content_filter' };
const ANTH_FINISH: Record<string, string> = { end_turn: 'stop', stop_sequence: 'stop', tool_use: 'tool_calls', max_tokens: 'length', refusal: 'refusal', model_context_window_exceeded: 'length' };

function safe(v: unknown): string | null {
  return typeof v === 'string' && SAFE_TOKEN.test(v) ? v : null;
}

function mapFinish(table: Record<string, string>, raw: unknown): string | null {
  if (!truthy(raw)) return null;
  return typeof raw === 'string' && Object.prototype.hasOwnProperty.call(table, raw) ? table[raw]! : 'other';
}

function applyUsage(api: string, pr: ParsedResponse, u: unknown, r: Redactor): void {
  if (!isObj(u)) return;
  const raw = safeRawUsage(u, r);
  if (raw === null) {
    pr.normalizationErrors++;
    return;
  }
  const [norm, errs] = normalizeUsage(api, u);
  pr.usage = norm;
  pr.usageRaw = raw;
  pr.normalizationErrors += errs;
}

function registerToolCalls(pr: ParsedResponse, msg: Content): void {
  for (const part of (JSON.parse(msg.body) as Msg).parts) {
    if (part.type === 'tool_call' && part.id && part.name) pr.toolCalls.push([part.id as string, part.name as string, msg.hash]);
  }
}

// Responses output items the client executes; every other *_call item is a provider-run (built-in) tool.
const CLIENT_CALL_ITEMS = new Set(['function_call', 'custom_tool_call', 'computer_call', 'local_shell_call', 'shell_call', 'apply_patch_call']);

/** Provider-run tool invocations in a response, by tool, counted from the response itself (not from content). */
function builtinCalls(api: string, obj: Obj): Record<string, number> {
  const out: Record<string, number> = {};
  const add = (k: string): void => {
    out[k] = (out[k] ?? 0) + 1;
  };
  if (api === RESPONSES) {
    for (const item of list(get(obj, 'output'))) {
      const t = isObj(item) ? get(item, 'type') : undefined;
      if (typeof t === 'string' && t.endsWith('_call') && !CLIENT_CALL_ITEMS.has(t) && safe(t)) add(t.slice(0, -'_call'.length));
    }
  } else if (api === MESSAGES) {
    for (const b of list(get(obj, 'content'))) {
      if (!isObj(b)) continue;
      const t = get(b, 'type');
      const name = t === 'server_tool_use' ? safe(get(b, 'name')) : t === 'mcp_tool_use' ? 'mcp' : null;
      if (name) add(name);
    }
  }
  return out;
}

export function parseResponseObj(api: string, obj: unknown, norm: Normalizer): ParsedResponse {
  const pr = newResponse();
  if (!isObj(obj)) {
    pr.partial = true;
    pr.reason = 'parse_error';
    return pr;
  }
  const id = get(obj, 'id');
  const model = get(obj, 'model');
  pr.responseId = typeof id === 'string' ? id : null;
  pr.responseModel = typeof model === 'string' ? model : null;
  const usageObj = get(obj, 'usage');
  pr.serviceTier = safe(get(obj, 'service_tier')) ?? (api === MESSAGES && isObj(usageObj) ? safe(get(usageObj, 'service_tier')) : null);
  pr.builtinCalls = builtinCalls(api, obj);
  try {
    if (api === CHAT) {
      const choices = list(or(get(obj, 'choices'), [])).filter(isObj);
      const idx = (c: Obj): number => {
        const v = get(c, 'index');
        return typeof v === 'number' ? v : v instanceof PyFloat ? v.v : v === undefined ? 0 : NaN;
      };
      choices.sort((a, b) => idx(a) - idx(b));
      const msgs: Content[] = [];
      for (const ch of choices) {
        const c = norm.memo('chat', or(get(ch, 'message'), { role: 'assistant' }), chatMessage);
        if (c) msgs.push(c);
      }
      pr.outputs = msgs;
      pr.alternatives = msgs.length > 1 ? msgs : [];
      if (choices.length) {
        const raw = get(choices[0], 'finish_reason');
        pr.finishReason = mapFinish(CHAT_FINISH, raw);
        pr.finishRaw = safe(raw);
      }
      if (msgs.length) {
        registerToolCalls(pr, msgs[0]!);
        pr.toolCallCount = pr.toolCalls.length;
      }
      applyUsage(api, pr, get(obj, 'usage'), norm.r);
    } else if (api === RESPONSES) {
      pr.outputs = respItems(norm, list(or(get(obj, 'output'), [])));
      for (const m of pr.outputs) registerToolCalls(pr, m);
      pr.toolCallCount = pr.toolCalls.length;
      const status = get(obj, 'status');
      pr.status = safe(status);
      if (status === 'completed') {
        pr.finishReason = pr.toolCalls.length ? 'tool_calls' : 'stop';
        pr.finishRaw = 'completed';
      } else if (status === 'incomplete') {
        const reason = get(or(get(obj, 'incomplete_details'), {}), 'reason');
        pr.finishReason = reason === 'max_output_tokens' ? 'length' : reason === 'content_filter' ? 'content_filter' : 'other';
        pr.finishRaw = safe(reason) ?? 'incomplete';
      } else if (status === 'failed') {
        pr.failed = true;
        const err = or(get(obj, 'error'), {});
        pr.errorType = safe(get(err, 'code')) ?? safe(get(err, 'type')) ?? 'response_failed';
      }
      applyUsage(api, pr, get(obj, 'usage'), norm.r);
    } else if (api === MESSAGES) {
      const c = norm.memo('anthropic', { content: or(get(obj, 'content'), []), role: 'assistant' }, anthMessage);
      pr.outputs = c ? [c] : [];
      if (c) registerToolCalls(pr, c);
      pr.toolCallCount = pr.toolCalls.length;
      const raw = get(obj, 'stop_reason');
      pr.finishReason = mapFinish(ANTH_FINISH, raw);
      pr.finishRaw = safe(raw);
      applyUsage(api, pr, get(obj, 'usage'), norm.r);
    }
  } catch (e) {
    if (!(e instanceof UnsupportedContent)) throw e;
    pr.outputs = [];
    pr.alternatives = [];
    pr.toolCalls = [];
    pr.partial = true;
    pr.reason = 'parse_error';
    pr.normalizationErrors++;
  }
  return pr;
}

export function errorTypeFromBody(status: number, body: Uint8Array | null): string {
  let obj: Json | null = null;
  try {
    obj = pyLoads(body ?? new Uint8Array());
  } catch {
    obj = null;
  }
  const err = get(obj, 'error');
  if (isObj(err)) {
    for (const k of ['type', 'code']) {
      const s = safe(get(err, k));
      if (s) return s;
    }
  }
  return `http_${status}`;
}

// --- streaming --------------------------------------------------------------

export interface StreamResult {
  obj: Obj | null;
  terminal: boolean;
  errorType: string | null;
  malformed: boolean;
  firstOutputTs: bigint | null;
}

const nonempty = (v: unknown): boolean => typeof v === 'string' && v !== '';

function loadsEvent(data: string): { ok: true; v: Json } | { ok: false } {
  try {
    return { ok: true, v: pyLoads(data) };
  } catch {
    return { ok: false };
  }
}

function pyStrip(s: string): string {
  return s.replace(/^[\s\x1c-\x1f\x85]+|[\s\x1c-\x1f\x85]+$/g, '');
}

export function assembleChat(events: SSEEvent[], n: number | null): StreamResult {
  type T = { id: Json | null; name: string; args: string };
  type C = { content: string | null; refusal: string | null; tools: Map<number, T>; finish: Json | null };
  const choices = new Map<number, C>();
  const meta: Record<string, string> = {};
  let usage: Json | null = null;
  let done = false;
  let error: string | null = null;
  let malformed = false;
  let first: bigint | null = null;
  for (const ev of events) {
    if (pyStrip(ev.data) === '[DONE]') {
      done = true;
      continue;
    }
    const r = loadsEvent(ev.data);
    if (!r.ok) {
      malformed = true;
      continue;
    }
    const d = r.v;
    if (!isObj(d)) continue;
    const err = get(d, 'error');
    if (isObj(err)) {
      error = safe(get(err, 'type')) ?? safe(get(err, 'code')) ?? 'stream_error';
      continue;
    }
    for (const k of ['id', 'model', 'service_tier']) {
      const v = get(d, k);
      if (typeof v === 'string') meta[k] = v;
    }
    if (isObj(get(d, 'usage'))) usage = get(d, 'usage')!;
    for (const ch of list(or(get(d, 'choices'), []))) {
      if (!isObj(ch)) continue;
      const idx = pyKey(get(ch, 'index') ?? 0) as number;
      let st = choices.get(idx);
      if (!st) {
        st = { content: null, refusal: null, tools: new Map(), finish: null };
        choices.set(idx, st);
      }
      const delta = or(get(ch, 'delta'), {});
      if (nonempty(get(delta, 'content'))) {
        st.content = (st.content ?? '') + (get(delta, 'content') as string);
        first ??= ev.ts;
      }
      if (nonempty(get(delta, 'refusal'))) {
        st.refusal = (st.refusal ?? '') + (get(delta, 'refusal') as string);
        first ??= ev.ts;
      }
      for (const tc of list(or(get(delta, 'tool_calls'), []))) {
        const ti = pyKey(get(tc, 'index') ?? 0) as number;
        let t = st.tools.get(ti);
        if (!t) {
          t = { id: null, name: '', args: '' };
          st.tools.set(ti, t);
        }
        if (truthy(get(tc, 'id'))) t.id = get(tc, 'id')!;
        const fn = or(get(tc, 'function'), {});
        if (truthy(get(fn, 'name'))) t.name += pyStr(get(fn, 'name'));
        if (nonempty(get(fn, 'arguments'))) {
          t.args += get(fn, 'arguments') as string;
          first ??= ev.ts;
        }
      }
      if (truthy(get(ch, 'finish_reason'))) st.finish = get(ch, 'finish_reason')!;
    }
  }
  const allFinished = choices.size > 0 && [...choices.values()].every((c) => truthy(c.finish)) && (n === null || choices.size >= n);
  const terminal = done || allFinished;
  const sorted = [...choices.entries()].sort((a, b) => a[0] - b[0]);
  const obj: Obj = {
    id: meta.id ?? null,
    model: meta.model ?? null,
    service_tier: meta.service_tier ?? null,
    choices: sorted.map(([i, c]) => {
      const tools = [...c.tools.entries()].sort((a, b) => a[0] - b[0]).map(([, t]) => ({ id: t.id, type: 'function', function: { name: t.name, arguments: t.args } }));
      return { index: i, finish_reason: c.finish, message: { role: 'assistant', content: c.content, refusal: c.refusal, tool_calls: tools.length ? tools : null } } as unknown as Json;
    }),
    usage,
  };
  return { obj, terminal, errorType: error, malformed, firstOutputTs: first };
}

const RESP_OUTPUT_DELTAS = new Set(['response.output_text.delta', 'response.function_call_arguments.delta', 'response.reasoning_summary_text.delta', 'response.reasoning_text.delta', 'response.refusal.delta']);

export function assembleResponses(events: SSEEvent[]): StreamResult {
  let final: Obj | null = null;
  let terminal = false;
  let error: string | null = null;
  let malformed = false;
  let first: bigint | null = null;
  for (const ev of events) {
    const r = loadsEvent(ev.data);
    if (!r.ok) {
      malformed = true;
      continue;
    }
    const d = r.v;
    if (!isObj(d)) continue;
    const t = or(get(d, 'type'), ev.event);
    if (typeof t === 'string' && RESP_OUTPUT_DELTAS.has(t) && nonempty(get(d, 'delta'))) {
      first ??= ev.ts;
    } else if (t === 'response.completed' || t === 'response.incomplete' || t === 'response.failed') {
      terminal = true;
      const resp = get(d, 'response');
      final = isObj(resp) ? resp : null;
    } else if (t === 'error') {
      const err = get(d, 'error');
      error = safe(get(d, 'code')) ?? safe(isObj(err) ? get(err, 'type') : null) ?? 'stream_error';
    }
  }
  return { obj: final, terminal, errorType: error, malformed, firstOutputTs: first };
}

export function assembleAnthropic(events: SSEEvent[]): StreamResult {
  let msg: Obj = {};
  const blocks = new Map<number, Obj>();
  const usage: Obj = {};
  let stop: Json | null = null;
  let terminal = false;
  let error: string | null = null;
  let malformed = false;
  let first: bigint | null = null;
  const setKey = (o: Obj, k: string, v: Json): void => {
    Object.defineProperty(o, k, { value: v, enumerable: true, writable: true, configurable: true });
  };
  const mergeUsage = (u: Obj): void => {
    for (const [k, v] of Object.entries(u)) if (v !== null) setKey(usage, k, v);
  };
  for (const ev of events) {
    const r = loadsEvent(ev.data);
    if (!r.ok) {
      malformed = true;
      continue;
    }
    const d = r.v;
    if (!isObj(d)) continue;
    const t = or(get(d, 'type'), ev.event);
    if (t === 'message_start') {
      const m = or(get(d, 'message'), {});
      msg = { id: get(m, 'id') ?? null, model: get(m, 'model') ?? null };
      const u = get(m, 'usage');
      if (isObj(u)) mergeUsage(u);
    } else if (t === 'content_block_start') {
      const blk: Obj = { ...(or(get(d, 'content_block'), {}) as Obj) };
      if (get(blk, 'type') === 'tool_use') blk._json = '';
      blocks.set(pyKey(get(d, 'index') ?? 0) as number, blk);
    } else if (t === 'content_block_delta') {
      const idx = pyKey(get(d, 'index') ?? 0) as number;
      let blk = blocks.get(idx);
      if (!blk) {
        blk = { type: 'text', text: '' };
        blocks.set(idx, blk);
      }
      const delta = or(get(d, 'delta'), {});
      const dt = get(delta, 'type');
      if (dt === 'text_delta') {
        blk.text = pyStr(get(blk, 'text') ?? '') + pyStr(or(get(delta, 'text'), ''));
        if (nonempty(get(delta, 'text'))) first ??= ev.ts;
      } else if (dt === 'input_json_delta') {
        blk._json = pyStr(get(blk, '_json') ?? '') + pyStr(or(get(delta, 'partial_json'), ''));
        if (nonempty(get(delta, 'partial_json'))) first ??= ev.ts;
      } else if (dt === 'thinking_delta') {
        blk.thinking = pyStr(get(blk, 'thinking') ?? '') + pyStr(or(get(delta, 'thinking'), ''));
        if (nonempty(get(delta, 'thinking'))) first ??= ev.ts;
      }
    } else if (t === 'message_delta') {
      const delta = or(get(d, 'delta'), {});
      if (truthy(get(delta, 'stop_reason'))) stop = get(delta, 'stop_reason')!;
      const u = get(d, 'usage');
      if (isObj(u)) mergeUsage(u);
    } else if (t === 'message_stop') {
      terminal = true;
    } else if (t === 'error') {
      const err = get(d, 'error');
      error = safe(isObj(err) ? get(err, 'type') : null) ?? 'stream_error';
    }
  }
  const content: Json[] = [];
  for (const [, b0] of [...blocks.entries()].sort((a, b) => a[0] - b[0])) {
    const blk: Obj = { ...b0 };
    if (get(blk, 'type') === 'tool_use') {
      const js = (get(blk, '_json') ?? '') as string;
      delete blk._json;
      if (js) {
        try {
          blk.input = strictLoads(js);
        } catch {
          blk._raw_args = js;
        }
      }
    }
    content.push(blk);
  }
  const obj: Obj = { id: get(msg, 'id') ?? null, model: get(msg, 'model') ?? null, content, stop_reason: stop, usage: Object.keys(usage).length ? usage : null };
  return { obj, terminal, errorType: error, malformed, firstOutputTs: first };
}

export class DecodeLimitError extends Error {}

export function decodeBody(body: Uint8Array, encoding: string | null, maxBytes = 4 << 20): Uint8Array | null {
  const enc = (encoding ?? 'identity').toLowerCase().trim();
  const check = (result: Uint8Array): Uint8Array => {
    if (result.length > maxBytes) throw new DecodeLimitError('decoded capture exceeds limit');
    return result;
  };
  const options = { maxOutputLength: maxBytes + 1 };
  if (enc === 'identity' || enc === '') return check(body);
  try {
    if (enc === 'gzip') return check(gunzipSync(body, options));
    if (enc === 'deflate') {
      try {
        return check(inflateSync(body, options));
      } catch (error) {
        if (error instanceof DecodeLimitError || (error as NodeJS.ErrnoException).code === 'ERR_BUFFER_TOO_LARGE') throw error;
        return check(inflateRawSync(body, options));
      }
    }
  } catch (error) {
    if (error instanceof DecodeLimitError || (error as NodeJS.ErrnoException).code === 'ERR_BUFFER_TOO_LARGE') {
      throw new DecodeLimitError('decoded capture exceeds limit');
    }
    return null;
  }
  return null;
}

export function parseSse(chunks: [bigint, Uint8Array][]): SSEEvent[] {
  const p = new SSEParser();
  const events: SSEEvent[] = [];
  for (const [ts, data] of chunks) events.push(...p.feed(data, ts));
  if (chunks.length) p.close(chunks[chunks.length - 1]![0]);
  return events;
}
