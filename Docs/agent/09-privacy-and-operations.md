# Privacy, failure behavior, and performance

## Content boundary

Default local behavior preserves the original product intent: capture text after in-process redaction. Regex redaction is best effort and cannot guarantee discovery of every secret or identifier. `capture_content=false` exports identities/metadata without content logs; those hashes can still permit equality linkage and dictionary guessing, so this mode is not an anonymity promise.

The worker receives bounded raw bytes because hot-path parsing is prohibited. Raw data must never enter exporter queues, logs, exception descriptions, diagnostics, disk spools or crash-report attachments created by this SDK. Release raw capture buffers after processing/drop/expiry. Process memory/core dumps are outside a promise of “no raw data ever in memory.” Do not add disk persistence without an explicit new design.

Default redaction tests cover API-secret patterns, emails, Luhn-valid cards, and phone-like strings. Retain the historical negative fixtures for non-Luhn 13-digit IDs and long order numbers. Document false positives; allow versioned custom patterns/allowlists. Apply the policy consistently across both languages and include it in memo/cache namespaces.

For `default-v1`, replacements are `[SECRET]`, `[EMAIL]`, `[CARD]`, and `[PHONE]`; apply secret/key rules first, then email, Luhn cards, then phones so one sensitive token is not reclassified by a later pass. Phone candidates follow the inherited scope: plus-prefixed 8–15 digits, separated groups totaling 10–13 digits, or exactly ten contiguous digits. M0 puts the actual regex patterns, flags, match precedence and positive/negative examples in the shared policy fixtures; language-specific regex differences must pass parity rather than being assumed equivalent. No default pattern should replace its own marker text.

Redact all exported text-bearing fields, including structured tool argument string leaves, invalid argument strings, result text, descriptions/schema strings, reasoning text, labels and usage extensions. Redaction must not destroy structural role/type/ID fields. Drop unapproved metadata and redact sensitive dictionary keys before canonicalization. A custom callback failure substitutes `[REDACTION_FAILED]` for the affected text leaf; count it, never use the original text as fallback. If safe traversal itself fails, suppress that content and mark the call partial.

Opaque case/session/prompt identifiers must not contain user text or credentials. The explicit API validates these; case identity must not be generated from a broadly redacted placeholder that collapses unrelated keys. Content hashes and explicit case IDs are tenant-scoped by backend authorization, not trusted as globally unique identities across customers.

## Initial resource budgets

These are initial engineering defaults, not measured capacity claims. All structures enforce both entry count and byte budget where variable-sized values are stored. Eviction increments a reason counter. Limits are shared by both language configurations.

| Structure | Maximum entries | Byte cap / TTL |
|---|---:|---|
| In-flight raw captures + completed raw queue | 1024 combined active/queued slots | 64 MiB aggregate; 4 MiB per attempt; active capture expires after 300 s for telemetry only |
| Processed export envelopes | 1024 | 32 MiB, bounded by retry/flush deadline |
| Normalized message/tool-def memo | 100,000 | 32 MiB; LRU, policy keyed |
| Acknowledged content hashes | 200,000 | 16 MiB accounting target; evict earlier when real overhead exceeds it |
| Pending content bodies | 10,000 | 16 MiB, retry deadline; future refs can recreate evicted content |
| Chain and response maps | 50,000 each | 16 MiB combined; 30 min TTL |
| Pending tools | 50,000 | 16 MiB; 300 s TTL |
| Failed attempt map | 10,000 | 8 MiB; 120 s TTL |

Byte caps include estimated container/metadata overhead and all retained copies; count raw request and response bytes together. Runtime RSS includes library/runtime overhead beyond payload caps, so separately measure it. Reserve a queue slot/budget when admitting an in-flight capture, not only at response end. If capacity is unavailable, observe only bounded safe metadata or skip capture and count the loss; never slow or reject the provider request.

On per-attempt size limit, retain only bounded prefix bytes, mark partial with limit reason, and stop capturing further bytes while the application continues reading normally. A truncated raw JSON prefix may be unparseable: emit only safe recoverable metadata with empty input references and partial=true, not a fabricated complete message. Tool spans for capacity eviction report not_observed/capacity.

An expired telemetry capture does not cancel a long-running application stream. If a callback arrives after finalization, ignore it for capture and release any reference. Backpressure follows the application, never the exporter.

## Local statistics

`stats()` returns a snapshot without network work. Define counters once in the shared registry, with Node camelCase aliases documented if used; sandbox reports normalize them to snake_case.

| Counter/gauge | Meaning |
|---|---|
| observed_requests | Matching supported provider attempts encountered |
| captured | Jobs finalized and admitted |
| processed | Jobs parsed and converted to records |
| dropped | Total attempts lost to admission/processing limits |
| dropped_by_reason | Queue full, byte budget, shutdown, unsupported body, other defined reason |
| internal_errors | Instrumentation code errors, not ordinary collector outages |
| normalization_errors | Invalid provider counts/shape/canonicalization cases |
| redaction_errors | Redactor callback/traversal failures |
| export_attempts / export_failures / export_retries | Network/export-operation counts, separately by signal |
| rejected_records | OTLP partial/full rejection count when known |
| exported_spans / exported_contents | Successfully acknowledged records; duplicate ack counts reported separately |
| pending_jobs / pending_exports / queue_bytes | Current gauges |
| partial_captures / content_evictions / tool_expirations | Completeness and state-loss observations |

Keep public aliases `processed`, `dropped`, `internal_errors` from the handoff. Document when export counts are batch-derived and when exact acceptance is unknown; never increment “exported” merely on enqueue. `stats()` proves internal state only; the receiver report is the delivery proof.

## Fault behavior

| Fault | Host behavior | Telemetry behavior |
|---|---|---|
| Provider 400/429/timeout | Preserve original provider behavior/retries | Attempt span when captured; no invented success |
| Collector down/slow | Provider calls unaffected | Background bounded retry, loss counters, unsuccessful/bounded flush |
| Collector 401 | Provider calls unaffected | Visible auth diagnostic, no tight retry loop |
| Queue full | Provider calls unaffected | Drop capture or pending telemetry according to cap, exact reason counter |
| Unsupported endpoint/body | Provider calls unaffected | Exclude or partial metadata with diagnostic; no support claim |
| Custom redactor raises | Provider calls unaffected | Fixed replacement marker or suppression; no raw export |
| Process SIGKILL/crash | No intercept guarantee | Unflushed in-memory records lost; no guarantee of expiry spans |
| Content accepted, span lost | Provider unaffected | Orphan content acceptable; backend retention policy later |
| Span accepted, content unavailable | Provider unaffected | Receiver marks missing content; replay possible within bounded state, never silent “clean” |

## Performance measurement

The original 3.3 ms/call and 1.5 ms worker numbers are unverified historical notes. Do not use the threaded HTTP mock's ~44 ms latency as instrumentation overhead. Measure provider-client baseline separately from SDK work.

Use a deterministic in-memory transport (Python) and deterministic fetch response fixture (Node), identical 42-message/approximately 24 KiB payload, plus 50-message and large-payload variants. Record exact serialized byte counts, warmup, sample count, CPU, OS, runtimes, GC settings, dependency versions and content policy. Run at least 1,000 warmup and 10,000 measured operations on a nominated idle runner. Keep baseline/enabled trials interleaved and report median/p95/p99 and repeated-trial spread.

Measure three quantities:

1. **Admission/caller cost:** replace worker submission with a bounded capture sink, drain it between samples, and compare enabled vs disabled transport. Do not accidentally benchmark an ever-growing list. Include byte tee/copy overhead and metadata snapshot.
2. **Worker cost:** replay immutable captures separately through parse/redact/hash/state/record, with warm and cold memo results separated. Report CPU per call and allocations independently of exporter/network time.
3. **Integrated behavior:** live worker and healthy collector at 200 attempts/s for 60 seconds after warmup. Measure host request latency, Node event-loop delay, queue occupancy, RSS, export lag and exact record/drop counts.

Initial release targets on the recorded dedicated runner: p95 additional caller cost <0.2 ms per reference call; median worker processing <0.5 ms per 50-message warm-history call; zero capture drops/export failures at 200 calls/s; no sustained queue growth after steady state; RSS increase remains within configured retained-byte caps plus a documented runtime-overhead allowance measured in a no-load baseline. Cold histories are reported separately, not hidden in a warm-cache claim.

Node additionally reports p95 event-loop delay change and worker transfer cost; set a numeric regression threshold from the M4 baseline before release (initial target <=5 ms additional p95 under the load fixture). No hard timing assertions on shared noisy CI; on dedicated qualification runs budgets are gates. If a target fails, report the result and profile before changing the threshold or weakening product claims.

Likely optimization order: normalize only changed messages, memoize tool definitions, cache immutable chain prefixes, avoid repeated JSON serialization for memo lookup, bound OTel attribute arrays, and keep exporter serialization off the caller thread. Preserve canonical bytes and all golden tests through optimization. Never truncate message hash arrays silently to satisfy OTel limits: configure sufficient limits within the capture budget or mark partial/drop with a diagnostic.
