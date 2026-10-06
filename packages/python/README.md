# aelio (Python)

Wire-level instrumentation for OpenAI Chat Completions, OpenAI Responses and Anthropic Messages over `httpx2`/`httpx`, exporting Aelio schema 0.2 over OTLP/HTTP protobuf.

```python
import aelio

aelio.init(api_key="sandbox-aelio-key", endpoint="http://127.0.0.1:4318",
           service_name="weather-agent", compatible_hosts=["127.0.0.1:8081"])
# construct provider clients after init
result = aelio.flush(timeout_s=5.0)
aelio.shutdown(timeout_s=5.0)
```

See `Docs/agent/` in the repository for the contract, acceptance criteria and sandbox.
