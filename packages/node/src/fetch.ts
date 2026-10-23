// fetch boundary adapter. Hot path: route match, byte references, timestamps. No parsing on the event loop.
import { AsyncLocalStorage } from 'node:async_hooks';
import { newSpanId } from './cases.js';
import { currentScope, noteLlmCall, suppressed } from './context.js';
import { detectRoute } from './providers.js';
import type { Job } from './recorder.js';

export const WRAPPED = Symbol.for('aelio.fetch.wrapped');

/** What the fetch adapter needs from the active runtime. */
export interface CaptureHost {
  readonly accepting: boolean;
  readonly endpointAuthority: string;
  readonly compatibleHosts: Set<string>;
  readonly pathPrefixes: string[];
  readonly maxCaptureBytes: number;
  observed(): void;
  internalError(): void;
  admit(): boolean;
  reserve(n: number): boolean;
  track(cap: Capture): void;
  submit(cap: Capture): void;
}

type Fetch = typeof globalThis.fetch;
const inSend = new AsyncLocalStorage<boolean>();
const mono = (): bigint => process.hrtime.bigint();
const wallNs = (): bigint => BigInt(Math.round((performance.timeOrigin + performance.now()) * 1e6));
const encoder = new TextEncoder();
const NULL_BODY = new Set([101, 103, 204, 205, 304]);

export class Capture {
  private done = false;
  private natural = false;
  private responseRefs = 0;

  constructor(readonly host: CaptureHost, readonly job: Job) {}

  feed(chunk: Uint8Array): void {
    if (this.done || !chunk.length) return;
    const job = this.job;
    if (job.truncated) return;
    const n = chunk.length;
    const room = this.host.maxCaptureBytes - job.nbytes;
    if (n > room || !this.host.reserve(n)) {
      job.truncated = true;
      if (room > 0 && room < n && this.host.reserve(room)) {
        job.chunks.push([mono(), chunk.slice(0, room)]);
        job.nbytes += room;
      }
      return;
    }
    job.chunks.push([mono(), chunk.slice()]);
    job.nbytes += n;
  }

  markNatural(): void {
    this.natural = true;
  }

  finish(o: { exc?: unknown; cancelled?: boolean } = {}): void {
    if (this.done) return;
    this.done = true;
    const job = this.job;
    job.endMonoNs = mono();
    if (o.exc !== undefined) job.excType = excName(o.exc);
    job.cancelled = !!o.cancelled && !this.natural;
    registry.unregister(this);
    this.host.submit(this);
  }

  abandon(): void {
    this.finish({ cancelled: true });
  }

  expire(): void {
    if (this.done) return;
    this.job.truncated = true;
    this.finish();
  }

  watchResponse(response: Response): void {
    if (this.done) return;
    this.responseRefs++;
    registry.register(response, this, this);
  }

  releaseResponse(): void {
    if (--this.responseRefs === 0) this.abandon();
  }
}

function excName(e: unknown): string {
  const name = e && typeof e === 'object' && typeof (e as { name?: unknown }).name === 'string' ? (e as { name: string }).name : 'Error';
  return /^[A-Za-z_][A-Za-z0-9_.]{0,63}$/.test(name) ? name : 'Error';
}

function requestParts(input: unknown, init: RequestInit | undefined): { url: URL; method: string; headers: Headers; body: Uint8Array | null; unsupported: boolean } | null {
  let urlStr: string;
  let method = 'GET';
  let headers: HeadersInit | undefined;
  let body: unknown = undefined;
  if (typeof input === 'string') urlStr = input;
  else if (input instanceof URL) urlStr = input.href;
  else if (typeof Request !== 'undefined' && input instanceof Request) {
    urlStr = input.url;
    method = input.method;
    headers = input.headers;
    body = input.body === null ? undefined : input.body;
  } else return null;
  if (init) {
    if (init.method) method = init.method;
    if (init.headers !== undefined) headers = init.headers;
    if (init.body !== undefined) body = init.body;
  }
  let url: URL;
  try {
    url = new URL(urlStr);
  } catch {
    return null;
  }
  let bytes: Uint8Array | null = null;
  let unsupported = false;
  if (body === undefined || body === null) bytes = null;
  else if (typeof body === 'string') bytes = encoder.encode(body);
  else if (body instanceof Uint8Array) bytes = body;
  else if (body instanceof ArrayBuffer) bytes = new Uint8Array(body);
  else if (ArrayBuffer.isView(body)) bytes = new Uint8Array(body.buffer, body.byteOffset, body.byteLength);
  else unsupported = true;
  return { url, method: method.toUpperCase(), headers: new Headers(headers), body: bytes, unsupported };
}

function retryHeader(h: Headers): number | null {
  const raw = h.get('x-stainless-retry-count');
  return raw !== null && /^[0-9]+$/.test(raw) ? Number(raw) : null;
}

export function begin(host: CaptureHost, input: unknown, init: RequestInit | undefined): Capture | null {
  if (suppressed() || !host.accepting) return null;
  const parts = requestParts(input, init);
  if (!parts) return null;
  const { url } = parts;
  const port = url.port ? Number(url.port) : null;
  const hostname = url.hostname;
  const authority = url.host.toLowerCase();
  if (authority === host.endpointAuthority) return null;
  const route = detectRoute(parts.method, url.protocol.replace(':', ''), hostname, port, url.pathname, host.compatibleHosts, host.pathPrefixes);
  if (!route) return null;
  host.observed();
  if (!host.admit()) return null;
  const job: Job = {
    route,
    startWallNs: wallNs(),
    startMonoNs: mono(),
    requestBody: null,
    retryAttempt: retryHeader(parts.headers),
    scope: currentScope(),
    endMonoNs: 0n,
    status: null,
    contentType: '',
    contentEncoding: null,
    chunks: [],
    decoded: true,
    excType: null,
    cancelled: false,
    truncated: false,
    nbytes: 0,
    seq: 0,
    maxCaptureBytes: host.maxCaptureBytes,
    spanId: newSpanId(),
  };
  noteLlmCall(job.spanId!);
  const cap = new Capture(host, job);
  if (parts.body !== null) {
    const n = parts.body.length;
    if (n > host.maxCaptureBytes || !host.reserve(n)) job.truncated = true;
    else {
      job.requestBody = parts.body.slice();
      job.nbytes = n;
    }
  }
  host.track(cap);
  return cap;
}

const registry = new FinalizationRegistry<Capture>((cap) => {
  try {
    cap.releaseResponse();
  } catch {
    /* finalizers never throw */
  }
});

/** Return a Response that observes bytes as the application consumes them (no eager drain, backpressure preserved). */
export function attach(cap: Capture, resp: Response): Response {
  const job = cap.job;
  job.status = resp.status;
  job.contentType = resp.headers.get('content-type') ?? '';
  job.contentEncoding = resp.headers.get('content-encoding');
  job.decoded = true; // fetch already decodes content-encoding
  if (resp.body === null || NULL_BODY.has(resp.status)) {
    cap.markNatural();
    cap.finish();
    return resp;
  }
  const reader = resp.body.getReader();
  const stream = new ReadableStream<Uint8Array>(
    {
      async pull(ctrl) {
        let r: ReadableStreamReadResult<Uint8Array>;
        try {
          r = await reader.read();
        } catch (e) {
          cap.finish({ exc: e });
          throw e;
        }
        if (r.done) {
          cap.markNatural();
          cap.finish();
          ctrl.close();
          return;
        }
        try {
          cap.feed(r.value);
        } catch {
          cap.host.internalError();
        }
        ctrl.enqueue(r.value);
      },
      cancel(reason) {
        cap.finish({ cancelled: true });
        return reader.cancel(reason);
      },
    },
    { highWaterMark: 0 },
  );
  const out = new Response(stream, { status: resp.status, statusText: resp.statusText, headers: resp.headers });
  const metadata = { url: resp.url, redirected: resp.redirected, type: resp.type };
  function decorate(response: Response): Response {
    Object.defineProperties(response, {
      url: { value: metadata.url, enumerable: true },
      redirected: { value: metadata.redirected, enumerable: true },
      type: { value: metadata.type, enumerable: true },
      clone: { configurable: true, value: function (this: Response) {
        return decorate(Response.prototype.clone.call(this));
      } },
    });
    cap.watchResponse(response);
    return response;
  }
  decorate(out);
  return out;
}

export function isWrapped(f: unknown): boolean {
  return typeof f === 'function' && (f as unknown as Record<symbol, unknown>)[WRAPPED] !== undefined;
}

export function wrapFetch(orig: Fetch, getHost: () => CaptureHost | null): Fetch {
  if (typeof orig !== 'function') throw new TypeError('instrumentFetch expects a fetch function');
  if (isWrapped(orig)) return orig;
  const wrapped = async function (this: unknown, ...args: Parameters<Fetch>): Promise<Response> {
    const host = getHost();
    let cap: Capture | null = null;
    if (host && !inSend.getStore()) {
      try {
        cap = begin(host, args[0], args[1]);
      } catch {
        host.internalError();
      }
    }
    if (!cap) return Reflect.apply(orig, this, args) as Promise<Response>;
    let resp: Response;
    try {
      resp = await inSend.run(true, () => Reflect.apply(orig, this, args) as Promise<Response>);
    } catch (e) {
      try {
        cap.finish({ exc: e });
      } catch {
        host!.internalError();
      }
      throw e;
    }
    try {
      return attach(cap, resp);
    } catch {
      host!.internalError();
      try {
        cap.finish();
      } catch {
        /* already reported */
      }
      return resp;
    }
  };
  Object.defineProperty(wrapped, WRAPPED, { value: orig });
  Object.defineProperty(wrapped, 'name', { value: 'fetch' });
  return wrapped as Fetch;
}
