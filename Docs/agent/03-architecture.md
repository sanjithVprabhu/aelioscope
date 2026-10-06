# Architecture and runtime behavior

All paths in the following tree are proposed implementation paths.

```text
contracts/
  schema/0.2/{fields.json,span.schema.json,content.schema.json}
  fixtures/{canonical,providers,streams,invalid}/
packages/
  python/{pyproject.toml,src/aelio/,tests/}
  node/{package.json,tsconfig.json,src/,test/}
sandbox/
  pyproject.toml
  aelio_sandbox/{mock_provider.py,collector.py,run.py,verify.py}
  agents/{python_agent.py,node-agent.ts}
  scenarios/*.json
scripts/{check_contract.py,compare_parity.py,benchmark.py}
tests/{contract,integration,parity}/
artifacts/                 # ignored generated reports
```

## Data flow

```mermaid
flowchart TD
  A[Customer agent and provider SDK] --> B[Supported HTTP boundary]
  B --> C[Real provider or local mock]
  B --> D[Bounded raw capture with timestamps and scope snapshot]
  D --> E[Serial parser and redactor]
  E --> F[Canonical content and hashes]
  F --> G[Case tracker and pending tools]
  G --> H[Validated immutable export envelope]
  H --> I[Content acknowledgment and span export coordinator]
  I --> J[OTLP logs and traces receiver]
  J --> K[Schema, hash, link and count validation]
```

The sandbox runs the same provider-facing and exporter-facing network paths as an application, using loopback endpoints and fake credentials. In-memory exporters test units, but cannot substitute for the integration collector.

## Module responsibilities

| Module | Input → output | Constraints |
|---|---|---|
| Config | explicit arguments + environment → immutable config | Explicit wins; redact credentials in diagnostics; validate before patching |
| Wire adapter | real request/response → timestamped bounded capture | No provider-method patching; no payload changes; no JSON/redaction/hash work |
| Provider parser | request + response JSON/SSE → normalized call facts | Pure transformations; unknown types do not crash host; no export |
| Canonicalizer | provider facts + redactor policy → immutable canonical bytes | Exact shared golden vectors; never mutate memo entries |
| Case tracker | normalized input/output identities + scope → assignment | Serial state owner; conservative matching; TTL and size eviction |
| Recorder | assignment + facts → spans + referenced contents | Validate before export; one LLM span per captured attempt |
| Export coordinator | immutable envelope → OTLP logs/traces | Bounded retry; acknowledgment state; own-traffic suppression |
| Stats | internal events → local counters and gauges | No prompt text, tool values, secrets, or case keys |

## Capture state machine

1. `ignored`: request is not on a supported configured provider route, or suppression is active.
2. `started`: save start wall clock and monotonic clock, safe route identity, scope snapshot, retry evidence, and raw request bytes if already buffered. Never consume a streaming request body for telemetry.
3. `receiving`: tee decoded response chunks only as the application consumes them; retain timestamp and bounded bytes. Already-buffered non-stream bodies use the same finalization path.
4. `finalized`: submit exactly one immutable job on normal consumption, supported close/cancel, error, or capture timeout. Use an atomic/guarded once flag. Late close/finalizer callbacks cannot duplicate the attempt.
5. `processed` or `dropped`: worker parses/redacts/records or increments a reason-specific loss counter. Export failures are distinct from instrumentation bugs.

A GC finalizer is a last-resort resource cleanup, not a delivery guarantee. Never rely on it for a test that asserts timely spans. Cancellation may produce a partial observation, but cannot delay, consume, or transform the application's cancellation.

Use monotonic time for durations/deadlines and a captured wall-clock anchor for OTLP timestamps. Guard against clock reversal; do not create negative durations. Spans use actual request/response times, not queue or export times.

## Serial processing and concurrency

Python uses one background worker and a nonblocking bounded queue. Node uses one state-owning worker thread behind a bounded message channel; chunk collection remains on the event loop. A timer or resolved Promise by itself does not move parsing off the Node event loop. Batch tiny chunks for transfer without dropping their boundary timestamps. Copy/transfer only owned buffers; never detach bytes owned by the caller.

FIFO order helps sequential agents only after their captures have actually been finalized. It does not prove ordering across unconsumed streams, different workers, or out-of-order completions. Record request IDs and timestamps, make late reconciliation explicit, and preserve chain evidence for the server. Do not pause a new provider call to wait for telemetry ordering. Unresolved local links remain unresolved rather than fabricating a parent.

Use `contextvars` in Python and `AsyncLocalStorage` in Node to snapshot case/session/prompt scopes at request start. Worker thread context is not customer context. Child tasks inherit a scope snapshot; nested scope exit restores the previous value even on exception. Independent requests cannot bleed metadata into each other.

## Initialization and shutdown

| Operation | Required semantics |
|---|---|
| First init | Validate configuration, create private runtime, install supported hooks, start worker |
| Identical repeated init | Return same active runtime; no second worker/exporter or nested wrapping |
| Conflicting repeated init | Configuration error at the explicit init call; do not partly reconfigure a running runtime |
| Invalid init | Raise a useful configuration error before mutation; “never affect caller” applies to instrumentation of provider calls, not invalid direct API use |
| Flush | Snapshot accepted-job sequence; wait through that sequence and associated exports up to one overall deadline |
| Shutdown | Stop accepting new work, finalize bounded outstanding captures, flush within deadline, close resources, restore owned hooks |
| Repeated shutdown | Harmless; return settled result; no second expiry/export |
| Re-init after shutdown | New runtime namespace and caches; no stale credentials, hooks, or memo policies |
| Python fork | Child resets queues, locks, caches and exporters; never retransmits inherited parent jobs |
| Node worker/child process | Independent init in each process/worker; no implicit cross-worker capture claim |

Hook restoration checks ownership. If another library replaced a patched function after init, do not overwrite that newer function. Compose with prior wrappers and test lifecycle order. Do not automatically call `process.exit`, swallow signals, or keep Node alive solely for an idle telemetry timer. Python exit hooks are best effort; explicitly await flush/shutdown in examples and serverless handlers.

## Export and content coordination

An internal envelope contains one LLM attempt, any completed/expired tool observations, and the complete set of needed content bodies or content-cache references. Validate and redact the envelope before it enters any network exporter queue.

For content mode, the coordinator submits content first and releases dependent spans after successful content acceptance. Other unrelated envelopes may proceed. This improves local integrity but cannot guarantee downstream arrival order when intermediate collectors buffer signals. The receiver tolerates a bounded reconciliation interval.

Dedup key is `(destination/config epoch, schema version, redaction policy, content hash)` in the SDK; the backend adds authenticated tenant/environment scope. Only fully accepted content batches promote hashes to acknowledged. Retryable failures retain bounded bodies; exhausted failures release dependent spans with references, increment loss counters, and report missing content honestly. A future reference may retry the content. Do not block provider calls while any of this happens.

OTLP HTTP success is not always full acceptance: inspect the protobuf export response for rejected items. Do not blindly retry a partial-success response; its rejected items may not be individually identifiable. Count rejection, leave uncertain content unacknowledged, and permit later-reference replay. Follow OTLP retry guidance for retryable HTTP failures and connection errors; respect Retry-After and the overall deadline. [OTLP specification](https://opentelemetry.io/docs/specs/otlp/).

Authentication failure is visible and not retried in a tight loop. Retries may create duplicate deliveries; span identity `(trace_id, span_id)` and content hash make receiver storage idempotent. Content with the same hash and different bytes is a validation failure. A generic collector does not necessarily provide durable backend acceptance; document the actual endpoint guarantee.

## Backend boundary

The sandbox validates integrity and can demonstrate cross-process chain evidence. It is not the production stitcher. A future backend retains immutable SDK case IDs and records a separate canonical-case mapping. Join only within authenticated tenant/environment and compatible schema/redaction domains. Consider response IDs, chain hashes, sessions and time bounds; do not merge all matching redacted text globally. Preserve ambiguity and merge provenance.
