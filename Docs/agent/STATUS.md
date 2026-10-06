# Implementation status and resumable handoff

Updated: 2026-10-05.

## Current facts

- The shared contract, both SDKs, collector, mock provider, runner, verifier, parity tooling and tests are implemented. M6/M7 remain unqualified for release because performance and the full runtime matrix are outstanding.
- The [acceptance ledger](acceptance-ledger.md) covers all 64 AC IDs from [06](06-acceptance-and-tests.md): **62 pass, 2 partial (AC-PER-01, AC-PER-02: targets met on a shared machine, not a dedicated runner), 0 fail**, 0 not run. It is generated from the artifacts below by `scripts/acceptance_ledger.py`; nothing in it is hand-entered.
- All evidence was gathered on a shared 12-core development machine (load average about 3), not a nominated dedicated runner. The CI workflow (`.github/workflows/ci.yml`, Python 3.11/3.13 × Node 22/24) has **not been executed**.
- Only synthetic data, loopback endpoints and the fake keys `sandbox-provider-key` / `sandbox-aelio-key` are used. The old "32 tests passed" and benchmark figures in `Docs/HANDOFF.md` were not reused.

## Executed-code review and fixes

The independent follow-up review reproduced defects despite the original 241 Python / 166 Node passing tests. Repairs and regression coverage are recorded in [11 — Code review](11-code-review.md): Node structured-redaction bypass, unbounded export retention, false-positive flush completion, endpoint correlation collisions, unread-capture expiry, decompression expansion, cloned-response metadata, Python export redirects, verifier blind spots, and incomplete acceptance gating.

Post-fix validation: **263 Python tests passed; 177 Node tests passed; all 22 scenario sets passed**, with strict receiver-record verification and 20 applicable Python/Node parity comparisons. Typecheck and shared contract validation passed. The updated Python wheel/sdist installed in a clean environment and exported three sync/async/requests calls; the Node suite also tested packed ESM/CJS consumers. Logs and source checksums are in `artifacts/review/`.

## Benchmarks on the repaired source (2026-10-05 23:10, shared machine, load average about 2.5)

All four runs were repeated on the post-review source (`scripts/benchmark.py`, plus `--only-integrated`; `npm run bench`, plus `--only-integrated`). The pre-review reports are kept in `artifacts/bench-prev/`.

| Measure | Python | Node | Target |
|---|---|---|---|
| Added caller cost, p95 (10 interleaved trials) | 0.046 ms (spread −0.001…0.076) | 0.068 ms (spread 0.034…0.134) | < 0.2 ms: met |
| Warm 50-message worker, median (p95) | 0.427 ms (0.745) | 0.340 ms (0.741) | < 0.5 ms: met |
| Cold 50-message worker, median | 3.43 ms | 0.75 ms | reported only |
| Integrated, 200/s for 60 s after warmup | 13,000 / 13,000, 0 drops, 0 export failures | same | met |
| Host latency p95 (integrated) | 0.99 ms | 0.93 ms | reported |
| Node event-loop p95 vs no-SDK baseline | — | −0.008 ms | ≤ +5 ms: met |
| RSS over SDK-idle baseline (runtime allowance) | +89 MiB (2 MiB) | +172 MiB (17 MiB) | within 208 MiB of caps: met |
| Pending jobs, last 10 s | 0 | 0 | no sustained growth: met |

The ledger now has no failing IDs. It still exits 1 by design (the release gate rejects partial evidence), with AC-PER-01 and AC-PER-02 **partial**, not qualified. Doc 09 requires a nominated dedicated runner. The earlier full run missed the warm-worker target (0.66 / 0.52 ms), so the result is sensitive to machine load and must be confirmed there. The CI runtime matrix remains unexecuted.

## Interactive chat with payload inspector

Run `.venv/bin/python -m aelio_sandbox.chat` and open <http://127.0.0.1:8090>. Each turn uses the real OpenAI or Anthropic client with the Python SDK, against the in-process mock and collector. The page shows the JSON for that turn:

- provider wire traffic, with auth headers redacted;
- the exported spans;
- the content records, each labelled as new this turn, sent earlier (deduplicated), or suppressed;
- the collector's validation check and SDK flush/stats.

Controls switch between Chat Completions, Responses and Anthropic, and toggle the weather tool, streaming and content capture. Covered by `tests/sandbox/test_chat_app.py` (8 tests). With those added, the Python suite totals 271 passed.

## Runtimes and dependencies

| Item | Version |
|---|---|
| Python | 3.11.15 (`.venv`, pinned by `requirements-dev.lock`) |
| Node | 22.23.3 (nvm) |
| openai (py / js) | 3.24.0 / 7.28.0 |
| anthropic (py) / @anthropic-ai/sdk (js) | 1.11.0 / 0.131.0 |
| httpx, requests, protobuf, opentelemetry-proto, pytest | 0.28.1, 2.34.2, 7.36.2, 1.45.0, 9.1.1 |
| TypeScript, esbuild, @types/node | 7.0.2, 0.28.2, 22.20.5 |
| SDK versions | Python `0.2.0.dev0`, Node `0.2.0-dev.0`, schema `0.2` (single-sourced; checked by `check_contract.py`) |

The Node SDK has no runtime dependencies; OTLP protobuf is encoded in-package.

## Earlier implementation validation (superseded by review results above)

| Command | Observed result |
|---|---|
| `.venv/bin/python scripts/check_contract.py` | 9 contract JSON files, schema 0.2, versions consistent |
| `npm run typecheck` | SDK and sandbox agents typecheck clean |
| `.venv/bin/python -m pytest -q` | 241 passed → `artifacts/acceptance/python-pytest.json` (56 AC IDs) |
| `cd packages/node && npm test` | 166/166 pass → `artifacts/acceptance/node-test.json` (59 AC IDs) |
| `bash scripts/smoke_python_wheel.sh` | wheel + sdist built; clean venv; sync, async and `requests` calls → 3 LLM spans → `artifacts/python/wheel-smoke.json` |
| `bash scripts/run_matrix.sh` | 22/22 artifact sets pass `verify --strict`; 20/20 two-language sets pass `compare_parity.py`; handoff passes (93 s) |
| `bash scripts/kill_sandbox.sh` | no leftover sandbox processes |
| `.venv/bin/python scripts/benchmark.py` and `--only-integrated` | `artifacts/bench/python.json`, `python-integrated.json` |
| `cd packages/node && npm run bench` and `--only-integrated` | `artifacts/bench/node.json`, `node-integrated.json` |
| `.venv/bin/python scripts/acceptance_ledger.py --markdown Docs/agent/acceptance-ledger.md` | exit 1 because AC-PER-01 fails; ledger written |

The matrix covers the documented runbook commands (weather × 3 APIs, stream, retry, recovery, hashes-only, outage, handoff) and also streaming tools, missing stream usage, gzip, PII, slow streams, echo, HTTP 400, unanswered tools, traces-503 and logs-429 recovery, and Python async.

## Historical benchmarks before review fixes (shared machine; superseded by the table above)

| Measure | Python | Node | Target |
|---|---|---|---|
| Added caller cost, p95 (10 interleaved trials) | −0.025 ms (trial spread −0.055…+0.045) | 0.074 ms (spread 0.041…0.114) | < 0.2 ms: **met** |
| Warm 50-message worker, median | 0.664 ms | 0.523 ms (0.463 ms in the previous full run) | < 0.5 ms: **not met** |
| Cold 50-message worker, median | 5.22 ms | 1.17 ms | reported only |
| Integrated, 200/s for 60 s after 5 s warmup | 13,000 sent / 13,000 received, 0 drops, 0 export failures | same | **met** |
| Host latency p95 (integrated) | 1.05 ms | 0.89 ms | reported |
| Node event-loop p95 vs no-SDK baseline | — | −0.016 ms (5 ms histogram resolution) | ≤ +5 ms: met |
| RSS increase over SDK-idle baseline | +89 MiB | +157 MiB | within the 208 MiB of caps: met |
| Runtime allowance (SDK idle minus no SDK) | 2 MiB | 16 MiB (worker isolate) | documented |

AC-PER-01 fails on the warm-worker median, and the threshold was not changed. Profiling with cProfile shows no single hotspot left in the Python warm path. Per call, it splits into:

- memo lookups for about 52 messages: ~40%, of which `repr` keys are ~7%;
- span validation: ~18%;
- rolling SHA-256 prefix chain: ~10%;
- response parsing: ~8%;
- JSON decoding: ~8%.

An earlier Python figure of 0.54 ms was measured **with redaction disabled** because of a benchmark bug, now fixed; the current figure includes default-v1 redaction. Quick runs (`--quick`) reach 0.40–0.48 ms, but full runs on this machine come out at 0.52–0.66 ms. Qualifying needs a nominated idle runner. If that runner also misses, the next candidate optimizations are cheaper memo keys and caching chain steps.

## Defects found and fixed in the final hardening pass

- **Redaction memo was bounded by count only** (50,000 raw strings of any size), violating ADR-14. Fixed in both SDKs: an 8 MiB byte cap with FIFO eviction, and strings over 64 Ki characters are not memoized. Tests: `test_redaction_memo_is_byte_bounded` and the Node `AC-LIF-04 redaction memo is byte bounded`.
- **Node kept raw capture bytes alive after a capture finished**: the `FinalizationRegistry` held each capture until its `Response` was garbage-collected. Fixed by unregistering on finish. Measured with `npm run bench:retained` and `NO_RECORD=1`: capture-path retention is now flat (2.6 MB at 10k calls, 1.3 MB at 20k), where it previously grew about 0.9 KB per call.
- **Chain and response case-ID sets grew without bound under a shared key**, and each insert copied the whole set. Sets are now capped at two IDs, since assignment only distinguishes one case from ambiguous. Tests: `test_shared_chain_head_stays_bounded_and_ambiguous` and its Node counterpart.
- **Cache byte estimates undercounted real memory**: 256 or 400 B per entry against about 590–670 B measured in both V8 and CPython. They are now calibrated (`576 + 96 × case IDs`; pending tools `560 + string lengths`). With 40k unique calls, measured retained heap equals the estimate (ratio 1.00).
- **Redaction cost**: each default-v1 rule now has a contract-level `prefilter`, a necessary-condition regex. The rule is skipped when its prefilter doesn't match. A property test checks that every pattern match contains a prefilter match, using the fixtures plus 4,000 seeded fuzz strings with every rule hit. Cross-language redaction parity still passes.

## Known limitations and untested behaviour

- AC-PER-01 and AC-PER-02 are not qualified on a dedicated runner, and the CI matrix has not run. Python 3.13 and Node 24 are untested locally.
- In Node, a `fetch` reference saved before `init()` is not captured unless `instrumentFetch()` is applied; this is documented and tested (AC-NOD-01).
- AC-CAS-08 proves that chain evidence is compatible across a Python→Node handoff. No production stitcher is claimed, and local case IDs differ.
- In Node, integer-like JSON object keys enumerate first in memory. Exported content uses sorted RFC 8785 keys, so hashes are unaffected; the parity fuzz test compares key-sorted entries.
- RSS is bounded by caps but keeps rising for about 60 s at 200/s while the chain map fills (12.5k entries at the calibrated estimate). The queues show no sustained growth: the last 10 s had at most 1 pending job.

## Milestones

| Milestone | State | Evidence |
|---|---|---|
| Documentation | Complete | Documents 01–10, acceptance IDs, hash examples |
| M0 repo/contract | Complete | `contracts/`, `scripts/check_contract.py`, `sync_contract.py`, `requirements-dev.lock` |
| M1 mock/collector | Complete | `sandbox/aelio_sandbox/{mock_provider,collector}.py`, collector validator tests |
| M2 Python slice | Complete | weather loop through OTLP for all 3 APIs (pytest + runner) |
| M3 Python breadth | Complete | streaming, retries, async, tools, `requests` adapter |
| M4 Node parity | Complete | fetch wrapper, worker thread, golden and fuzz parity with Python |
| M5 sandbox runner | Complete | `aelio_sandbox.run`, `verify`, `compare_parity.py`, `run_matrix.sh` |
| M6 hardening | Complete except AC-PER-01 | privacy, outage, limits, lifecycle; memory fixes above; warm-worker target missed |
| M7 qualification | Partial | clean wheel and npm-pack ESM/CJS consumers pass; dedicated-runner benchmarks and CI not executed |

## Next concrete tasks

1. Run `.github/workflows/ci.yml` (or its steps) on Python 3.13 and Node 24.
2. Run both benchmarks on a nominated idle runner and record CPU, OS and governor. If the warm-worker median still exceeds 0.5 ms, profile it and optimize the memo key and chain steps.
3. Regenerate the ledger after any change: `scripts/run_matrix.sh`, both test suites, the benchmarks, then `scripts/acceptance_ledger.py --markdown Docs/agent/acceptance-ledger.md`.

## Update template

```text
Date / agent:
Milestone / acceptance IDs:
Files changed:
Exact commands and exit status:
Runtime / dependency versions / lock hashes:
Artifact paths:
Observed result (actual counts, not expected only):
Known limitations / untested behavior:
Decisions changed with ADR reference:
Next concrete task:
External inputs needed only for dependent work:
```

Keep expected results distinct from observed results. If code does not run, record the error and the missing prerequisite; never mark a milestone complete based on documentation alone.
