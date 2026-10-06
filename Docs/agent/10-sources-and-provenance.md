# Sources, provenance and open decisions

## Reviewed material

The original [HANDOFF.md](../HANDOFF.md) was read in full (578 original lines). It is the product/design source, not proof of available implementation. No Aelio Console Chart Reference document was supplied. The new plan intentionally preserves the old source and marks its status rather than deleting historical context.

Primary technical references checked while preparing this documentation on 2026-10-05:

| Reference | Used for |
|---|---|
| [OpenAI Chat Completions streaming events](https://developers.openai.com/api/reference/resources/chat/subresources/completions/streaming-events) | Final usage chunk, empty choices, interrupted stream caveat |
| [OpenAI Responses streaming events](https://developers.openai.com/api/reference/resources/responses/streaming-events) | Completed/incomplete/failed event distinction |
| [OTLP specification](https://opentelemetry.io/docs/specs/otlp/) | HTTP protobuf signals, export responses, partial success and retry semantics |
| [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) | Language-neutral canonical JSON requirements |
| [Node globals / fetch](https://nodejs.org/api/globals.html#fetch) | Node fetch surface; runtime-version compatibility must still be tested |
| [Anthropic streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) | Event/delta stream assembly and terminal behavior |

Provider API sources establish wire semantics, not the compatibility of this unbuilt instrumentation with a particular future SDK package. Resolve exact packages, inspect installed transport choices and run the fixtures before marking support. The original handoff's provider versions and `httpx2` claims remain unverified. Documentation examples are synthetic and contain no live model recommendation.

## Original-handoff coverage map

| Original section | New home / disposition |
|---|---|
| 0 status and overview | README + STATUS correct repository status; 01 retains purpose |
| 1 product/glossary | 01; raw fact/derived boundary in 04 |
| 2 quickstart/dependencies/API | 05 API/config + 07 reproducible target commands; historical pins not promoted |
| 3 repository layout | 03 proposed two-language monorepo |
| 4 data flow/FIFO | 03 including limits of completion-order assumptions |
| D1–D4 wire capture/schema/raw facts | 02 preserved principles; 03–05 executable design |
| D5 dedup | ADR-04 + 03 acknowledgment/replay/idempotency |
| D6–D7 usage/unknown | ADR-17 + 04 numeric examples and absence rules |
| D8 root spans | ADR-12 + 04; clarified that Aelio root policy is not a universal OTel rule |
| D9–D10 grouping/stitching | ADR-05/06/16 + 04 algorithm + 03 backend boundary |
| D11 tools | ADR-09/13 + 04 observed/not-observed contract |
| D12 streams | ADR-07 + 04 state machine + AC-STR tests |
| D13 retries | ADR-06 + 04 optional observed retry index and scoped candidates |
| D14 isolation | 03 lifecycle + 06 isolation/lifecycle cases |
| D15 redaction | ADR-08/10 + 09 complete boundary and limits |
| D16–D17 hot path/memo | 03 worker design + 09 benchmark and policy-keyed caches |
| 6 full schema/canonical formats | 04 target 0.2; historical 0.1 unchanged |
| 7 case algorithm | 04 revised precedence, ambiguity, TTLs and context namespace |
| 8 mock/collector/harness | 07 build and operation specification |
| 9 old 32 tests | 06 expanded acceptance IDs; no claim old suite exists |
| 10 invariants | 04 validators + 06 release gate + 09 operational bounds |
| 11 performance | 09 reproducible methodology, budgets labeled as targets |
| 12 P0 | M0–M7; requests, unanswered tools, hashes-only, packaging, redaction retained |
| 12 P1/P2 | 08 subsequent milestones; Node advanced to initial scope |
| 13 provider/schema how-tos | Extension workflow below |
| 14 open questions | Decision table below |

## Extension workflow

For a provider: add approved route detection and provider/API enums; pinned request/response/error fixtures; canonical message/tool mapping; usage examples; SSE assembly/terminal rules; mock implementation; official client JSON/stream/async tests; response-to-echo equality tests; then both-language parity and support matrix. Parsers should remain reusable in a future gateway and free of SDK-client internals.

For a field: add its type/unit/absence rule and allowed span kinds to the shared registry; encode positive and negative validation; update Python/Node/collector; add OTLP decoded fixture; document it in 04 and decision log. Additive compatible fields get an explicit new schema revision; any canonical-byte/identity/meaning change is breaking even if an attribute name stays the same. No silent “code wins” divergence between languages.

## Product decisions and safe local defaults

| Question | Current implementation default | Needed before |
|---|---|---|
| Production ingest URL/auth/key format | Explicit loopback URLs and fake keys only in sandbox; production config mandatory | Real deployment |
| Capture default | Preserve redacted-content development default, support hashes-only; clearly document behavior | External customer onboarding |
| Data residency/self-hosting | No implicit external endpoint; architecture supports configured destination | Hosted production ingest |
| Session vs case | Session metadata does not force case boundary; explicit case available | Only change if product semantics demand it |
| Retention | Sandbox artifacts local/synthetic; production span/content retention not defined | Production storage |
| Python floor | Target 3.11+ matrix listed in 05; no claim older versions work | Package compatibility declaration |
| Node support | Target 22/24 matrix listed in 05; browser excluded | Package compatibility declaration |
| Package registry names | Local `aelio` and `@aelio/sdk` working names; ownership unverified | Publishing |
| 0.1 migration | No deployed 0.1 consumer verified; preserve historical schema, target 0.2 | Importing real historical data |
| Canonical case stitching | Local conservative inference; backend mapping separate | Multi-process production console |
| Production privacy policy | Explicit capture/redaction/retention choice by environment | Customer data export |

These do not block building or testing the local SDKs and sandbox. Do not repeatedly ask the owner for them while independent implementation work remains.
