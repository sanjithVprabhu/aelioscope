# @aelio/sdk (Node.js)

Wire-level LLM instrumentation for Node.js 22+, schema 0.2. Captures OpenAI Chat Completions, OpenAI Responses and
Anthropic Messages traffic made through `fetch`, and exports spans and content-addressed messages to an Aelio collector.

```js
import * as aelio from '@aelio/sdk';

await aelio.init({ apiKey: process.env.AELIO_API_KEY, endpoint: process.env.AELIO_ENDPOINT, serviceName: 'my-agent' });
// ... make provider calls with the global fetch, or pass aelio.instrumentFetch(fetch) to a client ...
await aelio.flush({ timeoutMs: 5000 });
await aelio.shutdown({ timeoutMs: 5000 });
```

- Declare features with `init({ workflows: [{ name, tools, terminal }] })`. Record work the wire layer cannot see with
  `withStep(kind, name, fn)` (`tool`, `agent`, `retrieval`, `guardrail`, `handoff`, `embedding`, `chain`); a throw,
  rejection or `step.fail(type)` marks it failed, and `step.charge(usd)` reports what the step itself cost. Pass
  `{ callId }` as the fourth argument when executing a tool the model called. `withWorkflow(name, fn)` tags the calls
  inside with the feature. `withUser(id, fn)` tags everything inside with a keyed hash of the end user's id (requires
  `userHashKey`); wrap one user message in `withStep('turn', ...)` and each delivery to the user in `withStep('reply', ...)`.
- `init({ policy: 'policy/constraints.yaml', toolValues: { issue_refund: ['amount'] } })` enforces declared rules on
  tool steps: `withStep('tool', 'issue_refund', fn, { values: { amount } })` throws `Blocked` (return `e.payload` to the
  model) when a block-mode rule refuses the call, and sets `step.warning` for warn-mode rules. Allowlisted argument
  values are exported as `aelio.tool.values`.
- Call `init()` before constructing provider clients. Clients that captured a `fetch` reference earlier are not
  observed; pass `fetch: aelio.instrumentFetch(savedFetch)` to such clients.
- `flush()` / `shutdown()` resolve to `{ completed, timedOut, pendingJobs, pendingExports, failedExports }` and never
  throw for export failures.
- Custom redaction is a worker-loadable module: `redactModule: { module: '/abs/path.mjs', exportName: 'redact' }`
  plus a `redactionPolicy` identifier. If the module cannot be loaded or throws, content is replaced with a failure
  marker; unredacted content is never exported.
- Normalization, redaction and export run in a worker thread; the application thread only copies bytes.
