"""Capture, streaming, errors and case assignment through real provider clients on loopback."""

from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest

import aelio
import python_agent as agent
from aelio.canonical import explicit_case_id

APIS = ["chat", "responses", "anthropic"]
API_NAME = {"chat": "openai.chat_completions", "responses": "openai.responses", "anthropic": "anthropic.messages"}
PROVIDER = {"chat": "openai_compatible", "responses": "openai_compatible", "anthropic": "anthropic_compatible"}


def run_flow(sb, api: str, scenario: str = "weather-two-cities", stream: bool = False) -> str:
    env = sb.agent_env(api, scenario, stream)
    if api == "anthropic":
        with sb.anthropic() as client:
            return agent.anthropic_flow(env, client)
    with sb.openai() as client:
        return agent.chat_flow(env, client) if api == "chat" else agent.responses_flow(env, client)


def check_trace_is_case(spans):
    for s in spans:
        a = s["attributes"]
        assert s["trace_id"] == a["aelio.case.id"]
        assert s["parent_span_id"] == ""
        assert a["aelio.capture.layer"] == "wire"


@pytest.mark.ac("AC-CAP-01")
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("api", APIS)
def test_plain_echo_on_off(sb, api, stream):
    sb.scenario("echo")
    baseline = run_flow(sb, api, "echo", stream)
    assert sb.m.requests() and sb.c.summary()["unique_llm_spans"] == 0
    sb.scenario("echo")
    sb.init()
    out = run_flow(sb, api, "echo", stream)
    sb.flush()
    assert out == baseline == "Echo: Hello sandbox"
    s = sb.c.assert_clean()
    assert (s["unique_llm_spans"], s["unique_tool_spans"], s["unique_cases"]) == (1, 0, 1)
    (span,) = sb.c.llm()
    a = span["attributes"]
    assert a["aelio.llm.api"] == API_NAME[api] and a["aelio.llm.provider"] == PROVIDER[api]
    assert a["aelio.llm.request.model"] == "mock-weather" and a["aelio.llm.response.model"] == "mock-weather-resolved"
    assert a["aelio.llm.request.stream"] is stream
    assert a["aelio.case.source"] == "new" and a["aelio.usage.status"] == "reported"
    assert ("aelio.llm.ttft_ms" in a) is stream
    assert span["resource"]["service.name"] == "pytest-python" and span["resource"]["aelio.sdk.name"] == "aelio-python"
    check_trace_is_case([span])


@pytest.mark.ac("AC-CAP-02", "AC-TOL-01", "AC-EXP-01", "AC-STR-01", "AC-STR-05")
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("api", APIS)
def test_two_city_weather_loop(sb, api, stream):
    sb.scenario("stream-finish-then-usage" if stream and api == "chat" else "weather-two-cities", split_bytes=7 if stream else 0)
    sb.init()
    out = run_flow(sb, api, stream=stream)
    sb.flush()
    assert out == agent.FINAL
    s = sb.c.assert_clean()
    assert (s["unique_llm_spans"], s["unique_tool_spans"], s["unique_cases"], s["unique_tool_def_records"]) == (2, 2, 1, 1)
    assert s["unique_message_records"] == (5 if api == "anthropic" else 6)
    assert s["auth_valid"] and s["requests"].get("traces:200") and s["requests"].get("logs:200")
    first, second = sorted(sb.c.llm(), key=lambda x: x["start_ns"])
    tools = sb.c.tools()
    check_trace_is_case([first, second, *tools])
    assert second["attributes"]["aelio.case.source"] in ("prefix_chain", "response_chain")
    assert first["attributes"]["aelio.llm.finish_reason"] == "tool_calls" and first["attributes"]["aelio.llm.tool_calls.count"] == 2
    assert first["attributes"]["aelio.usage.status"] == "reported"
    assert {t["attributes"]["aelio.tool.call_id"] for t in tools} == {"call_chennai", "call_pune"}
    for t in tools:
        a = t["attributes"]
        assert a["aelio.tool.requested_by"] == first["span_id"] and a["aelio.tool.result.status"] == "observed"
        assert a["aelio.timing.source"] == "reconstructed"
        assert first["end_ns"] <= t["start_ns"] <= t["end_ns"] <= second["start_ns"]
        assert a["aelio.tool.result.message"] in second["attributes"]["aelio.llm.input.messages"]
        assert sb.c.message(a["aelio.tool.result.message"]) is not None
    final = sb.c.message(second["attributes"]["aelio.llm.output.messages"][0])
    assert final["parts"][-1]["text"] == agent.FINAL


@pytest.mark.ac("AC-CAP-01", "AC-CAP-02")
@pytest.mark.parametrize("api", APIS)
async def test_async_clients(sb, api):
    sb.init()
    env = sb.agent_env(api)
    import os

    os.environ.setdefault("MOCK_BASE_URL", sb.mock.base_url)
    env.base_url, env.retries = sb.mock.base_url, 0
    out = await agent.run_async(env)
    await aelio.aflush(10.0)
    assert out == agent.FINAL
    s = sb.c.assert_clean()
    assert (s["unique_llm_spans"], s["unique_tool_spans"], s["unique_cases"]) == (2, 2, 1)


@pytest.mark.ac("AC-CAP-03")
def test_raw_http_to_compatible_host(sb):
    sb.scenario("echo")
    sb.init()
    body = {"model": "mock-weather", "messages": [{"role": "user", "content": "Hello sandbox"}]}
    with httpx.Client() as h:
        r = h.post(sb.mock.base_url + "/chat/completions", json=body, headers={"Authorization": "Bearer sandbox-provider-key"})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Echo: Hello sandbox"
    sb.flush()
    (span,) = sb.c.llm()
    assert span["attributes"]["aelio.llm.provider"] == "openai_compatible"
    assert span["attributes"]["server.address"] == "127.0.0.1"
    msg = sb.c.message(span["attributes"]["aelio.llm.input.messages"][0])
    assert msg == {"parts": [{"text": "Hello sandbox", "type": "text"}], "role": "user"}


@pytest.mark.ac("AC-CAP-04")
def test_excluded_routes_and_no_recursion(sb):
    sb.init()
    with sb.openai() as client:
        assert [m.id for m in client.models.list()] == ["mock-weather"]
        assert client.embeddings.create(model="mock-embed", input="x").data[0].embedding == [0.0, 0.1]
    with httpx.Client() as h:
        h.post(sb.collector.url + "/debug/reset", json={})
        r = h.post(f"http://localhost:{sb.mock.authority.split(':')[1]}/v1/messages", json={"model": "m", "max_tokens": 1, "messages": []}, headers={"x-api-key": "sandbox-provider-key"})
        assert r.status_code == 200
    sb.flush()
    s = sb.c.summary()
    assert s["unique_llm_spans"] == 0
    assert aelio.stats()["captured"] == 0


@pytest.mark.ac("AC-CAP-05")
def test_gzip_and_raw_response_helpers(sb):
    sb.scenario("gzip")
    sb.init()
    with sb.openai() as client:
        raw = client.chat.completions.with_raw_response.create(model="mock-weather", messages=[{"role": "user", "content": agent.QUESTION}], tools=[agent.CHAT_TOOL])
        assert raw.headers.get("content-encoding") == "gzip"
        parsed = raw.parse()
        assert [t.id for t in parsed.choices[0].message.tool_calls] == ["call_chennai", "call_pune"]
        with client.chat.completions.with_streaming_response.create(model="mock-weather", messages=[{"role": "user", "content": "Hello"}]) as resp:
            data = json.loads(b"".join(resp.iter_bytes()))
            assert data["choices"][0]["message"]["content"]
    sb.flush()
    llm = sb.c.llm()
    assert len(llm) == 2
    out = sb.c.message(sorted(llm, key=lambda s: s["start_ns"])[0]["attributes"]["aelio.llm.output.messages"][0])
    assert [p["id"] for p in out["parts"] if p["type"] == "tool_call"] == ["call_chennai", "call_pune"]
    sb.c.assert_clean()


@pytest.mark.ac("AC-STR-02")
def test_stream_without_usage(sb):
    sb.scenario("stream-no-usage")
    sb.init()
    with sb.openai() as client:
        with client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "Hello"}], stream=True) as s:
            text = "".join(c.choices[0].delta.content or "" for c in s if c.choices)
    assert text.startswith("Echo")
    sb.flush()
    (span,) = sb.c.llm()
    a = span["attributes"]
    assert a["aelio.usage.status"] == "absent" and a["aelio.capture.partial"] is False
    assert not [k for k in a if k.startswith("aelio.usage.") and k != "aelio.usage.status"]


@pytest.mark.ac("AC-STR-03")
def test_stream_cutoff_and_consumer_cancel(sb):
    sb.scenario("stream-cutoff")
    sb.init()
    with sb.openai() as client:
        with _maybe_raises() as caught:
            with client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "Hello"}], stream=True) as s:
                for _ in s:
                    pass
    sb.flush()
    (span,) = sb.c.llm()
    a = span["attributes"]
    assert a["aelio.capture.partial"] is True and a["aelio.capture.reason"] in ("missing_terminal", "transport")
    assert a["aelio.usage.status"] == "absent"
    sb.c.reset()
    sb.scenario("slow")
    with sb.openai() as client:
        with client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "Hello there"}], stream=True) as s:
            next(iter(s))
    sb.flush()
    (span,) = sb.c.llm()
    assert span["attributes"]["aelio.capture.partial"] is True and span["attributes"]["aelio.capture.reason"] == "cancelled"
    assert caught.exc is None or isinstance(caught.exc, Exception)


class _maybe_raises:
    def __enter__(self):
        self.exc = None
        return self

    def __exit__(self, et, ev, tb):
        self.exc = ev
        return ev is not None and isinstance(ev, Exception)


@pytest.mark.ac("AC-STR-09")
def test_stream_error_after_200(sb):
    sb.scenario("stream-error")
    sb.init()
    with sb.anthropic() as client:
        with pytest.raises(Exception) as ei:
            with client.messages.stream(model="mock-weather", max_tokens=10, messages=[{"role": "user", "content": "Hello"}]) as s:
                for _ in s:
                    pass
    sb.flush()
    (span,) = sb.c.llm()
    assert span["status"] == "ERROR" and span["attributes"]["error.type"]
    assert ei.value is not None


@pytest.mark.ac("AC-ERR-01")
@pytest.mark.parametrize("api", APIS)
def test_provider_400(sb, api):
    sb.scenario("http-400")
    with pytest.raises(Exception) as baseline:
        run_flow(sb, api, "http-400")
    sb.init()
    with pytest.raises(type(baseline.value)):
        run_flow(sb, api, "http-400")
    sb.flush()
    (span,) = sb.c.llm()
    a = span["attributes"]
    assert span["status"] == "ERROR" and a["http.response.status_code"] == 400 and a["error.type"]
    assert "aelio.llm.output.messages" not in a and a["aelio.usage.status"] == "absent"
    sb.c.assert_clean()


@pytest.mark.ac("AC-ERR-02", "AC-CAS-05")
@pytest.mark.parametrize("api", APIS)
def test_429_retry_joins_case(sb, api):
    sb.scenario("retry-429")
    sb.init()
    env = sb.agent_env(api, "retry-429")
    if api == "anthropic":
        with sb.anthropic(max_retries=1) as client:
            out = agent.anthropic_flow(env, client)
    else:
        with sb.openai(max_retries=1) as client:
            out = agent.chat_flow(env, client) if api == "chat" else agent.responses_flow(env, client)
    assert out == "Echo: Hello sandbox"
    assert [r["status"] for r in sb.m.requests()] == [429, 200]
    sb.flush()
    a0, a1 = [s["attributes"] for s in sorted(sb.c.llm(), key=lambda s: s["start_ns"])]
    assert a0["http.response.status_code"] == 429 and a0["aelio.llm.retry.attempt"] == 0
    assert a1["aelio.llm.retry.attempt"] == 1 and a1["aelio.case.source"] == "retry" and a1["aelio.case.id"] == a0["aelio.case.id"]


@pytest.mark.ac("AC-ERR-03")
def test_connection_refused_and_timeout(sb):
    import socket

    import openai

    sb.init()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    sb2 = aelio.shutdown(2.0)
    assert sb2.completed
    sb.init(compatible_hosts=[f"127.0.0.1:{port}", sb.mock.authority])
    with openai.OpenAI(api_key="sandbox-provider-key", base_url=f"http://127.0.0.1:{port}/v1", max_retries=0) as client:
        with pytest.raises(openai.APIConnectionError):
            client.chat.completions.create(model="m", messages=[{"role": "user", "content": "x"}])
    sb.scenario("slow", delay_headers_ms=500)
    with sb.openai(timeout=0.1) as client:
        with pytest.raises(openai.APITimeoutError):
            client.chat.completions.create(model="m", messages=[{"role": "user", "content": "y"}])
    sb.flush()
    spans = sb.c.llm()
    assert len(spans) == 2
    for sp in spans:
        assert "http.response.status_code" not in sp["attributes"] and sp["status"] == "ERROR"
        assert sp["attributes"]["error.type"] in ("ConnectError", "ReadTimeout", "TimeoutException", "ConnectTimeout")


@pytest.mark.ac("AC-CAS-01")
def test_explicit_scopes_and_stable_trace(sb):
    sb.scenario("echo")
    sb.init()
    with sb.openai() as client:
        with aelio.case("ticket-42"), aelio.session("conv-1"), aelio.prompt("greeter", "v3"):
            client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "A"}])
        client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "B"}])
    sb.flush()
    a, b = [s["attributes"] for s in sorted(sb.c.llm(), key=lambda s: s["start_ns"])]
    assert a["aelio.case.id"] == explicit_case_id("ticket-42", "sandbox", "pytest-python")
    assert (a["aelio.case.source"], a["aelio.case.key"], a["aelio.session.id"], a["aelio.prompt.id"], a["aelio.prompt.version"]) == ("explicit", "ticket-42", "conv-1", "greeter", "v3")
    assert b["aelio.case.source"] == "new" and "aelio.case.key" not in b and "aelio.session.id" not in b


@pytest.mark.ac("AC-CAS-02")
def test_prefix_chain_with_changed_system_date(sb):
    sb.scenario("echo")
    sb.init()
    with sb.openai() as client:
        msgs = [{"role": "system", "content": "Today is 2026-01-01"}, {"role": "user", "content": "hi"}]
        r = client.chat.completions.create(model="mock-weather", messages=msgs)
        msgs = [{"role": "system", "content": "Today is 2026-01-02"}, {"role": "user", "content": "hi"}, {"role": "assistant", "content": r.choices[0].message.content}, {"role": "user", "content": "more"}]
        client.chat.completions.create(model="mock-weather", messages=msgs)
    sb.flush()
    a, b = [s["attributes"] for s in sorted(sb.c.llm(), key=lambda s: s["start_ns"])]
    assert b["aelio.case.id"] == a["aelio.case.id"] and b["aelio.case.source"] == "prefix_chain"
    assert b["aelio.case.chain.parent"] == a["aelio.case.chain.self"]


@pytest.mark.ac("AC-CAS-03")
def test_previous_response_id_known_unknown(sb):
    sb.scenario("echo")
    sb.init()
    with sb.openai() as client:
        r1 = client.responses.create(model="mock-weather", input="hello")
        client.responses.create(model="mock-weather", input="again", previous_response_id=r1.id)
        client.responses.create(model="mock-weather", input="x", previous_response_id="resp_unknown_1")
    sb.flush()
    a, b, c = [s["attributes"] for s in sorted(sb.c.llm(), key=lambda s: s["start_ns"])]
    assert b["aelio.case.source"] == "response_chain" and b["aelio.case.id"] == a["aelio.case.id"]
    assert c["aelio.case.source"] == "unmatched_continuation" and c["aelio.case.confidence"] == 0.6
    assert c["aelio.llm.request.previous_response_id"] == "resp_unknown_1"


@pytest.mark.ac("AC-CAS-04")
def test_identical_first_turns_then_ambiguous(sb):
    sb.scenario("echo")
    sb.init()
    first = [{"role": "user", "content": "same"}]
    with sb.openai() as client:
        r1 = client.chat.completions.create(model="mock-weather", messages=first)
        client.chat.completions.create(model="mock-weather", messages=first)
        client.chat.completions.create(model="mock-weather", messages=first + [{"role": "assistant", "content": r1.choices[0].message.content}, {"role": "user", "content": "next"}])
    sb.flush()
    a, b, c = [s["attributes"] for s in sorted(sb.c.llm(), key=lambda s: s["start_ns"])]
    assert a["aelio.case.id"] != b["aelio.case.id"]
    assert c["aelio.case.source"] == "ambiguous" and c["aelio.case.confidence"] == 0.0
    assert c["aelio.case.id"] not in (a["aelio.case.id"], b["aelio.case.id"])


@pytest.mark.ac("AC-CAS-06")
def test_six_concurrent_agents(sb):
    sb.init()
    errors: list[BaseException] = []

    def one(i: int) -> None:
        try:
            with sb.openai() as client:
                env = sb.agent_env("chat")
                msgs = [{"role": "system", "content": agent.SYSTEM}, {"role": "user", "content": f"{agent.QUESTION} (agent {i})"}]
                first = client.chat.completions.create(model="mock-weather", messages=msgs, tools=[agent.CHAT_TOOL]).choices[0].message
                msgs.append(first.model_dump(exclude_none=True))
                for tc in first.tool_calls:
                    msgs.append({"role": "tool", "tool_call_id": tc.id, "content": agent.run_tool(tc.function.name, tc.function.arguments)})
                assert client.chat.completions.create(model="mock-weather", messages=msgs, tools=[agent.CHAT_TOOL]).choices[0].message.content == agent.FINAL
                del env
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    sb.flush()
    s = sb.c.assert_clean()
    assert (s["unique_cases"], s["unique_llm_spans"], s["unique_tool_spans"]) == (6, 12, 12)
    by_id = {x["span_id"]: x for x in sb.c.llm()}
    for t in sb.c.tools():
        assert by_id[t["attributes"]["aelio.tool.requested_by"]]["trace_id"] == t["trace_id"]


@pytest.mark.ac("AC-CAS-07")
def test_trimmed_edited_history_not_merged(sb):
    sb.scenario("echo")
    sb.init()
    with sb.openai() as client:
        base = [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"}]
        r = client.chat.completions.create(model="mock-weather", messages=base).choices[0].message.content
        client.chat.completions.create(model="mock-weather", messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "q1 EDITED"}, {"role": "assistant", "content": r}, {"role": "user", "content": "q2"}])
        client.chat.completions.create(model="mock-weather", messages=[{"role": "system", "content": "S"}, {"role": "assistant", "content": r}, {"role": "user", "content": "q1"}, {"role": "user", "content": "q2"}])
        client.chat.completions.create(model="mock-weather", messages=[{"role": "system", "content": "S"}, {"role": "assistant", "content": r}, {"role": "user", "content": "trimmed"}])
        r4 = client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "mail a@example.com"}]).choices[0].message.content
        client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "mail b@example.com"}, {"role": "assistant", "content": r4.replace("a@", "b@")}, {"role": "user", "content": "x"}])
        client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "mail a@example.com"}, {"role": "assistant", "content": r4}, {"role": "user", "content": "y"}])
    sb.flush()
    spans = [s["attributes"] for s in sorted(sb.c.llm(), key=lambda s: s["start_ns"])]
    first = spans[0]["aelio.case.id"]
    for a in spans[1:4]:
        assert a["aelio.case.source"] == "unmatched_continuation" and a["aelio.case.id"] != first
    collapsed, genuine = spans[5], spans[6]
    assert collapsed["aelio.case.chain.parent"] == genuine["aelio.case.chain.parent"]
    assert collapsed["aelio.case.source"] == "unmatched_continuation" and collapsed["aelio.case.id"] != spans[4]["aelio.case.id"]
    assert genuine["aelio.case.source"] == "prefix_chain" and genuine["aelio.case.id"] == spans[4]["aelio.case.id"]


@pytest.mark.ac("AC-TOL-03")
def test_unanswered_tool_shutdown_and_ttl(sb):
    sb.scenario("unanswered-tool")
    clock = [1000.0]
    sb.init(clock=lambda: clock[0], pending_tool_ttl_s=60)
    assert run_flow(sb, "chat", "unanswered-tool") == "tool requested; agent stopped"
    sb.flush()
    assert sb.c.tools() == []
    clock[0] += 61
    sb.flush()
    tools = sb.c.tools()
    assert len(tools) == 2
    for t in tools:
        a = t["attributes"]
        assert a["aelio.tool.result.status"] == "not_observed" and a["aelio.tool.result.reason"] == "ttl_expired"
        assert "aelio.tool.result.message" not in a and t["status"] == "UNSET"
    sb.flush()
    assert len(sb.c.tools()) == 2
    sb.c.reset()
    aelio.shutdown(5.0)
    sb.init()
    run_flow(sb, "anthropic", "unanswered-tool")
    res = aelio.shutdown(5.0)
    assert res.completed
    assert sorted(t["attributes"]["aelio.tool.result.reason"] for t in sb.c.tools()) == ["shutdown", "shutdown"]


@pytest.mark.ac("AC-TOL-04")
def test_anthropic_is_error_result(sb):
    sb.init()
    with sb.anthropic() as client:
        msgs = [{"role": "user", "content": agent.QUESTION}]
        first = client.messages.create(model="mock-weather", max_tokens=64, messages=msgs, tools=[agent.ANTH_TOOL])
        uses = [b for b in first.content if b.type == "tool_use"]
        msgs.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in first.content]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": uses[0].id, "content": "lookup failed", "is_error": True}, {"type": "tool_result", "tool_use_id": uses[1].id, "content": agent.run_tool(uses[1].name, uses[1].input)}]})
        client.messages.create(model="mock-weather", max_tokens=64, messages=msgs, tools=[agent.ANTH_TOOL])
    sb.flush()
    tools = {t["attributes"]["aelio.tool.call_id"]: t for t in sb.c.tools()}
    bad = tools["call_chennai"]
    assert bad["status"] == "ERROR" and bad["attributes"]["aelio.tool.result.is_error"] is True
    assert bad["attributes"]["error.type"] == "tool_result_error" and bad["attributes"]["aelio.tool.result.message"]
    assert tools["call_pune"]["status"] == "UNSET" and "aelio.tool.result.is_error" not in tools["call_pune"]["attributes"]
    sb.c.assert_clean()


@pytest.mark.ac("AC-EXP-06")
def test_five_turn_echo_transcript(sb):
    sb.scenario("echo")
    sb.init()
    msgs = [{"role": "system", "content": "five-turn system"}]
    with sb.openai() as client:
        for i in range(5):
            msgs.append({"role": "user", "content": f"turn {i} question"})
            reply = client.chat.completions.create(model="mock-weather", messages=msgs).choices[0].message.content
            msgs.append({"role": "assistant", "content": reply})
    sb.flush()
    s = sb.c.assert_clean()
    assert (s["unique_llm_spans"], s["unique_message_records"], s["unique_tool_spans"], s["unique_tool_def_records"], s["unique_cases"]) == (5, 11, 0, 0, 1)


def test_threads_and_asyncio_do_not_double_capture(sb):
    sb.scenario("echo")
    sb.init()

    async def main():
        async with sb.aopenai() as c:
            await asyncio.gather(*(c.chat.completions.create(model="m", messages=[{"role": "user", "content": f"q{i}"}]) for i in range(8)))

    asyncio.run(main())
    sb.flush()
    assert sb.c.summary()["unique_llm_spans"] == 8 == len(sb.m.requests())
