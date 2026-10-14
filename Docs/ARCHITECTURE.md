# Aelio Scope: system architecture (as built)

As of 2026-10-06 (commit `cc7fe94`). This document describes what exists in the repository today and how the pieces fit together. The design specification it implements is in `[Docs/agent/](agent/README.md)`. Verified test and qualification state is in [STATUS](agent/STATUS.md) and the generated [acceptance ledger](agent/acceptance-ledger.md).

## 1. What has been built

Aelio is the data-capture layer for an agent observability and process-mining product. It records what an LLM-powered agent actually did — every provider call, its timing, token usage, conversation content and tool calls — and ships those observations to a backend over OpenTelemetry (OTLP). Deriving costs, process variants, outcomes and findings is left to the backend, which is not part of this repository.

The repository contains five working parts:


| Part            | Path                                                                                | What it is                                                                                                                                                         |
| --------------- | ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Shared contract | `[contracts/](../contracts)`                                                        | Language-neutral field registry (schema 0.2), redaction policy and conformance fixtures. Both SDKs and the collector load it, so it is the single source of truth. |
| Python SDK      | `[packages/python](../packages/python)`                                             | `aelio` package. Hooks `httpx` (sync + async) and optionally `requests`; background worker thread; OTLP exporter.                                                  |
| Node SDK        | `[packages/node](../packages/node)`                                                 | `@aelio/sdk` (TypeScript, ESM + CJS, no runtime dependencies). Hooks global `fetch`; worker thread; in-package protobuf encoder.                                   |
| Sandbox         | `[sandbox/](../sandbox)`                                                            | Loopback mock LLM provider, validating OTLP collector, scenario runner, independent verifier, dummy agents in both languages, and an interactive chat inspector.   |
| Tooling         | `[scripts/](../scripts)`, `[.github/workflows/ci.yml](../.github/workflows/ci.yml)` | Contract gate, scenario matrix, Python/Node parity comparer, benchmarks, wheel smoke test, acceptance ledger generator, CI workflow.                               |


Supported surface in this release:

- **APIs:** OpenAI Chat Completions, OpenAI Responses, Anthropic Messages, both JSON and SSE streaming.
- **Endpoints:** official OpenAI/Anthropic hosts, plus explicitly configured compatible hosts and path prefixes.
- **Transports:** Python `httpx` (sync/async) and `requests` (opt-in via `instrument_requests()`); Node global `fetch`, or an explicitly wrapped `fetch` via `instrumentFetch()`.

Deliberately out of scope: the console, a production backend, cost calculation, framework adapters, other providers (Bedrock, Gemini), WebSocket/Realtime and browser runtimes. See [01 — Product and scope](agent/01-product-and-scope.md).

## 2. System context

```mermaid
flowchart LR
  subgraph App["Customer process"]
    Agent["Agent code"] --> SDKc["OpenAI / Anthropic client"]
    SDKc --> Hook["Aelio HTTP hook<br/>(httpx / requests / fetch)"]
    Hook --> Worker["Aelio worker<br/>parse · redact · hash · case · validate"]
    Worker --> Exp["Export coordinator"]
  end
  Hook -- "unchanged request/response" --> Prov["LLM provider<br/>(or sandbox mock)"]
  Exp -- "OTLP/HTTP protobuf<br/>/v1/logs (content)<br/>/v1/traces (spans)" --> Coll["OTLP receiver<br/>(sandbox collector today;<br/>Aelio backend later)"]
```



Design principles visible throughout the code:

- **Observe the wire, don't patch provider SDKs.** Capture happens at the HTTP client boundary, and the code parses provider wire formats directly. Provider client versions can change without breaking capture as long as their transport stays the same.
- **Never change the host's behaviour.** Request and response bytes, errors, retries and cancellation pass through untouched. The SDK never forces usage options or injects trace headers, and it never replaces the customer's global OpenTelemetry provider.
- **Keep the caller's hot path cheap.** On the calling thread the SDK only matches the route, takes timestamps and keeps references to bytes. All parsing happens on a single serial worker per runtime.
- **Emit raw observations only.** Costs, outcomes and variants are forbidden attribute prefixes in the contract (`aelio.cost`, `aelio.outcome`, `aelio.variant`, …).
- **Make everything bounded and observable.** Every queue, cache and capture has entry, byte and TTL limits. Every drop increments a reason-specific counter that `stats()` exposes.



## 3. Repository layout

```text
contracts/
  schema/0.2/fields.json        field registry: resource, span, LLM, tool, content attributes + enums
  fixtures/                     canonical JSON, envelopes, provider echo-equivalence, redaction, SSE, usage
packages/
  python/src/aelio/             Python SDK (see §4)
  node/src/                     Node SDK, mirrors the Python modules one-to-one
sandbox/
  aelio_sandbox/                mock_provider, collector, validate, run, verify, chat (+ chat_ui.html)
  agents/                       python_agent.py, node-agent.ts — deterministic dummy agents
scripts/                        check_contract, sync_contract, gen_fixtures, run_matrix, compare_parity,
                                benchmark, smoke_*, acceptance_ledger, kill_sandbox
tests/                          cross-cutting: contract corpus, sandbox runner/verify, chat app, ledger
Docs/agent/                     design specification 01–11, STATUS, acceptance ledger
```

`scripts/sync_contract.py` copies `contracts/` into each package (`aelio/_contract/`, `src/contract/`), so installed packages never depend on repo paths. `scripts/check_contract.py` fails if the copies drift or if the package versions disagree.

## 4. SDK internals

Both SDKs share the same pipeline and module names. The table maps each stage to its file in each language.


| Stage                               | Python (`packages/python/src/aelio/`)    | Node (`packages/node/src/`)                         | Runs on                  |
| ----------------------------------- | ---------------------------------------- | --------------------------------------------------- | ------------------------ |
| Public API, lifecycle               | `__init__.py`, `runtime.py`              | `index.ts`, `runtime.ts`                            | caller                   |
| Config + validation                 | `config.py`                              | `config.ts`                                         | caller (at `init`)       |
| Scopes (case / session / prompt)    | `context.py` (`contextvars`)             | `context.ts` (`AsyncLocalStorage`)                  | caller                   |
| HTTP capture                        | `wire.py` (httpx), `requests_adapter.py` | `fetch.ts`                                          | caller                   |
| Route detection + provider parsing  | `providers.py`                           | `providers.ts`                                      | worker                   |
| SSE decoding                        | `sse.py`                                 | `sse.ts`                                            | worker                   |
| Redaction                           | `redact.py`                              | `redact.ts`                                         | worker                   |
| Canonical JSON (RFC 8785) + hashing | `canonical.py`                           | `canonical.ts`                                      | worker                   |
| Case tracking + pending tools       | `cases.py`                               | `cases.ts`                                          | worker                   |
| Span/content assembly               | `recorder.py`                            | `recorder.ts`                                       | worker                   |
| Schema validation                   | `schema.py`                              | `schema.ts`                                         | worker                   |
| OTLP encoding + delivery            | `exporter.py` (`opentelemetry-proto`)    | `exporter.ts`, `protobuf.ts` (hand-written encoder) | exporter thread / worker |
| Counters                            | `Stats` in `runtime.py`                  | `stats.ts` (`SharedArrayBuffer` + `Atomics`)        | both                     |




### 4.1 Developer-facing API

```python
import aelio
aelio.init(api_key=..., endpoint="https://ingest.example", service_name="support-agent")  # before creating clients
with aelio.case("ticket-123"), aelio.session("s-9"), aelio.prompt("triage", version="4"):
    client.chat.completions.create(...)
aelio.flush(5.0)      # or await aelio.aflush(); shutdown()/ashutdown(); stats()
```

```ts
import { init, withCase, flush, instrumentFetch } from '@aelio/sdk';
init({ apiKey, endpoint, serviceName });
await withCase('ticket-123', () => client.chat.completions.create(...));
```

`init` validates before it installs any hooks. `endpoint` is required because there is no default ingest URL. Plain `http` is accepted only for loopback, and the sandbox keys (`sandbox-aelio-key`, `sandbox-provider-key`) are refused for non-loopback endpoints. Calling `init` again with the same config returns the running runtime; calling it with a different config raises.

### 4.2 Capture path (caller thread)

```mermaid
sequenceDiagram
  participant C as Provider client
  participant H as Aelio hook
  participant P as Provider
  participant Q as Worker queue
  C->>H: send(request)
  H->>H: detect_route (POST + supported host + path)?<br/>snapshot scope, timestamps, request bytes
  H->>P: original request (unchanged)
  P-->>H: response / stream
  H-->>C: same response, body tee'd as the app reads it
  Note over H: each chunk stored with its monotonic timestamp,<br/>bounded by max_capture_bytes
  H->>Q: one immutable Job on finish / error / cancel / TTL (once-only)
```



- **Hooking.** Python replaces `httpx.Client.send` / `AsyncClient.send` (and `httpx2`) with reversible wrappers. The `Patcher` restores only functions it still owns. Node swaps `globalThis.fetch`. A `fetch` reference saved before `init()` is not captured unless it is passed through `instrumentFetch()`.
- **Admission.** A job needs a queue slot (`queue_size`, default 1024) and a byte reservation (`queue_bytes`, default 64 MiB). If either is unavailable, the call proceeds untraced and a `queue_full` drop is counted. Captures over `max_capture_bytes` (4 MiB) are marked partial instead of growing.
- **Self-suppression.** The exporter's own HTTP traffic runs under a suppression flag so it never captures itself.
- **Fork safety (Python).** An after-fork hook gives the child a fresh runtime, so jobs inherited from the parent are never retransmitted.



### 4.3 Processing path (worker)

One serial worker owns all mutable state, so no locks are needed around parsing or case logic. Python uses a daemon thread (`aelio-worker`). Node uses a `worker_threads` Worker that receives jobs by `postMessage`; the event loop only collects chunks.

For each job, `Recorder.record()`:

1. **Parses the request and response.** Response bodies may be gzip-compressed (decompression is bounded) and may be JSON or SSE. The worker extracts model, params, messages, tool definitions, tool calls, finish reason, response ID and provider-reported usage. Unknown usage fields stay unknown rather than being invented.
2. **Normalizes and redacts.** Messages and tool definitions are normalized into a provider-neutral shape. The `default-v1` policy redacts API keys, tokens, JWTs, emails, card and phone numbers, and values under sensitive keys. A custom redact function can be supplied instead. Redaction always happens before hashing.
3. **Canonicalizes and hashes.** Content is serialized as RFC 8785 JSON. Each body gets a `c_` + 32-hex SHA-256 content hash, and the conversation history gets a rolling `h_` chain hash. The canonical bytes are identical in Python and Node, which the shared fixtures enforce. Normalized objects are memoized under a byte-bounded cache.
4. **Assigns a case.** `CaseTracker.assign()` groups calls into a *case*, one unit of agent work whose ID equals the OTel trace ID. It tries these sources in order:

  | Source                   | Evidence                                                                             |
  | ------------------------ | ------------------------------------------------------------------------------------ |
  | `explicit`               | `aelio.case(key)` scope; ID = hash of key + service + environment                    |
  | `retry`                  | same request fingerprint as a recent failed attempt                                  |
  | `response_chain`         | Responses `previous_response_id` seen before                                         |
  | `prefix_chain`           | the history's last assistant message matches a previous call's chain hash            |
  | `new`                    | no prior history                                                                     |
  | `unmatched_continuation` | has history, but no known parent                                                     |
  | `ambiguous`              | evidence points to more than one case, so a fresh case is opened instead of guessing |

   Lookups are scoped by endpoint, API and session, and every map is TTL- and byte-bounded.
5. **Reconstructs tool spans.** When a response requests tools, the tracker remembers them as *pending*. When a later request carries their results, the worker emits a tool span whose timing is the window from the response end to the next request start (`timing_source=reconstructed`). Tools whose results never arrive expire as `result.status=not_observed` with reason `ttl_expired`, `shutdown` or `capacity`. The SDK never claims a tool failed.
6. **Validates and envelopes.** Every span and content record is checked against `fields.json` before it is exported. The output is an `Envelope` holding one LLM span per HTTP attempt (including failed attempts), any tool spans, and the referenced content bodies.



### 4.4 Export path

```mermaid
flowchart LR
  E[Envelopes] --> B["Batch (≤256, schedule_delay 200 ms)"]
  B --> L["1. POST /v1/logs<br/>content bodies not yet acknowledged"]
  L -- 2xx, no partial rejection --> A["mark hashes acknowledged"]
  L --> T["2. POST /v1/traces<br/>spans referencing those hashes"]
```



- **Two signals.** Redacted content goes out as OTLP **log records** (event `aelio.content`, keyed by hash). Telemetry goes out as OTLP **spans** that reference content by hash.
- **Content first, deduplicated.** A hash is only marked acknowledged after the collector fully accepts it. A failed body is retried the next time some span references it. Repeat deliveries are harmless because ingestion is idempotent on `(trace_id, span_id)` and the content hash.
- **Bounded best-effort delivery.** Retries (default 3 attempts) honour `Retry-After` and an overall deadline. Auth failures stop retrying, and redirects are refused. The coordinator decodes OTLP partial-success responses to count rejected items. Held exports are capped at 1024 entries / 32 MiB.
- **Flush semantics.** `flush(timeout)` snapshots the job sequence number and waits until the worker and exporter have *settled* through it. It returns a `FlushResult` that reports remaining or failed work instead of claiming success.
- **Hashes-only mode.** `capture_content=False` sends spans with hashes but no bodies, and sets the `aelio.content.capture=false` resource attribute so receivers know the missing content is intentional.



### 4.5 What lands at the receiver


| Record                             | Key attributes (full list in `[fields.json](../contracts/schema/0.2/fields.json)`)                                                                                                                                                                                                              |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Resource                           | `service.name`, `service.instance.id`, `deployment.environment.name`, `aelio.schema_version=0.2`, `aelio.sdk.{name,version,language}`, `aelio.content.capture`, `aelio.redaction.policy`                                                                                                        |
| LLM span (`aelio.span.kind=llm`)   | `aelio.case.{id,source,confidence}`, `aelio.llm.{provider,api,request.model,response.id,finish_reason,ttft_ms,retry.attempt}`, `aelio.llm.{input,output}.messages` (hash arrays), `aelio.case.chain.{parent,self}`, `aelio.usage.*`, `aelio.capture.{partial,reason}`, HTTP status / error type |
| Tool span (`aelio.span.kind=tool`) | `aelio.tool.{name,call_id,requested_by}`, `aelio.tool.result.{status,message,is_error,reason}`                                                                                                                                                                                                  |
| Content log (`aelio.content`)      | `aelio.content.hash`, `aelio.content.kind`, canonical redacted body                                                                                                                                                                                                                             |


The wire contract is explained in [04 — Wire contract](agent/04-wire-contract.md).

## 5. Sandbox: proving data actually arrives

An SDK call succeeding does not prove telemetry was delivered. The sandbox runs the real provider clients and the real network paths, with nothing leaving `127.0.0.1`.

```mermaid
flowchart LR
  R["run.py<br/>scenario runner"] --> M["mock_provider.py<br/>deterministic OpenAI/Anthropic"]
  R --> C["collector.py<br/>validating OTLP receiver"]
  R --> PA["python_agent.py"] & NA["node-agent.ts"]
  PA & NA -- real openai / anthropic clients<br/>fake key --> M
  PA & NA -- OTLP --> C
  C --> Art["artifacts/<run>/<br/>spans.jsonl · contents.jsonl · provider-requests.jsonl"]
  Art --> V["verify.py --strict"] & PP["compare_parity.py"]
  V & PP --> AL["acceptance_ledger.py"]
```




| Component                      | Role                                                                                                                                                                                                                                                                                                                                                                           |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `mock_provider.py`             | Serves `/v1/chat/completions`, `/v1/responses` and `/v1/messages`, as JSON or SSE. The scenario is set by CLI flag or `/debug/scenario`, never by prompt keywords. Scenarios: `echo`, `weather-two-cities`, `retry-429`, `http-400`, `stream-tools`, `stream-no-usage`, `stream-cutoff`, `stream-finish-then-usage`, `stream-error`, `gzip`, `pii`, `slow`, `unanswered-tool`. |
| `collector.py` + `validate.py` | Accepts `/v1/traces` and `/v1/logs` protobuf and validates every record against the registry. It recomputes canonical bytes with the third-party `rfc8785` package, so an SDK bug cannot validate itself. It flags conflicting bodies under one hash. `/debug/faults` injects 429/503 errors and outages.                                                                      |
| `agents/`                      | Dummy weather agents that use a fixed dictionary of cities, one per language, with switches for streaming, async, retries, hashes-only mode and cross-process handoff.                                                                                                                                                                                                         |
| `run.py` / `verify.py`         | Run each language × API in an isolated process, then re-derive every count and link from the raw records instead of trusting summaries.                                                                                                                                                                                                                                        |
| `chat.py`                      | Interactive inspector at `http://127.0.0.1:8090`. Chat through the real clients and see each turn's provider wire traffic, decoded OTLP requests, spans, content records (new, deduplicated or suppressed) and SDK stats.                                                                                                                                                      |


The canonical success case (`weather-two-cities`) produces exactly two LLM spans and two reconstructed tool spans in one case, with both tool results linked and every content hash resolving.

## 6. Quality gates


| Gate            | Command                                 | Checks                                                                                         |
| --------------- | --------------------------------------- | ---------------------------------------------------------------------------------------------- |
| Contract        | `scripts/check_contract.py`             | Packaged copies match `contracts/`; versions consistent                                        |
| Fixtures        | `scripts/gen_fixtures.py --check`       | Golden canonical/provider/redaction vectors current                                            |
| Python tests    | `pytest -q`                             | Unit, integration-capture/export, `requests`, lifecycle, review regressions, sandbox, chat app |
| Node tests      | `cd packages/node && npm test`          | Same coverage plus conformance, Python-golden parity, packed ESM/CJS consumers                 |
| Scenario matrix | `scripts/run_matrix.sh`                 | 22 artifact sets, strict verify, 20 Python↔Node parity comparisons                             |
| Packaging       | `scripts/smoke_python_wheel.sh`         | Clean-venv wheel install exports sync, async and `requests` calls                              |
| Performance     | `scripts/benchmark.py`, `npm run bench` | Caller overhead, worker cost, 200 calls/s for 60 s                                             |
| Ledger          | `scripts/acceptance_ledger.py`          | Maps every one of 64 acceptance IDs to artifact evidence                                       |


Tests carry acceptance IDs (for example `@pytest.mark.ac("AC-LIF-03")`), so the ledger is generated from evidence and never hand-entered.

## 7. Current state

From [STATUS](agent/STATUS.md), dated 2026-10-05:

- Milestones M0–M5 are complete. M6 (hardening) is complete apart from performance qualification. M7 (release qualification) is partial.
- The acceptance ledger shows **62 of 64 pass, 2 partial, 0 fail**. The partials are AC-PER-01/02: performance targets were met, but on a shared machine, not a dedicated runner.
- Measured overhead: added caller cost p95 is 0.046 ms (Python) and 0.068 ms (Node) against a 0.2 ms target. 13,000 of 13,000 calls were delivered at 200 calls/s with zero drops.
- The CI workflow (Python 3.11/3.13 × Node 22/24 on Ubuntu) is defined but has not been executed.

Local setup on macOS (2026-10-06, Python 3.13 / Node 22): 271 Python tests ran with 1 failure, all Node tests passed, every matrix scenario passed and the wheel smoke test passed. The one failure, `test_fork_child_fresh_state`, is a macOS limitation: the forked child crashes in the system proxy lookup. It is not an SDK defect, and CI runs on Linux.

## 8. Open work

1. Run the CI matrix, especially Python 3.13 and Node 24.
2. Qualify the benchmarks on a nominated, idle, dedicated runner. If the warm-worker median still exceeds 0.5 ms, optimize memo keys and chain steps.
3. Later phases, all outside this repository's scope: the production ingest backend and cross-process case stitcher, the console, framework adapters and more providers.



## 9. Further reading


| Topic                                   | Document                                                          |
| --------------------------------------- | ----------------------------------------------------------------- |
| Design decisions (ADR-01–17)            | [02 — Decisions](agent/02-decisions.md)                           |
| Lifecycle, concurrency, delivery rules  | [03 — Architecture spec](agent/03-architecture.md)                |
| Field semantics, hashing, normalization | [04 — Wire contract](agent/04-wire-contract.md)                   |
| Acceptance IDs and test assertions      | [06 — Acceptance and tests](agent/06-acceptance-and-tests.md)     |
| Sandbox commands                        | [07 — Sandbox runbook](agent/07-sandbox-runbook.md)               |
| Privacy, limits, failure modes          | [09 — Privacy and operations](agent/09-privacy-and-operations.md) |
| Defects found and fixed after review    | [11 — Code review](agent/11-code-review.md)                       |


