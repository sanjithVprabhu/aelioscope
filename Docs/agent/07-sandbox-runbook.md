# Local sandbox and dummy-agent runbook

**Status:** the SDKs, `aelio_sandbox` CLI and npm scripts are implemented. The local scenario matrix has been rerun against the strengthened verifier; see [STATUS](STATUS.md) and the [code review](11-code-review.md) for evidence and remaining release gates. The code snippets below describe the intended flow; executable agents live in `sandbox/agents/`.

## What the sandbox proves

```text
Python or Node dummy agent
  -> actual installed provider SDK
  -> http://127.0.0.1:<mock-port>/v1/{chat/completions,responses,messages}
  -> SDK's real instrumentation + OTLP exporters
  -> http://127.0.0.1:<collector-port>/v1/{traces,logs}
  -> protobuf decoding + independent validation + persisted report
```

No real LLM, internet call, API credit or external backend is required after dependencies are installed. Use `sandbox-provider-key` for mock provider clients and `sandbox-aelio-key` for ingestion. These are distinct fake credentials so tests can detect accidental provider-key leakage. Bind services to loopback, allocate random free ports, and provide fixed-port flags for interactive debugging. Tests must restrict egress to the assigned loopback services.

## Build the harness in this order

1. Create `sandbox/pyproject.toml` with the `aelio_sandbox` package and pinned development dependency lock. Reuse generated OTLP protobuf message classes, not ad hoc JSON approximations.
2. Implement collector with both OTLP routes, decompression/size limits, authentication check, independent schema validation and query endpoints below. Positive and intentionally corrupt fixture tests come first.
3. Implement deterministic mock provider JSON responses for all three APIs; official client parsing must accept them. Then implement SSE equivalents from stored fixture events with programmable byte splitting and delays.
4. Implement Python dummy agent with a real provider client, then the matching Node agent. The only tools execute constant local dictionary lookups. No model-selected arbitrary code execution.
5. Add scenario runner that starts services, waits for readiness, starts one isolated agent subprocess, waits for its JSON lifecycle result, reconciles collector records, and writes artifacts. Every error path terminates spawned processes in `finally`.
6. Extend to retry/stream/privacy/outage scenarios and cross-language parity. A runner may orchestrate two SDK processes without implementing a production server stitcher.

## Collector interface

Default interactive bind: `127.0.0.1:4318`; automated mode uses port 0 and writes the selected port to its readiness JSON. Require `Bearer sandbox-aelio-key` on OTLP routes and localhost-only debug endpoints. Limit compressed and decompressed request bytes independently (initial 8 MiB compressed/16 MiB decompressed), with HTTP 413 for oversized input. Never log incoming authorization values; record only `auth_valid` and redacted request metadata.

| Route | Behavior |
|---|---|
| POST /v1/traces | Decode ExportTraceServiceRequest, validate resources/spans, accept unique spans, return encoded ExportTraceServiceResponse |
| POST /v1/logs | Decode ExportLogsServiceRequest, validate canonical content, store by scoped hash, return encoded ExportLogsServiceResponse |
| GET /healthz | 200 with readiness and schema versions |
| GET /debug/summary | Counts by SDK/API/case, validation errors, missing refs, suppressed refs, duplicates, conflicts, request/auth counters |
| GET /debug/records | Decoded spans/content for synthetic sandbox runs; paginated with deterministic ordering |
| POST /debug/faults | Configure bounded next-N failures by route, partial success, delayed ack, accepted-then-disconnect |
| POST /debug/reset | Clear state only between isolated SDK processes; return new receiver epoch |

Malformed protobuf produces 400. Full valid acceptance produces HTTP 200 and the proper response message (empty protobuf response may encode to zero bytes). Semantic-invalid test batches return HTTP 200 with signal-appropriate partial_success rejected counts and safe error text, retaining invalid-record diagnostics for tests. Auth failure produces 401 before storing. Faults intentionally override the selected behavior. Count inbound HTTP requests separately from unique accepted records.

Reconciliation checks input/output/tool-def hashes, tool call/result hashes, requested_by span existence, referenced call IDs and trace/case consistency. Missing refs are transient while other batches are in flight; after agent flush and at most 5 seconds of healthy collector reconciliation, they fail a content-mode run. Hashes-only refs go into `intentionally_suppressed`, never `missing_content`. Wrong same-hash bytes always fail. Identical duplicate delivery is counted but safely deduplicated.

Expose `llm()`, `tools()`, `message(hash)`, `missing_content()`, `hash_conflicts()` and `assert_clean()` in the Python test client. `assert_clean()` requires zero validation errors, zero conflicts, and zero unexplained missing links; it does **not** require zero retry duplicates.

## Mock provider interface

Default interactive bind: `127.0.0.1:8081`. Require fake provider bearer or Anthropic API-key headers according to the client being tested; never forward them. API routes are `/v1/chat/completions`, `/v1/responses`, `/v1/messages`. Add `/healthz` and loopback-only scenario controls.

Use an explicit scenario document keyed by test run, rather than ambiguous natural-language keyword detection. The scenario runner configures the mock through its local control endpoint before each isolated run. Keywords from the historical handoff may remain aliases for human debugging, but cannot be the only way to trigger failures.

| Scenario | Deterministic behavior |
|---|---|
| echo | Text reply `Echo: <latest user text>`; fixed synthetic model/id/usage |
| weather-two-cities | First request offers two get_weather calls (`call_chennai`, `call_pune`); after matching results, fixed final text |
| retry-429 | First request 429 with retry-after: 0; second success; keyed by run so retries see same state |
| http-400 | Every matching request fails with provider-shaped invalid_request_error |
| stream-tools | Same weather content emitted in indexed text/argument fragments |
| stream-no-usage | Valid terminal, no final usage fields |
| stream-cutoff | Stop after a partial JSON/argument event, no terminal |
| stream-finish-then-usage | Finish event followed by usage-only event and DONE |
| gzip | Compress JSON once with correct content encoding |
| pii | Include synthetic privacy sentinel text in input/output/tool paths |
| slow | Fixed controllable delays before headers and selected chunks |
| unanswered-tool | Tool requested, dummy agent exits normally without next provider call |

Fixtures must contain the fields the locked official clients require: IDs, object/type, model, output/message structure and provider-shaped errors. Preserve request vs response model distinction (`mock-weather` vs `mock-weather-resolved`) for assertions. Snapshot these fixtures and validate through the real clients, not only the parser under test. Record original uninstrumented client behavior for malformed/cutoff cases.

## Standard two-city scenario

Fixed tool schema:

```json
{"type":"function","function":{"name":"get_weather","description":"Return deterministic sandbox weather","parameters":{"type":"object","properties":{"city":{"type":"string","enum":["Chennai","Pune"]}},"required":["city"],"additionalProperties":false}}}
```

Fixed data: Chennai → `{"city":"Chennai","temp_c":31,"condition":"sunny"}`; Pune → `{"city":"Pune","temp_c":26,"condition":"cloudy"}`. Final assistant text: `Chennai: 31 C, sunny. Pune: 26 C, cloudy.` These are synthetic fixtures, not real weather.

The first request has one system message `You are a sandbox weather agent.` and one user message `What is the weather in Chennai and Pune?`. First response contains one assistant message with two tool calls and no text. Execute each only after checking the function name and city allowlist. Append two tool messages. Second request includes the original system/user, assistant calls, and both results. Second response contains the exact final text.

For Chat Completions this gives **2 LLM spans, 2 tool spans, 1 case, 6 message content records, 1 tool-def content record**. The same input/output may be delivered more than once after retry; count unique records. Anthropic normally places both results inside one user message, yielding **5 messages + 1 tool-def record** after normalization; compare language parity within the same provider fixture rather than claiming all providers have identical message boundaries.

## Python dummy agent target

Implement the following core in `sandbox/agents/python_agent.py`; CLI plumbing supplies URLs, run ID and scenario. Init precedes provider-client construction. Explicit scopes are intentionally absent in this default proof.

```python
import json
import os
import aelio
from openai import OpenAI

weather = {
    "Chennai": {"city": "Chennai", "temp_c": 31, "condition": "sunny"},
    "Pune": {"city": "Pune", "temp_c": 26, "condition": "cloudy"},
}
tool = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Return deterministic sandbox weather",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "enum": list(weather)}},
            "required": ["city"], "additionalProperties": False,
        },
    },
}
aelio.init(
    api_key="sandbox-aelio-key", endpoint=os.environ["AELIO_ENDPOINT"],
    service_name="sandbox-python", environment="sandbox",
    compatible_hosts=[os.environ["MOCK_AUTHORITY"]],
)
try:
    with OpenAI(api_key="sandbox-provider-key",
                base_url=os.environ["MOCK_BASE_URL"], max_retries=0) as client:
        messages = [
            {"role": "system", "content": "You are a sandbox weather agent."},
            {"role": "user", "content": "What is the weather in Chennai and Pune?"},
        ]
        first = client.chat.completions.create(
            model="mock-weather", messages=messages, tools=[tool])
        assistant = first.choices[0].message
        assert len(assistant.tool_calls or []) == 2
        messages.append(assistant.model_dump(exclude_none=True))
        for call in assistant.tool_calls:
            assert call.function.name == "get_weather"
            args = json.loads(call.function.arguments)
            assert set(args) == {"city"} and args["city"] in weather
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": json.dumps(weather[args["city"]],
                                                   sort_keys=True, separators=(",", ":"))})
        final = client.chat.completions.create(
            model="mock-weather", messages=messages, tools=[tool])
        answer = final.choices[0].message.content
        assert answer == "Chennai: 31 C, sunny. Pune: 26 C, cloudy."
    flushed = aelio.flush(timeout_s=5.0)
    assert flushed.completed, flushed
    print(json.dumps({"answer": answer, "stats": aelio.stats()}))
finally:
    aelio.shutdown(timeout_s=5.0)
```

At implementation time typecheck against the locked provider package and adapt only provider-client syntax as necessary. The observation and expected outputs remain fixed. Supply async, streaming, Responses and Anthropic variants using the same deterministic scenario; they are required in the acceptance matrix even though the first example is Chat JSON.

## Node dummy agent target

Implement this matching core in `sandbox/agents/node-agent.ts`. The fixture result keys are deliberately ordered to match Python's sorted JSON text. Canonicalization cannot repair two semantically equal JSON strings used as text if their byte order differs.

```typescript
import assert from 'node:assert/strict';
import * as aelio from '@aelio/sdk';
import OpenAI from 'openai';

const weather: Record<string, {city: string; condition: string; temp_c: number}> = {
  Chennai: {city: 'Chennai', condition: 'sunny', temp_c: 31},
  Pune: {city: 'Pune', condition: 'cloudy', temp_c: 26},
};
const tool: OpenAI.Chat.Completions.ChatCompletionTool = {
  type: 'function',
  function: {
    name: 'get_weather',
    description: 'Return deterministic sandbox weather',
    parameters: {
      type: 'object',
      properties: {city: {type: 'string', enum: Object.keys(weather)}},
      required: ['city'], additionalProperties: false,
    },
  },
};
aelio.init({
  apiKey: 'sandbox-aelio-key', endpoint: process.env.AELIO_ENDPOINT!,
  serviceName: 'sandbox-node', environment: 'sandbox',
  compatibleHosts: [process.env.MOCK_AUTHORITY!],
});
try {
  const client = new OpenAI({
    apiKey: 'sandbox-provider-key', baseURL: process.env.MOCK_BASE_URL!,
    maxRetries: 0,
  });
  const messages: OpenAI.Chat.Completions.ChatCompletionMessageParam[] = [
    {role: 'system', content: 'You are a sandbox weather agent.'},
    {role: 'user', content: 'What is the weather in Chennai and Pune?'},
  ];
  const first = await client.chat.completions.create({
    model: 'mock-weather', messages, tools: [tool],
  });
  const assistant = first.choices[0].message;
  assert.equal(assistant.tool_calls?.length, 2);
  messages.push({role: 'assistant', content: assistant.content,
                 tool_calls: assistant.tool_calls});
  for (const call of assistant.tool_calls ?? []) {
    assert.equal(call.type, 'function');
    if (call.type !== 'function') throw new Error('Unsupported fixture call');
    assert.equal(call.function.name, 'get_weather');
    const args = JSON.parse(call.function.arguments);
    assert.deepEqual(Object.keys(args), ['city']);
    assert.ok(Object.hasOwn(weather, args.city));
    messages.push({role: 'tool', tool_call_id: call.id,
                   content: JSON.stringify(weather[args.city])});
  }
  const final = await client.chat.completions.create({
    model: 'mock-weather', messages, tools: [tool],
  });
  const answer = final.choices[0].message.content;
  assert.equal(answer, 'Chennai: 31 C, sunny. Pune: 26 C, cloudy.');
  const flushed = await aelio.flush({timeoutMs: 5000});
  if (!flushed.completed) throw new Error('Telemetry did not flush');
  process.stdout.write(JSON.stringify({answer, stats: aelio.stats()}) + '\n');
} finally {
  await aelio.shutdown({timeoutMs: 5000});
}
```

The runner must validate required environment variables before starting either example. Typecheck provider types and union narrowing against the locked SDK version during M4; these examples have not been run against installed provider packages. Unit-test the tool dispatcher against unknown function names/cities without calling arbitrary code. Add a compiled JS entry point so the sandbox can run the built package without a TypeScript dev loader.

## Required command interface after M0–M5

From the repository root, M0 must provide the files and npm workspace scripts used here. First provision Python 3.13 (or another supported 3.11+ target) and Node 22/24 using the development environment's runtime manager. The documentation-review shell had Python 3.10.12 and Node 20.20.1, below the proposed SDK targets; those runtimes were used only for documentation/hash checks. Install dependencies from committed locks; package installation may require internet, test execution does not.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.lock
python -m pip install --no-deps -e packages/python -e sandbox
npm ci
npm run build --workspace @aelio/sdk
npm run build:sandbox
python -m aelio_sandbox.run --languages python,node --apis chat,responses,anthropic --scenario weather-two-cities --output artifacts/weather
python -m aelio_sandbox.verify artifacts/weather --strict
```

`requirements-dev.lock` is a pinned pip-consumable dependency file generated in M0; it must include the dependencies/extras needed for both editable projects. The npm workspace root owns build:sandbox and provider dev dependencies. Do not use unpinned pip install snippets from the old handoff as a reproducibility claim.

Additional required commands:

```bash
python -m aelio_sandbox.run --languages python,node --apis chat --scenario stream-finish-then-usage --stream --output artifacts/stream
python -m aelio_sandbox.run --languages python,node --apis chat --scenario retry-429 --provider-max-retries 1 --output artifacts/retry
python -m aelio_sandbox.run --languages python,node --apis chat --scenario weather-two-cities --collector-fault logs-503-once --output artifacts/recovery
python -m aelio_sandbox.run --languages python,node --apis chat --scenario weather-two-cities --capture-content false --output artifacts/hashes-only
python -m aelio_sandbox.run --languages python,node --apis chat --scenario weather-two-cities --collector-fault unavailable --expect-export-failure --output artifacts/outage
python scripts/compare_parity.py artifacts/weather
```

Runner CLI contract: `--languages` and `--apis` take comma-separated values; `--stream` selects SSE fixtures; `--provider-max-retries` defaults 0; `--capture-content` defaults true; `--collector-fault` is optional; every output directory receives one report per language/API combination. `--expect-export-failure` changes the scenario assertion, not the exporter result: the agent must still succeed, flush/loss must report failure, and the runner passes only if that expected failure is observed. Agent example code must use runner-supplied expectation instead of always asserting flush completion in outage scenarios.

Interactive services (separate terminals):

```bash
python -m aelio_sandbox.collector --host 127.0.0.1 --port 4318
python -m aelio_sandbox.mock_provider --host 127.0.0.1 --port 8081 --scenario weather-two-cities
```

Once running, these standard commands inspect receipt:

```bash
curl --fail http://127.0.0.1:4318/healthz
curl --fail http://127.0.0.1:4318/debug/summary
```

Example **expected shape, not an observed result**, for a single Chat weather run:

```json
{"unique_llm_spans":2,"unique_tool_spans":2,"unique_cases":1,"unique_message_records":6,"unique_tool_def_records":1,"validation_errors":[],"missing_content":[],"hash_conflicts":[],"auth_valid":true}
```

The verifier must independently compute these values from decoded records. A runner that simply writes the expected JSON does not pass. Negative tests delete a content record, alter one token count, change one trace ID and swap two tool-result references; strict verification must fail each mutation.

## Artifact layout and exit codes

```text
artifacts/weather/<language>/<api>/
  manifest.json             # seed, versions, config without secrets, expected counts
  summary.json              # actual assertions and failures
  spans.jsonl               # decoded accepted records
  contents.jsonl            # synthetic canonical bodies
  provider-requests.jsonl   # synthetic request summaries, no auth headers
  agent-result.json         # answer, counters, flush result
  failures.jsonl            # rejected payload diagnostics when intentionally tested
```

Exit 0 means all scenario assertions passed; 1 means assertion failure; 2 means harness/configuration/setup failure. A provider- or exporter-failure scenario can exit 0 only when its expected failure and host behavior were both proven. Never count a setup failure as a skipped successful scenario.

## Troubleshooting

| Symptom | Inspect / fix |
|---|---|
| Answer printed but zero spans | init order, actual HTTP transport, compatible host:port, path prefix, flush result, SDK captured counter |
| Traces arrive but content missing | content mode flag, logs route/auth, content acknowledgment state, collector reset mismatch |
| SDK says exported but collector empty | endpoint base/path, wrong collector instance, partial success parsing, report run identity |
| Too many spans | hook installed twice, clone branch double capture, retries counted as logical calls, receiver dedup missing |
| Tool spans missing | returned calls not echoed, result call ID mismatch, case ambiguity, stream not finalized, TTL |
| Parity hashes differ | JSON numbers/key sorting, redaction policy, tool result text serialization, provider message boundaries |
| Agent stalls under collector outage | exporter awaited on application path, unbounded response tee, worker queue blocking |
| Memory climbs on unread stream | eager clone drain, unbounded in-flight captures, expired jobs/caches not released |

Real-provider smoke testing is optional after local gates pass: use a configured real model, explicit destination, synthetic prompts and a caller-selected spending limit. It needs separate credentials and is not necessary to prove local transport, schema, integrity or parity.
