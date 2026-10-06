"""Deterministic Python dummy agent driving real provider clients against the sandbox mock.

Environment (validated before init): AELIO_ENDPOINT, MOCK_BASE_URL, MOCK_AUTHORITY, AGENT_API,
AGENT_SCENARIO. Optional: AGENT_STREAM=1, AGENT_ASYNC=1, AGENT_PROVIDER_MAX_RETRIES,
AGENT_CAPTURE_CONTENT=false, AGENT_EXPECT_EXPORT_FAILURE=1, AGENT_HISTORY_OUT/AGENT_HISTORY_IN.
Prints one JSON line: answer, stats, flush and shutdown results.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import aelio

WEATHER = {
    "Chennai": {"city": "Chennai", "temp_c": 31, "condition": "sunny"},
    "Pune": {"city": "Pune", "temp_c": 26, "condition": "cloudy"},
}
FINAL = "Chennai: 31 C, sunny. Pune: 26 C, cloudy."
SYSTEM = "You are a sandbox weather agent."
QUESTION = "What is the weather in Chennai and Pune?"
PII_QUESTION = "What is the weather in Chennai and Pune? I am alice@example.com, call +14155552671, card 4111 1111 1111 1111."
ECHO_SCENARIOS = {"echo", "retry-429", "http-400"}
PARAMS = {"type": "object", "properties": {"city": {"type": "string", "enum": list(WEATHER)}}, "required": ["city"], "additionalProperties": False}
CHAT_TOOL = {"type": "function", "function": {"name": "get_weather", "description": "Return deterministic sandbox weather", "parameters": PARAMS}}
RESP_TOOL = {"type": "function", "name": "get_weather", "description": "Return deterministic sandbox weather", "parameters": PARAMS}
ANTH_TOOL = {"name": "get_weather", "description": "Return deterministic sandbox weather", "input_schema": PARAMS}


def run_tool(name: str, args_json: str | dict[str, Any]) -> str:
    """Allowlisted constant lookup; never executes model-selected code."""
    if name != "get_weather":
        raise ValueError(f"unknown tool {name!r}")
    args = json.loads(args_json) if isinstance(args_json, str) else args_json
    if set(args) != {"city"} or args["city"] not in WEATHER:
        raise ValueError("unsupported tool arguments")
    return json.dumps(WEATHER[args["city"]], sort_keys=True, separators=(",", ":"))


class Env:
    def __init__(self) -> None:
        missing = [k for k in ("AELIO_ENDPOINT", "MOCK_BASE_URL", "MOCK_AUTHORITY", "AGENT_API", "AGENT_SCENARIO") if not os.environ.get(k)]
        if missing:
            raise SystemExit(f"missing environment: {', '.join(missing)}")
        self.endpoint = os.environ["AELIO_ENDPOINT"]
        self.base_url = os.environ["MOCK_BASE_URL"]
        self.authority = os.environ["MOCK_AUTHORITY"]
        self.api = os.environ["AGENT_API"]
        self.scenario = os.environ["AGENT_SCENARIO"]
        self.stream = os.environ.get("AGENT_STREAM") == "1"
        self.use_async = os.environ.get("AGENT_ASYNC") == "1"
        self.retries = int(os.environ.get("AGENT_PROVIDER_MAX_RETRIES", "0"))
        self.capture = os.environ.get("AGENT_CAPTURE_CONTENT", "true") != "false"
        self.expect_export_failure = os.environ.get("AGENT_EXPECT_EXPORT_FAILURE") == "1"
        self.history_out = os.environ.get("AGENT_HISTORY_OUT")
        self.history_in = os.environ.get("AGENT_HISTORY_IN")
        if self.api not in ("chat", "responses", "anthropic"):
            raise SystemExit(f"unsupported AGENT_API {self.api}")


def question(env: Env) -> str:
    return PII_QUESTION if env.scenario == "pii" else QUESTION


# ---------------------------------------------------------------------------
# Chat Completions


def _chat_collect(stream: Any) -> dict[str, Any]:
    content, calls, finish = "", {}, None
    for chunk in stream:
        for ch in chunk.choices:
            d = ch.delta
            if d.content:
                content += d.content
            for tc in d.tool_calls or []:
                c = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
                c["id"] = tc.id or c["id"]
                if tc.function and tc.function.name:
                    c["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    c["arguments"] += tc.function.arguments
            finish = ch.finish_reason or finish
    tool_calls = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for _, c in sorted(calls.items())]
    return {"content": content or None, "tool_calls": tool_calls, "finish": finish}


def chat_flow(env: Env, client: Any) -> str:
    kw: dict[str, Any] = {"model": "mock-weather"}
    if env.stream:
        kw["stream"] = True
        kw["stream_options"] = {"include_usage": True}

    def call(messages: list[dict[str, Any]], tools: bool) -> dict[str, Any]:
        args = dict(kw, messages=messages, **({"tools": [CHAT_TOOL]} if tools else {}))
        if env.stream:
            with client.chat.completions.create(**args) as s:
                return _chat_collect(s)
        m = client.chat.completions.create(**args).choices[0].message
        return {"content": m.content, "tool_calls": [tc.model_dump(exclude_none=True) for tc in m.tool_calls or []], "dump": m.model_dump(exclude_none=True)}

    if env.scenario in ECHO_SCENARIOS:
        r = call([{"role": "system", "content": SYSTEM}, {"role": "user", "content": "Hello sandbox"}], tools=False)
        return r["content"]
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question(env)}]
    first = call(messages, tools=True)
    assert len(first["tool_calls"]) == 2, first
    if env.scenario == "unanswered-tool":
        return "tool requested; agent stopped"
    assistant = first.get("dump") or {"role": "assistant", "tool_calls": first["tool_calls"]}
    messages.append(assistant)
    for tc in first["tool_calls"]:
        messages.append({"role": "tool", "tool_call_id": tc["id"], "content": run_tool(tc["function"]["name"], tc["function"]["arguments"])})
    if env.history_out:
        with open(env.history_out, "w", encoding="utf-8") as f:
            json.dump(messages, f)
        return "history exported"
    return call(messages, tools=True)["content"]


def chat_continue(env: Env, client: Any) -> str:
    with open(env.history_in, encoding="utf-8") as f:
        messages = json.load(f)
    return client.chat.completions.create(model="mock-weather", messages=messages, tools=[CHAT_TOOL]).choices[0].message.content


# ---------------------------------------------------------------------------
# Responses


def responses_flow(env: Env, client: Any) -> str:
    def call(inp: Any, tools: bool) -> Any:
        args: dict[str, Any] = {"model": "mock-weather", "instructions": SYSTEM, "input": inp}
        if tools:
            args["tools"] = [RESP_TOOL]
        if env.stream:
            final = None
            with client.responses.create(stream=True, **args) as s:
                for ev in s:
                    if ev.type == "response.completed":
                        final = ev.response
            return final
        return client.responses.create(**args)

    if env.scenario in ECHO_SCENARIOS:
        return call([{"role": "user", "content": "Hello sandbox"}], tools=False).output_text
    items: list[Any] = [{"role": "user", "content": question(env)}]
    first = call(items, tools=True)
    calls = [o for o in first.output if o.type == "function_call"]
    assert len(calls) == 2, first.output
    if env.scenario == "unanswered-tool":
        return "tool requested; agent stopped"
    items += [o.model_dump(exclude_none=True) for o in first.output]
    for c in calls:
        items.append({"type": "function_call_output", "call_id": c.call_id, "output": run_tool(c.name, c.arguments)})
    return call(items, tools=True).output_text


# ---------------------------------------------------------------------------
# Anthropic


def anthropic_flow(env: Env, client: Any) -> str:
    def call(messages: list[dict[str, Any]], tools: bool) -> Any:
        args: dict[str, Any] = {"model": "mock-weather", "max_tokens": 256, "system": SYSTEM, "messages": messages}
        if tools:
            args["tools"] = [ANTH_TOOL]
        if env.stream:
            with client.messages.stream(**args) as s:
                for _ in s:
                    pass
                return s.get_final_message()
        return client.messages.create(**args)

    if env.scenario in ECHO_SCENARIOS:
        return call([{"role": "user", "content": "Hello sandbox"}], tools=False).content[0].text
    messages: list[dict[str, Any]] = [{"role": "user", "content": question(env)}]
    first = call(messages, tools=True)
    uses = [b for b in first.content if b.type == "tool_use"]
    assert len(uses) == 2, first.content
    if env.scenario == "unanswered-tool":
        return "tool requested; agent stopped"
    messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in first.content]})
    messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": b.id, "content": run_tool(b.name, b.input)} for b in uses]})
    final = call(messages, tools=True)
    return "".join(b.text for b in final.content if b.type == "text")


# ---------------------------------------------------------------------------


def run_sync(env: Env) -> str:
    if env.api == "anthropic":
        import anthropic

        with anthropic.Anthropic(api_key="sandbox-provider-key", base_url=env.base_url.removesuffix("/v1"), max_retries=env.retries) as client:
            return anthropic_flow(env, client)
    import openai

    with openai.OpenAI(api_key="sandbox-provider-key", base_url=env.base_url, max_retries=env.retries) as client:
        if env.history_in:
            return chat_continue(env, client)
        return chat_flow(env, client) if env.api == "chat" else responses_flow(env, client)


async def run_async(env: Env) -> str:
    """Async variant of the Chat/Anthropic JSON flows using AsyncOpenAI/AsyncAnthropic."""
    if env.api == "anthropic":
        import anthropic

        async with anthropic.AsyncAnthropic(api_key="sandbox-provider-key", base_url=env.base_url.removesuffix("/v1"), max_retries=env.retries) as client:
            messages: list[dict[str, Any]] = [{"role": "user", "content": question(env)}]
            first = await client.messages.create(model="mock-weather", max_tokens=256, system=SYSTEM, messages=messages, tools=[ANTH_TOOL])
            uses = [b for b in first.content if b.type == "tool_use"]
            messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in first.content]})
            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": b.id, "content": run_tool(b.name, b.input)} for b in uses]})
            final = await client.messages.create(model="mock-weather", max_tokens=256, system=SYSTEM, messages=messages, tools=[ANTH_TOOL])
            return "".join(b.text for b in final.content if b.type == "text")
    import openai

    async with openai.AsyncOpenAI(api_key="sandbox-provider-key", base_url=env.base_url, max_retries=env.retries) as client:
        if env.api == "responses":
            items: list[Any] = [{"role": "user", "content": question(env)}]
            first = await client.responses.create(model="mock-weather", instructions=SYSTEM, input=items, tools=[RESP_TOOL])
            calls = [o for o in first.output if o.type == "function_call"]
            items += [o.model_dump(exclude_none=True) for o in first.output]
            items += [{"type": "function_call_output", "call_id": c.call_id, "output": run_tool(c.name, c.arguments)} for c in calls]
            return (await client.responses.create(model="mock-weather", instructions=SYSTEM, input=items, tools=[RESP_TOOL])).output_text
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": question(env)}]
        first = (await client.chat.completions.create(model="mock-weather", messages=messages, tools=[CHAT_TOOL])).choices[0].message
        messages.append(first.model_dump(exclude_none=True))
        for tc in first.tool_calls or []:
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": run_tool(tc.function.name, tc.function.arguments)})
        return (await client.chat.completions.create(model="mock-weather", messages=messages, tools=[CHAT_TOOL])).choices[0].message.content


def main() -> int:
    env = Env()
    aelio.init(
        api_key="sandbox-aelio-key",
        endpoint=env.endpoint,
        service_name="sandbox-python",
        environment="sandbox",
        capture_content=env.capture,
        compatible_hosts=[env.authority],
        export_timeout_s=1.0 if env.expect_export_failure else 5.0,
        max_export_attempts=2 if env.expect_export_failure else 3,
    )
    result: dict[str, Any] = {"language": "python", "api": env.api, "scenario": env.scenario}
    exit_code = 0
    try:
        try:
            result["answer"] = asyncio.run(run_async(env)) if env.use_async else run_sync(env)
        except Exception as exc:  # expected for http-400 and similar scenarios
            result["host_exception"] = type(exc).__name__
        flushed = aelio.flush(timeout_s=10.0)
        result["flush"] = flushed.to_dict()
        result["stats"] = aelio.stats()
        if not env.expect_export_failure and not flushed.completed:
            exit_code = 1
    finally:
        result["shutdown"] = aelio.shutdown(timeout_s=5.0).to_dict()
        result["stats_after_shutdown"] = result.get("stats")
    print(json.dumps(result, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
