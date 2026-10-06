# Acceptance criteria and test specification

Every row is a test requirement, not an existing test. Implement stable IDs in test names/markers and reports. “Both” means Python and Node unless a row is runtime-specific. Expected counts below are **unique accepted records**, not HTTP batch count, span creation attempts, or retry deliveries.

## Required evidence per run

Each report includes run ID, scenario, language, runtime/package versions, locked dependency versions, commit if available, seed, mock request count, expected/actual unique LLM/tool/content counts, validation errors, missing references, duplicate identical deliveries, hash conflicts, host output, host exception class where expected, SDK counters before/after, flush result, and duration. Save decoded receiver records alongside a summary. Never put real prompt secrets or credentials in CI artifacts.

Tests have a deadline and condition polling, not arbitrary sleeps. Reset the mock's scenario state between cases. Isolate SDK processes for hook/config/lifecycle tests; if a process is reused, clearing the collector's contents also requires resetting/reinitializing SDK dedup state. A collector reset without SDK reset creates false dangling-reference failures.

## Contract and canonicalization

| ID | Given / when | Required result |
|---|---|---|
| AC-CON-01 | Same valid/invalid envelope corpus fed to both validators and collector | Same accept/reject classification; nonzero valid control count; all mutation cases rejected |
| AC-CON-02 | Shared canonical fixtures including integers, floats, Unicode, nulls, order, negative zero | Exact canonical UTF-8 bytes, byte lengths, content hashes and chain hashes match goldens |
| AC-CON-03 | Mutate valid span: derived key, null, bad enum, negative token, bool token, bad hash, trace mismatch, parent, reversed time, nonstream TTFT | Every individual mutation rejected with field-specific diagnostic |
| AC-CON-04 | Mutate content body/hash/length/schema/event name | Noncanonical JSON, wrong bytes/hash, unknown version and wrong event rejected |
| AC-CON-05 | Normalize equivalent provider response and next request echo | Same message hash for chat, Anthropic, Responses manual history, multiple tools and reasoning/text combinations |
| AC-CON-06 | Invalid/unsafe argument JSON; duplicate keys; unknown content type | No host failure; defined raw-string fallback or partial diagnostic; no silent number rounding |
| AC-PAR-01 | Run same scenario fixtures through both SDKs | Canonical content/hash sets and normalized semantic fields equal; compare times/IDs structurally, not literally |

## Provider capture and streaming

| ID | Given / when | Required result |
|---|---|---|
| AC-CAP-01 | Plain echo, one provider request, telemetry on/off | Same host output; one LLM, zero tools; correct model/API/provider/resource; trace=case; no parent |
| AC-CAP-02 | Two-city weather loop without explicit scopes | Two LLM, two tools, one case; tool definitions plus all message refs resolve; final output fixture exact |
| AC-CAP-03 | Raw supported HTTP calls to configured compatible host | Same wire shape as corresponding provider SDK; provider labeled compatible |
| AC-CAP-04 | GET models, POST embeddings, unrelated host with `/messages`, OTLP own traffic | Zero Aelio LLM spans for excluded requests; no recursion |
| AC-CAP-05 | Gzip JSON and raw-response/helper entry points | Decoded content correct; supported response API behavior preserved; each call captured once |
| AC-STR-01 | Chat stream: role chunk, tool deltas, finish, usage-only chunk, DONE | Complete capture; usage retained; assembled args correct; finish chunk does not prematurely finalize |
| AC-STR-02 | Complete stream without final usage | partial=false, usage absent, no usage fields, no fabricated zero |
| AC-STR-03 | Mid-event cutoff or consumer cancel | partial=true with reason; usage absent; original cancellation/error semantics unchanged; <=1 span |
| AC-STR-04 | Responses completed/incomplete/failed fixtures | All terminal captures complete; failed→ERROR; incomplete preserves status/finish reason; no false transport partial |
| AC-STR-05 | Anthropic split tool JSON + message_stop + cumulative usage | One assembled tool call per ID; usage merged without summing cumulative output; complete |
| AC-STR-06 | All byte split points in small SSE corpus, CRLF, comments, multiline data, split Unicode | Same facts and hashes as unsplit fixture; deterministic parser results |
| AC-STR-07 | Multi-choice chat where choice 0 finishes before choice 1 | Both choices retained; complete only on defined full terminal evidence; alternatives ordered |
| AC-STR-08 | Delayed headers, empty role chunk, ping, first text, later text | TTFT points to first text/tool-args/reasoning output chunk timestamp, not first byte or worker start |
| AC-STR-09 | SSE provider error after HTTP 200, malformed JSON or unknown event | Error event maps to ERROR; malformed exchange partial; unknown unrelated event safely skipped |

Parameterize CAP-01/02 across all three APIs and JSON/SSE where meaningful. Python adds sync and async; Node adds global and explicit fetch. Keep raw-response helpers in the matrix only if supported by the pinned client.

## Usage and cases

| ID | Given / when | Required result |
|---|---|---|
| AC-USG-01 | OpenAI input=100 cached=40 output=20 reasoning=5 | input=60, cache_read=40, output=20, reasoning=5; cache_write absent; original safe usage retained |
| AC-USG-02 | Anthropic input=60 cache_read=30 cache_create=10 output=20 | 60/30/10/20 respectively, no double subtraction |
| AC-USG-03 | No cache breakdown; missing usage; explicit output zero | Missing components omitted; absent status forbids all usage payloads; explicit zero retained |
| AC-USG-04 | Contradictory cached>input; unknown usage extensions | No negative or clamped fictitious count; safe raw retained when final; normalization counter increments |
| AC-CAS-01 | Nested explicit case/session/prompt scopes, exceptions, concurrent tasks | Correct metadata/trace in each scope; restored outer/default scope; no cross-task leakage; explicit trace stable across languages |
| AC-CAS-02 | Two sequential calls echo full history but change system date | Same case via prefix; chain.parent equals previous chain.self |
| AC-CAS-03 | Known/unknown Responses previous_response_id | Known→same case/response_chain; unknown→unmatched_continuation, retained previous ID |
| AC-CAS-04 | Two identical first turns and identical outputs then ambiguous continuation | First turns distinct; continuation fresh case/ambiguous/confidence 0; no newest-case selection |
| AC-CAS-05 | 429 retry, application retry, simultaneous identical failures, different endpoints/params | Unique supported retries join; ambiguous retries separate; unrelated endpoints/params never join |
| AC-CAS-06 | Six concurrent unique two-city agents | Six cases, twelve LLM, twelve tool spans, no mixed requested_by/result links |
| AC-CAS-07 | Trimmed, edited, reordered history and redaction-collapsed text | Unmatched/ambiguous conservatively; no confident false merge |
| AC-CAS-08 | First call Python process, continuation Node process using exported history | Local case may differ; compatible chain evidence matches; no claim production stitcher exists |

## Tools and errors

| ID | Given / when | Required result |
|---|---|---|
| AC-TOL-01 | Two tool calls then results in next input | Two reconstructed spans inside response-end→next-request-start window; correct requested_by and call/result messages |
| AC-TOL-02 | Reused call IDs across cases, mixed Anthropic results, reordered parallel results | Each result linked to its own pending call; mixed content normalized correctly |
| AC-TOL-03 | No result; advance fake clock past TTL / capacity eviction / shutdown | One not_observed span with reason; no result hash; UNSET status; later close does not duplicate |
| AC-TOL-04 | Observed Anthropic is_error=true | Result retained; ERROR with safe error.type; no inferred business outcome |
| AC-ERR-01 | Provider 400 | One failed LLM; safe error type and HTTP 400; no invented output/usage; same client exception |
| AC-ERR-02 | 429 first request then success, provider max retries set to 1 | Mock count=2; two LLM attempts; same case if uniquely correlated; attempt 0/1 only when observed |
| AC-ERR-03 | Connection refused / timeout / abort | No invented HTTP status; correct safe exception class; caller receives original failure; bounded finalization |

## Export, privacy and host isolation

| ID | Given / when | Required result |
|---|---|---|
| AC-EXP-01 | Healthy collector with required fake bearer token | Both signal routes receive protobuf; correct resource/auth validation; expected unique counts; zero missing refs after flush/reconciliation |
| AC-EXP-02 | Logs return 503 once, then recover; traces accepted | Content retried/accepted before dependent release; final refs resolve; provider output unchanged |
| AC-EXP-03 | Collector accepts a batch but closes connection before ack | Retry allowed; receiver dedups identical IDs/hashes; no conflicting content; no double token accounting |
| AC-EXP-04 | Entire collector unavailable past retry/flush budget | Provider succeeds; completed=false or loss evident; timeout bounded; failure counters >0; no false delivered claim |
| AC-EXP-05 | OTLP partial-success rejection, then 401 and malformed ack cases | Rejects/errors counted; no blind partial-success retry; no tight auth loop; failed content not acknowledged |
| AC-EXP-06 | Five-turn echo transcript with one system prompt, no tools, unique user/assistant text | Five LLM spans, eleven unique message records (one system + five user + five assistant), zero tool spans/definitions |
| AC-PRI-01 | Synthetic email, API token, Luhn card, phone in all supported text locations | Secrets absent from raw decoded export payloads and diagnostics; hashes match redacted content; known non-Luhn/order ID fixtures retained |
| AC-PRI-02 | Custom redactor throws | Affected text becomes fixed failure marker or entire record suppressed per registry policy; no original text leaves process; error counter increments |
| AC-PRI-03 | capture_content=false on standard loop | Spans and hashes present, no content logs; resource flag false; receiver calls refs intentionally suppressed; bodies absent from exporter queues |
| AC-PRI-04 | Policy change/reinit; known secret in usage extension, tool schema, invalid args or scope label | Memo does not reuse old policy output; export scrubbed; opaque invalid scope key rejected before activation |
| AC-ISO-01 | Customer OTel global provider and active span already exist | Customer spans unaffected; no changed global; Aelio roots/case IDs correct; no injected outbound trace headers |
| AC-ISO-02 | Instrumentation parser/exporter deliberately throws | Provider result/exception unchanged; bounded diagnostic counter; no raw exception payload leakage |
| AC-CFG-01 | Missing endpoint, invalid URL/options, fake key to external host | Clear init error before patching; explicit config takes precedence over env; secrets hidden in error text |

AC-EXP-06 deliberately states the arithmetic explicitly: a “turn” in this fixture is one user request and one assistant reply. Do not derive assertions from a vague turn count. Input histories overlap, yielding one system + five user + five assistant messages = eleven.

## Lifecycle, transport, and bounds

| ID | Given / when | Required result |
|---|---|---|
| AC-LIF-01 | init twice, conflicting init, shutdown twice, reinit | One active worker/hook; conflict validation; idempotent teardown; clean new runtime |
| AC-LIF-02 | Concurrent flush with ongoing calls; bounded shutdown | Snapshot semantics honored; later calls don't extend deadline indefinitely; result reports remaining/lost work |
| AC-LIF-03 | Python fork; Node child/worker; another library wraps after init | Child fresh state/no duplicate parent jobs; worker init independent; shutdown doesn't overwrite newer wrapper |
| AC-LIF-04 | Queue fills, oversized stream, many unique long messages, stale pending tools | Defined count/byte/TTL bounds hold; provider unaffected; exact reason counters; no raw disk spill |
| AC-NOD-01 | init before provider construction vs saved fetch before init | Supported path captured; limitation detected/documented; explicit instrumentFetch repairs supported custom path |
| AC-NOD-02 | Full Response facade conformance corpus | status/headers/url/type/bodyUsed/clone/readers/cancel and errors equivalent to baseline; <=1 attempt observation |
| AC-NOD-03 | Slow consumer, unread stream, rapid chunks, AbortController | Bounded capture/channel memory; no eager drain; abort propagates; event-loop latency recorded |
| AC-NOD-04 | Packed package in ESM and CJS clean consumers | Imports/types work; same local collector assertions; no runtime dependency on repo source |
| AC-PYT-01 | Wheel installed in clean venv, sync/async clients and requests adapter | Supported client paths export correctly; py.typed present; no development-only import dependencies |
| AC-PER-01 | Reproducible benchmark with capture admission separated from worker | Report caller and worker costs separately; meet budgets in 09 on nominated runner |
| AC-PER-02 | 200 attempts/s for 60s after warmup; healthy collector | 12,000 captured LLM attempts, no drops/export failures; bounded RSS and queues; latency report |

## CI and release gate

1. Contract checks and parser fixtures run without network or provider credentials.
2. SDK unit tests and local integration tests run with outbound network denied except loopback after dependency install.
3. Parity runs compare both languages on the same fixtures and scenario seed. Provider-specific fields are compared only between equivalent API scenarios.
4. Package smoke runs consume built wheel/tarball, not source imports.
5. Compatibility matrix runs locked baselines. Candidate upgrades are a separate job, so latest package changes cannot silently alter baseline evidence.
6. Performance runs use a dedicated recorded environment; ordinary CI does not fail on arbitrary wall-clock noise. Semantic no-block/bounds tests remain mandatory everywhere.
7. Release qualification repeats the complete local integration/parity suite three times with fixed and alternate seeds. Normal edits run affected suites once unless evidence warrants repetition.

No release if any mandatory acceptance ID is skipped, either language lacks a required API path, privacy/host behavior regresses, refs remain unexplained in a healthy run, or compatibility/performance evidence is missing. Every waived optional extension must be listed as unsupported, not passing. Live-provider tests are optional separate evidence and never replace local deterministic tests.
