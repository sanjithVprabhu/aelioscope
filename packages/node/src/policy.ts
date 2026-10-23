// Policy gate: constraints.yaml parsing, rule validation and in-process evaluation (mirror of aelio/policy.py).
//
// The gate runs on the caller's event loop when withStep('tool', ...) starts. It sees this case's history so far
// (tools run, when they ended, tokens reported) and decides allow / warn / block from the declared rules. It never
// touches provider traffic. Both SDKs must match contracts/fixtures/policy/*.json exactly.
//
// The YAML reader is a strict subset (mappings, sequences, scalars, flow lists of scalars, comments) so the SDK keeps
// zero runtime dependencies; anything outside the subset is an error, never a silent misread.
import { createHash } from 'node:crypto';
import { readFileSync, statSync } from 'node:fs';
import { canonicalize } from './canonical.js';

export class PolicyError extends Error {
  override name = 'PolicyError';
}

type Value = null | boolean | number | string | Value[] | { [k: string]: Value };

// ---------------------------------------------------------------------------------------------- YAML subset

const KEY = /^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[A-Za-z0-9_.\-]+)\s*:(?:\s+|$)/;
const INT = /^-?(?:0|[1-9][0-9]*)$/;
const FLOAT = /^-?(?:0|[1-9][0-9]*)\.[0-9]+$/;

function stripComment(line: string, lineno: number): string {
  const out: string[] = [];
  let quote: string | null = null;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i]!;
    const prev = out.length ? out[out.length - 1]! : '';
    if (quote) {
      out.push(ch);
      if (quote === '"' && ch === '\\' && i + 1 < line.length) {
        out.push(line[i + 1]!);
        i++;
      } else if (ch === quote) {
        if (quote === "'" && line[i + 1] === "'") {
          out.push("'");
          i++;
        } else quote = null;
      }
    } else if ((ch === '"' || ch === "'") && (!out.length || ' \t-:[,'.includes(prev))) {
      quote = ch;
      out.push(ch);
    } else if (ch === '#' && (!out.length || prev === ' ' || prev === '\t')) {
      break;
    } else out.push(ch);
  }
  if (quote) throw new PolicyError(`line ${lineno}: unterminated quoted string`);
  return out.join('').trimEnd();
}

function scalar(text: string, lineno: number): Value {
  const t = text.trim();
  if (t === '' || t === 'null' || t === '~') return null;
  if (t.startsWith('[')) {
    if (!t.endsWith(']')) throw new PolicyError(`line ${lineno}: unterminated flow list`);
    const inner = t.slice(1, -1).trim();
    if (!inner) return [];
    const items: string[] = [];
    let buf = '';
    let quote: string | null = null;
    for (const ch of inner) {
      if (quote) {
        buf += ch;
        if (ch === quote) quote = null;
      } else if (ch === '"' || ch === "'") {
        quote = ch;
        buf += ch;
      } else if (ch === ',') {
        items.push(buf);
        buf = '';
      } else if ('[]{}'.includes(ch)) {
        throw new PolicyError(`line ${lineno}: nested flow collections are not supported`);
      } else buf += ch;
    }
    items.push(buf);
    return items.map((x) => scalar(x, lineno));
  }
  if ('{|>&*!'.includes(t[0]!)) throw new PolicyError(`line ${lineno}: unsupported YAML syntax '${t[0]}'`);
  if (t[0] === '"') {
    if (t.length < 2 || !t.endsWith('"')) throw new PolicyError(`line ${lineno}: bad double-quoted string`);
    try {
      return JSON.parse(t) as string;
    } catch {
      throw new PolicyError(`line ${lineno}: bad double-quoted string`);
    }
  }
  if (t[0] === "'") {
    if (t.length < 2 || !t.endsWith("'")) throw new PolicyError(`line ${lineno}: bad single-quoted string`);
    return t.slice(1, -1).replace(/''/g, "'");
  }
  if (t === 'true' || t === 'false') return t === 'true';
  if (INT.test(t) || FLOAT.test(t)) return Number(t);
  return t;
}

function keyOf(raw: string, lineno: number): string {
  const k = raw[0] === '"' || raw[0] === "'" ? scalar(raw, lineno) : raw;
  if (typeof k !== 'string' || !k) throw new PolicyError(`line ${lineno}: invalid key`);
  return k;
}

type Line = [number, string, number];
const isItem = (c: string): boolean => c === '-' || c.startsWith('- ');

/** Parse the supported YAML subset into plain values. */
export function parseYaml(text: string): Value {
  const lines: Line[] = [];
  let n = 0;
  for (const raw of text.split(/\r\n|\r|\n/)) {
    n++;
    const lead = raw.length - raw.replace(/^[ \t]+/, '').length;
    if (raw.slice(0, lead).includes('\t')) throw new PolicyError(`line ${n}: tabs are not allowed for indentation`);
    if (raw.trim() === '---' || raw.trim() === '...') {
      if (lines.length) throw new PolicyError(`line ${n}: multiple documents are not supported`);
      continue;
    }
    const body = stripComment(raw, n);
    if (body.trim()) lines.push([body.length - body.replace(/^ +/, '').length, body.trim(), n]);
  }
  if (!lines.length) throw new PolicyError('empty policy file');

  const block = (i: number, indent: number): [Value, number] => {
    const [ind, content, ln] = lines[i]!;
    if (ind !== indent) throw new PolicyError(`line ${ln}: unexpected indentation`);
    return isItem(content) ? seq(i, indent) : mapping(i, indent);
  };

  const mapping = (i: number, indent: number, first: string | null = null): [Record<string, Value>, number] => {
    const out: Record<string, Value> = {};
    while (i < lines.length) {
      let [ind, content, ln] = lines[i]!;
      if (first !== null) {
        content = first;
        first = null;
      } else if (ind < indent) break;
      else if (ind > indent) throw new PolicyError(`line ${ln}: unexpected indentation`);
      else if (isItem(content)) break;
      const m = KEY.exec(content);
      if (!m) throw new PolicyError(`line ${ln}: expected 'key: value'`);
      const key = keyOf(m[1]!, ln);
      if (Object.prototype.hasOwnProperty.call(out, key)) throw new PolicyError(`line ${ln}: duplicate key '${key}'`);
      const rest = content.slice(m[0].length);
      i++;
      if (rest.trim()) out[key] = scalar(rest, ln);
      else if (i < lines.length && (lines[i]![0] > indent || (lines[i]![0] === indent && isItem(lines[i]![1])))) {
        [out[key], i] = block(i, lines[i]![0]);
      } else out[key] = null;
    }
    return [out, i];
  };

  const seq = (i: number, indent: number): [Value[], number] => {
    const out: Value[] = [];
    while (i < lines.length) {
      const [ind, content, ln] = lines[i]!;
      if (ind !== indent || !isItem(content)) {
        if (ind > indent) throw new PolicyError(`line ${ln}: unexpected indentation`);
        break;
      }
      const rest = content.slice(1).replace(/^ +/, '');
      let item: Value;
      if (!rest) {
        i++;
        if (i < lines.length && lines[i]![0] > indent) [item, i] = block(i, lines[i]![0]);
        else item = null;
      } else if (KEY.test(rest)) {
        const col = indent + (content.length - rest.length);
        [item, i] = mapping(i, col, rest);
      } else {
        item = scalar(rest, ln);
        i++;
      }
      out.push(item);
    }
    return [out, i];
  };

  const [value, i] = block(0, lines[0]![0]);
  if (i !== lines.length) throw new PolicyError(`line ${lines[i]![2]}: unexpected content after the document`);
  return value;
}

// ---------------------------------------------------------------------------------------------- rule schema

export const MODES = ['observe', 'warn', 'block'] as const;
export type Mode = (typeof MODES)[number];
const OPS = ['<', '<=', '>', '>=', '==', '!='];
const CASE_SCOPED = new Set(['precedence', 'prohibition', 'freshness', 'repeat_cap', 'cost']);
const FIELDS: Record<string, [string[], string[]]> = {
  precedence: [['require', 'before'], []],
  prohibition: [['tool', 'after'], []],
  value: [['tool', 'field', 'op'], ['value', 'value_field']],
  freshness: [['tool', 'source', 'max_age'], []],
  repeat_cap: [['tool', 'max'], []],
  cost: [['metric', 'max'], []],
};
const COMMON = new Set(['id', 'type', 'mode', 'message', 'meta']);
const DURATION = /^([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)$/;
const UNIT_MS: Record<string, number> = { ms: 1, s: 1000, m: 60_000, h: 3_600_000 };

function durationMs(v: unknown, rid: string): number {
  const m = typeof v === 'string' ? DURATION.exec(v) : null;
  if (!m) throw new PolicyError(`rule ${rid}: max_age needs a unit, e.g. 120s, 500ms, 2m`);
  return Number(m[1]) * UNIT_MS[m[2]!]!;
}

function nonNegative(v: unknown, what: string, rid: string, integer = false): number {
  if (typeof v !== 'number' || v < 0 || (integer && !Number.isInteger(v))) throw new PolicyError(`rule ${rid}: ${what} must be a non-negative ${integer ? 'integer' : 'number'}`);
  return v;
}

export interface Rule {
  id: string;
  type: string;
  mode: Mode;
  spec: Record<string, Value>;
  message: string | null;
}

export function statement(r: Rule): string {
  const s = r.spec;
  switch (r.type) {
    case 'precedence': return `${s.require} must run before ${s.before}`;
    case 'prohibition': return `${s.tool} must never run after ${s.after}`;
    case 'value': return `${s.tool}.${s.field} must be ${s.op} ${'value_field' in s ? s.value_field : canonicalize(s.value)}`;
    case 'freshness': return `${s.source} result must be at most ${s.max_age} old when ${s.tool} runs`;
    case 'repeat_cap': return `${s.tool} at most ${s.max} times in a row`;
    default: return `at most ${s.max} ${s.metric} per case`;
  }
}

export interface Policy {
  rules: Rule[];
  version: string;
}

const isMap = (v: unknown): v is Record<string, Value> => v !== null && typeof v === 'object' && !Array.isArray(v);

/** Validate a parsed constraints document ({version: 1, rules: [...]}) into a Policy. */
export function loadPolicy(doc: Value): Policy {
  if (!isMap(doc) || Object.keys(doc).some((k) => k !== 'version' && k !== 'rules') || doc.version !== 1) throw new PolicyError('policy must be a mapping with version: 1 and rules');
  const raw = doc.rules ?? [];
  if (!Array.isArray(raw)) throw new PolicyError('rules must be a list');
  const rules: Rule[] = [];
  for (const r of raw) {
    if (!isMap(r)) throw new PolicyError('each rule must be a mapping');
    const rid = r.id;
    if (typeof rid !== 'string' || !rid) throw new PolicyError('each rule needs an id');
    if (rules.some((x) => x.id === rid)) throw new PolicyError(`rule ${rid} is declared twice`);
    const typ = r.type;
    if (typeof typ !== 'string' || !(typ in FIELDS)) throw new PolicyError(`rule ${rid}: type must be one of ${Object.keys(FIELDS).join(', ')}`);
    const [required, optional] = FIELDS[typ]!;
    const keys = Object.keys(r).filter((k) => !COMMON.has(k));
    const missing = required.filter((k) => !keys.includes(k)).sort();
    if (missing.length) throw new PolicyError(`rule ${rid}: missing ${missing.join(', ')}`);
    const unknown = keys.filter((k) => !required.includes(k) && !optional.includes(k)).sort();
    if (unknown.length) throw new PolicyError(`rule ${rid}: unknown field ${unknown.join(', ')}`);
    const mode = r.mode ?? 'observe';
    if (!MODES.includes(mode as Mode)) throw new PolicyError(`rule ${rid}: mode must be observe, warn or block`);
    const message = r.message ?? null;
    if (message !== null && (typeof message !== 'string' || !message)) throw new PolicyError(`rule ${rid}: message must be a non-empty string`);
    const spec: Record<string, Value> = {};
    for (const k of keys) spec[k] = r[k]!;
    for (const k of ['require', 'before', 'tool', 'after', 'source', 'field', 'value_field']) {
      if (k in spec && (typeof spec[k] !== 'string' || !spec[k])) throw new PolicyError(`rule ${rid}: ${k} must be a non-empty string`);
    }
    if (typ === 'value') {
      if (!OPS.includes(spec.op as string)) throw new PolicyError(`rule ${rid}: op must be one of ${OPS.join(' ')}`);
      if (('value' in spec) === ('value_field' in spec)) throw new PolicyError(`rule ${rid}: give exactly one of value or value_field`);
      if ('value' in spec && (spec.value === null || typeof spec.value === 'object')) throw new PolicyError(`rule ${rid}: value must be a number, string or boolean`);
    } else if (typ === 'freshness') durationMs(spec.max_age, rid);
    else if (typ === 'repeat_cap') {
      nonNegative(spec.max, 'max', rid, true);
      if ((spec.max as number) < 1) throw new PolicyError(`rule ${rid}: max must be at least 1`);
    } else if (typ === 'cost') {
      if (spec.metric !== 'tokens' && spec.metric !== 'spend') throw new PolicyError(`rule ${rid}: metric must be tokens or spend`);
      nonNegative(spec.max, 'max', rid);
    }
    rules.push({ id: rid, type: typ, mode: mode as Mode, spec, message: message as string | null });
  }
  const version = 'p_' + createHash('sha256').update(canonicalize(doc), 'utf8').digest('hex').slice(0, 16);
  return { rules, version };
}

export function loadPolicyText(text: string): Policy {
  return loadPolicy(parseYaml(text));
}

// ---------------------------------------------------------------------------------------------- evaluation

export interface Execution {
  tool: string;
  end_ms: number | null; // null while running
}

export interface Decision {
  decision: 'allow' | 'warn' | 'block';
  rule_id: string | null;
  violations: string[];
  unscoped: boolean;
  message: string | null;
}

const isNum = (x: unknown): x is number => typeof x === 'number';

/** null when the operands cannot be compared (the rule is then not evaluated). */
function compare(a: unknown, op: string, b: unknown): boolean | null {
  if (isNum(a) && isNum(b)) return { '<': a < b, '<=': a <= b, '>': a > b, '>=': a >= b, '==': a === b, '!=': a !== b }[op]!;
  if ((op === '==' || op === '!=') && typeof a === typeof b && (typeof a === 'string' || typeof a === 'boolean')) return op === '==' ? a === b : a !== b;
  return null;
}

/** Decide for one tool call. `history` is this case's earlier executions, or null when the call has no case. */
export function evaluate(policy: Policy, o: { tool: string; values: Record<string, unknown>; history: Execution[] | null; now_ms: number; tokens: number }): Decision {
  const violated: Rule[] = [];
  let unscoped = false;
  const hist = o.history ?? [];
  for (const r of policy.rules) {
    const s = r.spec;
    const applies = r.type === 'precedence' ? s.before === o.tool : r.type === 'cost' || s.tool === o.tool;
    if (!applies) continue;
    if (CASE_SCOPED.has(r.type) && o.history === null) {
      unscoped = true;
      continue;
    }
    let bad = false;
    if (r.type === 'precedence') bad = !hist.some((e) => e.tool === s.require);
    else if (r.type === 'prohibition') bad = hist.some((e) => e.tool === s.after);
    else if (r.type === 'value') {
      const f = s.field as string;
      if (!(f in o.values)) continue;
      if ('value_field' in s && !((s.value_field as string) in o.values)) continue;
      const rhs = 'value_field' in s ? o.values[s.value_field as string] : s.value;
      const ok = compare(o.values[f], s.op as string, rhs);
      if (ok === null) continue;
      bad = !ok;
    } else if (r.type === 'freshness') {
      const ends = hist.filter((e) => e.tool === s.source).map((e) => e.end_ms);
      if (!ends.length || ends[ends.length - 1] === null) continue;
      bad = o.now_ms - (ends[ends.length - 1] as number) > durationMs(s.max_age, r.id);
    } else if (r.type === 'repeat_cap') {
      let run = 0;
      for (let k = hist.length - 1; k >= 0 && hist[k]!.tool === o.tool; k--) run++;
      bad = run >= (s.max as number);
    } else if (r.type === 'cost') {
      if (s.metric !== 'tokens') continue; // spend needs prices: evaluated by the backend only
      bad = o.tokens > (s.max as number);
    }
    if (bad) violated.push(r);
  }
  const strongest = violated.reduce((m, r) => Math.max(m, MODES.indexOf(r.mode)), 0);
  const decision = strongest ? (MODES[strongest] as 'warn' | 'block') : 'allow';
  const lead = strongest ? violated.find((r) => MODES.indexOf(r.mode) === strongest)! : null;
  let message: string | null = null;
  if (lead) message = lead.message ?? (decision === 'block' ? `Blocked by policy rule ${lead.id}: ${statement(lead)}` : `Policy rule ${lead.id}: ${statement(lead)}`);
  return { decision, rule_id: lead?.id ?? null, violations: violated.map((r) => r.id), unscoped, message };
}

/** Thrown by withStep('tool', ...) when a rule in block mode refuses the call. Return `payload` to the model. */
export class Blocked extends Error {
  override name = 'Blocked';
  constructor(readonly ruleId: string, message: string) {
    super(message);
  }

  get payload(): { error: string; rule_id: string; message: string } {
    return { error: 'blocked_by_policy', rule_id: this.ruleId, message: this.message };
  }
}

// ---------------------------------------------------------------------------------------------- runtime state

interface CaseState {
  touched: number;
  executions: Execution[];
  tokens: number;
}

const nowS = (): number => performance.now() / 1000;

/** Holds the loaded policy and each explicit case's history. */
export class Gate {
  static MAX_CASES = 10_000;
  static TTL_S = 1800;
  static RELOAD_EVERY_S = 1;
  /** Seconds between file checks; per instance so tests can shorten it on the live runtime. */
  reloadEveryS = Gate.RELOAD_EVERY_S;
  policy: Policy;
  private cases = new Map<string, CaseState>();
  private mtime: bigint;
  private checked = nowS();

  constructor(readonly path: string, private readonly onError: () => void = () => {}) {
    this.mtime = statSync(path, { bigint: true }).mtimeNs;
    this.policy = loadPolicyText(readFileSync(path, 'utf8'));
  }

  private maybeReload(): void {
    const now = nowS();
    if (now - this.checked < this.reloadEveryS) return;
    this.checked = now;
    try {
      const mtime = statSync(this.path, { bigint: true }).mtimeNs;
      if (mtime === this.mtime) return;
      const policy = loadPolicyText(readFileSync(this.path, 'utf8'));
      this.policy = policy;
      this.mtime = mtime;
    } catch {
      this.onError(); // keep enforcing the last valid policy
    }
  }

  private state(caseKey: string): CaseState {
    const now = nowS();
    for (const [k, st] of this.cases) {
      if (now - st.touched <= Gate.TTL_S && this.cases.size < Gate.MAX_CASES) break;
      this.cases.delete(k);
    }
    const st = this.cases.get(caseKey) ?? { touched: now, executions: [], tokens: 0 };
    this.cases.delete(caseKey);
    st.touched = now;
    this.cases.set(caseKey, st);
    return st;
  }

  check(caseKey: string | null, tool: string, values: Record<string, unknown>): [Decision, Execution | null, string] {
    this.maybeReload();
    const st = caseKey ? this.state(caseKey) : null;
    const d = evaluate(this.policy, { tool, values, history: st ? st.executions : null, now_ms: performance.now(), tokens: st ? st.tokens : 0 });
    let ex: Execution | null = null;
    if (d.decision !== 'block' && st) {
      ex = { tool, end_ms: null };
      st.executions.push(ex);
    }
    return [d, ex, this.policy.version];
  }

  finish(ex: Execution | null): void {
    if (ex) ex.end_ms = performance.now();
  }

  addTokens(caseKey: string, n: number): void {
    this.state(caseKey).tokens += n;
  }
}
