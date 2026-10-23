"""ClickHouse backend over the HTTP interface (no driver dependency)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import CONTENT_COLUMNS, INGEST_COLUMNS, SPAN_COLUMNS, StoreError

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

SPANS_DDL = """
CREATE TABLE IF NOT EXISTS aelio_spans (
    trace_id        String,
    span_id         String,
    parent_span_id  String,
    name            String,
    kind            UInt8,
    start_ns        UInt64,
    end_ns          UInt64,
    duration_ms     Float64,
    status          LowCardinality(String),
    status_message  String,
    service_name    LowCardinality(String),
    span_kind       LowCardinality(String),
    llm_provider    LowCardinality(String),
    llm_api         LowCardinality(String),
    llm_model       LowCardinality(String),
    tool_name       String,
    session_id      String,
    case_key        String,
    input_tokens    Nullable(UInt64),
    output_tokens   Nullable(UInt64),
    attributes      String CODEC(ZSTD(3)),
    resource        String CODEC(ZSTD(3)),
    received_at_ms  UInt64,
    capture_layer   LowCardinality(String),
    step_name       String,
    step_parent     String,
    workflow_name   LowCardinality(String),
    workflow_role   LowCardinality(String),
    workflow_outcome LowCardinality(String),
    service_tier    LowCardinality(String),
    charge_usd      Nullable(Float64),
    user_hash       String,
    tool_values     String,
    gate_decision   LowCardinality(String),
    gate_rule_id    LowCardinality(String)
) ENGINE = ReplacingMergeTree
ORDER BY (service_name, trace_id, span_id)
"""

SPANS_MIGRATIONS = [
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS capture_layer LowCardinality(String)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS step_name String",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS step_parent String",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS workflow_name LowCardinality(String)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS workflow_role LowCardinality(String)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS workflow_outcome LowCardinality(String)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS service_tier LowCardinality(String)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS charge_usd Nullable(Float64)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS user_hash String",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS tool_values String",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS gate_decision LowCardinality(String)",
    "ALTER TABLE aelio_spans ADD COLUMN IF NOT EXISTS gate_rule_id LowCardinality(String)",
]

INGEST_DDL = """
CREATE TABLE IF NOT EXISTS aelio_ingest (
    received_at_ms  UInt64,
    signal          LowCardinality(String),
    http_status     UInt16,
    service_name    LowCardinality(String),
    sdk_name        LowCardinality(String),
    sdk_version     LowCardinality(String),
    instance_id     String,
    received        UInt32,
    accepted        UInt32,
    duplicates      UInt32,
    rejected        UInt32,
    error           String
) ENGINE = MergeTree
ORDER BY (service_name, received_at_ms)
"""

CONTENTS_DDL = """
CREATE TABLE IF NOT EXISTS aelio_contents (
    hash            String,
    kind            LowCardinality(String),
    service_name    LowCardinality(String),
    sdk_name        LowCardinality(String),
    redacted        UInt8,
    bytes           UInt32,
    body            String CODEC(ZSTD(3)),
    attributes      String CODEC(ZSTD(3)),
    resource        String CODEC(ZSTD(3)),
    received_at_ms  UInt64
) ENGINE = ReplacingMergeTree
ORDER BY hash
"""


class ClickHouseStore:
    def __init__(self, url: str, timeout_s: float = 10.0) -> None:
        p = urllib.parse.urlsplit(url)
        if not p.hostname:
            raise StoreError("clickhouse URL needs a host, e.g. clickhouse://user:pass@127.0.0.1:8123/aelio")
        scheme = "https" if p.scheme == "clickhouses" else "http"
        self.base = f"{scheme}://{p.hostname}:{p.port or (8443 if scheme == 'https' else 8123)}/"
        self.database = p.path.strip("/") or "default"
        if not _IDENT.match(self.database):
            raise StoreError("clickhouse database name must be a plain identifier")
        self.headers = {
            "X-ClickHouse-User": urllib.parse.unquote(p.username or "default"),
            "X-ClickHouse-Key": urllib.parse.unquote(p.password or ""),
        }
        self.timeout_s = timeout_s
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, query: str, body: bytes | None = None, params: dict[str, str] | None = None, database: bool = True) -> bytes:
        qs = {"query": query, "output_format_json_quote_64bit_integers": "0", **{f"param_{k}": v for k, v in (params or {}).items()}}
        if database:
            qs["database"] = self.database
        req = urllib.request.Request(self.base + "?" + urllib.parse.urlencode(qs), data=body if body is not None else b"", headers=self.headers, method="POST")
        try:
            with self.opener.open(req, timeout=self.timeout_s) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            raise StoreError(f"ClickHouse HTTP {exc.code}: {exc.read().decode('utf-8', 'replace').strip()[:300]}") from None
        except OSError as exc:
            raise StoreError(f"ClickHouse unreachable at {self.base}: {exc}") from None

    def _select(self, query: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        out = self._request(query + " FORMAT JSONEachRow", params=params)
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def _insert(self, table: str, columns: tuple[str, ...], rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        body = "\n".join(json.dumps({c: r[c] for c in columns}, separators=(",", ":")) for r in rows).encode("utf-8")
        self._request(f"INSERT INTO {table} ({', '.join(columns)}) FORMAT JSONEachRow", body)

    def ensure_schema(self) -> None:
        self._request(f"CREATE DATABASE IF NOT EXISTS {self.database}", database=False)
        self._request(SPANS_DDL)
        for m in SPANS_MIGRATIONS:
            self._request(m)
        self._request(CONTENTS_DDL)
        self._request(INGEST_DDL)

    def insert_spans(self, rows: list[dict[str, Any]]) -> None:
        self._insert("aelio_spans", SPAN_COLUMNS, rows)

    def insert_contents(self, rows: list[dict[str, Any]]) -> None:
        self._insert("aelio_contents", CONTENT_COLUMNS, rows)

    def insert_ingest(self, rows: list[dict[str, Any]]) -> None:
        self._insert("aelio_ingest", INGEST_COLUMNS, rows)

    # FINAL collapses rows that were inserted more than once (retries, re-imports) to one per key.
    def fetch_spans(self, service: str | None = None) -> list[dict[str, Any]]:
        where = "WHERE service_name = {service:String}" if service else ""
        return self._select(f"SELECT {', '.join(SPAN_COLUMNS)} FROM aelio_spans FINAL {where} ORDER BY start_ns, span_id", {"service": service} if service else None)

    def fetch_contents(self) -> list[dict[str, Any]]:
        return self._select(f"SELECT {', '.join(CONTENT_COLUMNS)} FROM aelio_contents FINAL ORDER BY hash")

    def fetch_ingest(self) -> list[dict[str, Any]]:
        return self._select(f"SELECT {', '.join(INGEST_COLUMNS)} FROM aelio_ingest ORDER BY received_at_ms")

    def counts(self) -> dict[str, int]:
        rows = self._select("SELECT (SELECT count() FROM aelio_spans FINAL) AS spans, (SELECT count() FROM aelio_contents FINAL) AS contents")
        return {"spans": int(rows[0]["spans"]), "contents": int(rows[0]["contents"])}

    def close(self) -> None:
        pass
