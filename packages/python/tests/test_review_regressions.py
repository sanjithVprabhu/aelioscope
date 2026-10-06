"""Regressions found by reviewing the executed implementation, beyond the original suite."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aelio.cases import CaseTracker
from aelio.config import build_config
from aelio.context import Scope
from aelio.exporter import ExportCoordinator, HttpTransport, Marker, TransportResult
from aelio.providers import CHAT, Normalizer, detect_route
from aelio.recorder import Envelope, Job, Recorder
from aelio.redact import make_redactor
from aelio.runtime import Stats


def coordinator():
    cfg = build_config(api_key="sandbox-aelio-key", endpoint="http://127.0.0.1:1", schedule_delay_ms=0)
    return ExportCoordinator(cfg=cfg, resource={}, stats=Stats(), validate=lambda _: True)


class BlockedTransport:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def send(self, signal, body):
        self.entered.set()
        assert self.release.wait(5), "test did not release the exporter"
        return TransportResult(200)


def envelope(seq):
    return Envelope(seq, spans=[{
        "trace_id": "1" * 32, "span_id": f"{seq:016x}", "name": "test",
        "start_ns": 1, "end_ns": 2, "status": "UNSET", "attributes": {},
    }])


@pytest.mark.ac("AC-LIF-04", "AC-EXP-04")
@pytest.mark.parametrize("limit", ["entries", "bytes"])
def test_export_backlog_is_bounded_including_inflight(limit):
    ex = coordinator()
    blocked = BlockedTransport()
    ex.transport = blocked
    ex.MAX_ENTRIES = 2
    try:
        ex.submit(envelope(1))
        ex.request_flush()
        assert blocked.entered.wait(2)
        assert ex.pending() == 1, "in-flight export must be visible"
        if limit == "bytes":
            ex.MAX_BYTES = ex._held_bytes
        for seq in range(2, 2002):
            ex.submit(envelope(seq))
        assert ex._held_entries <= 2
        assert ex._held_bytes <= ex.MAX_BYTES
        assert len(ex._q) <= 2, "dropped-job barriers must coalesce"
        assert ex.stats.snapshot()["dropped_by_reason"]["export_queue_full"] >= 1999
        blocked.release.set()
        assert ex.wait_settled(2001, time.monotonic() + 3)
        assert ex.failed_seqs and ex._held_bytes == 0 and ex._held_entries == 0
        assert ex.pending() == 0
    finally:
        blocked.release.set()
        ex.stop(2)


@pytest.mark.ac("AC-ISO-02", "AC-LIF-02")
def test_failed_processing_barrier_cannot_report_success():
    ex = coordinator()
    try:
        ex.submit(Marker(1, failed=True))
        assert ex.wait_settled(1, time.monotonic() + 2)
        assert ex.failed_seqs == [1]
    finally:
        ex.stop(2)


@pytest.mark.ac("AC-CAS-05")
@pytest.mark.parametrize("other", [(8082, "/v1"), (8081, "/tenant-b")])
def test_retry_does_not_cross_port_or_route_prefix(other):
    recorder = Recorder(tracker=CaseTracker(clock=lambda: 0), norm=Normalizer(make_redactor("default", None)),
                        service_name="test", environment=None, stats=Stats())
    def attempt(port, prefix, status, retry):
        route = detect_route("POST", "http", "localhost", port, prefix + "/chat/completions",
                             frozenset({"localhost:8081", "localhost:8082"}), ("/v1", "/tenant-b"))
        assert route
        return Job(route, 1000, 1, b'{"model":"m","messages":[{"role":"user","content":"same"}]}',
                   retry, Scope(), end_mono_ns=2, status=status,
                   chunks=[(2, b'{"error":{"type":"rate_limit_error"}}' if status == 429 else
                            b'{"id":"r","choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}')])
    first = recorder.record(attempt(8081, "/v1", 429, 0)).spans[-1]
    second = recorder.record(attempt(*other, 200, 1)).spans[-1]
    assert first["trace_id"] != second["trace_id"]
    assert second["attributes"]["aelio.case.source"] == "new"


@pytest.mark.ac("AC-PRI-01")
def test_constructor_field_does_not_bypass_structured_redaction():
    value = json.loads('{"constructor":"data","password":"synthetic-private-value","nested":{"email":"alice@example.com"}}')
    redacted, changed = make_redactor("default", None).json_value(value)
    assert changed
    assert redacted["constructor"] == "data"
    assert redacted["password"] == "[SECRET]"
    assert redacted["nested"]["email"] == "[EMAIL]"


@pytest.mark.ac("AC-PRI-01", "AC-EXP-05")
def test_export_transport_does_not_follow_redirect_with_credentials():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append((self.command, self.path))
            self.send_response(302)
            self.send_header("Location", "/unexpected")
            self.end_headers()
        def do_GET(self):
            seen.append((self.command, self.path))
            self.send_response(200)
            self.end_headers()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = HttpTransport(f"http://127.0.0.1:{server.server_port}", "sandbox-aelio-key", 1)
        assert transport.send("traces", b"fixture").status == 302
        assert seen == [("POST", "/v1/traces")]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.ac("AC-LIF-04")
def test_unread_capture_expires_without_closing_host_response(sb):
    import httpx
    sb.scenario("echo")
    rt = sb.init()
    with httpx.Client() as client:
        with client.stream("POST", sb.mock.base_url + "/chat/completions",
                           headers={"authorization": "Bearer sandbox-provider-key"},
                           json={"model": "m", "messages": [{"role": "user", "content": "unread"}]}) as response:
            rt._expire_captures(time.monotonic_ns() + 301_000_000_000)
            sb.flush()
            assert rt.snapshot()["queue_bytes"] == 0
            assert rt._slots == 0
            assert response.read()
    span = sb.c.llm()[0]
    assert span["attributes"]["aelio.capture.reason"] == "limit"


@pytest.mark.ac("AC-LIF-04")
@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_compressed_capture_expansion_is_bounded(encoding):
    import gzip
    import zlib
    from aelio.providers import DecodeLimitError, decode_body
    compress = gzip.compress if encoding == "gzip" else zlib.compress
    assert decode_body(compress(b"abc"), encoding, 3) == b"abc"
    with pytest.raises(DecodeLimitError):
        decode_body(compress(b"x" * 1_000_000), encoding, 1024)


@pytest.mark.ac("AC-LIF-02", "AC-ISO-02")
def test_overlapping_flushes_both_report_preceding_processing_failure(sb, monkeypatch):
    rt = sb.init()
    sb.scenario("echo")
    def broken_record(job):
        raise RuntimeError("injected instrumentation failure")
    monkeypatch.setattr(rt.recorder, "record", broken_record)
    with sb.openai() as client:
        assert client.chat.completions.create(model="m", messages=[{"role": "user", "content": "ok"}]).choices[0].message.content == "Echo: ok"
    gate = threading.Barrier(2)
    real_wait = rt.exporter.wait_settled
    def wait(seq, deadline):
        gate.wait(timeout=3)
        return real_wait(seq, deadline)
    monkeypatch.setattr(rt.exporter, "wait_settled", wait)
    results = []
    threads = [threading.Thread(target=lambda: results.append(rt.flush(5))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(6)
    monkeypatch.setattr(rt.exporter, "wait_settled", real_wait)
    assert len(results) == 2
    assert all(not r.completed and r.failed_exports > 0 for r in results)
