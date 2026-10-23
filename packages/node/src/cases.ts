// Serial case assignment and pending-tool state (owned by the single worker).
import { randomBytes } from 'node:crypto';

type Reason = 'ttl' | 'capacity';

export class BoundedTTLMap<K, V> {
  private d = new Map<string, { t: number; k: K; v: V }>();
  bytes = 0;
  evicted: [K, V, Reason][] = [];

  constructor(public maxEntries: number, public maxBytes: number, public ttlS: number, private clock: () => number, private keyOf: (k: K) => string = (k) => JSON.stringify(k), private size: (k: K, v: V) => number = () => 256) {}

  get length(): number {
    return this.d.size;
  }

  get(key: K): V | undefined {
    const ks = this.keyOf(key);
    const item = this.d.get(ks);
    if (!item) return undefined;
    if (this.clock() - item.t > this.ttlS) {
      this.remove(ks, 'ttl');
      return undefined;
    }
    return item.v;
  }

  set(key: K, value: V): void {
    const ks = this.keyOf(key);
    const old = this.d.get(ks);
    if (old) {
      this.bytes -= this.size(old.k, old.v);
      this.d.delete(ks);
    }
    this.d.set(ks, { t: this.clock(), k: key, v: value });
    this.bytes += this.size(key, value);
    while (this.d.size && (this.d.size > this.maxEntries || this.bytes > this.maxBytes)) {
      this.remove(this.d.keys().next().value as string, 'capacity');
    }
  }

  pop(key: K): V | undefined {
    const ks = this.keyOf(key);
    const item = this.d.get(ks);
    if (!item) return undefined;
    this.d.delete(ks);
    this.bytes -= this.size(item.k, item.v);
    return item.v;
  }

  private remove(ks: string, reason: Reason): void {
    const item = this.d.get(ks)!;
    this.d.delete(ks);
    this.bytes -= this.size(item.k, item.v);
    this.evicted.push([item.k, item.v, reason]);
  }

  expire(): void {
    const now = this.clock();
    for (const [ks, item] of this.d) {
      if (now - item.t <= this.ttlS) break;
      this.remove(ks, 'ttl');
    }
  }

  drainEvicted(): [K, V, Reason][] {
    const out = this.evicted;
    this.evicted = [];
    return out;
  }

  items(): [K, V][] {
    return [...this.d.values()].map((i) => [i.k, i.v]);
  }
}

export function newTraceId(): string {
  for (;;) {
    const t = randomBytes(16).toString('hex');
    if (t !== '0'.repeat(32)) return t;
  }
}

export function newSpanId(): string {
  for (;;) {
    const s = randomBytes(8).toString('hex');
    if (s !== '0'.repeat(16)) return s;
  }
}

export interface Assignment {
  caseId: string;
  source: string;
  confidence: number;
}

export interface PendingTool {
  caseId: string;
  spanId: string;
  callId: string;
  name: string;
  callMessage: string;
  startNs: bigint;
  source: string;
  confidence: number;
  caseKey: string | null;
  workflow?: string | null;
  userHash?: string | null;
  /** Canonical JSON of allowlisted call arguments. */
  values?: string | null;
}

// Per-entry byte estimates calibrated against measured V8/CPython retention (bench/retained.mjs).
const caseSetSize = <K>(_k: K, v: Set<string>): number => 576 + 96 * v.size;
const pendingSize = <K>(_k: K, t: PendingTool): number => 560 + t.name.length + t.callId.length + (t.caseKey?.length ?? 0);

export class CaseTracker {
  chains: BoundedTTLMap<[string, string], Set<string>>;
  responses: BoundedTTLMap<[string, string], Set<string>>;
  failed: BoundedTTLMap<string, Set<string>>;
  pending: BoundedTTLMap<[string, string, string], PendingTool>;
  /** Open manual step span id -> assignment and case key of the first span recorded inside it. */
  steps: BoundedTTLMap<string, [Assignment, string | null]>;

  constructor(readonly clock: () => number, readonly retryTtlS = 120, readonly toolTtlS = 300, readonly chainTtlS = 1800) {
    this.chains = new BoundedTTLMap(50_000, 8 << 20, chainTtlS, clock, undefined, caseSetSize);
    this.responses = new BoundedTTLMap(50_000, 8 << 20, chainTtlS, clock, undefined, caseSetSize);
    this.failed = new BoundedTTLMap(10_000, 8 << 20, retryTtlS, clock, (k) => k, caseSetSize);
    this.pending = new BoundedTTLMap(50_000, 16 << 20, toolTtlS, clock, undefined, pendingSize);
    this.steps = new BoundedTTLMap(50_000, 8 << 20, toolTtlS, clock, (k) => k);
  }

  noteStepCase(stepSpanId: string, assign: Assignment, caseKey: string | null): void {
    if (this.steps.get(stepSpanId) === undefined) this.steps.set(stepSpanId, [assign, caseKey]);
  }

  takeStepCase(stepSpanId: string): [Assignment, string | null] | undefined {
    return this.steps.pop(stepSpanId);
  }

  /** Sets are capped at two IDs: assignment only distinguishes one case from ambiguous. */
  private static add<K>(m: BoundedTTLMap<K, Set<string>>, key: K, caseId: string): void {
    const cur = m.get(key);
    if (cur && (cur.has(caseId) || cur.size >= 2)) {
      m.set(key, cur);
      return;
    }
    const s = new Set(cur ?? []);
    s.add(caseId);
    m.set(key, s);
  }

  assign(o: { explicitCaseId: string | null; scope: string; fingerprint: string; retryAttempt: number | null; previousResponseId: string | null; parent: string | null }): Assignment {
    if (o.explicitCaseId) return { caseId: o.explicitCaseId, source: 'explicit', confidence: 1.0 };
    const failed = this.failed.get(o.fingerprint);
    if (failed && failed.size) {
      if (failed.size === 1) return { caseId: [...failed][0]!, source: 'retry', confidence: (o.retryAttempt ?? 0) > 0 ? 1.0 : 0.9 };
      return { caseId: newTraceId(), source: 'ambiguous', confidence: 0.0 };
    }
    if (o.previousResponseId) {
      const c = this.responses.get([o.scope, o.previousResponseId]);
      if (c && c.size) {
        if (c.size === 1) return { caseId: [...c][0]!, source: 'response_chain', confidence: 1.0 };
        return { caseId: newTraceId(), source: 'ambiguous', confidence: 0.0 };
      }
    }
    if (o.parent) {
      const c = this.chains.get([o.scope, o.parent]);
      if (c && c.size) {
        if (c.size === 1) return { caseId: [...c][0]!, source: 'prefix_chain', confidence: 1.0 };
        return { caseId: newTraceId(), source: 'ambiguous', confidence: 0.0 };
      }
    }
    if (!o.parent && !o.previousResponseId) return { caseId: newTraceId(), source: 'new', confidence: 1.0 };
    return { caseId: newTraceId(), source: 'unmatched_continuation', confidence: 0.6 };
  }

  registerSuccess(o: { scope: string; caseId: string; fingerprint: string; chainSelves: string[]; responseId: string | null }): void {
    this.failed.pop(o.fingerprint);
    for (const h of o.chainSelves) CaseTracker.add(this.chains, [o.scope, h] as [string, string], o.caseId);
    if (o.responseId) CaseTracker.add(this.responses, [o.scope, o.responseId] as [string, string], o.caseId);
  }

  registerFailure(o: { fingerprint: string; caseId: string }): void {
    CaseTracker.add(this.failed, o.fingerprint, o.caseId);
  }

  addPending(tool: PendingTool): void {
    this.pending.set([tool.caseId, tool.spanId, tool.callId], tool);
  }

  /** Close pending calls answered in this input. resultIds: [callId, result message hash, isError]. */
  matchResults(caseId: string, inputHashes: Set<string>, resultIds: [string, string, boolean | null][]): [PendingTool, string, boolean | null][] {
    if (!resultIds.length) return [];
    const byCall = new Map<string, [[string, string, string], PendingTool][]>();
    for (const [key, tool] of this.pending.items()) {
      if (tool.caseId === caseId && inputHashes.has(tool.callMessage)) {
        const arr = byCall.get(tool.callId) ?? [];
        arr.push([key, tool]);
        byCall.set(tool.callId, arr);
      }
    }
    const out: [PendingTool, string, boolean | null][] = [];
    const seen = new Set<string>();
    for (const [callId, resultHash, isError] of resultIds) {
      if (seen.has(callId)) continue;
      seen.add(callId);
      const cands = byCall.get(callId) ?? [];
      if (cands.length !== 1) continue;
      const [key, tool] = cands[0]!;
      this.pending.pop(key);
      out.push([tool, resultHash, isError]);
    }
    return out;
  }

  expiredTools(): [PendingTool, string][] {
    this.pending.expire();
    const out: [PendingTool, string][] = this.pending.drainEvicted().map(([, tool, why]) => [tool, why === 'ttl' ? 'ttl_expired' : 'capacity']);
    for (const m of [this.chains, this.responses, this.failed] as BoundedTTLMap<unknown, unknown>[]) {
      m.expire();
      m.drainEvicted();
    }
    return out;
  }

  drainAllPending(): PendingTool[] {
    const items = this.pending.items();
    for (const [k] of items) this.pending.pop(k);
    return items.map(([, t]) => t);
  }
}
