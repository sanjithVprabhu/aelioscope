"""Validating OTLP/HTTP protobuf receiver for the local sandbox.

    python -m aelio_sandbox.collector --host 127.0.0.1 --port 4318

Open /dashboard on the same address to browse everything received.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from google.protobuf import json_format
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as logs_svc
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as trace_svc

from . import validate as V

EXPECTED_AUTH = "Bearer sandbox-aelio-key"
MAX_COMPRESSED = 8 << 20
MAX_DECOMPRESSED = 16 << 20
SCHEMA_VERSIONS = ["0.2"]
OTLP_ID_FIELDS = ("traceId", "spanId", "parentSpanId")
DASHBOARD = Path(__file__).with_name("dashboard.html")


def otlp_json(msg: Any) -> dict[str, Any]:
    """OTLP/JSON encoding per the OTLP spec: lowerCamelCase names, integer enums, hex trace/span IDs."""
    d = json_format.MessageToDict(msg, use_integers_for_enums=True)

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                if k in OTLP_ID_FIELDS and isinstance(v, str):
                    o[k] = base64.b64decode(v).hex()
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(d)
    return d


class Store:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.epoch = 0
        self.keep_exports = 0  # >0 retains that many decoded export requests (interactive inspection only)
        self.reset()

    def reset(self) -> int:
        with self.lock:
            self.epoch += 1
            self.spans: dict[tuple[str, str], dict[str, Any]] = {}
            self.contents: dict[str, dict[str, Any]] = {}
            self.resources: dict[str, dict[str, Any]] = {}
            self.validation_errors: list[dict[str, Any]] = []
            self.hash_conflicts: list[dict[str, Any]] = []
            self.span_conflicts: list[dict[str, Any]] = []
            self.duplicate_spans = 0
            self.duplicate_contents = 0
            self.requests: dict[str, int] = {}
            self.auth_failures = 0
            self.auth_valid_requests = 0
            self.faults: list[dict[str, Any]] = []
            self.fault_hits: list[dict[str, Any]] = []
            self.exports: list[dict[str, Any]] = []
            self.export_seq = 0
            return self.epoch

    def record_export(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.export_seq += 1
            self.exports.append({"seq": self.export_seq, **entry})
            del self.exports[: max(0, len(self.exports) - self.keep_exports)]

    def count(self, key: str) -> None:
        self.requests[key] = self.requests.get(key, 0) + 1

    def take_fault(self, route: str) -> dict[str, Any] | None:
        with self.lock:
            for f in self.faults:
                if f["route"] in (route, "*") and f["remaining"] != 0:
                    if f["remaining"] > 0:
                        f["remaining"] -= 1
                    self.fault_hits.append({"route": route, "kind": f["kind"], "ts": time.time()})
                    return dict(f)
        return None

    # -- ingestion ---------------------------------------------------------------
    def _resource(self, res: Any) -> tuple[dict[str, Any], list[str]]:
        typed = {kv.key: V.any_value_to_typed(kv.value) for kv in res.attributes}
        errs = V.validate_resource(typed)
        plain = {k: V.plain(v) for k, v in typed.items()}
        inst = str(plain.get("service.instance.id", ""))
        if not errs:
            self.resources[inst] = plain
        return plain, errs

    def ingest_traces(self, req: Any) -> tuple[int, str]:
        rejected, first_err = 0, ""
        with self.lock:
            for rs in req.resource_spans:
                resource, rerrs = self._resource(rs.resource)
                for ss in rs.scope_spans:
                    for sp in ss.spans:
                        attrs = {kv.key: V.any_value_to_typed(kv.value) for kv in sp.attributes}
                        rec = {
                            "trace_id": sp.trace_id.hex(),
                            "span_id": sp.span_id.hex(),
                            "parent_span_id": sp.parent_span_id.hex(),
                            "name": sp.name,
                            "kind": sp.kind,
                            "start_ns": sp.start_time_unix_nano,
                            "end_ns": sp.end_time_unix_nano,
                            "status": {0: "UNSET", 1: "OK", 2: "ERROR"}.get(sp.status.code, "UNSET"),
                            "status_message": sp.status.message,
                            "attributes": attrs,
                        }
                        errs = rerrs + V.validate_span(rec)
                        if errs:
                            rejected += 1
                            first_err = first_err or f"{rec['span_id']}: {errs[0]}"
                            self.validation_errors.append({"signal": "traces", "id": rec["span_id"], "errors": errs})
                            continue
                        stored = {**rec, "attributes": {k: V.plain(v) for k, v in attrs.items()}, "resource": resource}
                        key = (rec["trace_id"], rec["span_id"])
                        old = self.spans.get(key)
                        if old is not None:
                            if old["attributes"] == stored["attributes"] and old["start_ns"] == stored["start_ns"]:
                                self.duplicate_spans += 1
                            else:
                                self.span_conflicts.append({"trace_id": key[0], "span_id": key[1]})
                            continue
                        self.spans[key] = stored
        return rejected, first_err

    def ingest_logs(self, req: Any) -> tuple[int, str]:
        rejected, first_err = 0, ""
        with self.lock:
            for rl in req.resource_logs:
                resource, rerrs = self._resource(rl.resource)
                for sl in rl.scope_logs:
                    for lr in sl.log_records:
                        attrs = {kv.key: V.any_value_to_typed(kv.value) for kv in lr.attributes}
                        body = V.any_value_to_typed(lr.body)
                        errs = rerrs + V.validate_content(lr.event_name, body, attrs)
                        h = V.plain(attrs.get("aelio.content.hash", ("string", "")))
                        if errs:
                            rejected += 1
                            first_err = first_err or f"{h}: {errs[0]}"
                            self.validation_errors.append({"signal": "logs", "id": h, "errors": errs})
                            continue
                        old = self.contents.get(h)
                        if old is not None:
                            if old["body"] == body[1]:
                                self.duplicate_contents += 1
                            else:
                                self.hash_conflicts.append({"hash": h})
                            continue
                        self.contents[h] = {
                            "event_name": lr.event_name,
                            "attributes": {k: V.plain(v) for k, v in attrs.items()},
                            "resource": resource,
                            "hash": h,
                            "body": body[1],
                            "kind": V.plain(attrs["aelio.content.kind"]),
                            "redacted": V.plain(attrs["aelio.content.redacted"]),
                            "bytes": V.plain(attrs["aelio.content.bytes"]),
                            "sdk": resource.get("aelio.sdk.name"),
                            "service": resource.get("service.name"),
                        }
        return rejected, first_err

    # -- queries -------------------------------------------------------------------
    def _filtered_spans(self, service: str | None = None) -> list[dict[str, Any]]:
        spans = list(self.spans.values())
        if service:
            spans = [s for s in spans if s["resource"].get("service.name") == service]
        return sorted(spans, key=lambda s: (s["start_ns"], s["span_id"]))

    def reconcile(self, service: str | None = None) -> dict[str, Any]:
        with self.lock:
            spans = self._filtered_spans(service)
            by_id = {s["span_id"]: s for s in spans}
            missing, suppressed, link_errors = set(), set(), []
            referenced: set[str] = set()

            def ref(s: dict[str, Any], h: str) -> None:
                referenced.add(h)
                if s["resource"].get("aelio.content.capture") is False:
                    suppressed.add(h)
                elif h not in self.contents:
                    missing.add(h)

            for s in spans:
                a = s["attributes"]
                for key in ("aelio.llm.input.messages", "aelio.llm.output.messages"):
                    for h in a.get(key, []):
                        ref(s, h)
                for key in ("aelio.llm.tool_defs", "aelio.tool.call.message", "aelio.tool.result.message"):
                    if key in a:
                        ref(s, a[key])
                if a.get("aelio.span.kind") == "tool":
                    req = by_id.get(a["aelio.tool.requested_by"])
                    if req is None:
                        link_errors.append({"span_id": s["span_id"], "error": "requested_by span not received"})
                    else:
                        if req["trace_id"] != s["trace_id"]:
                            link_errors.append({"span_id": s["span_id"], "error": "requested_by in different case"})
                        if a["aelio.tool.call.message"] not in req["attributes"].get("aelio.llm.output.messages", []):
                            link_errors.append({"span_id": s["span_id"], "error": "call message not in requester output"})
                    for key, ptype in (("aelio.tool.call.message", "tool_call"), ("aelio.tool.result.message", "tool_result")):
                        h = a.get(key)
                        c = self.contents.get(h) if h else None
                        if c is not None:
                            parts = json.loads(c["body"]).get("parts", [])
                            if not any(p.get("type") == ptype and p.get("id") == a["aelio.tool.call_id"] for p in parts):
                                link_errors.append({"span_id": s["span_id"], "error": f"{key} lacks {ptype} {a['aelio.tool.call_id']}"})
            kinds = [s["attributes"]["aelio.span.kind"] for s in spans]
            msg_refs = {h for h in referenced if self.contents.get(h, {}).get("kind") == "message"}
            def_refs = {h for h in referenced if self.contents.get(h, {}).get("kind") == "tool_defs"}
            return {
                "epoch": self.epoch,
                "schema_versions": SCHEMA_VERSIONS,
                "unique_llm_spans": kinds.count("llm"),
                "unique_tool_spans": kinds.count("tool"),
                "unique_cases": len({s["trace_id"] for s in spans}),
                "unique_message_records": len(msg_refs) if service else sum(1 for c in self.contents.values() if c["kind"] == "message"),
                "unique_tool_def_records": len(def_refs) if service else sum(1 for c in self.contents.values() if c["kind"] == "tool_defs"),
                "validation_errors": list(self.validation_errors),
                "missing_content": sorted(missing),
                "intentionally_suppressed": sorted(suppressed),
                "link_errors": link_errors,
                "hash_conflicts": list(self.hash_conflicts),
                "span_conflicts": list(self.span_conflicts),
                "duplicate_span_deliveries": self.duplicate_spans,
                "duplicate_content_deliveries": self.duplicate_contents,
                "requests": dict(self.requests),
                "auth_failures": self.auth_failures,
                "auth_valid": self.auth_failures == 0 and self.auth_valid_requests > 0,
                "fault_hits": len(self.fault_hits),
                "sdks": sorted({str(r.get("aelio.sdk.name")) for r in self.resources.values()}),
            }

    def records(self, kind: str, offset: int, limit: int, service: str | None) -> dict[str, Any]:
        with self.lock:
            if kind == "contents":
                items: list[Any] = [self.contents[h] for h in sorted(self.contents)]
            else:
                items = self._filtered_spans(service)
            return {"epoch": self.epoch, "total": len(items), "offset": offset, "items": items[offset: offset + limit]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: Store

    def log_message(self, fmt: str, *args: Any) -> None:  # silence default stderr logging
        pass

    def _send(self, code: int, body: bytes = b"", ctype: str = "application/json", headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: Any) -> None:
        self._send(code, json.dumps(obj, sort_keys=True).encode("utf-8"))

    def _loopback(self) -> bool:
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        origin = self.headers.get("Origin")  # the dashboard is browser-facing; refuse cross-site pages
        return origin is None or urlsplit(origin).hostname in ("127.0.0.1", "localhost")

    def _read_body(self) -> bytes | None:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_COMPRESSED:
            self.rfile.read(n)
            self._send(413, b"")
            return None
        raw = self.rfile.read(n)
        self.wire_bytes = len(raw)
        enc = (self.headers.get("Content-Encoding") or "").lower()
        try:
            if enc == "gzip":
                d = zlib.decompressobj(16 + zlib.MAX_WBITS)
                raw = d.decompress(raw, MAX_DECOMPRESSED + 1)
            elif enc == "deflate":
                d = zlib.decompressobj()
                raw = d.decompress(raw, MAX_DECOMPRESSED + 1)
        except zlib.error:
            self._send(400, b"bad compression")
            return None
        if len(raw) > MAX_DECOMPRESSED:
            self._send(413, b"")
            return None
        return raw

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/healthz":
            return self._json(200, {"ok": True, "schema_versions": SCHEMA_VERSIONS, "epoch": self.store.epoch})
        if not self._loopback():
            return self._send(403)
        if url.path in ("/", "/dashboard"):
            return self._send(200, DASHBOARD.read_bytes(), "text/html; charset=utf-8")
        if url.path == "/debug/summary":
            return self._json(200, self.store.reconcile(q.get("service")))
        if url.path == "/debug/records":
            return self._json(200, self.store.records(q.get("kind", "spans"), int(q.get("offset", 0)), int(q.get("limit", 1000)), q.get("service")))
        self._send(404)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path in ("/v1/traces", "/v1/logs"):
            return self._otlp(path)
        if not self._loopback():
            return self._send(403)
        n = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(n) or b"{}")
        if path == "/debug/reset":
            return self._json(200, {"epoch": self.store.reset()})
        if path == "/debug/faults":
            with self.store.lock:
                self.store.faults = []
                for f in payload.get("faults", [payload] if payload.get("kind") else []):
                    self.store.faults.append({"route": f.get("route", "*"), "kind": f["kind"], "status": f.get("status", 503), "remaining": f.get("count", 1), "retry_after": f.get("retry_after")})
            return self._json(200, {"faults": self.store.faults})
        self._send(404)

    def _otlp(self, path: str) -> None:
        signal = path.rsplit("/", 1)[1]
        st = self.store
        body = self._read_body()
        if body is None:
            return
        with st.lock:
            if self.headers.get("Authorization") != EXPECTED_AUTH:
                st.auth_failures += 1
                st.count(f"{signal}:401")
                return self._send(401, b"")
            st.auth_valid_requests += 1
        fault = st.take_fault(signal)
        if fault and fault["kind"] in ("status", "unavailable", "auth"):
            code = 401 if fault["kind"] == "auth" else int(fault["status"])
            st.count(f"{signal}:{code}")
            hdrs = {"Retry-After": str(fault["retry_after"])} if fault.get("retry_after") is not None else None
            return self._send(code, b"", headers=hdrs)
        try:
            if signal == "traces":
                req = trace_svc.ExportTraceServiceRequest.FromString(body)
            else:
                req = logs_svc.ExportLogsServiceRequest.FromString(body)
        except DecodeError:
            st.count(f"{signal}:400")
            return self._send(400, b"malformed protobuf", "text/plain")
        if fault and fault["kind"] == "partial_success":
            n = sum(len(ss.spans) for rs in req.resource_spans for ss in rs.scope_spans) if signal == "traces" else sum(len(sl.log_records) for rl in req.resource_logs for sl in rl.scope_logs)
            st.count(f"{signal}:200-partial")
            return self._send(200, self._response(signal, n, "fault: partial success"), "application/x-protobuf")
        rejected, err = st.ingest_traces(req) if signal == "traces" else st.ingest_logs(req)
        if fault and fault["kind"] == "disconnect_after_accept":
            st.count(f"{signal}:accepted-disconnect")
            self.close_connection = True
            try:
                self.connection.shutdown(2)
            except OSError:
                pass
            return
        if fault and fault["kind"] == "malformed_ack":
            st.count(f"{signal}:200-malformed")
            return self._send(200, b"\xff\xff\xff\xff", "application/x-protobuf")
        st.count(f"{signal}:200")
        resp = self._response(signal, rejected, err)
        if st.keep_exports > 0:
            ack = (trace_svc.ExportTraceServiceResponse if signal == "traces" else logs_svc.ExportLogsServiceResponse).FromString(resp)
            st.record_export({
                "received_at": time.time(),
                "request_line": f"POST {path} HTTP/1.1",
                "headers": {
                    "Content-Type": self.headers.get("Content-Type"),
                    "Content-Encoding": self.headers.get("Content-Encoding"),
                    "User-Agent": self.headers.get("User-Agent"),
                    "Authorization": "Bearer [redacted]" if self.headers.get("Authorization") else None,
                },
                "wire_bytes": self.wire_bytes,
                "protobuf_bytes": len(body),
                "signal": signal,
                "items": sum(len(ss.spans) for rs in req.resource_spans for ss in rs.scope_spans) if signal == "traces" else sum(len(sl.log_records) for rl in req.resource_logs for sl in rl.scope_logs),
                "rejected_by_validation": rejected,
                "request": otlp_json(req),
                "response": {"status": 200, "content_type": "application/x-protobuf", "body": otlp_json(ack)},
            })
        self._send(200, resp, "application/x-protobuf")

    @staticmethod
    def _response(signal: str, rejected: int, err: str) -> bytes:
        if signal == "traces":
            r = trace_svc.ExportTraceServiceResponse()
            if rejected:
                r.partial_success.rejected_spans = rejected
                r.partial_success.error_message = err[:200]
        else:
            r = logs_svc.ExportLogsServiceResponse()
            if rejected:
                r.partial_success.rejected_log_records = rejected
                r.partial_success.error_message = err[:200]
        return r.SerializeToString()


class Collector:
    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.store = Store()
        handler = type("BoundHandler", (Handler,), {"store": self.store})
        self.server = ThreadingHTTPServer((host, port), handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, name="collector", daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "Collector":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Aelio sandbox OTLP collector")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4318)
    args = ap.parse_args(argv)
    c = Collector(args.host, args.port)
    print(json.dumps({"ready": True, "url": c.url, "port": c.server.server_address[1], "schema_versions": SCHEMA_VERSIONS}), flush=True)
    print(f"Dashboard: {c.url}/dashboard", file=sys.stderr, flush=True)
    try:
        c.server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
