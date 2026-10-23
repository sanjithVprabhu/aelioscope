# Aelioscope / Aelio instrumentation SDKs

Python and Node.js SDKs that capture LLM provider calls (OpenAI Chat Completions, OpenAI Responses and Anthropic Messages) at the HTTP layer and export them as OTLP spans and content logs. The [agent execution guide](Docs/agent/README.md) has the specification; [STATUS](Docs/agent/STATUS.md) and the generated [acceptance ledger](Docs/agent/acceptance-ledger.md) have the verified state, including what is not yet qualified.

| Path | Contents |
|---|---|
| `contracts/` | Shared field registry, redaction policy and conformance fixtures (copied into both packages) |
| `packages/python` | `aelio` Python SDK (httpx/requests capture, worker thread, OTLP exporter) |
| `packages/node` | `@aelio/sdk` Node SDK (fetch wrapper, worker thread, ESM + CJS builds) |
| `sandbox/` | Loopback mock provider, validating OTLP collector, runner, verifier, Python/Node demo agents |
| `scripts/` | Contract checks, matrix runner, parity comparer, benchmarks, wheel smoke, acceptance ledger |

## Setup

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r requirements-dev.lock -e packages/python -e sandbox
export NVM_DIR="$HOME/.nvm"; . "$NVM_DIR/nvm.sh"; nvm use 22   # Node >= 22
npm ci
```

## Validate

```bash
.venv/bin/python scripts/check_contract.py
npm run typecheck
.venv/bin/python -m pytest -q
(cd packages/node && npm test)
bash scripts/run_matrix.sh            # every runbook scenario, strict verify + Python/Node parity
bash scripts/smoke_python_wheel.sh
.venv/bin/python scripts/acceptance_ledger.py --markdown Docs/agent/acceptance-ledger.md
bash scripts/kill_sandbox.sh
```

## Interactive chat with payload inspector

```bash
.venv/bin/python -m aelio_sandbox.chat     # then open http://127.0.0.1:8090
```

Chat through the real OpenAI or Anthropic client, instrumented by the Python SDK, against the local mock provider. Click any reply to see that turn's JSON:

- **OTLP export (standard)**: every OTLP/HTTP request the SDK sent to the collector for that turn. Each one is decoded from protobuf into the standard OTLP/JSON encoding and shown with its headers (auth redacted), byte sizes and the collector's response.
- **Spans (decoded)**: the collector's flattened view; content hashes link to their records.
- **Content records**: redacted, canonical bodies, each marked new, deduplicated or suppressed.
- **Provider wire**: the exact request/response bodies or SSE events, with auth headers redacted.
- **Turn summary** and **SDK stats**.

Switch the API, toggle the weather tool, streaming and content capture, or Reset. To see redaction, turn the tool off and type an email or card number. The wire tab shows what the client received; the content tab shows what was exported.

## Collector dashboard and persistent storage

The collector serves a dashboard at `/dashboard` (for example http://127.0.0.1:4318/dashboard) covering everything it has received: cases, spans, content and issues.

To keep data across restarts, give the collector a store URL. Storage is database-agnostic: the collector writes through `aelio_sandbox.storage.TelemetryStore`, and every backend has the same `aelio_spans` / `aelio_contents` tables.

```bash
docker compose -f sandbox/clickhouse/docker-compose.yml up -d          # open-source ClickHouse on 127.0.0.1:8123
export AELIO_COLLECTOR_STORE=clickhouse://aelio:aelio-local@127.0.0.1:8123/aelio   # or sqlite:///abs/path/aelio.db
.venv/bin/python -m aelio_sandbox.collector --port 4318
.venv/bin/python -m aelio_sandbox.storage - stats                       # row counts; also: spans, copy-from <collector-url>
```

Records are acknowledged once they are in memory and written to the database in the background. Retries are idempotent. In the dashboard, set **Source → Database** to read the data back from the store. To query it directly, use `docker exec -it aelio-clickhouse clickhouse-client --user aelio --password aelio-local -d aelio`. Set `AELIO_TEST_CLICKHOUSE=clickhouse://aelio:aelio-local@127.0.0.1:8123/aelio_test` to include ClickHouse in the sandbox tests.

## Single scenario

`.venv/bin/python -m aelio_sandbox.run --languages python,node --apis chat,responses,anthropic --scenario weather-two-cities --output artifacts/weather`, then `.venv/bin/python -m aelio_sandbox.verify artifacts/weather --strict`.

Everything runs on loopback with synthetic data and fake keys only (`sandbox-provider-key`, `sandbox-aelio-key`). The historical [engineering handoff](Docs/HANDOFF.md) describes an older codebase; its results are not evidence for this one.
