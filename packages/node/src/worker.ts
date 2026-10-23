// Worker thread: parsing, redaction, hashing, case assignment, validation and export.
import { parentPort, workerData } from 'node:worker_threads';
import { pathToFileURL } from 'node:url';
import type { Config } from './config.js';
import { CaseTracker, type PendingTool } from './cases.js';
import { ExportCoordinator, HttpTransport, type Marker } from './exporter.js';
import { contentAttrs } from './protobuf.js';
import { Normalizer } from './providers.js';
import { Recorder, type Envelope, type Job, type StepJob } from './recorder.js';
import { makeRedactor, type RedactFn } from './redact.js';
import { validateContent, validateSpan } from './schema.js';
import { SharedStats, SLOT } from './stats.js';
import { FIELDS } from './contract.js';

export type ToWorker =
  | { t: 'job'; job: Job }
  | { t: 'step'; job: StepJob }
  | { t: 'flush'; id: number; seq: number; since: number }
  | { t: 'shutdown_tools'; seq: number }
  | { t: 'advance_clock'; ms: number }
  | { t: 'test'; op: 'pause' | 'resume' | 'fail_records' | 'max_pending'; value?: number }
  | { t: 'stop' };

export type FromWorker = { t: 'flushed'; id: number; failed: number } | { t: 'ready' } | { t: 'stopped' } | { t: 'tokens'; caseKey: string; n: number };

interface WorkerInit {
  cfg: Config;
  resource: Record<string, unknown>;
  stats: SharedArrayBuffer;
  version: string;
}

const init = workerData as WorkerInit;
const port = parentPort!;
const cfg = init.cfg;
const stats = new SharedStats(init.stats);
let clockOffset = 0;
const clock = (): number => performance.now() / 1000 + clockOffset;
const wallNs = (): bigint => BigInt(Math.round((performance.timeOrigin + performance.now()) * 1e6));

async function loadRedact(): Promise<RedactFn | 'default' | null> {
  const r = cfg.redact;
  if (r === 'default' || r === null) return r;
  try {
    const mod = (await import(pathToFileURL(r.module).href)) as Record<string, unknown>;
    const fn = mod[r.exportName] ?? (mod.default as Record<string, unknown> | undefined)?.[r.exportName];
    if (typeof fn !== 'function') throw new Error('redact export is not a function');
    return fn as RedactFn;
  } catch {
    stats.add('internal_errors', 1);
    return () => {
      throw new Error('redaction module failed to load');
    };
  }
}

const tracker = new CaseTracker(clock, cfg.retryTtlMs / 1000, cfg.pendingToolTtlMs / 1000);
const exporter = new ExportCoordinator(cfg, init.resource, stats, init.version, new HttpTransport(cfg.endpoint, cfg.apiKey, cfg.exportTimeoutMs, init.version));
let recorder: Recorder | null = null;
let redactErrors = (): number => 0;
const backlog: ToWorker[] = [];
let paused = false;
let failRecords = 0;

function validated(env: Envelope): Envelope {
  const good = env.spans.filter((s) => {
    if (validateSpan(s).length) {
      stats.add('internal_errors', 1);
      env.failed = true;
      return false;
    }
    return true;
  });
  env.spans = good;
  const contents = cfg.captureContent ? env.contents.filter((c) => !validateContent(FIELDS.content.event_name, c.body, contentAttrs(c)).length) : [];
  if (cfg.captureContent && contents.length !== env.contents.length) {
    stats.add('internal_errors', 1);
    env.failed = true;
  }
  env.contents = contents;
  return env;
}

function expiredEnvelope(tools: [PendingTool, string][], seq: number): Envelope | null {
  if (!tools.length || !recorder) return null;
  stats.add('tool_expirations', tools.length);
  return validated(recorder.expired(tools, wallNs(), seq));
}

function sweep(): void {
  const env = expiredEnvelope(tracker.expiredTools(), stats.slotGet(SLOT.processed));
  if (env) exporter.submit(env);
}

function processed(seq: number): void {
  stats.slotMax(SLOT.processed, seq);
}

function handle(m: ToWorker): void {
  if (m.t === 'job') {
    const job = m.job;
    let out: Envelope | Marker;
    try {
      if (failRecords > 0) {
        failRecords--;
        throw new Error('injected recorder failure');
      }
      out = validated(recorder!.record(job));
      stats.add('processed', 1);
      stats.set('redaction_errors', redactErrors());
    } catch {
      stats.add('internal_errors', 1);
      stats.drop('processing_error');
      out = { seq: job.seq, marker: true, failed: true };
    } finally {
      stats.slotAdd(SLOT.admitted, -1);
      stats.slotAdd(SLOT.bytes, -job.nbytes);
      job.chunks = [];
      job.requestBody = null;
    }
    processed(job.seq);
    exporter.submit(out);
    sweep();
  } else if (m.t === 'step') {
    let out: Envelope | Marker;
    try {
      out = validated(recorder!.recordStep(m.job));
      stats.add('processed', 1);
    } catch {
      stats.add('internal_errors', 1);
      stats.drop('processing_error');
      out = { seq: m.job.seq, marker: true, failed: true };
    }
    processed(m.job.seq);
    exporter.submit(out);
  } else if (m.t === 'flush') {
    const since = m.since;
    const env = expiredEnvelope(tracker.expiredTools(), m.seq);
    exporter.submit(env ?? { seq: m.seq, marker: true });
    processed(m.seq);
    void exporter.waitSettled(m.seq).then(() => {
      const failed = exporter.failedSeqs.filter((s) => since < s && s <= m.seq).length;
      port.postMessage({ t: 'flushed', id: m.id, failed } satisfies FromWorker);
    });
  } else if (m.t === 'shutdown_tools') {
    const env = expiredEnvelope(tracker.drainAllPending().map((t) => [t, 'shutdown'] as [PendingTool, string]), m.seq);
    exporter.submit(env ?? { seq: m.seq, marker: true });
    processed(m.seq);
  } else if (m.t === 'advance_clock') {
    clockOffset += m.ms / 1000;
    sweep();
  } else if (m.t === 'test') {
    if (m.op === 'fail_records') failRecords = m.value ?? 1;
    else if (m.op === 'max_pending') tracker.pending.maxEntries = m.value ?? 1;
  } else if (m.t === 'stop') {
    clearInterval(timer);
    void exporter.stop().then(() => {
      port.postMessage({ t: 'stopped' } satisfies FromWorker);
      port.close();
    });
  }
}

function drainBacklog(): void {
  for (const b of backlog.splice(0)) {
    try {
      handle(b);
    } catch {
      stats.add('internal_errors', 1);
    }
  }
}

port.on('message', (m: ToWorker) => {
  if (m.t === 'test' && (m.op === 'pause' || m.op === 'resume')) {
    paused = m.op === 'pause';
    if (!paused && recorder) drainBacklog();
    return;
  }
  if ((!recorder || paused) && m.t !== 'stop') {
    backlog.push(m);
    return;
  }
  try {
    handle(m);
  } catch {
    stats.add('internal_errors', 1);
  }
});

const timer = setInterval(() => {
  if (!recorder) return;
  try {
    sweep();
  } catch {
    stats.add('internal_errors', 1);
  }
}, Math.max(50, cfg.scheduleDelayMs));

void loadRedact().then((fn) => {
  const redactor = makeRedactor(fn, cfg.redactionPolicy);
  redactErrors = () => redactor.errors;
  const onTokens = cfg.policy ? (caseKey: string, n: number): void => port.postMessage({ t: 'tokens', caseKey, n } satisfies FromWorker) : null;
  recorder = new Recorder(tracker, new Normalizer(redactor), cfg.serviceName, cfg.environment, stats, cfg.workflows, cfg.toolValues, onTokens);
  if (!paused) drainBacklog();
  port.postMessage({ t: 'ready' } satisfies FromWorker);
});
