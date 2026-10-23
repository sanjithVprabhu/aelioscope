// Runtime lifecycle: main-thread admission + one worker thread for processing and export.
import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Worker } from 'node:worker_threads';
import { buildConfig, ConfigError, identity, type Config, type InitOptions } from './config.js';
import { canonicalize } from './canonical.js';
import { Gate } from './policy.js';
import { SCHEMA_VERSION } from './contract.js';
import { Capture, wrapFetch, WRAPPED, type CaptureHost } from './fetch.js';
import { validateResource, type Attrs } from './schema.js';
import { emptyStats, SharedStats, SLOT } from './stats.js';
import { VERSION } from './version.js';
import type { StepJob } from './recorder.js';
import type { FromWorker, ToWorker } from './worker.js';

export interface FlushResult {
  completed: boolean;
  timedOut: boolean;
  pendingJobs: number;
  pendingExports: number;
  failedExports: number;
}

export interface LifecycleOptions {
  timeoutMs?: number;
}

declare const __AELIO_WORKER__: string | undefined;

function workerPath(): string {
  if (typeof __AELIO_WORKER__ === 'string') return __AELIO_WORKER__;
  const here = typeof __dirname === 'string' ? __dirname : dirname(fileURLToPath(import.meta.url));
  const candidate = join(here, 'worker.cjs');
  if (existsSync(candidate)) return candidate;
  return join(here, '..', 'dist', 'worker.cjs');
}

function timeoutOf(o: LifecycleOptions | undefined): number {
  const t = o?.timeoutMs ?? 5000;
  if (typeof t !== 'number' || !Number.isFinite(t) || t < 0) throw new ConfigError('timeoutMs must be a finite non-negative number');
  return t;
}

export class Runtime implements CaptureHost {
  readonly stats = new SharedStats();
  readonly instanceId = randomUUID().replace(/-/g, '');
  readonly resource: Attrs;
  readonly compatibleHosts: Set<string>;
  accepting = true;
  private worker: Worker;
  private active = new Set<Capture>();
  private flushId = 0;
  private lastReportedSeq = 0;
  private flushes = new Map<number, (failed: number) => void>();
  private stopped: Promise<void>;
  private resolveStopped!: () => void;
  private shutdownResult: Promise<FlushResult> | null = null;
  private refs = 0;
  private captureTimer: NodeJS.Timeout;
  installedFetch: { wrapper: typeof fetch; orig: typeof fetch } | null = null;
  readonly gate: Gate | null = null;

  constructor(readonly cfg: Config) {
    this.compatibleHosts = new Set(cfg.compatibleHosts);
    this.resource = {
      'service.name': cfg.serviceName,
      'service.instance.id': this.instanceId,
      'aelio.schema_version': SCHEMA_VERSION,
      'aelio.sdk.name': 'aelio-node',
      'aelio.sdk.version': VERSION,
      'aelio.sdk.language': 'javascript',
      'aelio.content.capture': cfg.captureContent,
      'aelio.redaction.policy': cfg.redactionPolicy,
      // The SDK records every supported call it observes; there is no sampler.
      'aelio.sampling.rate': 1,
    };
    if (cfg.policy) {
      try {
        this.gate = new Gate(cfg.policy, () => this.stats.add('internal_errors', 1));
      } catch (e) {
        throw new ConfigError(`policy ${cfg.policy}: ${(e as Error).message}`);
      }
      this.resource['aelio.sdk.gate'] = true;
    }
    if (cfg.workflows.length) this.resource['aelio.workflows'] = canonicalize({ workflows: cfg.workflows.map((w) => ({ name: w.name, terminal: w.terminal, tools: [...w.tools], ...(w.reply?.length ? { reply: [...w.reply] } : {}) })) });
    if (cfg.serviceVersion) this.resource['service.version'] = cfg.serviceVersion;
    if (cfg.environment) this.resource['deployment.environment.name'] = cfg.environment;
    const errs = validateResource(this.resource);
    if (errs.length) throw new ConfigError(`invalid resource: ${errs.join('; ')}`);
    this.stopped = new Promise((r) => (this.resolveStopped = r));
    this.worker = new Worker(workerPath(), { workerData: { cfg, resource: this.resource, stats: this.stats.buffer, version: VERSION }, name: 'aelio-worker' });
    this.captureTimer = setInterval(() => this.expireCaptures(process.hrtime.bigint()), 1000);
    this.captureTimer.unref();
    this.worker.unref();
    this.worker.on('message', (m: FromWorker) => {
      if (m.t === 'flushed') {
        this.flushes.get(m.id)?.(m.failed);
        this.flushes.delete(m.id);
      } else if (m.t === 'stopped') this.resolveStopped();
      else if (m.t === 'tokens') this.gate?.addTokens(m.caseKey, m.n);
    });
    this.worker.on('error', () => this.stats.add('internal_errors', 1));
    this.worker.on('exit', () => {
      clearInterval(this.captureTimer);
      this.resolveStopped();
      for (const f of this.flushes.values()) f(-1);
      this.flushes.clear();
    });
  }

  // -- CaptureHost (event-loop hot path) --------------------------------------
  get endpointAuthority(): string {
    return this.cfg.endpointAuthority;
  }
  get pathPrefixes(): string[] {
    return this.cfg.pathPrefixes;
  }
  get maxCaptureBytes(): number {
    return this.cfg.maxCaptureBytes;
  }
  observed(): void {
    this.stats.add('observed_requests', 1);
  }
  internalError(): void {
    this.stats.add('internal_errors', 1);
  }
  admit(): boolean {
    if (this.stats.slotAdd(SLOT.admitted, 1) > this.cfg.queueSize) {
      this.stats.slotAdd(SLOT.admitted, -1);
      this.stats.drop('queue_full');
      return false;
    }
    return true;
  }
  reserve(n: number): boolean {
    if (this.stats.slotAdd(SLOT.bytes, n) > this.cfg.queueBytes) {
      this.stats.slotAdd(SLOT.bytes, -n);
      return false;
    }
    return true;
  }
  track(cap: Capture): void {
    this.active.add(cap);
  }
  submit(cap: Capture): void {
    this.active.delete(cap);
    this.stats.add('captured', 1);
    cap.job.seq = this.stats.slotAdd(SLOT.seq, 1);
    this.post({ t: 'job', job: cap.job });
  }

  /** Same FIFO as captures, so spans recorded inside the step are assigned before the step itself. */
  submitStep(job: StepJob): void {
    job.seq = this.stats.slotAdd(SLOT.seq, 1);
    this.post({ t: 'step', job });
  }

  private expireCaptures(now: bigint): void {
    for (const cap of this.active) {
      if (now - cap.job.startMonoNs >= 300_000_000_000n) cap.expire();
    }
  }

  private post(m: ToWorker): void {
    try {
      this.worker.postMessage(m);
    } catch {
      this.stats.add('internal_errors', 1);
    }
  }

  private nextSeq(): number {
    return this.stats.slotAdd(SLOT.seq, 1);
  }

  private async withRef<T>(p: Promise<T>): Promise<T> {
    if (this.refs++ === 0) this.worker.ref();
    try {
      return await p;
    } finally {
      if (--this.refs === 0) this.worker.unref();
    }
  }

  /** Test hook: advance the worker's TTL clock. */
  advanceClock(ms: number): void {
    this.post({ t: 'advance_clock', ms });
  }

  /** Test hook: pause/resume worker processing, inject recorder failures, shrink pending-tool capacity. */
  testControl(op: 'pause' | 'resume' | 'fail_records' | 'max_pending', value?: number): void {
    this.post({ t: 'test', op, value });
  }

  async flush(timeoutMs: number): Promise<FlushResult> {
    const id = ++this.flushId;
    const since = this.lastReportedSeq;
    const target = this.nextSeq();
    let timer: NodeJS.Timeout | undefined;
    const settled = new Promise<number>((resolve) => this.flushes.set(id, (failed) => {
      if (failed >= 0) this.lastReportedSeq = Math.max(this.lastReportedSeq, target);
      resolve(failed);
    }));
    this.post({ t: 'flush', id, seq: target, since });
    const timeout = new Promise<null>((resolve) => (timer = setTimeout(() => resolve(null), timeoutMs)));
    const failed = await this.withRef(Promise.race([settled, timeout]));
    clearTimeout(timer);
    this.flushes.delete(id);
    const pendingJobs = Math.max(0, this.stats.slotGet(SLOT.seq) - this.stats.slotGet(SLOT.processed));
    const ok = failed !== null && failed >= 0;
    const res: FlushResult = {
      completed: ok && failed === 0,
      timedOut: !ok,
      pendingJobs: ok ? 0 : pendingJobs,
      pendingExports: this.stats.get('pending_exports'),
      failedExports: ok ? failed : 0,
    };
    this.stats.set('pending_jobs', res.pendingJobs);
    return res;
  }

  shutdown(timeoutMs: number): Promise<FlushResult> {
    if (this.shutdownResult) return this.shutdownResult;
    this.shutdownResult = (async () => {
      const deadline = performance.now() + timeoutMs;
      this.accepting = false;
      clearInterval(this.captureTimer);
      for (const cap of [...this.active]) cap.finish({ cancelled: true });
      this.post({ t: 'shutdown_tools', seq: this.nextSeq() });
      const res = await this.flush(Math.max(0, deadline - performance.now()));
      this.post({ t: 'stop' });
      let timer: NodeJS.Timeout | undefined;
      await this.withRef(Promise.race([this.stopped, new Promise<void>((r) => (timer = setTimeout(r, Math.max(0, deadline - performance.now()) + 100)))]));
      clearTimeout(timer);
      await this.worker.terminate();
      this.uninstallFetch();
      return res;
    })();
    return this.shutdownResult;
  }

  installFetch(): void {
    const g = globalThis as { fetch?: typeof fetch };
    if (typeof g.fetch !== 'function') return;
    if ((g.fetch as unknown as Record<symbol, unknown>)[WRAPPED] !== undefined) return;
    const orig = g.fetch;
    const wrapper = wrapFetch(orig, getHost);
    g.fetch = wrapper;
    this.installedFetch = { wrapper, orig };
  }

  uninstallFetch(): void {
    const g = globalThis as { fetch?: typeof fetch };
    if (this.installedFetch && g.fetch === this.installedFetch.wrapper) g.fetch = this.installedFetch.orig;
    this.installedFetch = null;
  }

  snapshot(): Record<string, unknown> {
    this.stats.set('pending_jobs', Math.max(0, this.stats.slotGet(SLOT.seq) - this.stats.slotGet(SLOT.processed)));
    this.stats.set('queue_bytes', this.stats.slotGet(SLOT.bytes));
    return this.stats.snapshot();
  }
}

// ---------------------------------------------------------------------------
// Module-level singleton

let RT: Runtime | null = null;
let LAST_SHUTDOWN: FlushResult | null = null;
const DONE: FlushResult = Object.freeze({ completed: true, timedOut: false, pendingJobs: 0, pendingExports: 0, failedExports: 0 });

function getHost(): CaptureHost | null {
  return RT;
}

export function getRuntime(): Runtime | null {
  return RT;
}

export function init(options: InitOptions = {}): Runtime {
  const cfg = buildConfig(options);
  if (RT !== null && RT.accepting) {
    if (identity(RT.cfg) === identity(cfg)) return RT;
    throw new ConfigError('aelio is already initialized with a different configuration; call shutdown() first');
  }
  const rt = new Runtime(cfg);
  RT = rt;
  rt.installFetch();
  return rt;
}

export function instrumentFetch(originalFetch: typeof fetch): typeof fetch {
  return wrapFetch(originalFetch, getHost);
}

export async function flush(options?: LifecycleOptions): Promise<FlushResult> {
  const t = timeoutOf(options);
  const rt = RT;
  if (rt === null) return { ...DONE };
  return rt.flush(t);
}

export async function shutdown(options?: LifecycleOptions): Promise<FlushResult> {
  const t = timeoutOf(options);
  const rt = RT;
  if (rt === null) return { ...(LAST_SHUTDOWN ?? DONE) };
  const res = await rt.shutdown(t);
  if (RT === rt) RT = null;
  LAST_SHUTDOWN = res;
  return { ...res };
}

export function stats(): Record<string, unknown> {
  return RT === null ? emptyStats() : RT.snapshot();
}
