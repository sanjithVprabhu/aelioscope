// Acknowledgment-aware OTLP/HTTP export coordinator (runs inside the worker thread).
import * as http from 'node:http';
import * as https from 'node:https';
import type { Config } from './config.js';
import { encodeLogs, encodeSpans, rejectedCount } from './protobuf.js';
import type { Content } from './providers.js';
import type { Envelope } from './recorder.js';
import type { SharedStats } from './stats.js';

export interface TransportResult {
  status: number | null;
  body: Uint8Array;
  retryAfter: number | null;
  error: string | null;
}

export interface Transport {
  send(signal: 'traces' | 'logs', body: Uint8Array): Promise<TransportResult>;
}

/** Proxy-free node:http transport. node:http is never instrumented, so export traffic cannot recurse. */
export class HttpTransport implements Transport {
  private readonly agent: http.Agent;
  private readonly headers: Record<string, string>;

  constructor(private readonly endpoint: string, apiKey: string, private readonly timeoutMs: number, sdkVersion: string) {
    this.agent = endpoint.startsWith('https:') ? new https.Agent({ keepAlive: true }) : new http.Agent({ keepAlive: true });
    this.headers = { 'Content-Type': 'application/x-protobuf', Authorization: `Bearer ${apiKey}`, 'User-Agent': `aelio-node/${sdkVersion}` };
  }

  send(signal: 'traces' | 'logs', body: Uint8Array): Promise<TransportResult> {
    const url = new URL(`${this.endpoint}/v1/${signal}`);
    const mod = url.protocol === 'https:' ? https : http;
    return new Promise((resolve) => {
      let settled = false;
      const done = (r: TransportResult): void => {
        if (!settled) {
          settled = true;
          resolve(r);
        }
      };
      const req = mod.request(url, { method: 'POST', agent: this.agent, headers: { ...this.headers, 'Content-Length': String(body.length) }, timeout: this.timeoutMs }, (res) => {
        const chunks: Buffer[] = [];
        res.on('data', (c: Buffer) => chunks.push(c));
        res.on('end', () => {
          const status = res.statusCode ?? null;
          const ra = res.headers['retry-after'];
          const parsed = typeof ra === 'string' && ra.trim() !== '' && Number.isFinite(Number(ra)) ? Number(ra) : null;
          done({ status, body: status !== null && status >= 200 && status < 300 ? Buffer.concat(chunks) : new Uint8Array(), retryAfter: parsed, error: null });
        });
        res.on('error', (e) => done({ status: null, body: new Uint8Array(), retryAfter: null, error: e.name }));
      });
      req.on('timeout', () => req.destroy(Object.assign(new Error('timeout'), { name: 'TimeoutError' })));
      req.on('error', (e) => done({ status: null, body: new Uint8Array(), retryAfter: null, error: e.name }));
      req.end(body);
    });
  }

  close(): void {
    this.agent.destroy();
  }
}

export interface Marker {
  seq: number;
  marker: true;
  failed?: boolean;
}

type Item = Envelope | Marker;

function retainedSize(value: unknown, seen = new Set<object>()): number {
  if (typeof value === 'string') return 64 + value.length * 2;
  if (value === null || typeof value !== 'object') return 16;
  if (seen.has(value)) return 0;
  seen.add(value);
  if (Array.isArray(value)) return 64 + value.reduce((n, v) => n + 8 + retainedSize(v, seen), 0);
  return 128 + Object.entries(value).reduce((n, [k, v]) => n + 32 + retainedSize(k, seen) + retainedSize(v, seen), 0);
}

export class ExportCoordinator {
  static MAX_BATCH = 256;
  static MAX_ENTRIES = 1024;
  static MAX_BYTES = 32 << 20;
  private q: { item: Item; size: number }[] = [];
  private heldEntries = 0;
  private heldBytes = 0;
  private inflight = 0;
  settledSeq = 0;
  failedSeqs: number[] = [];
  acked = new Map<string, true>();
  authFailed = false;
  private flushRequested = false;
  private stopped = false;
  private wakeFn: (() => void) | null = null;
  private waiters: { seq: number; resolve: () => void }[] = [];
  private loop: Promise<void>;

  constructor(
    private readonly cfg: Config,
    private readonly resource: Record<string, unknown>,
    private readonly stats: SharedStats,
    private readonly sdkVersion: string,
    readonly transport: Transport,
  ) {
    this.loop = this.run();
  }

  submit(item: Item): void {
    let size = 'spans' in item ? retainedSize(item) : 0;
    if (this.stopped || (size && (this.heldEntries >= ExportCoordinator.MAX_ENTRIES || this.heldBytes + size > ExportCoordinator.MAX_BYTES))) {
      this.stats.drop('export_queue_full');
      this.stats.add('export_failures', 1);
      item = { seq: item.seq, marker: true, failed: true };
      size = 0;
    }
    if (size) {
      this.heldEntries++;
      this.heldBytes += size;
    }
    const last = this.q.at(-1)?.item;
    if ('marker' in item && item.failed && last && 'marker' in last && last.failed) this.q[this.q.length - 1] = { item, size };
    else this.q.push({ item, size });
    this.stats.set('pending_exports', this.pending());
    if (this.q.length >= ExportCoordinator.MAX_BATCH) this.wake();
  }

  pending(): number {
    return this.q.length + this.inflight;
  }

  private wake(): void {
    const f = this.wakeFn;
    this.wakeFn = null;
    f?.();
  }

  private sleep(ms: number): Promise<void> {
    return new Promise((resolve) => {
      const t = setTimeout(() => {
        this.wakeFn = null;
        resolve();
      }, ms);
      this.wakeFn = () => {
        clearTimeout(t);
        resolve();
      };
    });
  }

  waitSettled(seq: number): Promise<void> {
    if (this.settledSeq >= seq) return Promise.resolve();
    this.flushRequested = true;
    this.wake();
    return new Promise((resolve) => this.waiters.push({ seq, resolve }));
  }

  async stop(): Promise<void> {
    this.stopped = true;
    this.wake();
    await this.loop;
    (this.transport as { close?: () => void }).close?.();
  }

  private async run(): Promise<void> {
    const delay = this.cfg.scheduleDelayMs;
    while (!this.stopped) {
      if (!this.q.length) {
        await this.sleep(500);
        continue;
      }
      if (!this.flushRequested && this.q.length < ExportCoordinator.MAX_BATCH) await this.sleep(delay);
      if (this.stopped) break;
      const entries = this.q.splice(0, ExportCoordinator.MAX_BATCH);
      const batch = entries.map(({ item }) => item);
      this.inflight = batch.length;
      if (!this.q.length) this.flushRequested = false;
      this.stats.set('pending_exports', this.pending());
      if (!batch.length) continue;
      let ok: boolean;
      try {
        ok = await this.export(batch);
      } catch {
        this.stats.add('internal_errors', 1);
        ok = false;
      }
      const top = Math.max(...batch.map((b) => b.seq));
      this.heldBytes -= entries.reduce((n, e) => n + e.size, 0);
      this.heldEntries -= entries.filter((e) => e.size > 0).length;
      this.inflight = 0;
      this.stats.set('pending_exports', this.pending());
      if (!ok) {
        this.failedSeqs.push(...batch.map((b) => b.seq));
        if (this.failedSeqs.length > 10_000) this.failedSeqs.splice(0, this.failedSeqs.length - 10_000);
      }
      this.settledSeq = Math.max(this.settledSeq, top);
      this.waiters = this.waiters.filter((w) => {
        if (this.settledSeq >= w.seq) {
          w.resolve();
          return false;
        }
        return true;
      });
      if (this.waiters.length) this.flushRequested = true;
    }
  }

  private async export(batch: Item[]): Promise<boolean> {
    const envs = batch.filter((b): b is Envelope => 'spans' in b);
    let ok = !batch.some((b) => b.failed);
    if (this.cfg.captureContent) {
      const fresh = new Map<string, Content>();
      for (const e of envs) for (const c of e.contents) if (!this.acked.has(c.hash) && !fresh.has(c.hash)) fresh.set(c.hash, c);
      if (fresh.size) {
        const contents = [...fresh.values()];
        const nowNs = BigInt(Math.round((performance.timeOrigin + performance.now()) * 1e6));
        if (await this.send('logs', encodeLogs(this.resource, contents, this.sdkVersion, nowNs))) {
          for (const c of contents) this.acked.set(c.hash, true);
          while (this.acked.size > 200_000) this.acked.delete(this.acked.keys().next().value!);
          this.stats.add('exported_contents', contents.length);
        } else ok = false;
      }
    }
    const spans = envs.flatMap((e) => e.spans);
    if (spans.length) {
      if (await this.send('traces', encodeSpans(this.resource, spans, this.sdkVersion))) this.stats.add('exported_spans', spans.length);
      else ok = false;
    }
    return ok;
  }

  private async send(signal: 'traces' | 'logs', body: Uint8Array): Promise<boolean> {
    if (this.authFailed) {
      this.stats.add('export_failures', 1, signal);
      return false;
    }
    const attempts = this.cfg.maxExportAttempts;
    const deadline = performance.now() + this.cfg.exportTimeoutMs * attempts;
    for (let attempt = 0; attempt < attempts; attempt++) {
      this.stats.add('export_attempts', 1, signal);
      const res = await this.transport.send(signal, body);
      if (res.status !== null && res.status >= 200 && res.status < 300) {
        const rejected = rejectedCount(res.body);
        if (rejected === null) {
          this.stats.add('export_failures', 1, signal);
          return false;
        }
        if (rejected > 0) {
          this.stats.add('rejected_records', rejected);
          this.stats.add('export_failures', 1, signal);
          return false;
        }
        return true;
      }
      if (res.status === 401 || res.status === 403) {
        this.authFailed = true;
        this.stats.add('export_failures', 1, signal);
        return false;
      }
      const retryable = res.status === null || [408, 429, 502, 503, 504].includes(res.status);
      if (!retryable || attempt === attempts - 1) {
        this.stats.add('export_failures', 1, signal);
        return false;
      }
      this.stats.add('export_retries', 1, signal);
      const backoff = Math.min(2000, 100 * 2 ** attempt) * (0.5 + Math.random() / 2);
      const wait = Math.min(res.retryAfter !== null ? res.retryAfter * 1000 : backoff, Math.max(0, deadline - performance.now()));
      await new Promise((r) => setTimeout(r, wait));
      if (this.stopped) {
        this.stats.add('export_failures', 1, signal);
        return false;
      }
    }
    return false;
  }
}
