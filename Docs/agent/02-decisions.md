# Decisions and corrections to the historical handoff

These are implementation defaults for the next agent, not claims about existing code. Update this table when evidence changes a decision.

| ID | Decision | Reason and consequence | Verification |
|---|---|---|---|
| ADR-01 | Python and Node ship against one shared schema, target 0.2 | User requested both ecosystems; a Python-only `schema.py` cannot govern two independent implementations | AC-CON-01, AC-PAR-01 |
| ADR-02 | Treat old implementation/test/version claims as unverified | No corresponding files exist in this checkout; recover supplied source if available, otherwise build it | M0 evidence ledger |
| ADR-03 | Use RFC 8785 canonical JSON for 0.2 | Python sorted JSON and JS JSON.stringify differ in numeric formatting, key ordering, and Unicode edge cases | AC-CON-02 |
| ADR-04 | Delivery is bounded best effort; ingestion is idempotent | Two OTLP signals and network retries cannot provide process-wide “exactly once” delivery | AC-EXP-02–05 |
| ADR-05 | Ambiguous history creates a new local case with `ambiguous` source | Choosing the most recent identical history can merge unrelated users; confidence 0.5 does not undo that merge | AC-CAS-04 |
| ADR-06 | Retry matching includes endpoint, API, model, parameters, input, tools, scope, and lineage when available | Identical text alone does not identify a logical request; SDK retry count alone cannot distinguish concurrent identical retries | AC-CAS-05 |
| ADR-07 | Separate provider generation completion, stream closure, and telemetry capture completeness | Chat finish chunks can precede usage; Responses incomplete/failed terminal events are not transport truncation | AC-STR-01–05 |
| ADR-08 | Raw bytes may briefly exist in bounded process memory before redaction | Worker-side redaction and no hot-path parsing imply an in-memory raw capture queue. Promise no unredacted export, not no unredacted memory | AC-PRI-01–04 |
| ADR-09 | Expired tools mean `result_not_observed`, not a known failed tool | Tool execution/outcome cannot be inferred from an absent next request; a process killed before export cannot emit an expiry span | AC-TOL-03 |
| ADR-10 | Hashes-only is explicitly signaled and tested | Missing content is intentional in this mode, not a collector integrity error; hashes are not anonymization | AC-PRI-03 |
| ADR-11 | Initialize before clients; support only measured transport paths | Global fetch hooks miss previously captured references; future provider SDK transport changes require new compatibility evidence | AC-NOD-01–04 |
| ADR-12 | Keep root spans in a private telemetry provider | Preserves old trace/case contract without coupling to customer instrumentation; missing ambient parents are not inherently invalid OTel | AC-ISO-01 |
| ADR-13 | Reconstructed timing ends at the next request start, not worker processing time | Worker lag must not become fictitious tool duration; concurrent tool windows overlap | AC-TOL-01 |
| ADR-14 | TTL and byte limits apply to every stateful structure | Entry-count-only limits do not bound raw payload or memo memory | AC-LIF-04 |
| ADR-15 | Require endpoint configuration; fake keys are loopback-only | Historical ingest URL is a placeholder. Do not silently transmit to an unverified production domain | AC-CFG-01 |
| ADR-16 | Explicit case keys are opaque correlation keys; namespace includes service/environment | Avoid accidental case collisions between deployments. Redaction must not collapse distinct sensitive keys into one case | AC-CAS-01 |
| ADR-17 | Unknown usage components remain unknown | Do not invent cache-write fields for providers or silently clamp contradictory counts into plausible totals | AC-USG-01–04 |

## Preserved design principles

Keep HTTP observation rather than provider method patching; parse provider wire formats; use `aelio.*`; emit raw observations only; retain original numeric usage fields safely; redaction precedes hashing; use one serial state owner per SDK runtime; never change the host's error or response semantics; keep hooks reversible; memoize immutable normalized objects under a redaction-policy namespace.

## Required refinements

**Content delivery.** Marking a hash “sent” when it enters a batch can suppress it forever if export fails. Track `pending`, `acknowledged`, and `failed/evicted` content states. Requeue failed content on future reference within the retention budget. A lost acknowledgment can cause a resend; the collector must distinguish repeat delivery of identical content from a conflicting body under the same hash. Stock OTel batch processors alone do not provide the per-content acknowledgment interface required here; implement an acknowledgment-aware wrapper/coordinator or explicitly downgrade the guarantee and change the tests before release.

**Streaming.** Parse complete SSE events incrementally with a UTF-8 decoder, including split code points and multiple events per chunk. Preserve bytes and backpressure for the application. Worker parsing uses timestamps saved alongside chunks to compute first output latency; first network byte is not necessarily first generated content. Chat must keep collecting after a finish reason when more events arrive. Complete all observed/requested choices before treating finish reasons as sufficient completion evidence.

**Case ambiguity.** Inference is evidence, not identity. Scope indices by runtime namespace, endpoint/API and explicit session where supplied. Redaction can make distinct conversations identical. The default response is a fresh case plus ambiguity evidence, not “pick latest.” The backend may later stitch with additional evidence, always within tenant and environment boundaries.

**Versioning.** Schema 0.2 is a planned breaking revision, not an already deployed version. An eventual 0.1 importer must retain its original canonical bytes/hashes. Store both versions separately; migration must never relabel old data. SDK package versions are independent from schema versions.
