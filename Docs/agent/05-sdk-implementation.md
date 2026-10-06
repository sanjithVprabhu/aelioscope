# Python and Node.js implementation guide

The interfaces below are **target APIs to implement**, not available imports in this checkout. Keep both SDKs behaviorally equivalent while following normal conventions in each language.

## Public APIs

Python package/import working name: `aelio`. Node package working name: `@aelio/sdk`. Registry availability and ownership are not verified; local workspace packages and tarballs do not require publication.

```python
import aelio

runtime = aelio.init(
    api_key="sandbox-aelio-key",
    endpoint="http://127.0.0.1:4318",
    service_name="weather-agent-python",
    environment="sandbox",
    capture_content=True,
    compatible_hosts=["127.0.0.1:8081"],
)

with aelio.case("ticket-4411"):
    with aelio.session("conversation-9"):
        with aelio.prompt("weather-policy", "v1"):
            pass  # ordinary provider calls here

result = aelio.flush(timeout_s=5.0)
snapshot = aelio.stats()
aelio.shutdown(timeout_s=5.0)
```

```typescript
import * as aelio from '@aelio/sdk';

const runtime = aelio.init({
  apiKey: 'sandbox-aelio-key',
  endpoint: 'http://127.0.0.1:4318',
  serviceName: 'weather-agent-node',
  environment: 'sandbox',
  captureContent: true,
  compatibleHosts: ['127.0.0.1:8081'],
});

await aelio.withCase('ticket-4411', () =>
  aelio.withSession('conversation-9', () =>
    aelio.withPrompt('weather-policy', 'v1', async () => {
      // ordinary provider calls here
    }),
  ),
);

const result = await aelio.flush({timeoutMs: 5000});
const snapshot = aelio.stats();
await aelio.shutdown({timeoutMs: 5000});
```

Scope callbacks return the callback's value and preserve rejection/exception identity. Python also supplies `await aelio.aflush(timeout_s=...)` and `await aelio.ashutdown(...)` so async callers do not block an event loop. Python sync shutdown is valid in synchronous examples. Node always returns Promises for lifecycle drains.

`flush`/`shutdown` results contain `completed: boolean`, `timed_out: boolean`, `pending_jobs: integer`, `pending_exports: integer`, and `failed_exports: integer`. Node uses camelCase equivalents. `completed` is true only when the snapshot drained and its export operations settled successfully. Permanent loss is reflected in the result and counters; zero pending alone is not proof of delivery. Provider calls never raise exporter errors. Direct configuration and invalid scope API calls may raise validation errors.

## Configuration contract

Arguments override environment variables, then defaults. Booleans in environment accept `true/false/1/0` only. Durations and counts reject negative/NaN/infinite values. M0 exposes this table through a shared configuration fixture.

| Python / Node | Environment | Default / semantics |
|---|---|---|
| api_key / apiKey | AELIO_API_KEY | Required; fake value permitted only in local sandbox |
| endpoint | AELIO_ENDPOINT | Required base URL; no production placeholder fallback |
| service_name / serviceName | AELIO_SERVICE_NAME | unknown_service |
| service_version / serviceVersion | AELIO_SERVICE_VERSION | absent |
| environment | AELIO_ENVIRONMENT | absent |
| capture_content / captureContent | AELIO_CAPTURE_CONTENT | true for local development; explicit choice required in production deployment documentation |
| redact | none | default policy; Python None / Node null explicitly disables text redaction |
| redaction_policy / redactionPolicy | none | default-v1; required versioned name for custom function |
| compatible_hosts / compatibleHosts | none | [] beyond known official hosts; exact host:port matching |
| path_prefixes / pathPrefixes | none | ["/v1"]; exact known route templates, not arbitrary suffix matching |
| queue_size / queueSize | none | 1024 capture jobs |
| queue_bytes / queueBytes | none | 64 MiB aggregate raw capture + queued jobs |
| max_capture_bytes / maxCaptureBytes | none | 4 MiB combined request/response capture per attempt |
| schedule_delay_ms / scheduleDelayMs | none | 200 ms |
| export_timeout_s / exportTimeoutMs | none | 5 s / 5000 ms per operation bounded by overall flush deadline |
| retry_ttl_s / retryTtlMs | none | 120 s / 120000 ms |
| pending_tool_ttl_s / pendingToolTtlMs | none | 300 s / 300000 ms; inject fake clock in tests |
| max_export_attempts / maxExportAttempts | none | 3 including first attempt; bounded exponential backoff with jitter |

Additional implementation limits are in 09. Options for in-memory `span_exporter`/`log_exporter` and Node equivalents are test injection points; they must not bypass shared record validation. Never log the complete configuration with credentials.

Python `redact` accepts `"default"`, None, or a synchronous string-to-string callable. Node accepts `"default"`, null, or `{module: absoluteModulePath, exportName: "redact"}` pointing to a worker-loadable synchronous function. JavaScript closures cannot be transferred to worker threads; do not stringify/eval a callback or silently execute expensive redaction on the main thread. Validate the descriptor and resolve its local path before activating hooks; load the function inside the worker before processing queued captures. An import/export error fails closed for content and reports a redaction/runtime initialization error, never falling back to unredacted output. Both custom forms require a versioned redaction policy and obey the same failure-marker contract. The module form is local configuration, never downloaded from telemetry or provider content.

Known official host defaults are exact `api.openai.com` and `api.anthropic.com` matches with the corresponding API routes. Configured compatible hosts must include nondefault ports and route prefixes. Azure-style deployment paths need explicit configured templates until a tested Azure adapter is added. Reject the reserved literal sandbox credentials for non-loopback endpoints; do not claim to detect every possible invalid production credential locally.

## Python modules and order

Use `packages/python/src/aelio/`:

1. `config.py`, `schema.py`: configuration, generated/shared field registry loading, shape and semantic validation.
2. `canonical.py`, `redact.py`: pure functions with immutable values, policy-aware memo, JCS and hashes.
3. `providers.py`, `sse.py`: route detection and normalized call assembly; fixture driven.
4. `context.py`, `cases.py`: scope propagation, serial case and tool state.
5. `wire.py`: transport adapters and capture lifecycle.
6. `core.py`, `emitter.py`: record construction, private OTel resource/providers and OTLP coordination.
7. `runtime.py`, `__init__.py`: init, lifecycle, counters, fork handling, public exports, `py.typed`.

Start with the HTTP client actually used by the locked provider SDKs. Inspect dependency metadata and a real local call. The historical `httpx2` version is **not** an installation requirement or proof of transport support. Add separate adapters only for libraries you actually test. Cover sync/async send, already-buffered JSON, iterators, raw-response APIs, stream helpers and repeated close. Raw request streams that cannot be safely observed are passed through and counted unsupported.

The wrapper must call the original method with the exact arguments and preserve return/exception identity where the Python client API permits. Restrict catch blocks to instrumentation work; do not turn application/provider exceptions into successful empty responses. Re-raise original exceptions unchanged after best-effort telemetry finalization. Do not consume the response iterator early, double-decompress gzip, force stream=False, or run network work inside a finalizer.

For `requests`, instrument `Session.send` and consumption paths in a separately optional module. Test `.content`, `.json()`, `.iter_content()`, streaming close, compression, retries visible at that boundary, and exporter suppression. Internal adapter retries not crossing the hooked boundary cannot be claimed as individually captured.

## Node modules and transport spike

Use `packages/node/src/` equivalents: `config.ts`, `schema.ts`, `canonical.ts`, `redact.ts`, `providers.ts`, `sse.ts`, `context.ts`, `cases.ts`, `wire/fetch.ts`, `worker.ts`, `exporter.ts`, `runtime.ts`, and `index.ts`. Publish ESM and CJS entry points with declarations and test both from a packed tarball. Keep import side effects absent until init.

First implement and test `aelio.instrumentFetch(originalFetch)` as an explicit adapter. Then let init install an idempotent global fetch wrapper. Guard against double instrumentation when an already wrapped fetch is supplied to a provider SDK. Global fetch is a Node API with its own versioned behavior; pin supported runtime versions and confirm provider client transport choices rather than assuming all HTTP uses it. [Node fetch documentation](https://nodejs.org/api/globals.html#fetch).

An explicit client integration looks like this after implementation:

```typescript
const instrumentedFetch = aelio.instrumentFetch(globalThis.fetch);
// Supply instrumentedFetch through the pinned provider SDK's supported fetch option.
// Verify that exact option against its installed types during M4.
```

Global hooks installed after a library saved a fetch reference cannot intercept that saved reference. State this limitation and provide the explicit adapter; do not silently claim capture. Direct undici APIs require independent instrumentation and conformance tests later.

M4 begins with a transport spike. Compare a wrapped and unwrapped Response for status/statusText/headers/url/redirected/type/ok/bodyUsed, `text`, `json`, `arrayBuffer`, `blob`, `formData` where supported, `clone`, body reader iteration, cancel, abort, locked/disturbed streams and native receiver-brand requirements. A response facade must bind native methods correctly and capture clone branches once per underlying attempt. If equivalence cannot be proved, narrow the supported surface explicitly and block the relevant release gate rather than publish a broken general wrapper.

Do not independently drain `response.clone()` or an unbounded tee branch; that can defeat backpressure and grow memory for slow/unread streams. Observe bytes on application consumption through a bounded pass-through stream/facade, preserve metadata explicitly, and cap retained capture bytes. The JS Response object's identity may differ, but its documented behavior for the supported surface must not. Aborts and backpressure must propagate to the original stream. On unsupported body types, pass through with a diagnostic.

Transfer bounded capture jobs to one worker thread for parsing/redaction/hash work. Acknowledge queue admission asynchronously without delaying fetch. Keep main-thread admission counters so `postMessage` cannot become an unbounded queue. Use a control channel for scope snapshots, flush sequence barriers and stats; never reconstruct async scopes from the worker's ambient context.

## Compatibility evidence

Initial **target test matrix**, not current support claims:

| Axis | Planned coverage |
|---|---|
| Python runtime | 3.11, 3.12, 3.13; add newer runtimes only after CI; older versions need explicit demand |
| Node runtime | 22 and 24, exact patch versions pinned by CI |
| Provider SDK | One locked baseline and one newest resolver-selected candidate per provider per language |
| Platform | Linux every change; macOS/Windows package and smoke checks before release |
| Python mode | sync, asyncio, fork lifecycle on supported POSIX runtime |
| Node mode | ESM, CJS, global fetch, explicit fetch, abort, independent worker init |

Do not label a version “latest” without recording resolution date and exact version. Baseline runs use immutable lockfiles; candidate dependency upgrades run separately. Save provider version, HTTP transport, OTel/protobuf versions, runtime, OS, supported entry points, failing exclusions and artifact path in the compatibility report.

No package publish step is necessary to validate installation. Build Python wheel/sdist and an npm tarball, install each into a clean temporary consumer, and execute the corresponding dummy agent against the sandbox.
