"""Database-agnostic persistence for what the sandbox collector accepts.

The collector only talks to the ``TelemetryStore`` interface below. Every backend stores the same two
tables with the same columns (``SPAN_COLUMNS`` / ``CONTENT_COLUMNS``), so a console written against
these rows works on any of them. Pick a backend with a URL:

    clickhouse://user:password@127.0.0.1:8123/aelio   (ClickHouse HTTP interface; clickhouses:// for TLS)
    sqlite:///absolute/path/aelio.db                  (stdlib, zero setup)

Adding a database means one module implementing ``TelemetryStore`` plus a scheme in ``open_store``.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

# Shared table layout. Promoted columns make common console queries cheap; ``attributes`` and
# ``resource`` keep the complete records as JSON text so nothing the SDK sent is lost.
SPAN_COLUMNS = (
    "trace_id", "span_id", "parent_span_id", "name", "kind", "start_ns", "end_ns", "duration_ms",
    "status", "status_message", "service_name", "span_kind", "llm_provider", "llm_api", "llm_model",
    "tool_name", "session_id", "case_key", "input_tokens", "output_tokens", "attributes", "resource",
    "received_at_ms", "capture_layer", "step_name", "step_parent", "workflow_name", "workflow_role",
    "workflow_outcome", "service_tier", "charge_usd", "user_hash", "tool_values", "gate_decision", "gate_rule_id",
)
# Columns added after the first release of the tables; backends add them to existing tables on startup.
SPAN_COLUMNS_ADDED = ("capture_layer", "step_name", "step_parent", "workflow_name", "workflow_role", "workflow_outcome", "service_tier", "charge_usd", "user_hash", "tool_values", "gate_decision", "gate_rule_id")
CONTENT_COLUMNS = (
    "hash", "kind", "service_name", "sdk_name", "redacted", "bytes", "body", "attributes", "resource",
    "received_at_ms",
)
# One row per OTLP export request and resource: the inputs for unmapped-record counts (D3) and ingest status (S3).
INGEST_COLUMNS = (
    "received_at_ms", "signal", "http_status", "service_name", "sdk_name", "sdk_version", "instance_id",
    "received", "accepted", "duplicates", "rejected", "error",
)


class StoreError(RuntimeError):
    pass


class TelemetryStore(Protocol):
    def ensure_schema(self) -> None: ...
    def insert_spans(self, rows: list[dict[str, Any]]) -> None: ...
    def insert_contents(self, rows: list[dict[str, Any]]) -> None: ...
    def insert_ingest(self, rows: list[dict[str, Any]]) -> None: ...
    def fetch_spans(self, service: str | None = None) -> list[dict[str, Any]]: ...
    def fetch_contents(self) -> list[dict[str, Any]]: ...
    def fetch_ingest(self) -> list[dict[str, Any]]: ...
    def counts(self) -> dict[str, int]: ...
    def close(self) -> None: ...


def open_store(url: str) -> TelemetryStore:
    scheme = urlsplit(url).scheme.lower()
    if scheme in ("clickhouse", "clickhouses"):
        from .clickhouse import ClickHouseStore
        return ClickHouseStore(url)
    if scheme == "sqlite":
        from .sqlite import SQLiteStore
        return SQLiteStore(url)
    raise StoreError(f"unsupported store URL scheme {scheme!r}; use clickhouse://, clickhouses:// or sqlite:///")


def safe_url(url: str) -> str:
    """The URL without credentials, for logs and the dashboard."""
    p = urlsplit(url)
    netloc = p.hostname or ""
    if p.port:
        netloc += f":{p.port}"
    return urlunsplit((p.scheme, netloc, p.path, "", ""))


# -- record <-> row mapping ---------------------------------------------------------

def _int_or_none(v: Any) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def span_row(span: dict[str, Any], received_at_ms: int | None = None) -> dict[str, Any]:
    a, r = span["attributes"], span["resource"]
    return {
        "trace_id": span["trace_id"],
        "span_id": span["span_id"],
        "parent_span_id": span.get("parent_span_id") or "",
        "name": span["name"],
        "kind": int(span["kind"]),
        "start_ns": int(span["start_ns"]),
        "end_ns": int(span["end_ns"]),
        "duration_ms": max(0.0, (int(span["end_ns"]) - int(span["start_ns"])) / 1e6),
        "status": span.get("status", "UNSET"),
        "status_message": span.get("status_message", ""),
        "service_name": str(r.get("service.name", "")),
        "span_kind": str(a.get("aelio.span.kind", "")),
        "llm_provider": str(a.get("aelio.llm.provider", "")),
        "llm_api": str(a.get("aelio.llm.api", "")),
        "llm_model": str(a.get("aelio.llm.request.model", "")),
        "tool_name": str(a.get("aelio.tool.name", "")),
        "session_id": str(a.get("aelio.session.id", "")),
        "case_key": str(a.get("aelio.case.key", "")),
        "input_tokens": _int_or_none(a.get("aelio.usage.input_tokens")),
        "output_tokens": _int_or_none(a.get("aelio.usage.output_tokens")),
        "attributes": json.dumps(a, sort_keys=True, separators=(",", ":")),
        "resource": json.dumps(r, sort_keys=True, separators=(",", ":")),
        "received_at_ms": received_at_ms if received_at_ms is not None else int(time.time() * 1000),
        "capture_layer": str(a.get("aelio.capture.layer", "")),
        "step_name": str(a.get("aelio.step.name", "")),
        "step_parent": str(a.get("aelio.step.parent", "")),
        "workflow_name": str(a.get("aelio.workflow.name", "")),
        "workflow_role": str(a.get("aelio.workflow.role", "")),
        "workflow_outcome": str(a.get("aelio.workflow.outcome", "")),
        "service_tier": str(a.get("aelio.llm.response.service_tier", "")),
        "charge_usd": float(a["aelio.step.charge_usd"]) if isinstance(a.get("aelio.step.charge_usd"), (int, float)) else None,
        "user_hash": str(a.get("aelio.user.hash", "")),
        "tool_values": str(a.get("aelio.tool.values", "")),
        "gate_decision": str(a.get("aelio.gate.decision", "")),
        "gate_rule_id": str(a.get("aelio.gate.rule_id", "")),
    }


def ingest_row(*, signal: str, http_status: int, resource: dict[str, Any], received: int = 0, accepted: int = 0,
               duplicates: int = 0, rejected: int = 0, error: str = "", received_at_ms: int | None = None) -> dict[str, Any]:
    return {
        "received_at_ms": received_at_ms if received_at_ms is not None else int(time.time() * 1000),
        "signal": signal,
        "http_status": int(http_status),
        "service_name": str(resource.get("service.name") or ""),
        "sdk_name": str(resource.get("aelio.sdk.name") or ""),
        "sdk_version": str(resource.get("aelio.sdk.version") or ""),
        "instance_id": str(resource.get("service.instance.id") or ""),
        "received": int(received),
        "accepted": int(accepted),
        "duplicates": int(duplicates),
        "rejected": int(rejected),
        "error": str(error or "")[:300],
    }


def row_span(row: dict[str, Any]) -> dict[str, Any]:
    """Inverse of ``span_row``: the collector's in-memory span record."""
    return {
        "trace_id": row["trace_id"],
        "span_id": row["span_id"],
        "parent_span_id": row["parent_span_id"],
        "name": row["name"],
        "kind": int(row["kind"]),
        "start_ns": int(row["start_ns"]),
        "end_ns": int(row["end_ns"]),
        "status": row["status"],
        "status_message": row["status_message"],
        "attributes": json.loads(row["attributes"]),
        "resource": json.loads(row["resource"]),
    }


def content_row(content: dict[str, Any], received_at_ms: int | None = None) -> dict[str, Any]:
    return {
        "hash": content["hash"],
        "kind": content["kind"],
        "service_name": str(content.get("service") or ""),
        "sdk_name": str(content.get("sdk") or ""),
        "redacted": 1 if content.get("redacted") else 0,
        "bytes": int(content.get("bytes") or 0),
        "body": content["body"],
        "attributes": json.dumps(content["attributes"], sort_keys=True, separators=(",", ":")),
        "resource": json.dumps(content["resource"], sort_keys=True, separators=(",", ":")),
        "received_at_ms": received_at_ms if received_at_ms is not None else int(time.time() * 1000),
    }


def row_content(row: dict[str, Any]) -> dict[str, Any]:
    """Inverse of ``content_row``: the collector's in-memory content record."""
    return {
        "event_name": "aelio.content",
        "attributes": json.loads(row["attributes"]),
        "resource": json.loads(row["resource"]),
        "hash": row["hash"],
        "body": row["body"],
        "kind": row["kind"],
        "redacted": bool(row["redacted"]),
        "bytes": int(row["bytes"]),
        "sdk": row["sdk_name"] or None,
        "service": row["service_name"] or None,
    }


# -- background writer ----------------------------------------------------------------

class PersistWriter:
    """Batches accepted records into a store on its own thread.

    Ingestion never waits on the database: the collector acknowledges the SDK once the record is in
    memory, and the writer retries failed batches with backoff. Inserts are idempotent (spans keyed by
    trace/span ID, contents by hash), so a retried batch cannot create duplicates.
    """

    def __init__(self, store: TelemetryStore, url: str, *, max_queue: int = 100_000, batch: int = 500, interval_s: float = 0.25) -> None:
        self.store, self.backend = store, safe_url(url)
        self.batch, self.interval_s = batch, interval_s
        self.q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(max_queue)
        self.lock = threading.Lock()
        self.persisted = {"spans": 0, "contents": 0, "ingest": 0}
        self.errors = 0
        self.dropped = 0
        self.last_error: str | None = None
        self.inflight = 0
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="persist-writer", daemon=True)
        self.thread.start()

    def submit(self, table: str, row: dict[str, Any]) -> None:
        try:
            self.q.put_nowait((table, row))
        except queue.Full:
            with self.lock:
                self.dropped += 1

    def stats(self) -> dict[str, Any]:
        with self.lock:
            return {
                "backend": self.backend,
                "persisted_spans": self.persisted["spans"],
                "persisted_contents": self.persisted["contents"],
                "persisted_ingest": self.persisted["ingest"],
                "pending": self.q.qsize() + self.inflight,
                "errors": self.errors,
                "dropped": self.dropped,
                "last_error": self.last_error,
            }

    def flush(self, timeout_s: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self.lock:
                if self.q.qsize() == 0 and self.inflight == 0:
                    return True
            time.sleep(0.02)
        return False

    def close(self, timeout_s: float = 10.0) -> None:
        self.flush(timeout_s)
        self._stop.set()
        self.thread.join(timeout_s)
        self.store.close()

    def _take(self) -> list[tuple[str, dict[str, Any]]]:
        items: list[tuple[str, dict[str, Any]]] = []
        try:
            items.append(self.q.get(timeout=self.interval_s))
        except queue.Empty:
            return items
        with self.lock:
            self.inflight = 1
        while len(items) < self.batch:
            try:
                items.append(self.q.get_nowait())
            except queue.Empty:
                break
        with self.lock:
            self.inflight = len(items)
        return items

    def _run(self) -> None:
        while not self._stop.is_set():
            items = self._take()
            if not items:
                continue
            spans = [r for t, r in items if t == "spans"]
            contents = [r for t, r in items if t == "contents"]
            ingest = [r for t, r in items if t == "ingest"]
            backoff = 0.2
            while not self._stop.is_set():
                try:
                    # Contents first, so a span is never readable before the messages it references.
                    if contents:
                        self.store.insert_contents(contents)
                    if spans:
                        self.store.insert_spans(spans)
                    if ingest:
                        self.store.insert_ingest(ingest)
                    with self.lock:
                        self.persisted["contents"] += len(contents)
                        self.persisted["spans"] += len(spans)
                        self.persisted["ingest"] += len(ingest)
                        self.inflight = 0
                    break
                except Exception as exc:  # retry: the database may be starting or briefly unavailable
                    with self.lock:
                        self.errors += 1
                        self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2, 5.0)
