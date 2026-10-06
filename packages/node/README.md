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

- Call `init()` before constructing provider clients. Clients that captured a `fetch` reference earlier are not
  observed; pass `fetch: aelio.instrumentFetch(savedFetch)` to such clients.
- `flush()` / `shutdown()` resolve to `{ completed, timedOut, pendingJobs, pendingExports, failedExports }` and never
  throw for export failures.
- Custom redaction is a worker-loadable module: `redactModule: { module: '/abs/path.mjs', exportName: 'redact' }`
  plus a `redactionPolicy` identifier. If the module cannot be loaded or throws, content is replaced with a failure
  marker; unredacted content is never exported.
- Normalization, redaction and export run in a worker thread; the application thread only copies bytes.
