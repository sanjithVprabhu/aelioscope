# Aelio Instrumentation SDK — Engineering Handoff

> **Historical handoff — status checked 2026-10-05.** At the initial documentation review, the implementation described here was absent. A new two-language implementation now exists; see [current status](agent/STATUS.md) and the [executed-code review](agent/11-code-review.md). The version numbers, performance measurements, and “32 passing tests” below remain historical claims. Start with the [new agent execution guide](agent/README.md), which supersedes this document. The [decision log](agent/02-decisions.md) records intentional contract changes. Original technical material is retained below for provenance.

> **Audience:** a coding agent (or engineer) continuing this work with no prior context.
> **Read this whole file before changing code.** Sections 4–6 are the contract; section 12 is the backlog.

---

## 0. TL;DR

- **What it is:** a Python SDK that a team adds to their AI agent with one line (`aelio.init(...)`). It captures every LLM call the agent makes (OpenAI chat completions, OpenAI Responses, Anthropic messages, and any OpenAI-/Anthropic-compatible endpoint). It reconstructs tool calls and groups calls into **cases** (one unit of agent work). It ships everything to the Aelio backend over **OTLP/HTTP**.
- **How it captures:** it hooks the HTTP client (`httpx2`/`httpx`) that the official provider SDKs send through, and parses the providers' public **wire formats**. It does **not** patch SDK methods.
- **What it sends:** spans (one per LLM call, one per reconstructed tool call) plus content records (each unique message, sent once, keyed by hash). Raw facts only. Cost, outcome, variant and intent are computed server-side.
- **Status:** working v0. **32 end-to-end tests pass, stable across repeated runs.** Real `openai` and `anthropic` SDKs run against a mock provider, and a collector decodes the protobuf and validates every record against the schema.
- **Biggest open items:** isolating the true hot-path overhead (§11), a `requests`-library hook, more providers (Bedrock/Gemini), framework-layer integrations, the TypeScript SDK, and the server-side stitcher (§12).

---

## 1. Product context (why this exists)

Aelio is an observability and optimization console for AI agent fleets, built on **process mining over agent traces**. The console (see the "Aelio Console Chart Reference" spec) shows cost per resolved case, wasted spend, silent-failure rate, policy adherence, latency, process variants and ranked findings with one-click fixes.

All of that depends on this SDK producing complete, honest, well-structured data. Key product rules that shape the SDK:

1. **Never fabricate a number.** Unknown is shown as unknown. So the SDK must never emit `0` for something the provider didn't report.
2. **Every number carries its denominator.** So the SDK must make populations countable: cases, attempts, partial streams.
3. **The end user does nothing.** The developer adds one line and nothing else. Every other signal (case boundaries, tool calls, retries) must be **inferred** from traffic. Optional explicit hints exist but are never required.
4. **Text is required.** Search, intent clustering, variant labelling and LLM-judged outcomes all need prompts and responses. So content is captured by default, redacted in-process.

Glossary:
- **Span:** one step: one LLM call attempt, or one tool execution.
- **Case:** all spans for one unit of work, such as one support conversation or one task run. On the wire, **case id = OTel trace id**.
- **Variant:** the ordered path of activity types inside a case. Computed server-side.
- **Terminal activity / outcome:** whether a case resolved. Computed server-side. **Never on the wire.**
- **Tier (L0–L6):** how much of the schema a source fills: structure, timing, cost, cache, semantics, change, control. Computed server-side from which fields are present.

---

## 2. Quickstart

### 2.1 Environment used to build this

| Component | Version |
|---|---|
| Python | 3.13 |
| openai | 3.24.0 (uses `httpx2`) |
| anthropic | 1.11.0 (uses `httpx2`) |
| httpx2 | 2.13.0 |
| opentelemetry-sdk / exporter-otlp-proto-http / proto | 1.45.0 |
| pytest / pytest-asyncio | 9.1.1 / 1.4.0 |

```bash
pip install openai anthropic opentelemetry-sdk opentelemetry-exporter-otlp-proto-http \
            opentelemetry-proto pytest pytest-asyncio
```

### 2.2 Run the tests

```bash
cd aelio-sdk
python -m pytest tests -q -p no:cacheprovider        # expect: 32 passed in ~8s
python -m pytest tests -q -s -k overhead              # prints a (noisy) per-call timing
```

Each test spins up the **mock LLM server** and the **validating OTLP collector** in-process, on random local ports. No network or API keys are needed.

### 2.3 Use the SDK

```python
import aelio
aelio.init(api_key="...", endpoint="https://ingest.aelio.dev",   # endpoint is a PLACEHOLDER
           service_name="support-agent", service_version="1.4.0", environment="prod")

# ...agent code unchanged: openai.OpenAI(), anthropic.Anthropic(), raw httpx to compatible endpoints...

# Optional hints (never required):
with aelio.case("ticket-4411"):            # pin a case boundary to your own id
    ...
with aelio.session("conv-9"):              # tag a session/thread id
    ...
with aelio.prompt("refund-policy", "v7"):  # tag prompt identity (not visible on the wire otherwise)
    ...

aelio.flush()      # drain worker + exporters (tests, serverless)
aelio.shutdown()   # also registered via atexit
aelio.stats()      # {"processed", "dropped", "internal_errors"}
```

Environment variable fallbacks: `AELIO_API_KEY`, `AELIO_ENDPOINT`, `AELIO_SERVICE_NAME`.

`init()` options: `capture_content` (default True), `redact` (`"default"`, `None`, or a `Callable[[str], str]`), `span_exporter` / `log_exporter` (inject in-memory exporters for unit tests), `export_timeout_s`, `schedule_delay_ms`, `queue_size`.

---

## 3. Repository layout

```
aelio-sdk/
├── HANDOFF.md              ← this file
├── aelio/
│   ├── __init__.py         public API: init/flush/shutdown/stats/case/session/prompt; _Runtime (worker thread, queue, fork handling)
│   ├── schema.py           SINGLE SOURCE OF TRUTH: attribute names, enums, validate_span(), validate_content()
│   ├── wire.py             HTTP hooks: Client.send/AsyncClient.send + Response.iter_bytes/aiter_bytes/close/aclose; Capture
│   ├── providers.py        endpoint detection; request/response/SSE parsing → Call; usage normalization
│   ├── canonical.py        provider-neutral message + tool-def canonical forms; hashing; MessageMemo
│   ├── cases.py            CaseTracker: prefix-chain case assignment, retry grouping, pending tool calls
│   ├── core.py             Recorder.record(): emits content records, tool spans, the llm span
│   ├── emitter.py          private OTel TracerProvider/LoggerProvider; case-id-as-trace-id generator
│   └── redact.py           default PII redactor (secrets, email, Luhn-valid cards, phones)
├── sandbox/
│   ├── mock_llm.py         deterministic mock of OpenAI chat/responses + Anthropic messages (JSON, SSE, gzip, errors)
│   └── collector.py        OTLP/HTTP receiver; decodes protobuf; validates against aelio.schema; query helpers
└── tests/
    ├── conftest.py         starts servers, init()s aelio once per session, Run helper, client fixtures
    ├── agents.py           minimal custom agents (OpenAI chat, Anthropic, Responses) incl. streaming variants
    ├── test_capture.py     end-to-end capture per API, streaming, errors, retries, async, raw responses
    ├── test_cases_and_safety.py   case assignment edge cases, redaction, dedup, isolation, outage, overhead
    └── test_schema.py      proves the validator rejects bad payloads (so "clean" means something)
```

---

## 4. Architecture

### 4.1 Data flow

```
customer code
   │  openai / anthropic SDK (any entry point: create, parse, stream helpers, with_raw_response)
   ▼
httpx2.Client.send  ──[hook: wire.send]──►  _begin(): path match? capture raw request bytes, start time,
   │                                         retry header, explicit scope (contextvars). NO parsing here.
   ▼
httpx2.Response  ──[hook: iter_bytes/aiter_bytes]──► Capture.feed(chunk): tee decoded bytes, record TTFT
   │              ──[hook: close/aclose, GC finalizer]──► Capture.finish(complete)
   ▼
Capture.finish  ──► runtime.submit(job)   (bounded queue, put_nowait; full → drop + count)
                         │
                         ▼   single background worker thread, FIFO
                  Capture.process():
                    parse_request()          (memoized per message)
                    parse_error() | assemble_stream() | json → parse_response_json()
                    Recorder.record():
                      1. emit content records (dedup by hash, once per process)
                      2. CaseTracker.assign()  → case id, source, confidence, chain.parent
                      3. close pending tool calls whose results appear in this input → tool spans
                      4. emit the llm span (trace id = case id)
                      5. register chain.self + response id; register this output's tool calls as pending
                         │
                         ▼
                  Emitter (private OTel providers, BatchSpanProcessor / BatchLogRecordProcessor)
                         │
                         ▼
                  OTLP/HTTP protobuf → {endpoint}/v1/traces  and  {endpoint}/v1/logs
                  header: authorization: Bearer <api_key>
```

### 4.2 Why a single FIFO worker

Ordering matters. Call N's tool calls must be registered as pending, and its `chain.self` recorded, before call N+1 is processed. Otherwise N+1 can't find its case or close the tool spans. One worker processing jobs in completion order guarantees this for sequential agents. **Do not parallelize the worker** without replacing this guarantee, for example by sharding by conversation.

---

## 5. Design decisions (the contract — change only with a written reason)

**D1 — Capture at the HTTP wire, not by patching SDK methods.**
The SDKs expose many entry points (`create`, `parse`, `stream()` helpers, `with_raw_response`), and several bypass `create`. In openai 3.24, `chat.completions.stream()` builds its own partial. In anthropic 1.11, `messages.stream()` calls `_post` directly. Method patching misses calls and breaks on SDK releases. Every entry point goes through one `send()`.

Side benefits: any OpenAI- or Anthropic-compatible endpoint works (vLLM, LiteLLM, OpenRouter, Azure-style hosts, raw custom agents using httpx), and each SDK retry is visible as its own attempt.

**D2 — Parse public wire formats.** Provider HTTP APIs are versioned and documented, so they change far less than SDK internals. The same parsers (`providers.py`, `canonical.py`) can run inside a future gateway or proxy unchanged.

**D3 — Transport is OTLP/HTTP protobuf; namespace is `aelio.*`.** Standard OTel collectors work. Third-party OTel data can be mapped server-side with the same pipeline. Some standard OTel keys are used where they fit: `service.name`, `server.address`, `http.response.status_code`, `error.type`, `deployment.environment.name`.

**D4 — Raw facts only on the wire.** No cost, outcome, terminal activity, variant or intent. The validator **rejects** any attribute starting with `aelio.cost`, `aelio.outcome`, `aelio.variant`, `aelio.intent` or `aelio.terminal`. This keeps derivations fixable server-side, including retroactively.

**D5 — Content is content-addressed and sent once.** Each canonical message is sent as an OTLP **log record** whose body is canonical JSON. Spans carry only hashes. Dedup is per process (LRU, 200k hashes). Repeated conversation history therefore costs almost nothing after the first send.

**D6 — Usage normalization (critical for cost correctness).**
- `aelio.usage.input_tokens` **excludes** cache reads and cache writes. Total input = `input + cache_read + cache_write`.
- OpenAI (chat and Responses) reports prompt/input tokens **including** cached ones, so we subtract `cached_tokens` and `cache_write_tokens`, clamped at ≥0.
- Anthropic's `input_tokens` already excludes `cache_read_input_tokens` and `cache_creation_input_tokens`, so it maps directly.
- `output_tokens` is inclusive. `reasoning_tokens` is an informational subset.
- `aelio.usage.raw` always carries the provider's original usage JSON, so the server can re-derive if this mapping is ever wrong.

**D7 — Absent is not zero.** If the provider didn't report usage (for example, an OpenAI stream without `stream_options.include_usage`, or a cut-off stream), the span has `aelio.usage.status="absent"` and **no** usage fields. The validator enforces this.

**D8 — Case id = trace id.** A custom `IdGenerator` forces the trace id from a contextvar, so all spans of a case share one trace. **Every Aelio span is a root span**: no parent. They are started with an empty `Context()`, so a customer's ambient span is never used as a parent. The collector rejects any Aelio span with a parent, because the parent would be an orphan we never send.

**D9 — Case assignment by history-prefix chaining** (`cases.py`). See §7 for the algorithm. System messages are excluded from the chain because agents often inject dynamic content into system prompts (dates, memory, RAG).

**D10 — The server is authoritative for stitching.** SDK chaining only works within one process. With multiple workers or pods, request N+1 can land elsewhere. Every LLM span therefore carries `aelio.case.chain.parent` and `aelio.case.chain.self` (and `previous_response_id` for Responses), so the server can stitch across processes by joining `parent → self`.

**D11 — Tool spans are reconstructed from the wire.** A model's tool call (id, name, args) appears in response N. The tool result with the same id appears in request N+1. Tool span timing runs from the end of response N to the start of request N+1, marked `aelio.timing.source="reconstructed"`. This is a wall-clock window, not exact execution time; parallel tool calls share the same window.

**D12 — Stream completeness comes from protocol terminal events, not socket draining.** SDKs stop reading right after `[DONE]` or `message_stop`, so "the iterator didn't finish" does **not** mean partial. Terminal events:
- chat: `[DONE]` or any `finish_reason`
- Responses: `response.completed`, `response.incomplete` or `response.failed`
- Anthropic: `message_stop`

No terminal event → `aelio.capture.partial=true` and usage absent.

**D13 — Retries.** Each attempt is its own LLM span with `aelio.llm.retry.attempt` taken from the SDK's own `x-stainless-retry-count` header (0 = first try). A failed attempt's input key is remembered for 120 s. An identical later request joins the same case with `case.source="retry"`, confidence 1.0 if the header is >0 (SDK retry), or 0.9 otherwise (app-level retry loop).

**D14 — Never hurt the host application.**
- Private `TracerProvider`/`LoggerProvider`. The SDK never calls `set_tracer_provider`.
- All hook code is wrapped. Internal failures increment `internal_errors` and never raise.
- Exceptions from the real `send()` are re-raised unchanged, after recording a transport-error span.
- The queue is bounded and never blocks: if full, the job is dropped and counted.
- On fork, the worker restarts (`os.register_at_fork`).
- Hooks are idempotent (`_aelio_patched` flag) and reversible on `shutdown()`.
- If the collector or backend is down, export fails in the background and customer calls are unaffected (tested).

**D15 — Redaction happens before hashing, in-process.** Because redaction precedes hashing, chaining still works on redacted content. The default redactor covers API secrets, emails, Luhn-valid card numbers, and phones (`+` with 8–15 digits; separated groups totalling 10–13 digits; or exactly 10 contiguous digits). Long contiguous digit runs such as order ids are kept. If a custom redactor raises, the text becomes `[REDACTION_FAILED]`: we fail closed.

**D16 — Hot path does almost nothing.** On the caller's thread: path match, keep a reference to the raw request bytes, timestamps, tee response chunks. All JSON parsing, normalization, redaction, hashing and OTel work happens on the worker.

**D17 — Normalization is memoized per raw message** (`MessageMemo`, 100k entries, keyed by blake2b of tag + sorted JSON). Without this, redaction re-scanned the entire history on every call. Profiling showed 85% of worker time in regex. Memoized results are shared objects: **never mutate canonical message objects.**

---

## 6. Wire schema reference (v0.1)

`schema.py` is authoritative. If this table and the code disagree, the code wins and this table must be fixed.

### 6.1 Resource attributes (once per process)

| Key | Notes |
|---|---|
| `service.name` | from `init(service_name)` or `AELIO_SERVICE_NAME`, else `unknown_service` |
| `service.version` | optional |
| `deployment.environment.name` | optional |
| `aelio.schema_version` | `"0.1"`; collector rejects resources without it |
| `aelio.sdk.name` / `aelio.sdk.version` / `aelio.sdk.language` | `aelio-python` / `0.1.0` / `python` |

### 6.2 Every span

| Key | Type | Required | Notes |
|---|---|---|---|
| `aelio.span.kind` | enum | yes | `llm, tool, agent, handoff, retrieval, embedding, guardrail, chain` (v0 emits `llm` and `tool`) |
| `aelio.capture.layer` | enum | yes | `wire, framework, manual` (v0 emits `wire`) |
| `aelio.timing.source` | enum | yes | `measured, reconstructed` |
| `aelio.case.id` | 32 hex | yes | **must equal trace id** |
| `aelio.case.source` | enum | yes | `explicit, prefix_chain, response_chain, retry, new, unmatched_continuation` |
| `aelio.case.confidence` | float [0,1] | yes | see §7; feeds console D8 "grouping" |
| `aelio.case.key` | string | – | developer key when `source=explicit` |
| `aelio.session.id` | string | – | explicit only |
| `aelio.user.hash` | string | – | reserved, explicit only, hashed |
| `aelio.capture.partial` | bool | – | stream ended without terminal event / body cut off |
| `http.response.status_code` | int | – | absent on transport errors |
| `server.address` | string | – | request host |
| `error.type` | string | – | provider error type (`rate_limit_error`, ...) or exception class (`ConnectError`) |
| OTel status | | | ERROR with description = error type on failure |

### 6.3 LLM span (`aelio.span.kind = llm`)

| Key | Type | Req | Notes |
|---|---|---|---|
| `aelio.llm.provider` | string | yes | `openai`, `anthropic` (official hosts) or `openai_compatible`, `anthropic_compatible` |
| `aelio.llm.api` | enum | yes | `openai.chat_completions, openai.responses, anthropic.messages` |
| `aelio.llm.request.model` | string | yes | `"unknown"` if missing |
| `aelio.llm.response.model` / `.response.id` | string | – | |
| `aelio.llm.request.previous_response_id` | string | – | Responses API server-side state |
| `aelio.llm.request.stream` | bool | yes | |
| `aelio.llm.request.temperature` / `.top_p` / `.max_tokens` / `.tool_choice` | | – | `tool_choice` flattened to `"auto"`, `"function:get_weather"`, ... |
| `aelio.llm.input.messages` | string[] of `c_` hashes | yes | ordered, system first if present |
| `aelio.llm.output.messages` | string[] of `c_` hashes | – | required on success unless partial |
| `aelio.llm.tool_defs` | `c_` hash | – | hash of the offered tool set |
| `aelio.llm.tool_calls.count` | int | – | |
| `aelio.llm.finish_reason` | enum | – | `stop, tool_calls, length, content_filter, refusal, other` |
| `aelio.llm.finish_reason.raw` | string | – | provider value |
| `aelio.llm.ttft_ms` | float | – | streaming only; validator rejects it on non-stream calls |
| `aelio.llm.retry.attempt` | int | yes | 0 = first try |
| `aelio.case.chain.parent` / `.chain.self` / `.chain.self_alternatives` | `h_` hashes | – | server stitching (D10) |
| `aelio.prompt.id` / `aelio.prompt.version` | string | – | only via `aelio.prompt()` |
| `aelio.usage.status` | enum | yes | `reported, absent` |
| `aelio.usage.input_tokens` / `output_tokens` / `cache_read_tokens` / `cache_write_tokens` / `reasoning_tokens` | int | – | only when `reported`; semantics per D6 |
| `aelio.usage.raw` | JSON string | – | provider original |

### 6.4 Tool span (`aelio.span.kind = tool`)

| Key | Notes |
|---|---|
| `aelio.tool.name`, `aelio.tool.call_id` | required |
| `aelio.tool.call.message` | `c_` hash of the assistant message containing the call (required) |
| `aelio.tool.result.message` | `c_` hash of the message containing the result (required) |
| `aelio.tool.requested_by` | 16-hex span id of the LLM span that requested it (required) |
| `aelio.tool.result.is_error` | true when Anthropic `tool_result.is_error` |
| `aelio.timing.source` | must be `reconstructed` for wire-layer tool spans |

Tool args and results are **not** duplicated into separate records. Read them from the referenced messages by `call_id`.

### 6.5 Content records (OTLP log records)

- **body:** canonical JSON string (`json.dumps(sort_keys=True, separators=(",",":"), ensure_ascii=False)`)
- **event_name:** `aelio.content`
- **attributes:**
  - `aelio.content.hash`: `c_` + first 32 hex of sha256(body)
  - `aelio.content.kind`: `message` or `tool_defs`
  - `aelio.content.redacted`: bool
  - `aelio.content.bytes`
  - `aelio.schema_version`

The collector recomputes the hash and checks the body is canonical.

**Canonical message:**

```json
{"role": "system|user|assistant|tool",
 "parts": [
   {"type": "text", "text": "..."},
   {"type": "tool_call", "id": "call_1", "name": "get_weather", "args": "<canonical JSON string>"},
   {"type": "tool_result", "id": "call_1", "content": [ ...parts... ], "is_error": true},
   {"type": "image", "ref": "r_<32hex of sha256(url|data|file_id)>"},
   {"type": "reasoning", "text": "..."}  /  {"type": "reasoning", "redacted": true},
   {"type": "other", "raw_type": "input_audio"}
 ]}
```

Rules:
- A message whose parts are **all** `tool_result` gets role `tool`. This holds for every provider, so Anthropic's user-role tool results become `tool`.
- `developer` maps to `system`.
- Metadata is dropped: `cache_control`, item `id`/`status`, nulls, thinking signatures, encrypted reasoning, annotations.
- Tool `args` are parsed and re-serialized canonically when they're valid JSON, so OpenAI's string args and Anthropic's object input hash identically. Invalid JSON is kept as a raw string.
- Image bytes are never sent, only a ref hash.

**Canonical tool defs:** `{"tools": [{"name", "description", "parameters"} | {"name", "builtin": true}]}`

**Hash and id formats:**

| Prefix | Meaning |
|---|---|
| `c_` + 32 hex | content hash |
| `h_` + 32 hex | chain hash: `sha256(f"{prev}:{h}")`, starting from `"h_root"` |
| `r_` + 32 hex | media ref |
| (32 hex) | explicit case id: `content_hash({"case_key": key})` without the `c_` prefix |

### 6.6 Provider mapping cheatsheet

| Concept | OpenAI chat | OpenAI Responses | Anthropic messages |
|---|---|---|---|
| path suffix | `/chat/completions` | `/responses` | `/messages` |
| system | `system`/`developer` messages | `instructions` param + system items | `system` param (string or blocks) |
| tool call | `message.tool_calls[].function{name,arguments}` | `function_call{call_id,name,arguments}` item | `tool_use{id,name,input}` block |
| tool result | `role=tool, tool_call_id` | `function_call_output{call_id,output}` | `tool_result{tool_use_id,content,is_error}` in user msg |
| finish | `finish_reason` | `status` + `incomplete_details.reason` (+ any function_call → `tool_calls`) | `stop_reason` |
| usage in | `prompt_tokens` (incl. cache) | `input_tokens` (incl. cache) | `input_tokens` (excl. cache) |
| cache | `prompt_tokens_details.cached_tokens`, `.cache_write_tokens` | `input_tokens_details.cached_tokens` | `cache_read_input_tokens`, `cache_creation_input_tokens` |
| reasoning | `completion_tokens_details.reasoning_tokens` | `output_tokens_details.reasoning_tokens` | `output_tokens_details.reasoning_tokens` |
| stream terminal | `[DONE]` / finish_reason | `response.completed/incomplete/failed` | `message_stop` |
| stream usage | only with `stream_options.include_usage` | in `response.completed` | `message_start` + cumulative `message_delta` |

---

## 7. Case assignment algorithm (`cases.py`, `core.py`)

```
input  = request messages as [(role, hash)]
convo  = input without system messages
chain  = rolling hash over convo hashes              # chain[k] = H(chain[k-1], h_k)
parent = chain[index of last assistant message]      # None if no assistant message
attempt_key = rolling(all input hashes incl. system + [tool_defs_hash, model])[-1]

if explicit case (aelio.case(key))                  → explicit,               1.0
elif attempt_key failed within 120 s                 → retry,                  1.0 (SDK header>0) / 0.9
elif previous_response_id seen in this process       → response_chain,         1.0
elif parent is None                                  → new (fresh case id),    1.0
elif parent in chain_self map:
     one case maps to it                             → prefix_chain,           1.0
     several cases map to it (identical histories)   → prefix_chain (latest),  0.5
else                                                 → unmatched_continuation (fresh id), 0.6

after the call succeeds:
  chain_self = rolling(convo + output hashes)[-1]    # chat: one per choice; others: whole output
  register chain_self → case; register response_id → case
  register each output tool_call id as pending (name, message hash, end time, span id, case)
after the call fails:
  remember attempt_key → case (for retry grouping)
```

Why `parent == previous chain_self` works: request N+1's history is request N's input followed by N's output. So the rolling hash up to N+1's last assistant message equals N's `chain_self`. This holds for chat (tool results come after the assistant message), Anthropic (tool results in the next user message), and Responses with manual history (all output items echoed contiguously).

**Known breakers**, all of which should degrade to `unmatched_continuation`, never mis-assign:
- frameworks that trim or summarize history (sliding windows, compaction)
- edited or reordered history
- assistant messages re-serialized with content changes

LRU sizes: chains, responses and pending tool calls are 50k each; failures are 10k.

---

## 8. Sandbox

### 8.1 Mock LLM (`sandbox/mock_llm.py`)

`ThreadingHTTPServer` implementing all three APIs, JSON and SSE (chunked). Behaviour is scripted by keywords in the latest user text:

| Keyword | Effect |
|---|---|
| `weather` (with tools) | model calls `get_weather`; `two cities` → two parallel calls |
| *(tool result present)* | model answers in text |
| `FAIL429` | first attempt per unique text → 429 (`retry-after: 0`); retries succeed |
| `FAIL400` | 400 `invalid_request_error` |
| `GZIP` | non-streaming body gzip-compressed |
| `SLOW` | 150 ms pause |
| `CUTOFF` | stream stops mid-way without terminal event |
| `CACHE` in system prompt | usage reports cache reads (and Anthropic cache writes) |

Otherwise the mock replies `Echo: <first 80 chars>`. Response models get a `-2026` suffix so request and response model differ.

> ⚠️ Each call against the mock takes about 44 ms because of `http.server` and TCP delayed-ACK. **Do not use the sandbox for latency numbers.** Use `httpx2.MockTransport` (see §11).
>
> ⚠️ Occasionally a `ConnectionResetError` traceback from the mock server prints during the suite, around the 429 test. Tests still pass. Likely the client closing the 429 connection early. Worth silencing or fixing in the mock (backlog P2-6).

### 8.2 Collector (`sandbox/collector.py`)

OTLP/HTTP on `/v1/traces` and `/v1/logs`. It decodes protobuf (gzip-aware) and validates:
- every span via `schema.validate_span()`
- every content record via `schema.validate_content()`
- that no Aelio span has a parent
- that resources carry the schema version

It records the `authorization` header. Query helpers: `llm()`, `tools()`, `dangling()` (hashes referenced by spans but never received), `message(h)`, `content_dupes`. `Handler.fail_with = 503` simulates an outage.

### 8.3 Test harness

- `aelio.init()` runs **once per session** because the SDK is global.
- `Run()` clears spans and errors (not contents, since dedup is process-wide) and flushes on exit.
- `assert_clean()` requires: no validation errors, no dangling references, no duplicate content.
- Every test uses a unique `tag` in its user text so conversations from different tests never chain into each other.

---

## 9. Test inventory (32 tests)

**test_capture.py**
- OpenAI chat tool loop: 2 LLM + 2 tool spans, one case, `parent == prev self`, tool timing inside the gap, `requested_by` linkage, echoed assistant message hashes equal, args canonical, resource and auth present.
- Usage excludes cached tokens (OpenAI).
- Streaming tool loop with usage: args reassembled from deltas, TTFT recorded.
- Streaming without `include_usage`: usage **absent**, not zero.
- Stream abandoned midway: `partial=true`, usage absent.
- Gzip response decoded.
- `with_raw_response` captured and its return type unchanged.
- HTTP 400: error status, `error.type`, no output, usage absent.
- 429 then retry: two attempt spans, attempt 0/1, same case, `source=retry`.
- Transport failure: `error.type=ConnectError`, no HTTP status, exception re-raised.
- Anthropic tool loop with `cache_control` system blocks: input not reduced, cache read/write, system canonicalized, tool results get role `tool`.
- Anthropic `messages.stream()` helper, which bypasses `create`, still captured; args reassembled.
- Anthropic stream cut off by server: partial.
- Responses API with manual history; with `previous_response_id` (`response_chain`); streaming.
- Async: AsyncOpenAI (plain and stream) and AsyncAnthropic stream.
- Non-LLM traffic (GET `/models`, POST `/embeddings`) ignored.

**test_cases_and_safety.py**
- 6 concurrent agents with identical system prompts → 6 cases, each with 2 LLM + 2 tool spans.
- Dynamic system prompt still chains.
- Identical conversations from two users → confidence 0.5 on the ambiguous continuation.
- Unseen history → `unmatched_continuation`, 0.6, `chain.parent` present.
- Explicit `case`/`session`/`prompt` scoping, including outside-the-block behaviour.
- PII redacted before leaving the process, chaining intact, `redacted` flag set.
- Non-Luhn 13-digit number kept.
- History content sent exactly once (5-turn conversation → 11 records).
- Customer's own OTel provider and spans untouched; Aelio spans never parented to theirs.
- Collector returning 503: customer calls all succeed with correct outputs, `internal_errors == 0`.
- Overhead smoke check. Noisy; see §11.

**test_schema.py**
- The validator accepts a good span and rejects: absent-with-fields, case≠trace, derived fields, bad enum, negative ints, non-hash refs, TTFT on non-stream, success without output, out-of-range confidence, end before start, non-canonical or mismatched content.

---

## 10. Invariants checklist — must hold after any change

- [ ] `python -m pytest tests -q` → all pass, three runs in a row.
- [ ] No Aelio code path can raise into the caller or alter the response object, bytes or exception.
- [ ] No span has a parent. `aelio.case.id == trace id`.
- [ ] No derived fields on the wire (D4). No `0` standing in for unknown (D7).
- [ ] Every hash referenced by a span is delivered as a content record (`dangling() == []`).
- [ ] A message produces the same hash whether seen in a response or echoed in a later request.
- [ ] Redaction runs before hashing and before anything is queued for export.
- [ ] Hot path does no JSON parsing, regex or hashing.
- [ ] Worker remains single and FIFO (or the ordering guarantee is replaced explicitly).
- [ ] Schema changes are made in `schema.py`, covered by `validate_span`, tested in `test_schema.py`, and this file is updated. Additive changes keep `0.x`; renames or removals bump `SCHEMA_VERSION`.

---

## 11. Performance — current state

Measured with `httpx2.MockTransport` (no network), a 42-message, 24 KB chat request, and in-memory exporters:

| Measurement | Value |
|---|---|
| Apparent per-call overhead in a tight loop, **before** memoization | ~5.5 ms |
| Apparent per-call overhead in a tight loop, **after** memoization (D17) | ~3.3 ms |
| Worker CPU per call under cProfile (profiler inflates) | ~1.5 ms |
| OpenAI SDK's *own* request transform for the same payload, under cProfile | ~29 ms/call |

**Interpretation, not yet proven.** The caller-thread work is tiny. The apparent overhead is mostly the background worker competing for the GIL in a zero-latency loop. With real LLM latency (hundreds of ms), the worker runs while the caller waits on the network.

**Unfinished:** isolate the caller-thread-only cost. Pause the worker by replacing `runtime.submit` with `list.append`, compare enabled vs disabled, then replay jobs to time the worker alone.

Remaining worker hotspots from the profile:
- `MessageMemo.get_or` → `json.dumps` of each raw message for the cache key
- `cases.rolling` recomputing chains over full history three times per call
- OTel attribute cleaning on large `input.messages` arrays

Budgets to aim for:
- caller thread < 0.2 ms/call
- worker < 0.5 ms/call at 50 messages
- zero drops at 200 calls/s per process

---

## 12. Backlog (prioritized, with acceptance criteria)

### P0 — finish v0 hardening
1. **Isolate hot-path overhead** (§11). *Done when:* a benchmark script reports caller-only and worker-only costs separately, and a regression test asserts caller-only stays under budget.
2. **Cut worker cost.**
   - Cache rolling-chain prefixes per conversation. Reuse `chain[k]` from the parent instead of recomputing from root.
   - Memoize `tool_defs` normalization.
   - Consider hashing raw message bytes for the memo key.
   *Done when:* worker < 0.5 ms/call for the §11 payload.
3. **`requests` library hook** for custom agents calling endpoints with `requests`. Patch `requests.Session.send`, tee `Response.iter_content`/`content`. Must not capture the OTLP exporter's own requests: they go to non-LLM paths, but also add an explicit `_inside` guard in the exporter thread. *Done when:* `test_capture` includes a raw-`requests` agent producing an identical span shape.
4. **Unanswered tool calls.** When a pending tool call expires (case ends after a tool call, or the agent crashed), emit a tool span with `aelio.tool.result.message` absent and a status such as `aelio.tool.outcome="unanswered"`. Add to schema and validator; validator currently requires the result message. *Done when:* tested via a TTL override.
5. **`capture_content=False` path.** Spans must still carry hashes; no content records sent; collector must not flag dangling references in this mode (add a resource flag `aelio.content.capture=false`). *Done when:* tested.
6. **Packaging:** `pyproject.toml` (package `aelio`, extras `[openai]`, `[anthropic]`), version single-sourced, `py.typed`, a CI workflow running tests on 3.10–3.13.
7. **Configurable redaction:** allow extra patterns and allowlists; document limits. Regex PII detection is best-effort; offer a "no text, hashes only" mode for strict customers.

### P1 — breadth
1. **More wire formats:** AWS Bedrock (Converse + InvokeModel), Google Gemini / Vertex (`generateContent`, `streamGenerateContent`), Azure OpenAI host detection (`*.openai.azure.com` → `provider=azure_openai`), OpenAI embeddings (`kind=embedding`).
2. **Framework layer** (`capture.layer=framework`):
   - OpenAI Agents SDK trace processor
   - LangChain/LangGraph callback handler
   - Claude Agent SDK hooks
   - LlamaIndex and CrewAI events

   These add agent/handoff/retrieval/guardrail spans and true tool execution timing. **Dedup rule:** the wire LLM span stays canonical and is the only carrier of tokens. Framework spans must reference wire spans (for example via `tool.call_id` or response id) rather than duplicating usage. Real tool spans from a framework replace reconstructed ones for the same `call_id`.
3. **TypeScript SDK** (Mastra, Vercel AI SDK, raw `fetch`): hook `globalThis.fetch` and undici; same schema, same canonicalization. Port `canonical.py` with byte-identical hashing, and add cross-language golden tests.
4. **Server-side ingest and stitcher:** OTLP receiver → join `chain.parent → chain.self` and `previous_response_id → response.id` across processes; merge cases; recompute confidence; compute tiers per source. The SDK's `case.id` is a hint the server may override.
5. **Gateway mode:** run `providers.py` + `canonical.py` inside an LLM proxy for zero-code capture in any language. This is also the future L6 enforcement point.

### P2 — later
1. L6 enforcement hooks (inline allow/warn/block with `gate.latency_us`).
2. Sampling: emit the sampling rate and support head sampling by case.
3. Self-telemetry export (dropped jobs, internal errors) as an OTel metric.
4. Multi-choice (`n>1`) chat: verify the server picks the right chain alternative.
5. Large-payload guard: captures above 32 MB are marked partial today; consider streaming hashing.
6. Silence or fix the mock server's occasional `ConnectionResetError` traceback.

---

## 13. How-tos

### Add a new provider wire format
1. `providers.detect_api()`: recognise method + path, and set `provider` from the host.
2. Add a constant to `schema.LLM_APIS`.
3. `providers.parse_request()`: model, stream flag, params, input messages via `norm.m(tag, raw, fn)`, tool defs.
4. Add `canonical.Normalizer` methods: one for messages (must give the **same hash** for a response message and its echo in the next request), one for tool defs.
5. `providers.parse_response_json()`: outputs, finish mapping to the enum, usage normalized per D6, raw usage kept.
6. Streaming: add an `_assemble_*` that rebuilds the non-stream object and sets `call.partial` when the terminal event is missing.
7. Extend `sandbox/mock_llm.py` with that API, JSON and SSE.
8. Add tests mirroring the existing ones: tool loop, streaming, error, cache usage.

### Add a schema field
1. Add the constant in `schema.py` with a comment on semantics and units.
2. Add validation (type, enum, cross-field rules) and a rejection case in `test_schema.py`.
3. Emit it in `core.py` (or the relevant layer). Never emit `None`; the emitter filters `None` anyway.
4. Update §6 of this file.

---

## 14. Open questions for the product owner

1. **Ingest endpoint and auth:** real URL, key format, per-environment keys? `https://ingest.aelio.dev` is a placeholder.
2. **Default content policy:** capture text by default with regex redaction (current), or hashes-only by default with opt-in text?
3. **Data residency / self-hosting** for enterprise customers. This affects whether content records go to a separate endpoint.
4. **Case semantics:** should `aelio.session()` imply a case boundary for chat products, where one session = one case?
5. **Retention:** content and spans may need different retention periods.
6. **Python floor:** built and tested on 3.13 only. Confirm minimum supported version, probably 3.9 or 3.10, and test it.
