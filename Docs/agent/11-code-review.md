# Review of the executed implementation — 2026-10-05

## Assessment

The implementation is suitable for continued local integration testing after the fixes below. It is **not release-qualified**: the performance target lacks passing dedicated-runner evidence and Python 3.13 / Node 24 CI has not run. Passing unit tests alone was insufficient: the pre-review suites passed 241 Python and 166 Node tests while direct reproductions exposed privacy, memory, correlation and verification defects.

## Reproduced defects and repairs

| Defect | Impact | Repair and regression |
|---|---|---|
| Node redaction used `value.constructor === Object` | A legitimate JSON `constructor` property skipped traversal, leaking password values and email text in structured arguments | Inspect the object's prototype instead of a data property; test native/strict/provider JSON parsers and actual tool-argument normalization |
| Export queues were unbounded in both SDKs | Slow/unavailable collectors accumulated redacted envelopes after capture slots were released | Cap retained envelopes by count and estimated bytes, including the batch in flight; coalesce consecutive rejection barriers; expose drops and unsuccessful flush results |
| Failed recording/validation could become a successful empty export barrier | `flush.completed` could be true although accepted captures disappeared | Carry failure state through worker/export barriers; preserve host output while reporting telemetry failure |
| Concurrent flushes shared a moving failure cursor | One overlapping caller could consume failures before another checked them | Snapshot each caller's failure boundary when flush starts; test simultaneous flushes after an injected recording failure |
| Case correlation used hostname without port/path | Requests to separate compatible endpoints on the same host could join one retry/case | Retain full normalized endpoint identity privately, including scheme, authority and route; keep exported server.address as hostname |
| Unread captures had no enforced age limit | In-flight slots/raw buffers could remain occupied indefinitely | Expire telemetry capture after 300 seconds without cancelling the application's response; synchronize Python feeding/finalization |
| Compressed capture was decoded without output bounds | A small compressed response could expand beyond the capture budget inside telemetry processing | Bound gzip/deflate output and mark oversized capture partial with reason limit |
| Node clone metadata was lost | Response clones lost url/type/redirected metadata; original-response GC could end capture while a clone remained | Decorate each clone and track live response references while keeping one attempt observation |
| Python exporter followed redirects | Ingestion credentials could be forwarded to an unexpected destination | Disable automatic ingest redirects; test that redirected requests are not followed |
| Verifier trusted saved schema validation | A forbidden cost field added to a span still passed strict verification | Independently revalidate decoded resources, spans and content; retain log metadata for new artifacts; detect empty attempt files and conflicting duplicate spans |
| Parity comparer compared content hash sets without comparing common bodies | Modified canonical bytes under an unchanged hash could appear equal | Compare body bytes for shared hashes as well as set membership |
| Acceptance gate returned success with partial/missing evidence | A zero exit code did not establish release readiness; skipped tests and incomplete load metrics could be overlooked | Nonzero exit on incomplete/unknown evidence; explicit report-only mode; account for skips and require RSS/queue/event-loop evidence |

The export byte accounting is conservative container/payload accounting, not a promise of a hard operating-system RSS ceiling. Benchmarks must be rerun after these changes, especially because queue accounting and capture synchronization add work. Existing schema/content hashes did not change; package versions remain development versions.

## Verification performed

| Check | Result |
|---|---|
| `.venv/bin/python -m pytest -q` | 263 passed |
| Node 22 `npm run test:node` | 177 passed, including packed-package tests |
| `npm run typecheck` | Passed |
| `.venv/bin/python scripts/check_contract.py` | Passed: nine contract files, consistent schema/package versions |
| `bash scripts/run_matrix.sh` | All 22 sets exit 0; strict verification and 20 two-language parity sets pass |
| `bash scripts/smoke_python_wheel.sh` | Clean installed wheel: sync, async and requests produce three received LLM spans |
| Acceptance ledger generation | Exit 1 as intended: 62 pass, one historical performance failure, one unqualified performance result |

The initial restricted test attempt could not bind sockets. Integration tests were rerun with loopback networking enabled; permission-denied setup errors were not classified as product failures. Synthetic data and local endpoints were used throughout. No production endpoint, external-provider call, package publication or deployment was involved.

New focused tests are in `packages/python/tests/test_review_regressions.py`, `packages/node/test/review-regressions.test.mjs`, `tests/sandbox/test_acceptance_ledger.py`, and extensions to existing transport/verifier/export tests. `artifacts/review/` contains command logs and a source checksum manifest for this review. Historical performance artifacts remain preserved and explicitly unqualified for the repaired source.

## Remaining release work

Run the repaired source through the full declared runtime/platform matrix and the dedicated-runner performance methodology in 09. Rebuild package artifacts after any further source changes. Regenerate the acceptance ledger with fresh evidence; do not change performance thresholds to make the gate pass. This review does not claim exhaustive absence of defects or replace production ingest, authentication and retention qualification.
