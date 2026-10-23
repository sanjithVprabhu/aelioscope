"""Interactive sandbox chat: each turn returns the provider wire, exported spans and content records."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import aelio
from aelio_sandbox.chat import App, make_handler


@pytest.fixture(scope="module")
def server():
    app = App()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    aelio.shutdown(timeout_s=5.0)


def post(url: str, body: dict, origin: str | None = None) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"content-type": "application/json", **({"Origin": origin} if origin else {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=30) as r:
        return json.loads(r.read())


@pytest.mark.parametrize("api", ["chat", "responses", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
def test_tool_turn_exposes_wire_spans_and_contents(server, api, stream):
    _, url = server
    post(url + "/api/reset", {})
    t = post(url + "/api/send", {"api": api, "stream": stream, "tools": True, "text": "weather in Chennai and Pune?"})
    assert t["error"] is None and t["answer"] == "Chennai: 31 C, sunny. Pune: 26 C, cloudy."
    assert [s["attributes"]["aelio.span.kind"] for s in t["spans"]] == ["llm", "tool", "tool", "llm"]
    assert len(t["wire"]) == 2 and all(w["response"]["status"] == 200 and w["response"]["body"] for w in t["wire"])
    assert all(c["delivery"] == "delivered this turn" and c["body_parsed"] for c in t["contents"])
    assert t["flush"]["completed"] and not t["collector"]["validation_errors"] and not t["collector"]["missing_content"]
    for w in t["wire"]:
        sent = {k.lower(): v for k, v in w["request"]["headers"].items()}
        assert "sandbox-provider-key" not in json.dumps(w)
        assert sent.get("authorization", sent.get("x-api-key")) == "[redacted]"


def test_redaction_visible_wire_vs_export_and_hashes_only(server):
    app, url = server
    post(url + "/api/reset", {})
    t = post(url + "/api/send", {"api": "chat", "tools": False, "text": "mail alice@example.com"})
    assert t["wire"][0]["response"]["body"]["choices"][0]["message"]["content"] == "Echo: mail alice@example.com"
    bodies = json.dumps([c["body_parsed"] for c in t["contents"]])
    assert "alice@example.com" not in bodies and "[EMAIL]" in bodies
    again = post(url + "/api/send", {"api": "chat", "tools": False, "text": "second"})
    system = [c for c in again["contents"] if c["body_parsed"].get("role") == "system"]
    assert system and system[0]["delivery"].startswith("delivered in an earlier turn")
    post(url + "/api/reset", {})
    post(url + "/api/config", {"capture_content": False})
    try:
        h = post(url + "/api/send", {"api": "anthropic", "tools": False, "text": "hashes only"})
        assert h["spans"] and h["contents"] and all(c["delivery"].startswith("suppressed") for c in h["contents"])
    finally:
        post(url + "/api/config", {"capture_content": True})


def test_turn_exposes_standard_otlp_json_exports(server):
    _, url = server
    post(url + "/api/reset", {})
    t = post(url + "/api/send", {"api": "chat", "tools": True, "text": "weather in Chennai and Pune?"})
    traces = [x for x in t["otlp"] if x["request_line"] == "POST /v1/traces HTTP/1.1"]
    logs = [x for x in t["otlp"] if x["request_line"] == "POST /v1/logs HTTP/1.1"]
    assert traces and logs and all(x["rejected_by_validation"] == 0 for x in t["otlp"])
    assert all(x["headers"]["Content-Type"] == "application/x-protobuf" and x["headers"]["Authorization"] == "Bearer [redacted]" for x in t["otlp"])
    assert "sandbox-aelio-key" not in json.dumps(t["otlp"])
    spans = [sp for x in traces for rs in x["request"]["resourceSpans"] for ss in rs["scopeSpans"] for sp in ss["spans"]]
    assert {sp["spanId"] for sp in spans} == {s["span_id"] for s in t["spans"]}
    sp = spans[0]
    assert len(sp["traceId"]) == 32 and len(sp["spanId"]) == 16 and int(sp["traceId"], 16) >= 0
    assert isinstance(sp["kind"], int) and isinstance(sp["startTimeUnixNano"], str)
    assert all(set(a) == {"key", "value"} for a in sp["attributes"])
    records = [lr for x in logs for rl in x["request"]["resourceLogs"] for sl in rl["scopeLogs"] for lr in sl["logRecords"]]
    hashes = {a["value"]["stringValue"] for lr in records for a in lr["attributes"] if a["key"] == "aelio.content.hash"}
    assert hashes == {c["hash"] for c in t["contents"]}
    again = post(url + "/api/send", {"api": "chat", "tools": False, "text": "next"})
    assert {x["seq"] for x in again["otlp"]}.isdisjoint({x["seq"] for x in t["otlp"]})


def test_rejects_foreign_origin(server):
    _, url = server
    with pytest.raises(urllib.error.HTTPError) as e:
        post(url + "/api/reset", {}, origin="http://evil.example")
    assert e.value.code == 403


def test_collector_dashboard_served_and_guarded(server):
    app, _ = server
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(app.collector.url + "/dashboard", timeout=10) as r:
        assert r.status == 200 and r.headers["Content-Type"].startswith("text/html")
        assert b"/debug/records" in r.read()
    for path, method in (("/debug/summary", "GET"), ("/debug/reset", "POST")):
        req = urllib.request.Request(app.collector.url + path, b"{}" if method == "POST" else None, {"Origin": "http://evil.example"}, method=method)
        with pytest.raises(urllib.error.HTTPError) as e:
            opener.open(req, timeout=10)
        assert e.value.code == 403


STORES = ["sqlite"] + (["clickhouse"] if os.environ.get("AELIO_TEST_CLICKHOUSE") else [])


@pytest.mark.parametrize("backend", STORES)
def test_persisted_records_read_back_identical(server, backend, tmp_path):
    from aelio_sandbox.storage import PersistWriter, open_store

    app, url = server
    store_url = f"sqlite:///{tmp_path}/aelio.db" if backend == "sqlite" else os.environ["AELIO_TEST_CLICKHOUSE"]
    db = open_store(store_url)
    db.ensure_schema()
    if backend == "clickhouse":  # dedicated test database; start empty
        db._request("TRUNCATE TABLE aelio_spans")
        db._request("TRUNCATE TABLE aelio_contents")
    post(url + "/api/reset", {})
    store = app.collector.store
    store.persist = PersistWriter(db, store_url)
    try:
        post(url + "/api/send", {"api": "chat", "tools": True, "text": "weather in Chennai and Pune?"})
        post(url + "/api/send", {"api": "anthropic", "stream": True, "tools": False, "text": "mail jane@example.com"})
        assert aelio.flush(timeout_s=10.0).completed
        assert store.persist.flush(10.0)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        get = lambda p: json.loads(opener.open(app.collector.url + p, timeout=10).read())
        live, saved = get("/debug/summary"), get("/debug/summary?source=store")
        assert live["persistence"]["errors"] == 0 and live["persistence"]["pending"] == 0
        assert saved["ingest"] == live["ingest"] and live["ingest"]["raw_spans"] > 0
        for k in ("unique_llm_spans", "unique_tool_spans", "unique_cases", "unique_message_records", "unique_tool_def_records", "missing_content", "link_errors"):
            assert saved[k] == live[k], k
        for kind in ("spans", "contents"):
            assert get(f"/debug/records?kind={kind}&limit=1000&source=store")["items"] == get(f"/debug/records?kind={kind}&limit=1000")["items"]
        # Clearing the live collector does not touch the database.
        post(url + "/api/reset", {})
        assert get("/debug/summary?source=store")["unique_llm_spans"] == live["unique_llm_spans"]
    finally:
        w, store.persist = store.persist, None
        w.close()
