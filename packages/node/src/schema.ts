// Registry-driven validation of Aelio records before they enter an exporter queue.
// Attribute values are plain JS values; the exporter encodes int vs double from the registry type.
import { canonicalize, contentHash, strictLoads, utf8Length } from './canonical.js';
import { FIELDS, type FieldSpec } from './contract.js';

/** An explicitly typed OTLP double (e.g. from typed fixtures); plain JS numbers are untyped. */
export class Double {
  constructor(readonly v: number) {}
  valueOf(): number {
    return this.v;
  }
}

export type AttrValue = string | boolean | number | Double | string[];
export type Attrs = Record<string, AttrValue>;

/** Decode a typed fixture value ({"string": x}, {"int": n}, {"double": d}, {"array": [...]}, ...). */
export function fromTyped(v: unknown): unknown {
  if (v === null || typeof v !== 'object' || Array.isArray(v) || Object.keys(v).length !== 1) throw new Error('typed value must have exactly one key');
  const [t, x] = Object.entries(v as Record<string, unknown>)[0]!;
  if (t === 'array') return (x as unknown[]).map(fromTyped);
  if (t === 'null') return null;
  if (t === 'double') return new Double(Number(x));
  if (t === 'int') return Number(x);
  return x;
}

export interface SpanRecord {
  trace_id: string;
  span_id: string;
  parent_span_id: string;
  name: string;
  kind: number;
  start_ns: bigint;
  end_ns: bigint;
  status: 'UNSET' | 'ERROR';
  status_message: string;
  attributes: Attrs;
}

const PAT: Record<string, RegExp> = Object.fromEntries(Object.entries(FIELDS.patterns).map(([k, v]) => [k, new RegExp(v)]));
const ENUMS: Record<string, Set<string>> = Object.fromEntries(Object.entries(FIELDS.enums).map(([k, v]) => [k, new Set(v)]));

const raw = (v: unknown): unknown => (v instanceof Double ? v.v : v);

function typeOk(spec: FieldSpec, v: unknown): string | null {
  const t = spec.type;
  if (v === null || v === undefined) return 'null value';
  let ok: boolean;
  switch (t) {
    case 'string': ok = typeof v === 'string'; break;
    case 'bool': ok = typeof v === 'boolean'; break;
    case 'int': ok = Number.isSafeInteger(v); break;
    case 'number': ok = (typeof v === 'number' || v instanceof Double) && Number.isFinite(raw(v)); break;
    case 'content_hash': ok = typeof v === 'string' && PAT.content_hash!.test(v); break;
    case 'chain_hash': ok = typeof v === 'string' && PAT.chain_hash!.test(v); break;
    case 'content_hash_array': ok = Array.isArray(v) && v.every((i) => typeof i === 'string' && PAT.content_hash!.test(i)); break;
    case 'chain_hash_array': ok = Array.isArray(v) && v.every((i) => typeof i === 'string' && PAT.chain_hash!.test(i)); break;
    case 'span_id_hex': ok = typeof v === 'string' && PAT.span_id!.test(v) && v !== '0'.repeat(16); break;
    case 'case_id': ok = typeof v === 'string' && PAT.trace_id!.test(v) && v !== '0'.repeat(32); break;
    case 'json_string':
      ok = typeof v === 'string';
      if (ok) {
        try {
          ok = canonicalize(strictLoads(v as string)) === v;
        } catch {
          ok = false;
        }
      }
      break;
    default:
      return `unknown registry type ${t}`;
  }
  if (!ok) return `expected ${t}`;
  const rv = raw(v);
  if (spec.enum && !ENUMS[spec.enum]!.has(rv as string)) return 'value not in enum';
  if (spec.pattern && !PAT[spec.pattern]!.test(rv as string)) return `must match ${spec.pattern} pattern`;
  if ('const' in spec && rv !== spec.const) return `must equal ${String(spec.const)}`;
  if (spec.min !== undefined && typeof rv === 'number' && rv < spec.min) return `below minimum ${spec.min}`;
  if (spec.max !== undefined && typeof rv === 'number' && rv > spec.max) return `above maximum ${spec.max}`;
  return null;
}

const COMMON_REG: Record<string, FieldSpec> = { ...FIELDS.span_common };
const LLM_REG: Record<string, FieldSpec> = { ...FIELDS.span_common, ...FIELDS.llm };
const TOOL_REG: Record<string, FieldSpec> = { ...FIELDS.span_common, ...FIELDS.tool };
const MANUAL_KINDS: Set<unknown> = new Set(FIELDS.enums.manual_span_kind);

function forbidden(key: string): boolean {
  return FIELDS.forbidden_prefixes.some((p) => key === p || key.startsWith(p));
}

export function validateResource(attrs: Attrs): string[] {
  const errs: string[] = [];
  const reg = FIELDS.resource;
  for (const [key, v] of Object.entries(attrs)) {
    if (forbidden(key)) { errs.push(`${key}: forbidden derived field`); continue; }
    const spec = reg[key];
    if (!spec) { errs.push(`${key}: unknown resource attribute`); continue; }
    const e = typeOk(spec, v);
    if (e) errs.push(`${key}: ${e}`);
  }
  for (const [key, spec] of Object.entries(reg)) if (spec.required && !(key in attrs)) errs.push(`${key}: required`);
  return errs;
}

export function validateSpan(span: SpanRecord): string[] {
  const errs: string[] = [];
  const a = span.attributes;
  if (!(PAT.trace_id!.test(span.trace_id) && span.trace_id !== '0'.repeat(32))) errs.push('trace_id: must be nonzero 32 lowercase hex');
  if (!(PAT.span_id!.test(span.span_id) && span.span_id !== '0'.repeat(16))) errs.push('span_id: must be nonzero 16 lowercase hex');
  if (span.parent_span_id) errs.push('parent_span_id: Aelio spans must be roots');
  if (typeof span.start_ns !== 'bigint' || typeof span.end_ns !== 'bigint' || span.start_ns <= 0n) errs.push('timestamps: integer nanoseconds required');
  else if (span.end_ns < span.start_ns) errs.push('timestamps: end before start');
  if (span.status !== 'UNSET' && span.status !== 'ERROR') errs.push('status: must be UNSET or ERROR');
  const kind = a['aelio.span.kind'];
  const layer = a['aelio.capture.layer'];
  const reg = kind === 'llm' ? LLM_REG : kind === 'tool' ? TOOL_REG : COMMON_REG;
  for (const [key, v] of Object.entries(a)) {
    if (forbidden(key)) { errs.push(`${key}: forbidden derived field`); continue; }
    const spec = reg[key];
    if (!spec) { errs.push(`${key}: not allowed on ${String(kind ?? 'unknown')} span`); continue; }
    if (spec.reserved) { errs.push(`${key}: reserved, not emitted in this release`); continue; }
    if (spec.layer !== undefined && spec.layer !== layer) { errs.push(`${key}: only allowed on ${spec.layer} spans`); continue; }
    const e = typeOk(spec, v);
    if (e) errs.push(`${key}: ${e}`);
  }
  for (const [key, spec] of Object.entries(reg)) {
    const needed = (spec.required && (spec.layer ?? layer) === layer) || (spec.required_on !== undefined && spec.required_on === layer);
    if (needed && !(key in a)) errs.push(`${key}: required`);
  }
  if (errs.length) return errs;
  return cross(span, a, kind as string, span.status);
}

function cross(span: SpanRecord, a: Attrs, kind: string, status: string): string[] {
  const e: string[] = [];
  const has = (k: string): boolean => k in a;
  if (a['aelio.case.id'] !== span.trace_id) e.push('aelio.case.id: must equal trace_id');
  if ((status === 'ERROR') !== has('error.type')) e.push('error.type: required exactly when status is ERROR');
  if (a['aelio.capture.partial'] !== has('aelio.capture.reason')) e.push('aelio.capture.reason: present exactly when capture.partial is true');
  const src = a['aelio.case.source'];
  const conf = raw(a['aelio.case.confidence']);
  if (has('aelio.case.key') && src !== 'explicit') e.push('aelio.case.key: only allowed with explicit case source');
  if (src === 'explicit' && conf !== 1) e.push('aelio.case.confidence: explicit requires 1.0');
  if (src === 'ambiguous' && conf !== 0) e.push('aelio.case.confidence: ambiguous requires 0.0');
  const layer = a['aelio.capture.layer'];
  if (layer === 'manual') {
    if (!MANUAL_KINDS.has(kind)) e.push('aelio.span.kind: llm spans are wire-captured only');
    if (a['aelio.timing.source'] !== 'measured') e.push('aelio.timing.source: manual spans are measured');
    if (kind === 'tool' && has('aelio.step.name')) e.push('aelio.step.name: manual tool spans are named by aelio.tool.name');
    if (kind !== 'tool' && !has('aelio.step.name')) e.push('aelio.step.name: required on manual spans');
  } else if (kind !== 'llm' && kind !== 'tool') e.push(`aelio.span.kind: ${kind} spans are manual only`);
  const decision = a['aelio.gate.decision'];
  if (decision === undefined) {
    if (Object.keys(a).some((k) => k.startsWith('aelio.gate.'))) e.push('aelio.gate.decision: required with any aelio.gate field');
  } else {
    if ((decision === 'warn' || decision === 'block') !== has('aelio.gate.rule_id')) e.push('aelio.gate.rule_id: present exactly when the gate warned or blocked');
    if (decision === 'block' && (status !== 'ERROR' || a['error.type'] !== 'gate_blocked')) e.push('aelio.gate.decision: block requires ERROR with error.type=gate_blocked');
    if (!has('aelio.gate.policy_version')) e.push('aelio.gate.policy_version: required with a gate decision');
  }
  const role = a['aelio.workflow.role'];
  const outcome = a['aelio.workflow.outcome'];
  if ((role !== undefined || outcome !== undefined) && !has('aelio.workflow.name')) e.push('aelio.workflow.name: required with workflow.role or workflow.outcome');
  if ((role !== undefined || outcome !== undefined) && kind !== 'tool') e.push('aelio.workflow.role: only on tool spans');
  if ((outcome !== undefined) !== (role === 'terminal')) e.push('aelio.workflow.outcome: present exactly on terminal workflow tools');
  if (outcome !== undefined) {
    if ((outcome === 'failed') !== (status === 'ERROR')) e.push('aelio.workflow.outcome: failed exactly when status is ERROR');
    if (layer === 'wire' && (outcome === 'not_observed') !== (a['aelio.tool.result.status'] === 'not_observed')) e.push('aelio.workflow.outcome: not_observed exactly when the tool result was not observed');
    if (layer === 'manual' && outcome === 'not_observed') e.push('aelio.workflow.outcome: manual tools always observe their result');
  }
  if (kind === 'llm') {
    if (a['aelio.timing.source'] !== 'measured') e.push('aelio.timing.source: llm spans are measured');
    const partial = a['aelio.capture.partial'];
    if (!(a['aelio.llm.input.messages'] as string[]).length && !partial) e.push('aelio.llm.input.messages: empty only when partial');
    if (status === 'UNSET' && !partial && !has('aelio.llm.output.messages')) e.push('aelio.llm.output.messages: required on successful complete response');
    const usageKeys = Object.keys(a).filter((k) => k.startsWith('aelio.usage.') && k !== 'aelio.usage.status');
    if (a['aelio.usage.status'] === 'absent' && usageKeys.length) e.push('aelio.usage: absent status forbids usage fields');
    if (a['aelio.usage.status'] === 'reported') {
      if (!has('aelio.usage.raw')) e.push('aelio.usage.raw: required when usage reported');
      if (partial) e.push('aelio.usage.status: partial captures must not report usage');
    }
    if (has('aelio.llm.ttft_ms') && !a['aelio.llm.request.stream']) e.push('aelio.llm.ttft_ms: only allowed on streaming requests');
    if (has('aelio.llm.retry.attempt') !== has('aelio.llm.retry.source')) e.push('aelio.llm.retry.source: required exactly with retry.attempt');
  } else if (kind === 'tool' && layer === 'wire') {
    if (a['aelio.timing.source'] !== 'reconstructed') e.push('aelio.timing.source: wire tool spans are reconstructed');
    if (has('http.response.status_code')) e.push('http.response.status_code: not allowed on tool spans');
    if (a['aelio.tool.result.status'] === 'observed') {
      if (!has('aelio.tool.result.message')) e.push('aelio.tool.result.message: required when observed');
      if (has('aelio.tool.result.reason')) e.push('aelio.tool.result.reason: only when not_observed');
      if (a['aelio.tool.result.is_error'] === true && (status !== 'ERROR' || a['error.type'] !== 'tool_result_error')) e.push('aelio.tool.result.is_error: true requires ERROR with error.type=tool_result_error');
    } else {
      for (const k of ['aelio.tool.result.message', 'aelio.tool.result.is_error']) if (has(k)) e.push(`${k}: not allowed when not_observed`);
      if (!has('aelio.tool.result.reason')) e.push('aelio.tool.result.reason: required when not_observed');
      if (status !== 'UNSET') e.push('status: not_observed tool spans stay UNSET');
    }
  }
  return e;
}

function validateParts(parts: unknown, depth = 0): string | null {
  if (!Array.isArray(parts)) return 'parts must be an array';
  for (const p of parts) {
    if (p === null || typeof p !== 'object' || Array.isArray(p) || !ENUMS.part_type!.has((p as Record<string, unknown>).type as string)) return 'invalid part type';
    const o = p as Record<string, unknown>;
    const keys = Object.keys(o).sort().join(',');
    const t = o.type;
    let ok: boolean;
    if (t === 'text') ok = keys === 'text,type' && typeof o.text === 'string';
    else if (t === 'tool_call') ok = keys === 'args,id,name,type' && ['id', 'name', 'args'].every((k) => typeof o[k] === 'string');
    else if (t === 'tool_result') {
      ok = (keys === 'content,id,type' || keys === 'content,id,is_error,type') && typeof o.id === 'string';
      ok = ok && typeof (o.is_error ?? false) === 'boolean' && depth === 0 && validateParts(o.content, depth + 1) === null;
    } else if (t === 'image') ok = keys === 'ref,type' && typeof o.ref === 'string' && PAT.media_ref!.test(o.ref);
    else if (t === 'reasoning') ok = (keys === 'text,type' && typeof o.text === 'string') || (keys === 'redacted,type' && o.redacted === true);
    else ok = keys === 'raw_type,type' && typeof o.raw_type === 'string';
    if (!ok) return `invalid ${String(t)} part shape`;
  }
  return null;
}

export function validateContent(eventName: string, body: unknown, attrs: Attrs): string[] {
  const errs: string[] = [];
  if (eventName !== FIELDS.content.event_name) errs.push('event_name: must be aelio.content');
  const reg = FIELDS.content.attributes;
  for (const [key, v] of Object.entries(attrs)) {
    if (forbidden(key)) { errs.push(`${key}: forbidden derived field`); continue; }
    const spec = reg[key];
    if (!spec) { errs.push(`${key}: unknown content attribute`); continue; }
    const e = typeOk(spec, v);
    if (e) errs.push(`${key}: ${e}`);
  }
  for (const [key, spec] of Object.entries(reg)) if (spec.required && !(key in attrs)) errs.push(`${key}: required`);
  if (typeof body !== 'string') {
    errs.push('body: must be a canonical JSON string');
    return errs;
  }
  let value: unknown;
  try {
    value = strictLoads(body);
    if (canonicalize(value) !== body) errs.push('body: not RFC 8785 canonical');
  } catch {
    errs.push('body: invalid JSON');
    return errs;
  }
  if (attrs['aelio.content.hash'] !== contentHash(body)) errs.push('aelio.content.hash: does not match body');
  if (raw(attrs['aelio.content.bytes']) !== utf8Length(body)) errs.push('aelio.content.bytes: does not match body');
  const kind = attrs['aelio.content.kind'];
  const isPlain = (x: unknown): x is Record<string, unknown> => x !== null && typeof x === 'object' && !Array.isArray(x);
  if (kind === 'message') {
    if (!(isPlain(value) && Object.keys(value).sort().join(',') === 'parts,role' && ENUMS.message_role!.has(value.role as string))) errs.push('body: invalid message shape');
    else {
      const pe = validateParts(value.parts);
      if (pe) errs.push(`body: ${pe}`);
    }
  } else if (kind === 'tool_defs') {
    let ok = isPlain(value) && Object.keys(value).join(',') === 'tools' && Array.isArray(value.tools);
    if (ok) {
      for (const t of (value as { tools: unknown[] }).tools) {
        if (!isPlain(t) || typeof t.name !== 'string') ok = false;
        else if (t.builtin === true) ok = ok && Object.keys(t).sort().join(',') === 'builtin,name';
        else ok = ok && Object.keys(t).every((k) => ['name', 'description', 'parameters'].includes(k)) && typeof (t.description ?? '') === 'string' && isPlain(t.parameters ?? {});
      }
    }
    if (!ok) errs.push('body: invalid tool_defs shape');
  }
  return errs;
}
