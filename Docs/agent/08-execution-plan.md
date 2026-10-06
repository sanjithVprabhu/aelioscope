# Implementation plan and definition of done

Work in dependency order. Both SDKs belong to the initial scope; delivering only Python is an incomplete implementation. No time estimate here substitutes for acceptance evidence.

## M0 — Establish repository and executable contract

Dependencies: none. Current status: not started.

Tasks:

- Inspect supplied files and any recovered implementation. Record actual versions and source provenance; preserve recovered code before changing its schema.
- Create the target directories, Python packaging, npm workspaces, `.gitignore`, CI skeleton, pip-consumable dependency lock and package-lock. Use the target runtime matrix in 05; resolve exact provider/OTel versions and inspect their HTTP transports.
- Encode 04's field registry and semantic checks in shared fixtures; seed from the documented hash vectors. Define configuration and run-report schemas too.
- Create a compatibility report recording baseline and upgrade-candidate versions separately.
- Implement a documentation/contract check command that verifies required fixture files, schemas and acceptance-ID references. Update source examples if locked provider-client syntax differs.

Done when: clean dependency installation is repeatable; all planned paths/commands are accounted for; the positive/negative contract corpus exists; package names and schema versions agree; no historical test count is reported as current. Evidence: dependency lock hashes, repository inventory, compatibility report, contract validation output.

## M1 — Build independent receiver and deterministic provider

Dependencies: M0.

Tasks: collector protobuf/auth/decompression/validation, query helpers, mock provider JSON for all APIs, fixed weather tools, indexed SSE fixtures, fault controls, readiness and teardown. The collector should load the shared contract but must independently recompute hashes and cross-record links rather than trust the emitting SDK's validation result.

Done when: raw valid OTLP fixtures are accepted; independently corrupted fixtures are rejected; a real provider client in each language parses mock JSON/SSE; faults behave deterministically; no real external API call is required. Tests: AC-CON-03/04, receiver portions of AC-EXP-01/05. Evidence: decoded fixtures and mock compatibility reports.

## M2 — Python first vertical slice

Dependencies: M0, M1.

Tasks: config, explicit scopes, supported HTTP adapter, simple JSON parser, default redaction, canonical content, case tracker, private exporter, flush/shutdown, local counters, Chat weather dummy agent.

Done when: installed Python SDK captures two Chat requests without explicit case hints, collector sees two LLM/two tool/seven content records, same case and correct links, no changed host output, healthy flush success. Tests: AC-CAP-01/02, AC-TOL-01, AC-CAS-02, AC-EXP-01, AC-ISO-01. Evidence: actual `artifacts/weather/python/chat/` with receiver-validated counts.

Do not optimize regexes or add frameworks before this vertical slice works.

## M3 — Python provider and streaming coverage

Dependencies: M2.

Tasks: Anthropic/Responses JSON and SSE; Chat SSE; sync/async transport paths; error/retry attempts; raw supported HTTP; provider helper/raw response paths; usage normalization; stream timing/completeness; tool expiry; conservative ambiguity behavior.

Done when: all Python provider/case/tool/usage/stream/error rows pass, including split-event and echo-equivalence fixtures. No output/usage fabricated for failures. Tests: AC-CON-05/06, AC-CAP-03–05, AC-STR-01–09, AC-USG-01–04, AC-CAS-01–07, AC-TOL-02–04, AC-ERR-01–03. Evidence: per-API receiver reports and Python sync/async compatibility matrix.

## M4 — Node SDK with full initial parity

Dependencies: M0/M1; use M2/M3 fixtures as the comparison baseline.

Tasks: first prove supported fetch response/abort/backpressure behavior; implement explicit fetch adapter and global hook; worker-thread processing and AsyncLocalStorage; port pure parsers/canonicalizer/state contract; supply same APIs and fault handling; ESM/CJS declarations and dummy agent.

Done when: Node passes the same mandatory tests as Python and AC-NOD-01–04; canonical bytes match; no event-loop parsing claim rests on setTimeout alone; supported and excluded fetch behavior is explicit. Evidence: Node reports, cross-language golden comparison, Response conformance results, event-loop measurements.

If the fetch wrapper cannot preserve required behavior, solve or narrow it with a recorded decision; do not silently mark Node complete.

## M5 — Automated sandbox, parity and integrity proof

Dependencies: M3, M4.

Tasks: runner CLI exactly as in 07, process cleanup, strict verifier, version manifests, artifact output, fixed-seed scenarios, receiver mutation tests, hashes-only run, cross-process history handover. Build compiled dummy-agent entry points that consume the built SDKs.

Done when: a new checkout can execute the documented setup/run/verify commands; both languages' outputs are verified from actual receiver data; wrong counts/hash/link mutations cause nonzero verifier exits; same API scenario canonical fields match across languages. Tests: AC-PAR-01, AC-CAS-08, AC-EXP-01, AC-PRI-03. Evidence: full sandbox reports plus a deliberately failed verification example.

## M6 — Delivery, privacy, lifecycle and performance hardening

Dependencies: M5.

Tasks: acknowledgment-aware content export, lost-ack idempotency, partial-success handling, retry budgets, queue/cache/capture byte limits, late shutdown, Python fork, Node child/worker lifecycle, redaction policy isolation, explicit all-text-field leakage corpus, `requests` adapter, dedicated benchmarks. Fix observed mock connection-close noise without swallowing unexpected server errors.

Done when: outage does not alter host output; no false acknowledgment; all memory/TTL limits hold; failed redaction cannot export raw text; unknown usage stays unknown; bounds and benchmark reports meet 09. Tests: remaining AC-EXP/PRI/ISO/CFG/LIF/PYT/PER requirements and Node slow-reader tests. Evidence: outage/recovery reports, privacy byte scans, measured benchmark JSON, packaged requests smoke result.

## M7 — Package qualification and release readiness

Dependencies: M6.

Tasks: build wheel/sdist/npm tarball; install clean consumers; run runtime/platform matrix; qualify three repeat local integration/parity runs; update examples and support matrix from evidence; audit outstanding acceptance IDs and unimplemented claims.

Done when: all mandatory IDs have passed artifacts for applicable runtimes; Python/Node package versions are single sourced; `py.typed`/TS declarations work; packaging includes required contract resources; report says exactly what is supported. Evidence: artifact checksums, clean-install results, CI jobs, completed acceptance ledger. This milestone prepares release artifacts; it does not publish packages or deploy a production ingest service.

## Subsequent milestones retained from the original handoff

| Priority | Work | Entry / acceptance condition |
|---|---|---|
| Next | Production ingest and case stitcher | Authenticated tenancy, idempotent storage, content retention agreement, unresolved/ambiguous chain handling, late arrivals, immutable source IDs and merge provenance |
| Next | Framework adapters | Agent/handoff/retrieval/guardrail events; link wire spans without duplicate tokens; replace reconstructed tool timing through deterministic precedence |
| Next | Azure provider labeling, Bedrock, Gemini/Vertex, embeddings | Official fixtures and complete request/response/SSE/usage contract extensions; provider-specific test matrix |
| Next | More Node transports and Python clients | Verified transport boundary plus host-semantic and coverage tests |
| Later | Gateway | Reuse pure provider/canonical modules; test proxy latency and credentials isolation |
| Later | Sampling/self-telemetry | Case-consistent sampling, explicit population/rate, bounded metrics; no silent denominators |
| Later | Enforcement | Separate latency/error/decision contract; never smuggle business outcome fields into raw telemetry |
| Later | Very large/multimodal capture | Explicit content policy, streaming strategies and byte-budget evidence; no unlimited image/audio capture |

## Completion report template

For every milestone record: changes; acceptance IDs covered; exact commands and exit status; dependency/runtime versions; artifact paths; observed limitations; next unfinished dependency. If blocked by missing credentials or production decisions, continue local work and identify the exact dependent release activity. Local sandbox development does not need a production endpoint, package publishing rights or live provider key.
