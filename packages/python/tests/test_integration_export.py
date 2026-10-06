"""Export faults, privacy, host isolation, configuration and lifecycle on loopback."""

from __future__ import annotations

import json
import os
import socket
import threading
import time

import httpx
import pytest

import aelio
import python_agent as agent
from aelio import runtime as rt_mod
from aelio.config import ConfigError

SECRETS = ["alice@example.com", "+14155552671", "4111 1111 1111 1111", "sk-proj-abcdefghijklmnopqrstuvwx", "hunter2"]


def weather(sb, api="chat", scenario="weather-two-cities", stream=False):
    env = sb.agent_env(api, scenario, stream)
    if api == "anthropic":
        with sb.anthropic() as c:
            return agent.anthropic_flow(env, c)
    with sb.openai() as c:
        return agent.chat_flow(env, c) if api == "chat" else agent.responses_flow(env, c)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Recording:
    """Injected OTLP exporter that keeps raw protobuf bytes for privacy scans."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    def export(self, body: bytes) -> tuple[int, bytes]:
        self.bodies.append(body)
        return 200, b""


# -- export ----------------------------------------------------------------------


@pytest.mark.ac("AC-EXP-02")
def test_logs_503_once_then_recover(sb):
    sb.c.faults({"route": "logs", "kind": "status", "status": 503, "count": 1})
    sb.init()
    assert weather(sb) == agent.FINAL
    sb.flush()
    s = sb.c.assert_clean()
    assert s["requests"]["logs:503"] == 1 and s["fault_hits"] == 1
    assert (s["unique_llm_spans"], s["unique_tool_spans"]) == (2, 2)
    assert aelio.stats()["export_retries"] >= 1


@pytest.mark.ac("AC-EXP-03")
def test_disconnect_after_accept_dedups(sb):
    sb.c.faults({"route": "*", "kind": "disconnect_after_accept", "count": 2})
    sb.init()
    assert weather(sb) == agent.FINAL
    sb.flush()
    s = sb.c.assert_clean()
    assert s["duplicate_span_deliveries"] + s["duplicate_content_deliveries"] > 0
    assert not s["hash_conflicts"] and not s["span_conflicts"]
    assert (s["unique_llm_spans"], s["unique_tool_spans"], s["unique_cases"]) == (2, 2, 1)
    tokens = [x["attributes"].get("aelio.usage.output_tokens") for x in sb.c.llm()]
    assert len(tokens) == 2


@pytest.mark.ac("AC-EXP-04")
def test_collector_unavailable_bounded(sb):
    sb.init(endpoint=f"http://127.0.0.1:{free_port()}", export_timeout_s=0.3, max_export_attempts=2)
    assert weather(sb) == agent.FINAL
    t0 = time.monotonic()
    res = aelio.flush(timeout_s=3.0)
    assert time.monotonic() - t0 < 4.0
    assert res.completed is False and res.failed_exports > 0
    st = aelio.stats()
    assert st["export_failures"] > 0 and st["exported_spans"] == 0 and st["exported_contents"] == 0
    t0 = time.monotonic()
    aelio.shutdown(timeout_s=2.0)
    assert time.monotonic() - t0 < 3.0


@pytest.mark.ac("AC-EXP-05")
def test_partial_success_not_retried(sb):
    sb.c.faults({"route": "traces", "kind": "partial_success", "count": 1})
    sb.init()
    sb.scenario("echo")
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    res = aelio.flush(5.0)
    assert res.completed is False and res.failed_exports >= 1
    s = sb.c.summary()
    assert s["requests"].get("traces:200-partial") == 1 and "traces:200" not in s["requests"]
    st = aelio.stats()
    assert st["rejected_records"] >= 1 and st["export_failures"] >= 1


@pytest.mark.ac("AC-EXP-05")
def test_auth_failure_no_tight_loop(sb):
    sb.init(api_key="wrong-key-for-sandbox")
    sb.scenario("echo")
    with sb.openai() as c:
        for i in range(3):
            c.chat.completions.create(model="m", messages=[{"role": "user", "content": f"hi {i}"}])
            aelio.flush(2.0)
    s = sb.c.summary()
    assert s["auth_failures"] <= 2 and s["unique_llm_spans"] == 0
    assert aelio.stats()["export_failures"] >= 3


@pytest.mark.ac("AC-EXP-05")
def test_malformed_ack_leaves_content_unacknowledged(sb):
    sb.c.faults({"route": "logs", "kind": "malformed_ack", "count": 1})
    sb.init()
    sb.scenario("echo")
    msgs = [{"role": "system", "content": "shared system"}, {"role": "user", "content": "first"}]
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=msgs)
        assert aelio.flush(5.0).completed is False
        c.chat.completions.create(model="m", messages=[msgs[0], {"role": "user", "content": "second"}])
    sb.flush()
    s = sb.c.assert_clean()
    assert s["requests"]["logs:200-malformed"] == 1
    assert s["duplicate_content_deliveries"] >= 1


# -- privacy ---------------------------------------------------------------------


@pytest.mark.ac("AC-PRI-01")
@pytest.mark.parametrize("api", ["chat", "responses", "anthropic"])
def test_pii_absent_from_raw_export_bytes(sb, api):
    sb.scenario("pii")
    spans, logs = Recording(), Recording()
    sb.init(span_exporter=spans, log_exporter=logs)
    out = weather(sb, api, "pii")
    assert "alice@example.com" in out
    assert aelio.flush(5.0).completed
    raw = b"".join(spans.bodies + logs.bodies)
    assert raw and b"[EMAIL]" in raw and b"[CARD]" in raw and b"[PHONE]" in raw and b"[SECRET]" in raw
    for secret in SECRETS:
        assert secret.encode() not in raw, secret
    assert not any(s in json.dumps(aelio.stats()) for s in SECRETS)


@pytest.mark.ac("AC-PRI-01")
def test_pii_hashes_match_redacted_content_and_negatives_kept(sb):
    negatives = json.loads((agent_root() / "contracts/fixtures/redaction/default-v1.json").read_text())["negative_examples"]
    sb.scenario("echo")
    sb.init()
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=[{"role": "user", "content": "token sk-proj-abcdefghijklmnopqrstuvwx " + " | ".join(negatives)}])
    sb.flush()
    sb.c.assert_clean()
    bodies = " ".join(x["body"] for x in sb.c.contents())
    assert "sk-proj-abcdefghijklmnopqrstuvwx" not in bodies
    for n in negatives:
        assert json.dumps(n, ensure_ascii=False)[1:-1] in bodies, n


def agent_root():
    from pathlib import Path

    return Path(__file__).resolve().parents[3]


@pytest.mark.ac("AC-PRI-02", "AC-ISO-02")
def test_custom_redactor_throws(sb):
    def boom(text: str) -> str:
        raise RuntimeError(f"cannot redact {text}")

    sb.scenario("echo")
    sb.init(redact=boom, redaction_policy="custom-throwing-v1")
    with sb.openai() as c:
        r = c.chat.completions.create(model="m", messages=[{"role": "user", "content": "private words"}])
    assert r.choices[0].message.content == "Echo: private words"
    sb.flush()
    bodies = " ".join(x["body"] for x in sb.c.contents())
    assert "private words" not in bodies and "[REDACTION_FAILED]" in bodies
    st = aelio.stats()
    assert st["redaction_errors"] >= 2 and "private words" not in json.dumps(st)
    assert sb.c.llm()[0]["resource"]["aelio.redaction.policy"] == "custom-throwing-v1"


@pytest.mark.ac("AC-PRI-03")
def test_hashes_only_mode(sb):
    logs = Recording()
    sb.init(capture_content=False)
    assert weather(sb) == agent.FINAL
    sb.flush()
    s = sb.c.summary()
    assert s["requests"].get("logs:200") is None and sb.c.contents() == []
    assert s["intentionally_suppressed"] and not s["missing_content"] and not s["link_errors"]
    assert (s["unique_llm_spans"], s["unique_tool_spans"]) == (2, 2)
    llm = sb.c.llm()
    assert all(x["resource"]["aelio.content.capture"] is False for x in llm)
    assert all(x["attributes"]["aelio.llm.input.messages"] for x in llm)
    assert aelio.stats()["exported_contents"] == 0
    del logs


@pytest.mark.ac("AC-PRI-04")
def test_policy_change_reinit_no_memo_reuse(sb):
    sb.scenario("echo")
    msg = [{"role": "user", "content": "contact bob@example.com"}]
    sb.init()
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=msg)
    sb.flush()
    redacted = {x["body"] for x in sb.c.contents()}
    aelio.shutdown(5.0)
    sb.c.reset()
    sb.init(redact=lambda t: t.replace("bob", "[NAME]"), redaction_policy="names-only-v1")
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=msg)
    sb.flush()
    second = {x["body"] for x in sb.c.contents()}
    assert any("[EMAIL]" in b for b in redacted) and any("[NAME]@example.com" in b for b in second)
    assert redacted.isdisjoint(second)
    with pytest.raises(aelio.ScopeError):
        with aelio.case("bob@example.com"):
            pass


# -- isolation -------------------------------------------------------------------


@pytest.mark.ac("AC-ISO-01")
def test_customer_otel_provider_unaffected(sb):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(mem))
    trace.set_tracer_provider(provider)
    before = trace.get_tracer_provider()
    sb.scenario("echo")
    sb.init()
    tracer = trace.get_tracer("customer")
    with tracer.start_as_current_span("customer-request") as cs:
        with sb.openai() as c:
            c.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
        customer_trace = format(cs.get_span_context().trace_id, "032x")
    sb.flush()
    assert trace.get_tracer_provider() is before
    assert [s.name for s in mem.get_finished_spans()] == ["customer-request"]
    (span,) = sb.c.llm()
    assert span["parent_span_id"] == "" and span["trace_id"] != customer_trace
    assert span["trace_id"] == span["attributes"]["aelio.case.id"]
    assert sb.m.requests()[-1]["trace_headers"] == []


@pytest.mark.ac("AC-ISO-02")
def test_instrumentation_failures_do_not_reach_host(sb, monkeypatch):
    sb.scenario("echo")
    sb.init()
    rt = rt_mod.get_runtime()

    def broken(job):
        raise ValueError("parser exploded with SECRET-PAYLOAD")

    monkeypatch.setattr(rt.recorder, "record", broken)
    monkeypatch.setattr("aelio.wire.attach", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("attach broke")))
    with sb.openai() as c:
        r = c.chat.completions.create(model="m", messages=[{"role": "user", "content": "still works"}])
        with c.chat.completions.create(model="m", messages=[{"role": "user", "content": "stream"}], stream=True) as s:
            text = "".join(ch.choices[0].delta.content or "" for ch in s if ch.choices)
    assert r.choices[0].message.content == "Echo: still works" and text == "Echo: stream"
    res = aelio.flush(5.0)
    st = aelio.stats()
    assert st["internal_errors"] >= 2 and "SECRET-PAYLOAD" not in json.dumps(st)
    assert not res.completed and res.failed_exports > 0


# -- configuration -----------------------------------------------------------------


@pytest.mark.ac("AC-CFG-01")
def test_config_errors_before_patching(sb, monkeypatch):
    monkeypatch.delenv("AELIO_ENDPOINT", raising=False)
    original = httpx.Client.send
    with pytest.raises(ConfigError, match="endpoint"):
        aelio.init(api_key="sandbox-aelio-key")
    with pytest.raises(ConfigError) as ei:
        aelio.init(api_key="sandbox-aelio-key", endpoint="https://ingest.example.com")
    assert "sandbox-aelio-key" not in str(ei.value)
    with pytest.raises(ConfigError):
        aelio.init(api_key="k", endpoint="http://ingest.example.com")
    with pytest.raises(ConfigError):
        aelio.init(api_key="k", endpoint="http://127.0.0.1:1/v1/traces")
    with pytest.raises(ConfigError):
        aelio.init(api_key="k", endpoint="http://127.0.0.1:1", queue_size=0)
    assert httpx.Client.send is original and rt_mod.get_runtime() is None
    monkeypatch.setenv("AELIO_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("AELIO_SERVICE_NAME", "from-env")
    rt = sb.init(service_name="explicit")
    assert rt.cfg.endpoint == sb.collector.url and rt.cfg.service_name == "explicit"


# -- lifecycle -----------------------------------------------------------------------


@pytest.mark.ac("AC-LIF-01")
def test_init_twice_conflict_shutdown_twice_reinit(sb):
    sb.scenario("echo")
    a = sb.init()
    assert sb.init() is a
    with pytest.raises(ConfigError):
        sb.init(service_name="other")
    wrapped = httpx.Client.send
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=[{"role": "user", "content": "x"}])
    r1 = aelio.shutdown(5.0)
    r2 = aelio.shutdown(5.0)
    assert r1.completed and r1 == r2
    assert httpx.Client.send is not wrapped and not hasattr(httpx.Client.send, "__aelio_wrapped__")
    assert sb.c.summary()["unique_llm_spans"] == 1
    b = sb.init(service_name="pytest-python-2")
    assert b is not a and b.instance_id != a.instance_id
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=[{"role": "user", "content": "y"}])
    sb.flush()
    assert sb.c.summary()["unique_llm_spans"] == 2
    assert threading.active_count() < 50


@pytest.mark.ac("AC-LIF-02")
def test_concurrent_flush_and_bounded_shutdown(sb):
    sb.scenario("slow", delay_headers_ms=20)
    sb.init()
    stop = threading.Event()
    count = [0]

    def caller():
        with sb.openai() as c:
            while not stop.is_set():
                c.chat.completions.create(model="m", messages=[{"role": "user", "content": f"q{count[0]}"}])
                count[0] += 1

    ts = [threading.Thread(target=caller) for _ in range(3)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    res = aelio.flush(timeout_s=2.0)
    assert time.monotonic() - t0 < 2.5
    assert res.completed or res.timed_out
    t0 = time.monotonic()
    res2 = aelio.shutdown(timeout_s=1.0)
    assert time.monotonic() - t0 < 2.0
    stop.set()
    for t in ts:
        t.join()
    assert isinstance(res2.pending_jobs, int) and isinstance(res2.pending_exports, int)
    assert count[0] > 0 and sb.c.summary()["unique_llm_spans"] >= 1


@pytest.mark.ac("AC-LIF-03")
@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork only")
def test_fork_child_fresh_state(sb):
    sb.scenario("echo")
    sb.init()
    with sb.openai() as c:
        c.chat.completions.create(model="m", messages=[{"role": "user", "content": "parent"}])
    parent_instance = rt_mod.get_runtime().instance_id
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # child
        code = 1
        try:
            child = rt_mod.get_runtime()
            fresh = child is not None and child.instance_id != parent_instance and aelio.stats()["captured"] == 0
            with sb.openai() as c:
                c.chat.completions.create(model="m", messages=[{"role": "user", "content": "child"}])
            ok = aelio.flush(5.0).completed
            os.write(w, json.dumps({"fresh": fresh, "ok": ok}).encode())
            code = 0
        finally:
            os._exit(code)
    os.close(w)
    _, status = os.waitpid(pid, 0)
    child = json.loads(os.read(r, 1000))
    assert status == 0 and child == {"fresh": True, "ok": True}
    sb.flush()
    spans = sb.c.llm()
    assert len(spans) == 2
    assert len({s["resource"]["service.instance.id"] for s in spans}) == 2


@pytest.mark.ac("AC-LIF-03")
def test_shutdown_does_not_overwrite_newer_wrapper(sb):
    sb.init()
    ours = httpx.Client.send

    def theirs(self, request, *a, **k):
        return ours(self, request, *a, **k)

    httpx.Client.send = theirs
    try:
        aelio.shutdown(5.0)
        assert httpx.Client.send is theirs
    finally:
        httpx.Client.send = getattr(ours, "__aelio_wrapped__", ours)


@pytest.mark.ac("AC-LIF-04")
def test_capture_byte_limit_marks_partial(sb):
    sb.init(max_capture_bytes=400)
    out = weather(sb, "chat", stream=True)
    assert out == agent.FINAL
    sb.flush()
    llm = sb.c.llm()
    assert len(llm) == 2 and any(x["attributes"].get("aelio.capture.reason") == "limit" for x in llm)
    for x in llm:
        if x["attributes"].get("aelio.capture.reason") == "limit":
            assert x["attributes"]["aelio.capture.partial"] is True and x["attributes"]["aelio.usage.status"] == "absent"
    assert aelio.stats()["queue_bytes"] == 0


@pytest.mark.ac("AC-LIF-04")
def test_queue_full_drops_with_reason(sb):
    sb.scenario("echo")
    rt = sb.init(queue_size=2)
    gate = threading.Event()
    real = rt.recorder.record

    def slow(job):
        gate.wait(5)
        return real(job)

    rt.recorder.record = slow
    with sb.openai() as c:
        answers = [c.chat.completions.create(model="m", messages=[{"role": "user", "content": f"q{i}"}]).choices[0].message.content for i in range(5)]
    assert answers == [f"Echo: q{i}" for i in range(5)]
    gate.set()
    sb.flush()
    st = aelio.stats()
    assert st["dropped_by_reason"].get("queue_full") == 3 and st["captured"] == 2
    assert sb.c.summary()["unique_llm_spans"] == 2


@pytest.mark.ac("AC-LIF-04", "AC-TOL-03")
def test_pending_tool_capacity_eviction(sb):
    sb.scenario("unanswered-tool")
    rt = sb.init()
    rt.tracker.pending.max_entries = 1
    weather(sb, "chat", "unanswered-tool")
    sb.flush()
    tools = sb.c.tools()
    assert [t["attributes"]["aelio.tool.result.reason"] for t in tools] == ["capacity"]
    aelio.shutdown(5.0)
    reasons = sorted(t["attributes"]["aelio.tool.result.reason"] for t in sb.c.tools())
    assert reasons == ["capacity", "shutdown"]
