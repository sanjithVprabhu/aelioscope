// RFC 8785 (JCS) canonical JSON, strict/lenient parsing and Aelio hash identities.
import { createHash } from 'node:crypto';

export const MAX_SAFE_INTEGER = Number.MAX_SAFE_INTEGER;
export const CHAIN_ROOT = 'h_root';

export class CanonicalError extends Error {
  override name = 'CanonicalError';
}

/** Integer literal outside the interoperable range, kept as text so it is never silently rounded. */
export class UnsafeInteger {
  constructor(readonly text: string) {}
}

/** An integral float literal (e.g. `5.0`, `1e300`) from a lenient parse; Python keeps these as float, not int. */
export class PyFloat {
  constructor(readonly v: number) {}
  valueOf(): number {
    return this.v;
  }
}

export type Json = null | boolean | number | string | UnsafeInteger | PyFloat | Json[] | { [k: string]: Json };

const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

interface ParseOptions {
  /** Python json.loads semantics: duplicate keys last-wins, NaN/Infinity literals, exact big ints. */
  lenient: boolean;
}

class Parser {
  i = 0;
  constructor(readonly s: string, readonly o: ParseOptions) {}

  fail(msg: string): never {
    throw new CanonicalError(`${msg} at offset ${this.i}`);
  }

  ws(): void {
    const s = this.s;
    while (this.i < s.length) {
      const c = s.charCodeAt(this.i);
      if (c === 0x20 || c === 0x09 || c === 0x0a || c === 0x0d) this.i++;
      else break;
    }
  }

  value(): Json {
    this.ws();
    const s = this.s;
    const c = s[this.i];
    if (c === '{') return this.object();
    if (c === '[') return this.array();
    if (c === '"') return this.string();
    if (c === 't' && s.startsWith('true', this.i)) { this.i += 4; return true; }
    if (c === 'f' && s.startsWith('false', this.i)) { this.i += 5; return false; }
    if (c === 'n' && s.startsWith('null', this.i)) { this.i += 4; return null; }
    if (c === 'N' && s.startsWith('NaN', this.i)) return this.constant('NaN', NaN);
    if (c === 'I' && s.startsWith('Infinity', this.i)) return this.constant('Infinity', Infinity);
    if (c === '-' && s.startsWith('-Infinity', this.i)) return this.constant('-Infinity', -Infinity);
    if (c === '-' || (c !== undefined && c >= '0' && c <= '9')) return this.number();
    return this.fail('unexpected token');
  }

  constant(name: string, v: number): number {
    if (!this.o.lenient) this.fail(`non-finite JSON constant ${name}`);
    this.i += name.length;
    return v;
  }

  number(): Json {
    const m = /^-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?/.exec(this.s.slice(this.i, this.i + 400));
    if (!m) this.fail('invalid number');
    this.i += m[0].length;
    const text = m[0];
    if (m[1] === undefined && m[2] === undefined) {
      const n = Number(text);
      if (Math.abs(n) > MAX_SAFE_INTEGER) {
        if (this.o.lenient) return new UnsafeInteger(text);
        this.fail('integer outside interoperable range');
      }
      return n === 0 ? 0 : n;
    }
    const f = Number(text);
    return this.o.lenient && Number.isInteger(f) ? new PyFloat(f) : f;
  }

  string(): string {
    const s = this.s;
    this.i++;
    let out = '';
    let start = this.i;
    for (;;) {
      if (this.i >= s.length) this.fail('unterminated string');
      const c = s.charCodeAt(this.i);
      if (c === 0x22) {
        out += s.slice(start, this.i);
        this.i++;
        return out;
      }
      if (c < 0x20) this.fail('invalid control character in string');
      if (c === 0x5c) {
        out += s.slice(start, this.i);
        const e = s[this.i + 1];
        this.i += 2;
        switch (e) {
          case '"': out += '"'; break;
          case '\\': out += '\\'; break;
          case '/': out += '/'; break;
          case 'b': out += '\b'; break;
          case 'f': out += '\f'; break;
          case 'n': out += '\n'; break;
          case 'r': out += '\r'; break;
          case 't': out += '\t'; break;
          case 'u': {
            const hex = s.slice(this.i, this.i + 4);
            if (!/^[0-9a-fA-F]{4}$/.test(hex)) this.fail('invalid \\u escape');
            out += String.fromCharCode(parseInt(hex, 16));
            this.i += 4;
            break;
          }
          default: this.fail('invalid escape');
        }
        start = this.i;
        continue;
      }
      this.i++;
    }
  }

  array(): Json[] {
    this.i++;
    const out: Json[] = [];
    this.ws();
    if (this.s[this.i] === ']') { this.i++; return out; }
    for (;;) {
      out.push(this.value());
      this.ws();
      const c = this.s[this.i++];
      if (c === ']') return out;
      if (c !== ',') this.fail('expected , or ]');
    }
  }

  object(): { [k: string]: Json } {
    this.i++;
    const out: { [k: string]: Json } = {};
    this.ws();
    if (this.s[this.i] === '}') { this.i++; return out; }
    for (;;) {
      this.ws();
      if (this.s[this.i] !== '"') this.fail('expected string key');
      const k = this.string();
      this.ws();
      if (this.s[this.i++] !== ':') this.fail('expected :');
      const v = this.value();
      if (Object.prototype.hasOwnProperty.call(out, k)) {
        if (!this.o.lenient) this.fail('duplicate object key');
      }
      Object.defineProperty(out, k, { value: v, enumerable: true, writable: true, configurable: true });
      this.ws();
      const c = this.s[this.i++];
      if (c === '}') return out;
      if (c !== ',') this.fail('expected , or }');
    }
  }

  parse(): Json {
    const v = this.value();
    this.ws();
    if (this.i !== this.s.length) this.fail('extra data');
    return v;
  }
}

const UTF8 = new TextDecoder('utf-8', { fatal: true });

export function toText(input: string | Uint8Array): string {
  return typeof input === 'string' ? input : UTF8.decode(input);
}

/** Strict: rejects duplicate keys, NaN/Infinity, unsafe integer literals. */
export function strictLoads(input: string | Uint8Array): Json {
  return new Parser(toText(input), { lenient: false }).parse();
}

// Tokens where native JSON.parse would diverge from Python json.loads: unsafe integers and any literal with >15
// significant characters, exponents, integral float literals (`1.0`), integer `-0`. Conservative: string contents
// that merely look like these only cost the slower exact parser.
const NATIVE_DIVERGES = /[0-9][0-9.]{15,}|[0-9][eE]|\.[0-9]*0(?![0-9])|-0(?![.0-9])/;

/** Python `json.loads` compatible parse used for provider bodies (parity with the Python SDK). */
export function pyLoads(input: string | Uint8Array): Json {
  const text = toText(input);
  if (!NATIVE_DIVERGES.test(text)) {
    try {
      return JSON.parse(text) as Json;
    } catch {
      // NaN/Infinity literals and malformed input go through the exact parser (same values and errors).
    }
  }
  return new Parser(text, { lenient: true }).parse();
}

function esNumber(x: number): string {
  if (!Number.isFinite(x)) throw new CanonicalError('non-finite number');
  if (Number.isInteger(x) && Math.abs(x) > MAX_SAFE_INTEGER && Math.abs(x) < 1e21) {
    throw new CanonicalError('number prints as an unsafe integer');
  }
  return Object.is(x, -0) ? '0' : String(x);
}

function checkStr(s: string): void {
  if (LONE_SURROGATE.test(s)) throw new CanonicalError('invalid Unicode (lone surrogate)');
}

function ser(v: unknown, out: string[]): void {
  if (v === null) out.push('null');
  else if (v === true) out.push('true');
  else if (v === false) out.push('false');
  else if (typeof v === 'number') out.push(esNumber(v));
  else if (v instanceof PyFloat) out.push(esNumber(v.v));
  else if (typeof v === 'string') {
    checkStr(v);
    out.push(JSON.stringify(v));
  } else if (v instanceof UnsafeInteger) {
    throw new CanonicalError('integer outside interoperable range');
  } else if (Array.isArray(v)) {
    out.push('[');
    v.forEach((item, i) => {
      if (i) out.push(',');
      ser(item, out);
    });
    out.push(']');
  } else if (typeof v === 'object') {
    const keys = Object.keys(v as object);
    for (const k of keys) checkStr(k);
    keys.sort();
    out.push('{');
    keys.forEach((k, i) => {
      if (i) out.push(',');
      out.push(JSON.stringify(k), ':');
      ser((v as Record<string, unknown>)[k], out);
    });
    out.push('}');
  } else {
    throw new CanonicalError(`unsupported JSON type ${typeof v}`);
  }
}

export function canonicalize(v: unknown): string {
  const out: string[] = [];
  ser(v, out);
  return out.join('');
}

export function sha32(data: string | Uint8Array): string {
  return createHash('sha256').update(data).digest('hex').slice(0, 32);
}

export function contentHash(body: string): string {
  return 'c_' + sha32(Buffer.from(body, 'utf8'));
}

export function chainNext(previous: string, chash: string): string {
  return 'h_' + sha32(`${previous}:${chash}`);
}

export function rollingChain(hashes: string[]): string[] {
  const out: string[] = [];
  let prev = CHAIN_ROOT;
  for (const h of hashes) {
    prev = chainNext(prev, h);
    out.push(prev);
  }
  return out;
}

export function mediaRef(reference: string): string {
  return 'r_' + sha32(Buffer.from(reference, 'utf8'));
}

export function explicitCaseId(key: string, environment: string | null | undefined, serviceName: string): string {
  return sha32(Buffer.from(canonicalize({ case_key: key, environment: environment ?? '', service_name: serviceName }), 'utf8'));
}

export function isCanonical(body: string): boolean {
  try {
    return canonicalize(strictLoads(body)) === body;
  } catch {
    return false;
  }
}

export function utf8Length(s: string): number {
  return Buffer.byteLength(s, 'utf8');
}
