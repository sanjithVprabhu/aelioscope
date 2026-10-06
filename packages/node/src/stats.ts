// Counters in a SharedArrayBuffer so stats() stays synchronous while the worker updates them.
import { FIELDS } from './contract.js';

export const COUNTERS: readonly string[] = FIELDS.stats_counters;
export const SIGNALS = ['traces', 'logs'] as const;
export const SIGNAL_COUNTERS = ['export_attempts', 'export_failures', 'export_retries'] as const;
export const DROP_REASONS = ['queue_full', 'export_queue_full', 'processing_error'] as const;
/** Internal coordination slots after the public counters. */
export const SLOT = {
  admitted: 0, // capture slots currently held
  bytes: 1, // reserved capture bytes
  seq: 2, // last sequence number assigned by the main thread
  processed: 3, // highest sequence processed by the worker
} as const;

const N_SIGNAL = SIGNALS.length * SIGNAL_COUNTERS.length;
const SIZE = COUNTERS.length + N_SIGNAL + DROP_REASONS.length + Object.keys(SLOT).length;

export class SharedStats {
  readonly arr: BigInt64Array;

  constructor(readonly buffer: SharedArrayBuffer = new SharedArrayBuffer(SIZE * 8)) {
    this.arr = new BigInt64Array(buffer);
  }

  private idx(name: string): number {
    const i = COUNTERS.indexOf(name);
    if (i < 0) throw new Error(`unknown counter ${name}`);
    return i;
  }

  add(name: string, n = 1, signal?: string): void {
    if (!n) return;
    Atomics.add(this.arr, this.idx(name), BigInt(n));
    if (signal) {
      const s = SIGNALS.indexOf(signal as (typeof SIGNALS)[number]);
      const c = SIGNAL_COUNTERS.indexOf(name as (typeof SIGNAL_COUNTERS)[number]);
      if (s >= 0 && c >= 0) Atomics.add(this.arr, COUNTERS.length + s * SIGNAL_COUNTERS.length + c, BigInt(n));
    }
  }

  set(name: string, value: number): void {
    Atomics.store(this.arr, this.idx(name), BigInt(value));
  }

  get(name: string): number {
    return Number(Atomics.load(this.arr, this.idx(name)));
  }

  drop(reason: (typeof DROP_REASONS)[number]): void {
    this.add('dropped', 1);
    Atomics.add(this.arr, COUNTERS.length + N_SIGNAL + DROP_REASONS.indexOf(reason), 1n);
  }

  private slotIdx(slot: number): number {
    return COUNTERS.length + N_SIGNAL + DROP_REASONS.length + slot;
  }

  slotAdd(slot: number, n: number): number {
    return Number(Atomics.add(this.arr, this.slotIdx(slot), BigInt(n))) + n;
  }

  slotGet(slot: number): number {
    return Number(Atomics.load(this.arr, this.slotIdx(slot)));
  }

  slotMax(slot: number, v: number): void {
    const i = this.slotIdx(slot);
    for (;;) {
      const cur = Atomics.load(this.arr, i);
      if (cur >= BigInt(v) || Atomics.compareExchange(this.arr, i, cur, BigInt(v)) === cur) return;
    }
  }

  snapshot(): Record<string, unknown> {
    const out: Record<string, unknown> = {};
    COUNTERS.forEach((k, i) => (out[k] = Number(Atomics.load(this.arr, i))));
    const byReason: Record<string, number> = {};
    DROP_REASONS.forEach((r, i) => {
      const v = Number(Atomics.load(this.arr, COUNTERS.length + N_SIGNAL + i));
      if (v) byReason[r] = v;
    });
    const bySignal: Record<string, Record<string, number>> = {};
    SIGNALS.forEach((s, si) => {
      SIGNAL_COUNTERS.forEach((c, ci) => {
        const v = Number(Atomics.load(this.arr, COUNTERS.length + si * SIGNAL_COUNTERS.length + ci));
        if (v) (bySignal[s] ??= {})[c] = v;
      });
    });
    out.dropped_by_reason = byReason;
    out.by_signal = bySignal;
    return out;
  }
}

export function emptyStats(): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const k of COUNTERS) out[k] = 0;
  out.dropped_by_reason = {};
  out.by_signal = {};
  return out;
}
