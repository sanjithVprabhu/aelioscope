"""`requests` adapter (M6): consumption paths, compression, streaming close, exclusions."""

from __future__ import annotations

import json

import pytest
import requests

import aelio
import python_agent as agent

HDR = {"Authorization": "Bearer sandbox-provider-key"}


def session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    return s


@pytest.fixture
def rq(sb):
    sb.init()
    assert aelio.instrument_requests() is True
    assert aelio.instrument_requests() is True
    return sb


@pytest.mark.ac("AC-PYT-01")
def test_json_and_gzip_content(rq):
    rq.scenario("gzip")
    body = {"model": "mock-weather", "messages": [{"role": "user", "content": agent.QUESTION}], "tools": [agent.CHAT_TOOL]}
    with session() as s:
        r = s.post(rq.mock.base_url + "/chat/completions", json=body, headers=HDR)
        assert r.headers["content-encoding"] == "gzip"
        assert [t["id"] for t in r.json()["choices"][0]["message"]["tool_calls"]] == ["call_chennai", "call_pune"]
    rq.flush()
    (span,) = rq.c.llm()
    out = rq.c.message(span["attributes"]["aelio.llm.output.messages"][0])
    assert [p["id"] for p in out["parts"] if p["type"] == "tool_call"] == ["call_chennai", "call_pune"]
    rq.c.assert_clean()


@pytest.mark.ac("AC-PYT-01")
def test_two_city_loop_over_requests(rq):
    msgs = [{"role": "system", "content": agent.SYSTEM}, {"role": "user", "content": agent.QUESTION}]
    url = rq.mock.base_url + "/chat/completions"
    with session() as s:
        first = s.post(url, json={"model": "mock-weather", "messages": msgs, "tools": [agent.CHAT_TOOL]}, headers=HDR).json()["choices"][0]["message"]
        msgs.append(first)
        for tc in first["tool_calls"]:
            msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": agent.run_tool(tc["function"]["name"], tc["function"]["arguments"])})
        final = s.post(url, json={"model": "mock-weather", "messages": msgs, "tools": [agent.CHAT_TOOL]}, headers=HDR).json()
    assert final["choices"][0]["message"]["content"] == agent.FINAL
    rq.flush()
    s = rq.c.assert_clean()
    assert (s["unique_llm_spans"], s["unique_tool_spans"], s["unique_cases"]) == (2, 2, 1)


@pytest.mark.ac("AC-PYT-01")
def test_streaming_iter_content_and_lines(rq):
    rq.scenario("stream-tools", split_bytes=5)
    body = {"model": "mock-weather", "messages": [{"role": "user", "content": agent.QUESTION}], "tools": [agent.CHAT_TOOL], "stream": True, "stream_options": {"include_usage": True}}
    with session() as s:
        with s.post(rq.mock.base_url + "/chat/completions", json=body, headers=HDR, stream=True) as r:
            lines = [ln for ln in r.iter_lines() if ln]
    assert lines[-1] == b"data: [DONE]"
    rq.flush()
    (span,) = rq.c.llm()
    a = span["attributes"]
    assert a["aelio.capture.partial"] is False and a["aelio.llm.tool_calls.count"] == 2 and "aelio.llm.ttft_ms" in a


@pytest.mark.ac("AC-PYT-01")
def test_streaming_close_early_is_cancelled(rq):
    rq.scenario("slow")
    body = {"model": "mock-weather", "messages": [{"role": "user", "content": "Hello there friend"}], "stream": True}
    with session() as s:
        r = s.post(rq.mock.base_url + "/chat/completions", json=body, headers=HDR, stream=True)
        next(r.iter_content(16))
        r.close()
    rq.flush()
    (span,) = rq.c.llm()
    assert span["attributes"]["aelio.capture.partial"] is True and span["attributes"]["aelio.capture.reason"] == "cancelled"


def test_requests_exclusions_and_uninstall(rq):
    with session() as s:
        assert s.get(rq.mock.base_url + "/models", headers=HDR).json()["data"][0]["id"] == "mock-weather"
        s.post(rq.collector.url + "/debug/reset", json={})
    rq.flush()
    assert rq.c.summary()["unique_llm_spans"] == 0
    aelio.shutdown(5.0)
    assert not hasattr(requests.Session.send, "__aelio_wrapped__")
    with session() as s:
        s.post(rq.mock.base_url + "/chat/completions", data=json.dumps({"model": "m", "messages": []}), headers=HDR)
    assert rq.c.summary()["unique_llm_spans"] == 0
