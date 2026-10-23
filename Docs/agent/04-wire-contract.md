# Wire contract — target schema 0.2

This is the normative design for M0's executable registry and fixtures. Schema 0.1 remains documented in the historical handoff. OTLP envelopes follow the standard protobuf definitions; this document governs Aelio semantics inside them.

## Envelope and identity

Send traces to `{endpoint}/v1/traces` and content logs to `{endpoint}/v1/logs`, with `Content-Type: application/x-protobuf` and `Authorization: Bearer <AELIO_API_KEY>`. Endpoint is a base URL, may include a configured path prefix, and must not already end in a signal path. Production URLs require HTTPS; explicit loopback sandbox URLs may use HTTP. Do not export provider authorization headers, cookies, URL query strings, or raw error messages.

Use nonzero random 16-byte trace IDs and nonzero random 8-byte span IDs, lowercase hexadecimal in assertions. Every Aelio span is a root span with empty parent ID and has `aelio.case.id` equal to its trace ID. A resource identifies the SDK and service; content records may be trace-independent because they can be reused by several cases.

## Resource attributes

| Attribute | Type | Rule |
|---|---|---|
| `service.name` | string | Required; explicit, then env, then `unknown_service` |
| `service.version` | string | Optional application release |
| `deployment.environment.name` | string | Optional, default grouping namespace uses empty string when absent |
| `service.instance.id` | string | Random per runtime process instance; no hostname required |
| `aelio.schema_version` | string | Required, `0.2` |
| `aelio.sdk.name` | string | `aelio-python` or `aelio-node` |
| `aelio.sdk.version` | string | Built package version, single sourced |
| `aelio.sdk.language` | string | `python` or `javascript` |
| `aelio.content.capture` | bool | Required; false means content references are intentionally unresolved |
| `aelio.redaction.policy` | string | Required stable policy identifier; custom policies supply versioned identity |
| `aelio.sdk.gate` | bool | `true` when a policy file is loaded and the gate runs in the request path (enforcement tier L6). Absent otherwise |
| `aelio.workflows` | JSON string | Canonical `{"workflows":[{name, terminal, tools}]}` as declared at init, so the backend knows every feature and can resolve shared tools. Absent when none are declared |
| `aelio.sampling.rate` | number | Fraction of supported calls recorded, 0–1. The SDKs have no sampler and always send `1` (unsampled). Absent means unreported (older SDKs) |

Do not add arbitrary user-controlled resource keys. Production tenant identity comes from authenticated ingestion, not an SDK-supplied tenant assertion.

## Attributes on every span

| Attribute | Type | Rule |
|---|---|---|
| `aelio.span.kind` | enum | `llm`, `tool`, `agent`, `handoff`, `retrieval`, `embedding`, `guardrail`, `chain`, `turn`, `reply`. Wire spans are `llm` or `tool`; manual spans are any kind except `llm`. `turn` wraps the handling of one user message (its start is when the message arrived); `reply` wraps delivering something to the user |
| `aelio.capture.layer` | enum | `wire` (observed provider traffic) or `manual` (an app-declared step); reserved: framework |
| `aelio.timing.source` | enum | `measured` for LLM and manual spans; `reconstructed` for wire tools |
| `aelio.case.id` | string | Required nonzero 32 lowercase hex, equals trace ID |
| `aelio.case.source` | enum | explicit, prefix_chain, response_chain, retry, new, unmatched_continuation, ambiguous |
| `aelio.case.confidence` | finite number | Required between 0 and 1; heuristic score, not calibrated probability |
| `aelio.case.key` | string | Optional opaque explicit key only; rejected by scope API if default secret/PII detector matches |
| `aelio.session.id` | string | Optional opaque scope metadata; never implies case by itself |
| `aelio.user.hash` | string | `u_` + 32 hex: the first 128 bits of HMAC-SHA256(`user_hash_key`, `"aelio.user.v1:" + user id`), set inside `aelio.user(id)` / `withUser(id, fn)`. The key is required (`user_hash_key` / `userHashKey` / `AELIO_USER_HASH_KEY`, at least 16 characters), so ids such as phone numbers cannot be recovered by guessing; the raw id never leaves the process. Same key and id give the same hash in both SDKs. No automatic user inference |
| `aelio.capture.partial` | bool | Required; capture completeness, not provider generation outcome |
| `aelio.capture.reason` | enum | Present when partial: cancelled, transport, missing_terminal, limit, parse_error, unsupported_body |
| `server.address` | string | Hostname only, when known; tool spans may omit |
| `http.response.status_code` | integer | Known HTTP status only; absent on connection errors and tool spans |
| `error.type` | string | Safe error class/code only; required for OTel ERROR |
| `aelio.step.name` | string | Manual spans other than `tool`: the step's opaque name. Not allowed on wire spans; manual tools use `aelio.tool.name` |
| `aelio.step.parent` | span ID hex | The enclosing manual step's span ID, on any span recorded inside it |
| `aelio.step.charge_usd` | number ≥ 0 | Manual spans only: what the step itself cost in US dollars, as reported by the app (`step.charge(usd)`), e.g. a paid API or GPU job. A reported fact, not a derived cost; LLM token cost is still computed after ingest |
| `aelio.workflow.name` | string | The feature this span belongs to: the declared workflow owning the tool, else the enclosing workflow scope |
| `aelio.workflow.role` | enum | Tool spans whose tool is declared in a workflow: `terminal`, `reply` (listed in the workflow's optional `reply` tools), or `step` |
| `aelio.workflow.outcome` | enum | Exactly on terminal tools: `delivered`, `failed` (exactly when the span is ERROR) or `not_observed` (wire result never seen) |

Start/end timestamps are integer nanoseconds; end must be >= start. Successful LLM attempts use OTel UNSET, failures ERROR. Provider `response.failed` and HTTP errors are failures even if an SSE HTTP status was 200. Incomplete generation caused by a length limit need not be ERROR. An unobserved tool result is UNSET, not known failure.

Reject attributes beginning `aelio.cost`, `aelio.outcome`, `aelio.variant`, `aelio.intent`, or `aelio.terminal` at **all** scopes, including resources and logs. Reject unknown Aelio fields unless the registry explicitly reserves them; allow listed standard OTel attributes. Never emit null attributes, NaN, infinity, mixed-type arrays, or boolean token counts (Python bool is not an acceptable int here).

## LLM attributes

| Attribute suffix (prefix `aelio.`) | Type | Rule |
|---|---|---|
| `llm.provider` | enum | openai, anthropic, openai_compatible, anthropic_compatible |
| `llm.api` | enum | openai.chat_completions, openai.responses, anthropic.messages |
| `llm.request.model` | string | Required; `unknown` only if unavailable |
| `llm.response.model`, `llm.response.id` | string | Optional observed values |
| `llm.request.previous_response_id` | string | Optional request value |
| `llm.request.stream` | bool | Required |
| `llm.response.service_tier` | string | Pricing tier the provider applied: OpenAI's top-level `service_tier` (default, flex, priority, scale), Anthropic's `usage.service_tier` (standard, priority, batch) |
| `llm.builtin_tool_calls` | JSON string | Canonical `{tool: count}` of provider-run tools in the response (OpenAI Responses `*_call` items other than client-executed ones; Anthropic `server_tool_use` by name, `mcp_tool_use` as `mcp`). Counted from the response, so present even with content capture off |
| `llm.request.temperature`, `llm.request.top_p` | finite number | Optional observed values |
| `llm.request.max_tokens` | nonnegative integer | Optional normalized request limit |
| `llm.request.tool_choice` | string | auto, none, required, or function:name; preserve unsupported value only as safe enum `other` |
| `llm.input.messages` | content-hash array | Required, ordered; empty only if request unparseable and partial is true |
| `llm.output.messages` | content-hash array | Required on successfully parsed nonpartial response; may be empty for valid empty output |
| `llm.tool_defs` | content hash | Optional |
| `llm.tool_calls.count` | nonnegative integer | Optional observed output call count |
| `llm.finish_reason` | enum | stop, tool_calls, length, content_filter, refusal, other |
| `llm.finish_reason.raw` | string | Safe provider reason enum, optional |
| `llm.response.status` | string | Optional observed provider status, especially completed/incomplete/failed |
| `llm.ttft_ms` | finite nonnegative number | Streaming only; first nonempty output text/tool-argument/reasoning delta timestamp minus request start |
| `llm.retry.attempt` | nonnegative integer | Optional; omit when retry index is not observed, rather than inventing 0 |
| `llm.retry.source` | enum | sdk_header or explicit_transport; required iff retry.attempt present |
| `case.chain.parent`, `case.chain.self` | chain hash | Optional according to available normalized history |
| `case.chain.self_alternatives` | chain-hash array | Optional alternative choices, same order as provider choices |
| `prompt.id`, `prompt.version` | string | Optional opaque explicit scope values |
| `usage.status` | enum | Required: reported or absent |
| `usage.input_tokens`, `usage.output_tokens` | nonnegative integer | Only reliable observed/derived fields when reported |
| `usage.cache_read_tokens`, `usage.cache_write_tokens`, `usage.reasoning_tokens` | nonnegative integer | Only present when known |
| `usage.raw` | JSON string | Required when reported; provider usage numeric structure, redacted string extensions |

TTFT is first observable output, not tokenizer-level measurement. Empty role announcements, pings, metadata and usage-only chunks do not set TTFT. A stream with no output delta omits it. Do not force usage reporting by editing customer requests.

## Manual steps and workflows

The wire layer only sees provider calls. Apps declare everything else with a step: `with aelio.step(kind, name)` in Python, `withStep(kind, name, fn)` in Node. A step is one manual span with measured timing. It is ERROR with `error.type` = the exception name when the block raises, or the value passed to `fail()`. Spans recorded inside a step carry `aelio.step.parent`. A step takes its case from an explicit case key; otherwise from the first span recorded inside it; otherwise it starts a new case.

A workflow is a feature: `init(workflows=[{name, tools, terminal, reply?}])`; `reply` lists the tools that deliver something to the user. `terminal` is one of its tools, and a tool may belong to several workflows. A tool span (model-called on the wire, or app-run as a manual `tool` step) is attributed to the enclosing `aelio.workflow(name)` scope when the tool belongs to that workflow, otherwise to the tool's only workflow, and then carries the workflow name and role. A shared tool outside a matching scope is ambiguous: it carries no role or outcome, and the backend resolves it from `aelio.workflows` and the rest of the case. The terminal tool's span also carries `aelio.workflow.outcome`: what was observed about its delivery. A case is resolved when it contains a terminal span with outcome `delivered`; that case-level judgement stays a backend derivation (`aelio.outcome*` remains forbidden). `aelio.workflow(name)` / `withWorkflow(name, fn)` tags the LLM calls and steps inside with the feature name.

## Policy gate and tool values

`init(policy="policy/constraints.yaml")` (Node `policy`; env `AELIO_POLICY`) loads the declared rules. The file is a strict YAML subset parsed without dependencies: mappings, sequences, scalars, flow lists of scalars and comments; anything else is an error. Schema `version: 1`, `rules: [{id, type, mode (observe | warn | block, default observe), message?, meta?, ...}]` with these types:

| type | fields | checked when | violated when |
|---|---|---|---|
| `precedence` | `require`, `before` | `before` is about to run | `require` has not run earlier in the case |
| `prohibition` | `tool`, `after` | `tool` is about to run | `after` has run earlier in the case |
| `value` | `tool`, `field`, `op` (`< <= > >= == !=`), `value` or `value_field` | `tool` is about to run with that field | the comparison fails; missing or non-comparable values are not evaluated |
| `freshness` | `tool`, `source`, `max_age` (with unit: `500ms`, `120s`, `2m`, `1h`) | `tool` is about to run after `source` finished | the last `source` result is older than `max_age` |
| `repeat_cap` | `tool`, `max` | `tool` is about to run | `tool` already ran `max` times in a row |
| `cost` | `metric` (`tokens` or `spend`), `max` | any gated tool call | the case's reported tokens exceed `max`. Token counts arrive after each LLM response is processed, so the check can lag one call; `spend` needs prices and is evaluated by the backend only |

The gate runs in the caller's thread when `aelio.step("tool", name, values=...)` / `withStep('tool', name, fn, { values })` starts, against the explicit case's history (`aelio.case(key)`). Without a case key, case-scoped rules are skipped and the span says so (`aelio.gate.unscoped`); value rules still apply. A violated rule in `warn` mode lets the call run and sets `step.warning`; in `block` mode the body never runs, the step raises `aelio.Blocked` (`payload` = `{"error": "blocked_by_policy", "rule_id", "message"}` to return to the model), and the span is ERROR with `error.type = gate_blocked`. The strongest mode among violated rules decides; the first such rule in file order is `aelio.gate.rule_id`. Every manual tool span evaluated by the gate carries `aelio.gate.decision` (allow | warn | block), `aelio.gate.violations` (canonical JSON list of all violated rule ids, observe-mode ones included), `aelio.gate.latency_us`, `aelio.gate.policy_version` (`p_` + 16 hex of SHA-256 over the canonical policy), and `aelio.gate.rule_id` exactly when it warned or blocked. The file is re-read when it changes (checked at most once a second); an invalid edit keeps the last valid policy and counts an internal error. Model-called tools whose execution is not wrapped in a tool step are not gated: the SDK never edits provider traffic. Both SDKs must match `contracts/fixtures/policy/*.json` exactly.

`init(tool_values={"issue_refund": ["amount", "currency"]})` (Node `toolValues`) names the argument fields copied into `aelio.tool.values` (canonical JSON). For model-called tools they are read from the call's arguments, so they are present even with content capture off; for app-run tools they come from `values=` / `step.values(...)`. Only numbers, booleans and redacted strings up to 256 characters are kept, and nothing outside the allowlist is exported. The gate sees every value the app passes.

## Tool attributes

Wire tool spans require `aelio.tool.name`, `aelio.tool.call_id`, `aelio.tool.call.message` (content hash), and `aelio.tool.requested_by` (requesting LLM span's 16-hex ID). Manual tool spans require only `aelio.tool.name`. They may carry `aelio.tool.call_id`, when the app passes the model's tool call id (`step("tool", name, call_id=...)`), so the backend merges the execution record with the wire tool span instead of counting two tools. They may also carry `aelio.tool.requested_by`: the SDK assigns each LLM span's ID when the request is sent and links a tool step to the last LLM call made before it in the same context (Python context; Node: inside an aelio scope). The result fields stay wire-only (`"layer": "wire"` in the registry).

`aelio.tool.result.status` is required: `observed` or `not_observed`.

- `observed`: require `aelio.tool.result.message`; optional `aelio.tool.result.is_error` when the provider representation explicitly reports it. A true observed error sets ERROR with `error.type=tool_result_error`.
- `not_observed`: omit result message and is_error; require `aelio.tool.result.reason` of `ttl_expired`, `shutdown`, or `capacity`. End timestamp is the expiry/eviction/shutdown observation, **not** a claimed tool completion time. Keep OTel status UNSET.

Pending tools are keyed by case + requesting span + call ID, never call ID alone. Match a result only when the case/history lineage identifies one pending call. Duplicate IDs or out-of-order outputs must not close another case's pending call. Emit one tool observation per pending entry; a late result after an expiry is retained as LLM input content and diagnostic evidence, not a second contradictory tool span. Future correction events require a new explicit contract.

## Content canonicalization

Content log `event_name` is `aelio.content`; its body is an RFC 8785 canonical JSON **string**. Attributes: `aelio.content.hash` (required), `aelio.content.kind` (`message` or `tool_defs`), `aelio.content.redacted` (bool indicating this record was changed by redaction), `aelio.content.bytes` (UTF-8 byte length), and `aelio.schema_version=0.2`.

Use a tested JCS implementation in each language. Preserve array order, exact string code points, and JSON value meaning. Do not normalize Unicode. Reject duplicate object keys, nonfinite values and invalid Unicode; handle integers outside the safe interoperable range without silently rounding them. If a tool-argument JSON string cannot be canonicalized safely, keep it as a redacted raw string. A provider object containing unsafe numeric values is an unsupported canonicalization case: mark partial and count it rather than pretend two languages agree. [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785).

Canonical message shape:

```json
{"parts":[{"text":"hello","type":"text"}],"role":"user"}
```

Allowed part shapes:

```text
text:        {type:"text", text:string}
tool_call:   {type:"tool_call", id:string, name:string, args:string}
tool_result: {type:"tool_result", id:string, content:Part[], is_error?:boolean}
image:       {type:"image", ref:"r_<32hex>"}
reasoning:   {type:"reasoning", text:string} OR {type:"reasoning", redacted:true}
other:       {type:"other", raw_type:string}
```

Rules: developer role → system; only nonempty all-tool-result messages become role tool; empty messages preserve original role. Anthropic mixed tool results and text keep their user role and original part order. Omit provider metadata such as item status, cache controls, signatures, encrypted reasoning, annotations and null optional fields. Preserve nulls **inside user tool arguments and parameter schemas**, where null has meaning. Never export hidden/encrypted reasoning or thinking signatures; only provider-visible supported text or a redacted marker.

For tool calls, parse valid argument JSON, redact string values and sensitive dictionary keys, then canonicalize and encode as the `args` string. Redact invalid raw argument strings too. Redact descriptions, schemas, tool results, visible reasoning, explicit labels, and usage string extensions, not only top-level chat text. Message/tool identifiers are treated as opaque provider identifiers; never infer secrets from a tool name without a documented normalization rule.

Canonical tool definitions: `{"tools":[{"name":string,"description"?:string,"parameters"?:object}|{"name":string,"builtin":true}]}`. Preserve supplied tool order. Absence differs from an empty description. All providers use the same rule. Media bytes and URLs are never exported: `r_` + first 32 lowercase SHA-256 hex of the UTF-8 **redacted** URL/data/file-ID reference. Media normalization between different encodings is not guaranteed.

Hash definitions (UTF-8, SHA-256, first 32 lowercase hexadecimal digits):

```text
c_hash(body) = "c_" + sha256(canonical_body_bytes)[0:32]
h_0 = "h_root"
h_i = "h_" + sha256(UTF8(h_(i-1) + ":" + c_hash_i))[0:32]
explicit_case_id = sha256(JCS({"case_key":key,"environment":env_or_empty,
                               "service_name":service}))[0:32]
```

The chain operates on non-system **message** hashes, not tool definitions. Empty history has no emitted chain.self (do not emit `h_root` as a normal chain hash). Explicit keys are validated opaque strings before use; if a key matches configured secret/PII checks, the scope API rejects it rather than redacting multiple keys into the same case. Random trace IDs are used for inferred cases. Hashes are deterministic identifiers, not encryption.

Shared [hash vectors](fixtures/hash-vectors.json) provide simple executable examples. They are a seed set, not a full JCS conformance suite. M0 adds floats, exponent formatting, negative zero, UTF-16 key order, surrogate rejection, duplicate keys, safe-integer boundaries, metadata removal, valid/invalid argument JSON, and cross-provider echoes.

## Provider normalization and streaming

| API | Request mapping | Response mapping |
|---|---|---|
| Chat | ordered messages; system/developer → system; tools[].function → definitions | choices[].message → ordered outputs; preserve each choice separately for chain alternatives |
| Responses | instructions → system; string input → user text; message/function_call/function_call_output items → canonical parts | output items in order; group contiguous assistant output parts into one canonical assistant message; use exactly the same grouping for echoed input |
| Anthropic | system string/blocks → system; messages → parts; tool_use/tool_result conversions | content blocks → one assistant message; stop_reason normalized |

Responses function-call outputs map to tool messages and break contiguous assistant grouping. Metadata-only items do not create empty phantom messages. Echo-equivalence fixtures must cover multiple assistant messages, reasoning plus tool calls, and separate function-call outputs; do not merge across an actual message boundary merely to get matching hashes.

SSE parser must handle LF/CRLF, comments, multiline data, split UTF-8, partial lines, arbitrary chunk boundaries, unknown event types and indexed parallel tool deltas. Chat terminal evidence is `[DONE]`, or complete finish reasons for all requested/observed choices at close; do not finalize on the first choice's finish reason. Keep collecting any later usage event. The final usage chunk may have empty choices and can be lost if the stream is interrupted. [OpenAI Chat streaming reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events).

Responses terminal events are `response.completed`, `response.incomplete`, and `response.failed`; save provider status independently of capture.partial. A complete incomplete/failed event is fully captured. [OpenAI Responses streaming reference](https://developers.openai.com/api/reference/resources/responses/streaming-events).

Anthropic message_stop is terminal. Assemble indexed content deltas; merge initial and final usage fields rather than summing cumulative counters. Midstream provider errors are failures even after HTTP 200. [Anthropic streaming documentation](https://platform.claude.com/docs/en/build-with-claude/streaming).

Use a state machine with separate `generation_terminal`, `usage_final`, `transport_closed`, `truncated`, and `error` flags. No terminal evidence → partial. A capture-size limit remains partial even if a later terminal signal is observed. Finalize once without forcing additional reads after the application stops.

## Usage normalization

`input_tokens` is uncached input; `output_tokens` includes reasoning; `reasoning_tokens` is a subset, never added again. Report only fields with provider evidence. For supported OpenAI fixtures, subtract the documented cached-input count from total input; absent cache breakdown means uncached input is unknown, not necessarily equal to total input. Do not invent cache-write tokens: support a provider extension only with a separately pinned mapping fixture. Anthropic input is mapped independently from cache-read and cache-creation counts, as described in the inherited contract; validate against the pinned provider version during M0.

Examples of the proposed normalized contract:

| Supplied final usage | Expected normalized fields |
|---|---|
| OpenAI total input 100, cached 40, output 20, reasoning 5 | input=60, cache_read=40, output=20, reasoning=5; omit cache_write |
| OpenAI total input 100, no cache breakdown, output 20 | output=20; omit input/cache_read/cache_write; raw retains total input=100 |
| Anthropic input 60, cache_read 30, cache_creation 10, output 20 | input=60, cache_read=30, cache_write=10, output=20 |
| Provider explicitly reports output 0 | output=0 is valid |
| No final usage or partial capture | status=absent, no normalized counts and no usage.raw |
| OpenAI cached 120 with total input 100 | retain safe raw with status=reported, omit contradictory derived input, increment normalization error; never clamp to 0 |

`usage.status=reported` means a final usage object exists, not that every component exists. Unknown fields stay in safe raw usage for later remapping. For partial captures, the conservative initial contract withholds all usage, even if intermediate cumulative values were observed.

## Case assignment algorithm

Build rolling non-system history hashes and identify parent as the prefix through the last complete assistant message. Build a private attempt fingerprint over endpoint/API, request model, input hashes including system, tool definitions, canonical request parameters, previous_response_id, explicit scope and any trusted transport lineage. Never export credentials in this fingerprint.

Precedence:

1. Explicit case scope → explicit, confidence 1.0.
2. Exactly one recent failed attempt with compatible trusted lineage → retry, 1.0 for observed SDK retry evidence; 0.9 for a unique application retry heuristic.
3. Exactly one matching previous_response_id → response_chain, 1.0.
4. More than one candidate at any matching step → fresh case, ambiguous, 0.0. Never select latest.
5. Unique parent-chain match → prefix_chain, 1.0.
6. No parent and no unmatched previous_response_id → new, 1.0 (confidence in opening a local case, not in global uniqueness).
7. Otherwise → unmatched_continuation, 0.6; retain parent/previous_response_id for server reconciliation.

Candidate maps contain scoped sets, not last-writer-wins single entries. Clear a failed-attempt candidate after successful retry association; retain retry groups while bounded TTL permits further attempts. A retry header without a matching predecessor does not identify that predecessor.

Register complete normalized output chain alternatives and response ID on usable responses. Do not register incomplete assembled assistant output as a reliable continuation parent. Register pending tool calls only when their ID, name and complete arguments were observed. Dynamic system messages do not affect prefix chaining; trimmed/edited/reordered history becomes unmatched. Unknown response IDs must not be classified new merely because there is no assistant message.

## Validator responsibilities

Validate both shape and cross-field invariants: root parent; case=trace; ID patterns; enums; exact attribute types; start<=end; output required on valid success; absence rules; TTFT only for streaming; retry source/index pairing; tool result status pairing; no forbidden derived fields; schema version; canonical byte equality; hash and byte length; resource content mode. During full-run reconciliation, verify requesting-span links, tool message IDs, all content references, namespace isolation and span uniqueness.
