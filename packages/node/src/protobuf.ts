// Minimal OTLP protobuf encoder (traces + logs requests) and partial_success decoder.
import { FIELDS, SCHEMA_VERSION } from './contract.js';
import type { Content } from './providers.js';
import { contentBytes } from './providers.js';
import type { Attrs, SpanRecord } from './schema.js';

const TYPES = new Map<string, string>();
for (const section of ['resource', 'span_common', 'llm', 'tool'] as const) for (const [k, s] of Object.entries(FIELDS[section])) TYPES.set(k, s.type);
for (const [k, s] of Object.entries(FIELDS.content.attributes)) TYPES.set(k, s.type);

class Writer {
  private parts: Uint8Array[] = [];
  private len = 0;

  private push(b: Uint8Array): void {
    this.parts.push(b);
    this.len += b.length;
  }

  varint(v: bigint | number): void {
    let x = BigInt.asUintN(64, BigInt(v));
    const out: number[] = [];
    while (x > 0x7fn) {
      out.push(Number(x & 0x7fn) | 0x80);
      x >>= 7n;
    }
    out.push(Number(x));
    this.push(Uint8Array.from(out));
  }

  tag(field: number, wire: number): void {
    this.varint((field << 3) | wire);
  }

  bytes(field: number, b: Uint8Array): void {
    this.tag(field, 2);
    this.varint(b.length);
    this.push(b);
  }

  string(field: number, s: string): void {
    this.bytes(field, Buffer.from(s, 'utf8'));
  }

  message(field: number, w: Writer): void {
    this.bytes(field, w.finish());
  }

  fixed64(field: number, v: bigint): void {
    this.tag(field, 1);
    const b = Buffer.alloc(8);
    b.writeBigUInt64LE(BigInt.asUintN(64, v));
    this.push(b);
  }

  double(field: number, v: number): void {
    this.tag(field, 1);
    const b = Buffer.alloc(8);
    b.writeDoubleLE(v);
    this.push(b);
  }

  finish(): Uint8Array {
    return Buffer.concat(this.parts, this.len);
  }
}

function anyValue(key: string, v: unknown): Writer {
  const t = TYPES.get(key) ?? 'string';
  const w = new Writer();
  if (t === 'bool') {
    w.tag(2, 0);
    w.varint(v ? 1 : 0);
  } else if (t === 'int') {
    w.tag(3, 0);
    w.varint(BigInt(Math.trunc(Number(v))));
  } else if (t === 'number') w.double(4, Number(v));
  else if (t.endsWith('_array')) {
    const arr = new Writer();
    for (const item of v as unknown[]) {
      const iv = new Writer();
      iv.string(1, String(item));
      arr.message(1, iv);
    }
    w.message(5, arr);
  } else w.string(1, String(v));
  return w;
}

function keyValues(parent: Writer, field: number, attrs: Attrs | Record<string, unknown>): void {
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined) continue;
    const kv = new Writer();
    kv.string(1, k);
    kv.message(2, anyValue(k, v));
    parent.message(field, kv);
  }
}

function resourceMsg(resource: Record<string, unknown>): Writer {
  const r = new Writer();
  keyValues(r, 1, resource);
  return r;
}

function scopeMsg(version: string): Writer {
  const s = new Writer();
  s.string(1, 'aelio');
  s.string(2, version);
  return s;
}

const hex = (s: string): Uint8Array => Buffer.from(s, 'hex');

export function encodeSpans(resource: Record<string, unknown>, spans: SpanRecord[], sdkVersion: string): Uint8Array {
  const ss = new Writer();
  ss.message(1, scopeMsg(sdkVersion));
  for (const s of spans) {
    const w = new Writer();
    w.bytes(1, hex(s.trace_id));
    w.bytes(2, hex(s.span_id));
    if (s.parent_span_id) w.bytes(4, hex(s.parent_span_id));
    w.string(5, s.name);
    w.tag(6, 0);
    w.varint(s.kind ?? 1);
    w.fixed64(7, s.start_ns);
    w.fixed64(8, s.end_ns);
    keyValues(w, 9, s.attributes);
    const st = new Writer();
    if (s.status === 'ERROR') {
      if (s.status_message) st.string(2, s.status_message);
      st.tag(3, 0);
      st.varint(2);
    }
    w.message(15, st);
    ss.message(2, w);
  }
  const rs = new Writer();
  rs.message(1, resourceMsg(resource));
  rs.message(2, ss);
  const req = new Writer();
  req.message(1, rs);
  return req.finish();
}

export function contentAttrs(c: Content): Attrs {
  return {
    'aelio.content.hash': c.hash,
    'aelio.content.kind': c.kind,
    'aelio.content.redacted': c.redacted,
    'aelio.content.bytes': contentBytes(c),
    'aelio.schema_version': SCHEMA_VERSION,
  };
}

export function encodeLogs(resource: Record<string, unknown>, contents: Content[], sdkVersion: string, nowNs: bigint): Uint8Array {
  const sl = new Writer();
  sl.message(1, scopeMsg(sdkVersion));
  for (const c of contents) {
    const w = new Writer();
    w.fixed64(1, nowNs);
    const body = new Writer();
    body.string(1, c.body);
    w.message(5, body);
    keyValues(w, 6, contentAttrs(c));
    w.fixed64(11, nowNs);
    w.string(12, FIELDS.content.event_name);
    sl.message(2, w);
  }
  const rl = new Writer();
  rl.message(1, resourceMsg(resource));
  rl.message(2, sl);
  const req = new Writer();
  req.message(1, rl);
  return req.finish();
}

class Reader {
  pos = 0;
  constructor(readonly b: Uint8Array) {}

  varint(): bigint {
    let shift = 0n;
    let out = 0n;
    for (let i = 0; i < 10; i++) {
      if (this.pos >= this.b.length) throw new Error('truncated varint');
      const byte = this.b[this.pos++]!;
      out |= BigInt(byte & 0x7f) << shift;
      if (!(byte & 0x80)) return out;
      shift += 7n;
    }
    throw new Error('varint too long');
  }

  skip(wire: number): void {
    if (wire === 0) this.varint();
    else if (wire === 1) this.advance(8);
    else if (wire === 2) this.advance(Number(this.varint()));
    else if (wire === 5) this.advance(4);
    else throw new Error(`unsupported wire type ${wire}`);
  }

  advance(n: number): void {
    if (n < 0 || this.pos + n > this.b.length) throw new Error('truncated field');
    this.pos += n;
  }

  sub(): Reader {
    const n = Number(this.varint());
    const start = this.pos;
    this.advance(n);
    return new Reader(this.b.subarray(start, start + n));
  }

  get done(): boolean {
    return this.pos >= this.b.length;
  }
}

/** Rejected record count from an Export*ServiceResponse; null when the bytes are malformed. */
export function rejectedCount(body: Uint8Array): number | null {
  try {
    const r = new Reader(body);
    let rejected = 0;
    while (!r.done) {
      const key = Number(r.varint());
      const field = key >>> 3;
      const wire = key & 7;
      if (field === 1 && wire === 2) {
        const ps = r.sub();
        while (!ps.done) {
          const k2 = Number(ps.varint());
          if (k2 >>> 3 === 1 && (k2 & 7) === 0) rejected = Number(BigInt.asIntN(64, ps.varint()));
          else ps.skip(k2 & 7);
        }
      } else r.skip(wire);
    }
    return rejected;
  } catch {
    return null;
  }
}
