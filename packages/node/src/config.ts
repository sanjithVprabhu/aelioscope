// Immutable SDK configuration: explicit options > environment > defaults (same rules as Python build_config).
import { existsSync } from 'node:fs';
import { isAbsolute, resolve } from 'node:path';
import { ScopeError, validateOpaque } from './context.js';

export const SANDBOX_KEYS = new Set(['sandbox-aelio-key', 'sandbox-provider-key']);
const LOOPBACK = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

export class ConfigError extends Error {
  override name = 'ConfigError';
}

export interface RedactModule {
  module: string;
  exportName: string;
}

/** A feature: the tools that make it up and the tool whose delivery is its outcome. */
export interface WorkflowSpec {
  name: string;
  tools: string[];
  terminal: string;
  /** Tools that deliver something to the user. */
  reply?: string[];
}

export interface InitOptions {
  apiKey?: string;
  endpoint?: string;
  serviceName?: string;
  serviceVersion?: string | null;
  environment?: string | null;
  captureContent?: boolean;
  redact?: 'default' | null | RedactModule;
  redactionPolicy?: string;
  compatibleHosts?: string[];
  pathPrefixes?: string[];
  queueSize?: number;
  queueBytes?: number;
  maxCaptureBytes?: number;
  scheduleDelayMs?: number;
  exportTimeoutMs?: number;
  retryTtlMs?: number;
  pendingToolTtlMs?: number;
  maxExportAttempts?: number;
  workflows?: WorkflowSpec[];
  /** Secret for hashing end-user ids (withUser); required to use withUser. Env AELIO_USER_HASH_KEY. */
  userHashKey?: string | null;
  /** Allowlist of argument fields copied into aelio.tool.values: { tool: [field, ...] }. */
  toolValues?: Record<string, string[]>;
  /** Path of constraints.yaml; enables the policy gate in withStep('tool', ...). Env AELIO_POLICY. */
  policy?: string | null;
}

export interface Config {
  apiKey: string;
  endpoint: string;
  endpointAuthority: string;
  serviceName: string;
  serviceVersion: string | null;
  environment: string | null;
  captureContent: boolean;
  redact: 'default' | null | RedactModule;
  redactionPolicy: string;
  compatibleHosts: string[];
  pathPrefixes: string[];
  queueSize: number;
  queueBytes: number;
  maxCaptureBytes: number;
  scheduleDelayMs: number;
  exportTimeoutMs: number;
  retryTtlMs: number;
  pendingToolTtlMs: number;
  maxExportAttempts: number;
  workflows: WorkflowSpec[];
  userHashKey: string | null;
  toolValues: [string, string[]][];
  policy: string | null;
}

const FIELD = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;

function buildToolValues(raw: unknown): [string, string[]][] {
  if (raw === undefined || raw === null) return [];
  if (typeof raw !== 'object' || Array.isArray(raw)) throw new ConfigError('toolValues must map a tool name to a list of argument field names');
  const out: [string, string[]][] = [];
  for (const [tool, fields] of Object.entries(raw as Record<string, unknown>)) {
    try {
      validateOpaque('tool name', tool);
    } catch (e) {
      if (e instanceof ScopeError) throw new ConfigError(e.message);
      throw e;
    }
    if (!Array.isArray(fields) || !fields.length || !fields.every((f) => typeof f === 'string' && FIELD.test(f)) || new Set(fields).size !== fields.length) {
      throw new ConfigError(`toolValues['${tool}'] must be a non-empty list of distinct field names (letters, digits, _)`);
    }
    out.push([tool, [...(fields as string[])]]);
  }
  return out.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
}

function buildPolicyPath(raw: unknown): string | null {
  if (raw === undefined || raw === null || raw === '') return null;
  if (typeof raw !== 'string' || !existsSync(raw)) throw new ConfigError('policy must be the path of an existing constraints.yaml file');
  return resolve(raw);
}

function buildUserHashKey(raw: unknown): string | null {
  if (raw === undefined || raw === null || raw === '') return null;
  if (typeof raw !== 'string' || raw.length < 16) throw new ConfigError('userHashKey must be a secret string of at least 16 characters');
  return raw;
}

function buildWorkflows(raw: unknown): WorkflowSpec[] {
  if (raw === undefined || raw === null) return [];
  if (!Array.isArray(raw)) throw new ConfigError('workflows must be an array of {name, tools, terminal}');
  const out: WorkflowSpec[] = [];
  for (const w of raw as unknown[]) {
    const keys = w !== null && typeof w === 'object' ? Object.keys(w) : [];
    if (!['name', 'tools', 'terminal'].every((k) => keys.includes(k)) || keys.some((k) => !['name', 'tools', 'terminal', 'reply'].includes(k))) throw new ConfigError('each workflow must be an object with name, tools, terminal and optionally reply');
    const o = w as Record<string, unknown>;
    let name: string;
    let tools: string[];
    try {
      name = validateOpaque('workflow name', o.name);
      tools = (Array.isArray(o.tools) ? o.tools : []).map((t) => validateOpaque('workflow tool', t));
    } catch (e) {
      if (e instanceof ScopeError) throw new ConfigError(e.message);
      throw e;
    }
    if (!tools.length || new Set(tools).size !== tools.length) throw new ConfigError(`workflow '${name}' needs a non-empty list of distinct tool names`);
    if (!tools.includes(o.terminal as string)) throw new ConfigError(`workflow '${name}': terminal must be one of its tools`);
    const reply = o.reply === undefined || o.reply === null ? [] : o.reply;
    if (!Array.isArray(reply) || new Set(reply).size !== reply.length || reply.some((t) => !tools.includes(t as string))) throw new ConfigError(`workflow '${name}': reply must be a list of distinct tools of the workflow`);
    if (out.some((x) => x.name === name)) throw new ConfigError(`workflow '${name}' is declared twice`);
    const spec: WorkflowSpec = { name, tools: Object.freeze([...tools]) as string[], terminal: o.terminal as string };
    if (reply.length) spec.reply = Object.freeze([...(reply as string[])]) as string[];
    out.push(Object.freeze(spec));
  }
  return out;
}

export function isLoopback(host: string | null | undefined): boolean {
  return LOOPBACK.has((host ?? '').toLowerCase());
}

function envBool(name: string): boolean | null {
  const raw = process.env[name];
  if (raw === undefined || raw === '') return null;
  const low = raw.trim().toLowerCase();
  if (low === 'true' || low === '1') return true;
  if (low === 'false' || low === '0') return false;
  throw new ConfigError(`${name} must be one of true/false/1/0`);
}

function nonneg(name: string, v: unknown, o: { integer?: boolean; positive?: boolean } = {}): number {
  if (typeof v !== 'number') throw new ConfigError(`${name} must be a number`);
  if (!Number.isFinite(v) || v < 0 || (o.positive && v === 0)) throw new ConfigError(`${name} must be a finite ${o.positive ? 'positive' : 'non-negative'} number`);
  if (o.integer && !Number.isSafeInteger(v)) throw new ConfigError(`${name} must be an integer`);
  return v;
}

function optStr(name: string, v: unknown): string | null {
  if (v === null || v === undefined || v === '') return null;
  if (typeof v !== 'string' || v.length > 256) throw new ConfigError(`${name} must be a string of at most 256 characters`);
  return v;
}

export function buildConfig(opts: InitOptions = {}): Config {
  if (opts === null || typeof opts !== 'object') throw new ConfigError('init options must be an object');
  const key = opts.apiKey !== undefined ? opts.apiKey : process.env.AELIO_API_KEY;
  if (!key || typeof key !== 'string') throw new ConfigError('apiKey is required (option or AELIO_API_KEY)');
  const ep = opts.endpoint !== undefined ? opts.endpoint : process.env.AELIO_ENDPOINT;
  if (!ep || typeof ep !== 'string') throw new ConfigError('endpoint is required (option or AELIO_ENDPOINT); there is no default ingest URL');
  let url: URL;
  try {
    url = new URL(ep);
  } catch {
    throw new ConfigError('endpoint must be an absolute http(s) URL');
  }
  if ((url.protocol !== 'http:' && url.protocol !== 'https:') || !url.hostname || !/^https?:\/\//i.test(ep)) throw new ConfigError('endpoint must be an absolute http(s) URL');
  if (url.search || url.hash || ep.includes('?') || ep.includes('#') || url.username || url.password) throw new ConfigError('endpoint must not contain credentials, query or fragment');
  const path = url.pathname.replace(/\/+$/, '');
  if (path.endsWith('/v1/traces') || path.endsWith('/v1/logs')) throw new ConfigError('endpoint is a base URL; do not include /v1/traces or /v1/logs');
  const loop = isLoopback(url.hostname);
  if (url.protocol === 'http:' && !loop) throw new ConfigError('plain http endpoints are only allowed for loopback sandbox collectors');
  if (SANDBOX_KEYS.has(key) && !loop) throw new ConfigError('sandbox credentials may only be used with a loopback endpoint');
  const endpoint = `${url.protocol}//${url.host}${path}`;

  const serviceName = optStr('serviceName', opts.serviceName || process.env.AELIO_SERVICE_NAME || 'unknown_service')!;
  const serviceVersion = optStr('serviceVersion', opts.serviceVersion !== undefined ? opts.serviceVersion : process.env.AELIO_SERVICE_VERSION);
  const environment = optStr('environment', opts.environment !== undefined ? opts.environment : process.env.AELIO_ENVIRONMENT);
  let cc: unknown = opts.captureContent !== undefined ? opts.captureContent : envBool('AELIO_CAPTURE_CONTENT');
  if (cc === null) cc = true;
  if (typeof cc !== 'boolean') throw new ConfigError('captureContent must be a boolean');

  const redact = opts.redact === undefined ? 'default' : opts.redact;
  let policy: string;
  if (redact === 'default') policy = opts.redactionPolicy || 'default-v1';
  else if (redact === null) policy = opts.redactionPolicy || 'none';
  else if (typeof redact === 'object' && typeof redact.module === 'string' && typeof redact.exportName === 'string') {
    if (!opts.redactionPolicy) throw new ConfigError('a custom redact module requires a versioned redactionPolicy name');
    if (!isAbsolute(redact.module) || !existsSync(redact.module)) throw new ConfigError('redact.module must be an absolute path to an existing local module');
    if (!redact.exportName) throw new ConfigError('redact.exportName must be a non-empty string');
    policy = opts.redactionPolicy;
  } else throw new ConfigError("redact must be 'default', null or {module, exportName}");

  const hosts: string[] = [];
  for (const h of opts.compatibleHosts ?? []) {
    if (typeof h !== 'string' || !h || h.includes('/') || h.includes(' ')) throw new ConfigError('compatibleHosts entries must be host or host:port strings');
    hosts.push(h.toLowerCase());
  }
  const prefixes = opts.pathPrefixes !== undefined ? [...opts.pathPrefixes] : ['/v1'];
  for (const p of prefixes) if (typeof p !== 'string' || !p.startsWith('/')) throw new ConfigError("pathPrefixes entries must start with '/'");

  return Object.freeze({
    apiKey: key,
    endpoint,
    endpointAuthority: url.host.toLowerCase(),
    serviceName,
    serviceVersion,
    environment,
    captureContent: cc,
    redact: redact && typeof redact === 'object' ? Object.freeze({ module: redact.module, exportName: redact.exportName }) : redact,
    redactionPolicy: policy,
    compatibleHosts: [...new Set(hosts)].sort(),
    pathPrefixes: prefixes,
    queueSize: nonneg('queueSize', opts.queueSize ?? 1024, { integer: true, positive: true }),
    queueBytes: nonneg('queueBytes', opts.queueBytes ?? 64 << 20, { integer: true, positive: true }),
    maxCaptureBytes: nonneg('maxCaptureBytes', opts.maxCaptureBytes ?? 4 << 20, { integer: true, positive: true }),
    scheduleDelayMs: nonneg('scheduleDelayMs', opts.scheduleDelayMs ?? 200),
    exportTimeoutMs: nonneg('exportTimeoutMs', opts.exportTimeoutMs ?? 5000, { positive: true }),
    retryTtlMs: nonneg('retryTtlMs', opts.retryTtlMs ?? 120000),
    pendingToolTtlMs: nonneg('pendingToolTtlMs', opts.pendingToolTtlMs ?? 300000),
    maxExportAttempts: nonneg('maxExportAttempts', opts.maxExportAttempts ?? 3, { integer: true, positive: true }),
    workflows: buildWorkflows(opts.workflows),
    toolValues: buildToolValues(opts.toolValues),
    policy: buildPolicyPath(opts.policy !== undefined ? opts.policy : process.env.AELIO_POLICY),
    userHashKey: buildUserHashKey(opts.userHashKey !== undefined ? opts.userHashKey : process.env.AELIO_USER_HASH_KEY),
  });
}

/** Comparable identity for repeated-init detection (credentials compared, never printed). */
export function identity(c: Config): string {
  return JSON.stringify(c);
}
