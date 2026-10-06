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

Do not add arbitrary user-controlled resource keys. Production tenant identity comes from authenticated ingestion, not an SDK-supplied tenant assertion.

## Attributes on every span

| Attribute | Type | Rule |
|---|---|---|
| `aelio.span.kind` | enum | `llm` or `tool` in this release; reserved: agent, handoff, retrieval, embedding, guardrail, chain |
| `aelio.capture.layer` | enum | `wire` in this release; reserved: framework, manual |
| `aelio.timing.source` | enum | `measured` for LLM; `reconstructed` for wire tools |
| `aelio.case.id` | string | Required nonzero 32 lowercase hex, equals trace ID |
| `aelio.case.source` | enum | explicit, prefix_chain, response_chain, retry, new, unmatched_continuation, ambiguous |
| `aelio.case.confidence` | finite number | Required between 0 and 1; heuristic score, not calibrated probability |
| `aelio.case.key` | string | Optional opaque explicit key only; rejected by scope API if default secret/PII detector matches |
| `aelio.session.id` | string | Optional opaque scope metadata; never implies case by itself |
| `aelio.user.hash` | string | Reserved; no automatic user inference |
| `aelio.capture.partial` | bool | Required; capture completeness, not provider generation outcome |
| `aelio.capture.reason` | enum | Present when partial: cancelled, transport, missing_terminal, limit, parse_error, unsupported_body |
| `server.address` | string | Hostname only, when known; tool spans may omit |
| `http.response.status_code` | integer | Known HTTP status only; absent on connection errors and tool spans |
| `error.type` | string | Safe error class/code only; required for OTel ERROR |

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

## Tool attributes

All tool spans require `aelio.tool.name`, `aelio.tool.call_id`, `aelio.tool.call.message` (content hash), and `aelio.tool.requested_by` (requesting LLM span's 16-hex ID).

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
