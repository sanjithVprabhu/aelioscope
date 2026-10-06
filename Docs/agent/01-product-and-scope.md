# Product and release scope

## Purpose

Aelio supplies trustworthy observations for an agent observability and process-mining console: calls, attempts, timing, provider-reported usage, conversation content, and evidence connecting steps. The backend later derives costs, process variants, intent, resolution, wasted work, and findings. Those derived values do not belong in SDK telemetry.

An application developer initializes the SDK before constructing provider clients. Existing agent logic continues to work. Optional case, session, and prompt scopes improve correlation, but the default dummy-agent test must succeed without them. “One-line setup” describes the developer experience, not universal coverage of every transport, framework, or execution boundary.

## Initial release capabilities

| Area | Required behavior |
|---|---|
| Python | Sync and async supported HTTP client instrumentation; OpenAI and Anthropic official client fixtures; raw supported HTTP client fixtures |
| Node.js | TypeScript implementation with JavaScript consumption and declarations; global fetch and explicit wrapped-fetch path; official OpenAI/Anthropic client fixtures |
| APIs | OpenAI Chat Completions, OpenAI Responses HTTP/SSE, Anthropic Messages HTTP/SSE |
| Endpoints | Official hosts; explicitly configured compatible hosts and path prefixes; loopback mock provider |
| Calls | JSON, streaming, tools, errors, reported usage/cache details, each visible HTTP retry attempt |
| Cases | Explicit, response-id, prefix-chain and retry evidence; unresolved ambiguity remains separate |
| Content | Redacted canonical messages and tool definitions; hashes-only option with explicit resource flag |
| Delivery | OTLP/HTTP protobuf logs and traces; bounded best-effort export with observable failure and idempotent ingestion |
| Isolation | No mutation of provider payloads, no forced usage options, no customer OTel global replacement, no injected trace headers |
| Sandbox | Real provider clients with fake keys, deterministic mock responses, collector validation, fault injection, machine-readable evidence |

Raw Python `requests` is a hardening task in M6, not a prerequisite to the first Python slice. Direct `undici.request`, `node:http`, browser runtimes, and custom transports are not covered merely because Node fetch is covered. List support per tested transport and provider SDK version.

## Deliberate limits

The first release does not build the console, production multi-tenant backend, billing/cost calculator, full server stitcher, framework adapters, gateway, policy enforcement, automatic sampling, embeddings, Bedrock, Gemini, audio, Realtime, WebSocket capture, or browser support. Multi-choice chat is a conformance test for parser correctness; broad product UX for alternative completions is later work.

Framework and gateway expansion retains the original handoff's direction. Framework tool timing may supersede a reconstructed window through explicit linkage; it must not duplicate token accounting. Additional providers need their own detection, request, response, stream, usage, and echo-equivalence tests before a support claim.

## Vocabulary

| Term | Exact meaning |
|---|---|
| Call attempt | One observable provider HTTP request and its response or transport error |
| LLM span | One captured attempt, including failed attempts |
| Tool span | A tool request/result observation; wire timing is an enclosing window, not measured tool runtime |
| Case | A hypothesized unit of agent work; SDK case ID equals its OTel trace ID |
| Session | Explicit grouping metadata; does not automatically force a case boundary |
| Content record | One redacted canonical JSON body, addressed by a content hash |
| Capture partial | SDK did not observe a complete supported exchange or hit its capture limit |
| Provider incomplete | Provider reported incomplete generation; distinct from incomplete capture |
| Reported usage | Provider supplied trustworthy final usage; absent fields remain absent |
| Flush | Bounded wait for accepted local work and export attempts, with a result reporting remaining work/failure |
| Delivered | Receiver accepted the record; it does not imply production durable storage unless that receiver promises it |

## Example of success

The dummy agent asks for the weather in Chennai and Pune. The mock requests two tools. The agent executes a fixed dictionary lookup for each city, adds results to history, and calls the mock again. The collector receives exactly two unique LLM spans and two unique reconstructed tool spans sharing one case, with two correctly linked tool results. Every referenced content hash resolves in content mode. Both languages produce identical canonical content for equivalent inputs.

Turning telemetry off produces the same application output. Breaking the collector does not break the agent. Breaking the provider still raises the provider client's original error and leaves a corresponding attempt observation when telemetry capacity permits.
