"""OTLP/HTTP protobuf encoding and the acknowledgment-aware export coordinator."""

from __future__ import annotations

import random
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Callable

from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as logs_svc
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as trace_svc
from opentelemetry.proto.common.v1 import common_pb2
from opentelemetry.proto.logs.v1 import logs_pb2
from opentelemetry.proto.resource.v1 import resource_pb2
from opentelemetry.proto.trace.v1 import trace_pb2

from . import contract
from ._version import __version__
from .providers import Content

_F = contract.fields()
_TYPES: dict[str, str] = {}
for _section in ("resource", "span_common", "llm", "tool"):
    for _k, _spec in _F[_section].items():
        _TYPES[_k] = _spec["type"]
for _k, _spec in _F["content"]["attributes"].items():
    _TYPES[_k] = _spec["type"]


def _any(key: str, v: Any) -> common_pb2.AnyValue:
    t = _TYPES.get(key, "string")
    if t == "bool":
        return common_pb2.AnyValue(bool_value=bool(v))
    if t == "int":
        return common_pb2.AnyValue(int_value=int(v))
    if t == "number":
        return common_pb2.AnyValue(double_value=float(v))
    if t.endswith("_array"):
        return common_pb2.AnyValue(array_value=common_pb2.ArrayValue(values=[common_pb2.AnyValue(string_value=str(i)) for i in v]))
    return common_pb2.AnyValue(string_value=str(v))


def _kvs(attrs: dict[str, Any]) -> list[common_pb2.KeyValue]:
    return [common_pb2.KeyValue(key=k, value=_any(k, v)) for k, v in attrs.items() if v is not None]


_SCOPE = common_pb2.InstrumentationScope(name="aelio", version=__version__)


def encode_spans(resource: dict[str, Any], spans: list[dict[str, Any]]) -> bytes:
    pb_spans = []
    for s in spans:
        pb_spans.append(
            trace_pb2.Span(
                trace_id=bytes.fromhex(s["trace_id"]),
                span_id=bytes.fromhex(s["span_id"]),
                name=s["name"],
                kind=s.get("kind", 1),
                start_time_unix_nano=s["start_ns"],
                end_time_unix_nano=s["end_ns"],
                attributes=_kvs(s["attributes"]),
                status=trace_pb2.Status(code=2 if s["status"] == "ERROR" else 0, message=s.get("status_message", "") if s["status"] == "ERROR" else ""),
            )
        )
    req = trace_svc.ExportTraceServiceRequest(
        resource_spans=[trace_pb2.ResourceSpans(resource=resource_pb2.Resource(attributes=_kvs(resource)), scope_spans=[trace_pb2.ScopeSpans(scope=_SCOPE, spans=pb_spans)])]
    )
    return req.SerializeToString()


def content_attrs(c: Content) -> dict[str, Any]:
    return {
        "aelio.content.hash": c.hash,
        "aelio.content.kind": c.kind,
        "aelio.content.redacted": c.redacted,
        "aelio.content.bytes": c.nbytes,
        "aelio.schema_version": contract.SCHEMA_VERSION,
    }


def encode_logs(resource: dict[str, Any], contents: list[Content]) -> bytes:
    now = time.time_ns()
    recs = [
        logs_pb2.LogRecord(
            time_unix_nano=now,
            observed_time_unix_nano=now,
            event_name="aelio.content",
            body=common_pb2.AnyValue(string_value=c.body),
            attributes=_kvs(content_attrs(c)),
        )
        for c in contents
    ]
    req = logs_svc.ExportLogsServiceRequest(
        resource_logs=[logs_pb2.ResourceLogs(resource=resource_pb2.Resource(attributes=_kvs(resource)), scope_logs=[logs_pb2.ScopeLogs(scope=_SCOPE, log_records=recs)])]
    )
    return req.SerializeToString()


@dataclass
class TransportResult:
    status: int | None
    body: bytes = b""
    retry_after: float | None = None
    error: str | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        # Ingestion credentials and content belong only to the configured URL.
        return None


class HttpTransport:
    """Proxy-free urllib transport. urllib is never instrumented, so export traffic cannot recurse."""

    def __init__(self, endpoint: str, api_key: str, timeout_s: float) -> None:
        self._endpoint = endpoint
        self._headers = {"Content-Type": "application/x-protobuf", "Authorization": f"Bearer {api_key}", "User-Agent": f"aelio-python/{__version__}"}
        self._timeout = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def send(self, signal: str, body: bytes) -> TransportResult:
        req = urllib.request.Request(f"{self._endpoint}/v1/{signal}", data=body, headers=self._headers, method="POST")
        try:
            with self._opener.open(req, timeout=self._timeout) as resp:
                return TransportResult(resp.status, resp.read())
        except urllib.error.HTTPError as exc:
            ra = exc.headers.get("Retry-After") if exc.headers else None
            try:
                retry_after = float(ra) if ra is not None else None
            except ValueError:
                retry_after = None
            return TransportResult(exc.code, b"", retry_after)
        except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as exc:
            return TransportResult(None, error=type(exc).__name__)


class _InjectedTransport:
    """Adapter for test exporters: objects exposing export(body: bytes) -> (status, response_body)."""

    def __init__(self, spans: Any, logs: Any, fallback: HttpTransport) -> None:
        self._spans, self._logs, self._fallback = spans, logs, fallback

    def send(self, signal: str, body: bytes) -> TransportResult:
        target = self._spans if signal == "traces" else self._logs
        if target is None:
            return self._fallback.send(signal, body)
        status, resp = target.export(body)
        return TransportResult(status, resp)


@dataclass
class Marker:
    seq: int
    payload: Any = None
    failed: bool = False


def retained_size(value: Any, seen: set[int] | None = None) -> int:
    """Conservative accounting for queued, redacted records, including containers."""
    if seen is None:
        seen = set()
    if id(value) in seen:
        return 0
    seen.add(id(value))
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(retained_size(k, seen) + retained_size(v, seen) for k, v in value.items())
    elif isinstance(value, (tuple, list)):
        size += sum(retained_size(v, seen) for v in value)
    elif hasattr(value, "__dict__"):
        size += retained_size(vars(value), seen)
    return size


class ExportCoordinator:
    MAX_BATCH = 256
    MAX_ENTRIES = 1024
    MAX_BYTES = 32 << 20

    def __init__(self, *, cfg: Any, resource: dict[str, Any], stats: Any, validate: Callable[[Any], bool]) -> None:
        self.cfg = cfg
        self.resource = resource
        self.stats = stats
        self.validate = validate
        http = HttpTransport(cfg.endpoint, cfg.api_key, cfg.export_timeout_s)
        self.transport: Any = _InjectedTransport(cfg.span_exporter, cfg.log_exporter, http) if (cfg.span_exporter or cfg.log_exporter) else http
        self._q: deque[Any] = deque()
        self._held_entries = 0
        self._held_bytes = 0
        self._inflight = 0
        self._cond = threading.Condition()
        self._flush_requested = False
        self._stop = threading.Event()
        self.settled_seq = 0
        self.failed_seqs: list[int] = []
        self.acked: OrderedDict[str, None] = OrderedDict()
        self.auth_failed = False
        self._thread = threading.Thread(target=self._run, name="aelio-exporter", daemon=True)
        self._thread.start()

    # -- producer side ---------------------------------------------------------
    def submit(self, item: Any) -> None:
        size = retained_size(item) if hasattr(item, "spans") else 0
        with self._cond:
            if self._stop.is_set() or (size and (self._held_entries >= self.MAX_ENTRIES or self._held_bytes + size > self.MAX_BYTES)):
                self.stats.drop("export_queue_full")
                self.stats.add("export_failures", 1)
                item = Marker(item.seq, failed=True)
                size = 0
            if size:
                self._held_entries += 1
                self._held_bytes += size
            # Consecutive rejected jobs need one ordered failure barrier, not an
            # unbounded queue of empty markers while the collector is stalled.
            if isinstance(item, Marker) and item.failed and self._q:
                last, last_size = self._q[-1]
                if isinstance(last, Marker) and last.failed:
                    self._q[-1] = (item, 0)
                else:
                    self._q.append((item, size))
            else:
                self._q.append((item, size))
            self._cond.notify_all()

    def pending(self) -> int:
        with self._cond:
            return len(self._q) + self._inflight

    def request_flush(self) -> None:
        with self._cond:
            self._flush_requested = True
            self._cond.notify_all()

    def wait_settled(self, seq: int, deadline: float) -> bool:
        with self._cond:
            while self.settled_seq < seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._flush_requested = True
                self._cond.notify_all()
                self._cond.wait(min(remaining, 0.05))
            return True

    def stop(self, timeout: float) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        self._thread.join(timeout=max(0.0, timeout))

    # -- worker side -----------------------------------------------------------
    def _run(self) -> None:
        delay = self.cfg.schedule_delay_ms / 1000.0
        while not self._stop.is_set():
            with self._cond:
                if not self._q:
                    self._cond.wait(0.5)
                    continue
                if not self._flush_requested and len(self._q) < self.MAX_BATCH:
                    self._cond.wait(delay)
                batch = []
                while self._q and len(batch) < self.MAX_BATCH:
                    batch.append(self._q.popleft())
                self._inflight = len(batch)
                if not self._q:
                    self._flush_requested = False
            if not batch:
                continue
            try:
                ok = self._export([item for item, _ in batch])
            except Exception:
                self.stats.add("internal_errors", 1)
                ok = False
            top = max(getattr(b, "seq", 0) for b, _ in batch)
            with self._cond:
                self._held_bytes -= sum(size for _, size in batch)
                self._held_entries -= sum(size > 0 for _, size in batch)
                self._inflight = 0
                if not ok:
                    self.failed_seqs.extend(getattr(b, "seq", 0) for b, _ in batch)
                    del self.failed_seqs[:-10_000]
                self.settled_seq = max(self.settled_seq, top)
                self._cond.notify_all()

    def _export(self, batch: list[Any]) -> bool:
        envs = [b for b in batch if hasattr(b, "spans")]
        ok = not any(getattr(b, "failed", False) for b in batch)
        if self.cfg.capture_content:
            new: dict[str, Content] = {}
            for e in envs:
                for c in e.contents:
                    if c.hash not in self.acked and c.hash not in new:
                        new[c.hash] = c
            if new:
                contents = list(new.values())
                if self._send("logs", encode_logs(self.resource, contents), len(contents)):
                    for c in contents:
                        self.acked[c.hash] = None
                    while len(self.acked) > 200_000:
                        self.acked.popitem(last=False)
                    self.stats.add("exported_contents", len(contents))
                else:
                    ok = False
        spans = [s for e in envs for s in e.spans]
        if spans:
            if self._send("traces", encode_spans(self.resource, spans), len(spans)):
                self.stats.add("exported_spans", len(spans))
            else:
                ok = False
        return ok

    def _send(self, signal: str, body: bytes, count: int) -> bool:
        if self.auth_failed:
            self.stats.add("export_failures", 1, signal)
            return False
        attempts = self.cfg.max_export_attempts
        deadline = time.monotonic() + self.cfg.export_timeout_s * attempts
        for attempt in range(attempts):
            self.stats.add("export_attempts", 1, signal)
            res = self.transport.send(signal, body)
            if res.status is not None and 200 <= res.status < 300:
                rejected = self._rejected(signal, res.body)
                if rejected is None:
                    self.stats.add("export_failures", 1, signal)
                    return False
                if rejected > 0:
                    self.stats.add("rejected_records", rejected)
                    self.stats.add("export_failures", 1, signal)
                    return False
                return True
            if res.status in (401, 403):
                self.auth_failed = True
                self.stats.add("export_failures", 1, signal)
                return False
            retryable = res.status is None or res.status in (408, 429, 502, 503, 504)
            if not retryable or attempt == attempts - 1:
                self.stats.add("export_failures", 1, signal)
                return False
            self.stats.add("export_retries", 1, signal)
            backoff = min(2.0, 0.1 * (2**attempt)) * (0.5 + random.random() / 2)
            wait = res.retry_after if res.retry_after is not None else backoff
            wait = min(wait, max(0.0, deadline - time.monotonic()))
            if self._stop.wait(wait):
                self.stats.add("export_failures", 1, signal)
                return False
        return False

    @staticmethod
    def _rejected(signal: str, body: bytes) -> int | None:
        try:
            if signal == "traces":
                r = trace_svc.ExportTraceServiceResponse.FromString(body)
                return r.partial_success.rejected_spans if r.HasField("partial_success") else 0
            r2 = logs_svc.ExportLogsServiceResponse.FromString(body)
            return r2.partial_success.rejected_log_records if r2.HasField("partial_success") else 0
        except Exception:
            return None
