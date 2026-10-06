// In-process redaction policies. Redaction always precedes hashing.
import { POLICY, type PolicyRule } from './contract.js';

export const FAILURE_MARKER = POLICY.failure_marker;
export const SENSITIVE_KEYS = new Set(POLICY.sensitive_keys.map((k) => k.toLowerCase()));
export const SENSITIVE_REPLACEMENT = POLICY.sensitive_key_replacement;

const isDigit = (c: string): boolean => c >= '0' && c <= '9';

function luhn(text: string): boolean {
  const digits = [...text].filter(isDigit).map(Number);
  if (digits.length < 13 || digits.length > 19) return false;
  let total = 0;
  digits.reverse().forEach((d, i) => {
    if (i % 2 === 1) {
      d *= 2;
      if (d > 9) d -= 9;
    }
    total += d;
  });
  return total % 10 === 0;
}

function digits10to13(text: string): boolean {
  const n = [...text].filter(isDigit).length;
  return n >= 10 && n <= 13;
}

const VALIDATORS: Record<string, (s: string) => boolean> = { luhn, digits_10_13: digits10to13 };

interface Rule {
  regex: RegExp;
  prefilter: RegExp | null;
  marker: string;
  validator?: (s: string) => boolean;
  prefixGroup: boolean;
}

function compile(rules: PolicyRule[]): Rule[] {
  return rules.map((r) => ({
    regex: new RegExp(r.pattern, 'g' + (r.flags?.includes('i') ? 'i' : '')),
    prefilter: r.prefilter ? new RegExp(r.prefilter, r.flags?.includes('i') ? 'i' : '') : null,
    marker: r.marker,
    validator: r.validator ? VALIDATORS[r.validator] : undefined,
    prefixGroup: !!r.prefix_group,
  }));
}

const DEFAULT_RULES = compile(POLICY.rules);

export function defaultRedact(text: string): string {
  for (const rule of DEFAULT_RULES) {
    if (rule.prefilter && !rule.prefilter.test(text)) continue;
    text = text.replace(rule.regex, (whole: string, ...groups: unknown[]) => {
      if (rule.validator && !rule.validator(whole)) return whole;
      if (rule.prefixGroup) return String(groups[0]) + rule.marker;
      return rule.marker;
    });
  }
  return text;
}

export type RedactFn = (text: string) => string;

export const MEMO_MAX_BYTES = 8 << 20;
export const MEMO_MAX_ENTRIES = 50_000;
export const MEMO_MAX_ITEM_CHARS = 64 << 10;
const memoSize = (value: string, out: string): number => value.length + out.length + 200;

export class Redactor {
  errors = 0;
  memoBytes = 0;
  private memo = new Map<string, string>();

  constructor(readonly policy: string, readonly fn: RedactFn | null, readonly memoMaxBytes = MEMO_MAX_BYTES) {}

  text(value: string): [string, boolean] {
    if (this.fn === null || !value) return [value, false];
    let cached = this.memo.get(value);
    if (cached === undefined) {
      try {
        const out = this.fn(value);
        if (typeof out !== 'string') throw new TypeError('redactor must return a string');
        cached = out;
      } catch {
        this.errors++;
        return [FAILURE_MARKER, true];
      }
      if (value.length <= MEMO_MAX_ITEM_CHARS) {
        this.memo.set(value, cached);
        this.memoBytes += memoSize(value, cached);
        while (this.memo.size && (this.memo.size > MEMO_MAX_ENTRIES || this.memoBytes > this.memoMaxBytes)) {
          const [k, v] = this.memo.entries().next().value as [string, string];
          this.memo.delete(k);
          this.memoBytes -= memoSize(k, v);
        }
      }
    }
    return [cached, cached !== value];
  }

  /** Redact string leaves; values under sensitive keys become a fixed marker. */
  jsonValue(value: unknown, keys = true): [unknown, boolean] {
    if (typeof value === 'string') return this.text(value);
    if (Array.isArray(value)) {
      let changed = false;
      const out = value.map((item) => {
        const [v, c] = this.jsonValue(item, keys);
        changed ||= c;
        return v;
      });
      return [out, changed];
    }
    // `constructor` is valid provider JSON data, not a trustworthy type tag.
    if (value !== null && typeof value === 'object' &&
        (Object.getPrototypeOf(value) === Object.prototype || Object.getPrototypeOf(value) === null)) {
      let changed = false;
      const out: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(value)) {
        let nv: unknown;
        if (keys && this.fn !== null && SENSITIVE_KEYS.has(k.toLowerCase()) && v !== null) {
          if (v !== SENSITIVE_REPLACEMENT) changed = true;
          nv = SENSITIVE_REPLACEMENT;
        } else {
          const [x, c] = this.jsonValue(v, keys);
          changed ||= c;
          nv = x;
        }
        Object.defineProperty(out, k, { value: nv, enumerable: true, writable: true, configurable: true });
      }
      return [out, changed];
    }
    return [value, false];
  }
}

export function makeRedactor(fn: RedactFn | 'default' | null, policy: string | null | undefined): Redactor {
  if (fn === 'default') return new Redactor(policy || 'default-v1', defaultRedact);
  if (fn === null) return new Redactor(policy || 'none', null);
  if (!policy) throw new Error('custom redact function requires a versioned redaction policy');
  return new Redactor(policy, fn);
}
