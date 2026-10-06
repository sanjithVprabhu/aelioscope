# Agent execution guide

Specification date: 2026-10-05. Product name: Aelio. Repository name: Aelioscope.

## What to build

Build Python and Node.js instrumentation SDKs that observe supported LLM HTTP calls, reconstruct tool-call windows, infer conservative case groupings, and export spans plus redacted content through OTLP/HTTP protobuf. Build a deterministic local mock provider and validating collector to prove that data actually reaches the receiver. Both SDKs are required for the initial release; Python supplies the first vertical slice, then Node reaches the same acceptance gate.

The owner requested detailed implementation documentation, acceptance criteria, tests, and sandbox instructions, and suggested Node and Python. Both SDKs and the sandbox have since been implemented. See [STATUS](STATUS.md) for qualification limits and the [code review](11-code-review.md) for defects found and repaired after the initial execution.

## Verified repository state

At the initial documentation review, only `Docs/HANDOFF.md` was present. That is a historical snapshot: the checkout now contains `packages/`, `contracts/`, `sandbox/`, `scripts/`, tests and CI configuration. The handoff's original test counts are not evidence for this implementation. Git metadata is unavailable in this checkout; do not invent a base commit.

The documents below remain the design specification. Status labels written during planning are superseded by [STATUS](STATUS.md), the generated acceptance ledger, and actual test artifacts. Shared executable contracts live in `contracts/`; the [seed hash examples](fixtures/hash-vectors.json) are retained as explanatory fixtures.

## Read order

| Document | Purpose |
|---|---|
| [01 — Product and scope](01-product-and-scope.md) | User experience, supported capabilities, release boundaries |
| [02 — Decisions and corrections](02-decisions.md) | Changes to the old handoff and why they are necessary |
| [03 — Architecture](03-architecture.md) | Components, lifecycle, queues, delivery, concurrency, isolation |
| [04 — Wire contract](04-wire-contract.md) | Fields, canonicalization, hashing, provider normalization, validators |
| [05 — SDK implementation](05-sdk-implementation.md) | Python and TypeScript APIs, module contracts, compatibility work |
| [06 — Acceptance and tests](06-acceptance-and-tests.md) | Stable test IDs, exact assertions, CI and release gates |
| [07 — Sandbox runbook](07-sandbox-runbook.md) | Build instructions, dummy-agent loops, commands, receiver assertions |
| [08 — Execution plan](08-execution-plan.md) | Ordered milestones with dependencies and definitions of done |
| [09 — Privacy and operations](09-privacy-and-operations.md) | Redaction, bounds, failures, observability, performance methodology |
| [10 — Sources and provenance](10-sources-and-provenance.md) | Source links, old-handoff coverage, product decisions still open |
| [STATUS — Implementation ledger](STATUS.md) | Honest current progress and a resumable handoff template |
| [11 — Executed-code review](11-code-review.md) | Reproduced defects, repairs, regression evidence and remaining release gates |

Read 01–04 before implementing. Consult 05–07 while building. Update STATUS and the compatibility matrix after each milestone.

## Authority and change control

For new development, these documents supersede conflicting historical statements. The default target schema is **0.2**, because canonical bytes, grouping behavior, and optional-result tool spans change incompatibly. Existing 0.1 data must remain labeled 0.1; never silently reinterpret its hashes as 0.2.

During M0, encode the contract in a language-neutral field registry, JSON schemas, and golden fixtures. Afterward those files are the executable contract and these documents explain it. If they disagree, file the discrepancy and correct both with a test; neither SDK implementation unilaterally becomes the source of truth. A schema change requires an entry in 02 and matching Python, Node, and collector fixtures.

## Copyable task for the next agent

> Read `Docs/agent/README.md`, `STATUS.md`, and documents 01–04 plus the code review. Inspect the current implementation and execute the earliest unfinished qualification task in STATUS; do not restart completed milestones from the historical plan. Follow the acceptance IDs in 06; an SDK call succeeding is insufficient evidence of telemetry delivery. Keep Python and Node on the same schema and canonical bytes. Record commands, versions, results, and remaining work in STATUS. Do not claim test passes, compatibility, or publishing without evidence. Use synthetic data and loopback services for the default sandbox.

## Completion standard

Planning complete means a subsequent agent can begin without inventing architecture, field semantics, test outcomes, or sandbox interfaces. Implementation complete means milestones M0–M7 pass with saved artifacts for both languages. Package publication, production deployment, and real-provider testing are separate activities with their own credentials and environment choices.
