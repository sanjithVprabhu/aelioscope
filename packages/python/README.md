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

Declare features and the steps the wire layer cannot see:

```python
aelio.init(..., workflows=[{"name": "skills_roadmap",
                            "tools": ["skills_roadmap_generate", "skills_roadmap_build"],
                            "terminal": "skills_roadmap_build"}])

aelio.init(..., user_hash_key=os.environ["AELIO_USER_HASH_KEY"])   # required for aelio.user()

with aelio.case(conversation_id), aelio.user(phone_number), aelio.workflow("skills_roadmap"), \
        aelio.step("turn", "user_message"):                 # one user message; reply with step("reply", ...)
    reply = client.chat.completions.create(...)          # captured on the wire
    with aelio.step("retrieval", "profile_lookup"):     # agent, retrieval, guardrail, handoff, embedding, chain
        profile = load_profile()
    with aelio.step("tool", "skills_roadmap_build") as s:  # a tool your code runs; terminal -> outcome
        result = build(profile)
        s.charge(0.004)                                     # what the tool itself cost, USD
        if not result.ok:
            s.fail("build_rejected")
    # executing a tool the model called: pass its id so it links to the model's call
    with aelio.step("tool", "web_lookup", call_id=tool_call.id):
        ...
```

Enforce declared rules on tools your code runs (`policy`), and capture chosen argument values (`tool_values`):

```python
aelio.init(..., policy="policy/constraints.yaml", tool_values={"issue_refund": ["amount"]})

with aelio.case(ticket_id):
    try:
        with aelio.step("tool", "issue_refund", values={"amount": amount}) as s:
            if s.warning:
                log.info(s.warning)        # a warn-mode rule was broken; the call still runs
            issue_refund(amount)
    except aelio.Blocked as b:
        tool_result = b.payload            # a block-mode rule refused the call; tell the model
```

See `Docs/agent/` in the repository for the contract, acceptance criteria and sandbox.
