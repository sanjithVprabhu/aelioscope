"""SQLite backend (stdlib): zero-setup persistence and the reference for the shared table layout."""

from __future__ import annotations

import sqlite3
import threading
from typing import Any
from urllib.parse import unquote, urlsplit

from . import CONTENT_COLUMNS, INGEST_COLUMNS, SPAN_COLUMNS, SPAN_COLUMNS_ADDED, StoreError

SCHEMA = """
CREATE TABLE IF NOT EXISTS aelio_spans (
    trace_id TEXT NOT NULL, span_id TEXT NOT NULL, parent_span_id TEXT NOT NULL, name TEXT NOT NULL,
    kind INTEGER NOT NULL, start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL, duration_ms REAL NOT NULL,
    status TEXT NOT NULL, status_message TEXT NOT NULL, service_name TEXT NOT NULL, span_kind TEXT NOT NULL,
    llm_provider TEXT NOT NULL, llm_api TEXT NOT NULL, llm_model TEXT NOT NULL, tool_name TEXT NOT NULL,
    session_id TEXT NOT NULL, case_key TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
    attributes TEXT NOT NULL, resource TEXT NOT NULL, received_at_ms INTEGER NOT NULL,
    capture_layer TEXT NOT NULL DEFAULT '', step_name TEXT NOT NULL DEFAULT '', step_parent TEXT NOT NULL DEFAULT '',
    workflow_name TEXT NOT NULL DEFAULT '', workflow_role TEXT NOT NULL DEFAULT '', workflow_outcome TEXT NOT NULL DEFAULT '',
    service_tier TEXT NOT NULL DEFAULT '', charge_usd REAL, user_hash TEXT NOT NULL DEFAULT '',
    tool_values TEXT NOT NULL DEFAULT '', gate_decision TEXT NOT NULL DEFAULT '', gate_rule_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (trace_id, span_id)
);
CREATE INDEX IF NOT EXISTS aelio_spans_service ON aelio_spans (service_name, start_ns);
CREATE TABLE IF NOT EXISTS aelio_contents (
    hash TEXT PRIMARY KEY, kind TEXT NOT NULL, service_name TEXT NOT NULL, sdk_name TEXT NOT NULL,
    redacted INTEGER NOT NULL, bytes INTEGER NOT NULL, body TEXT NOT NULL, attributes TEXT NOT NULL,
    resource TEXT NOT NULL, received_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS aelio_ingest (
    received_at_ms INTEGER NOT NULL, signal TEXT NOT NULL, http_status INTEGER NOT NULL, service_name TEXT NOT NULL,
    sdk_name TEXT NOT NULL, sdk_version TEXT NOT NULL, instance_id TEXT NOT NULL, received INTEGER NOT NULL,
    accepted INTEGER NOT NULL, duplicates INTEGER NOT NULL, rejected INTEGER NOT NULL, error TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS aelio_ingest_service ON aelio_ingest (service_name, received_at_ms);
"""


class SQLiteStore:
    def __init__(self, url: str) -> None:
        path = unquote(urlsplit(url).path)
        if url.startswith("sqlite:///:memory:"):
            path = ":memory:"
        if not path:
            raise StoreError("sqlite URL needs a path, e.g. sqlite:///tmp/aelio.db")
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")

    def ensure_schema(self) -> None:
        with self.lock:
            self.db.executescript(SCHEMA)
            have = {r[1] for r in self.db.execute("PRAGMA table_info(aelio_spans)")}
            for col in SPAN_COLUMNS_ADDED:
                if col not in have:
                    decl = "REAL" if col == "charge_usd" else "TEXT NOT NULL DEFAULT ''"
                    self.db.execute(f"ALTER TABLE aelio_spans ADD COLUMN {col} {decl}")
            self.db.commit()

    def _insert(self, table: str, columns: tuple[str, ...], rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        sql = f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})"
        with self.lock, self.db:
            self.db.executemany(sql, [tuple(r[c] for c in columns) for r in rows])

    def insert_spans(self, rows: list[dict[str, Any]]) -> None:
        self._insert("aelio_spans", SPAN_COLUMNS, rows)

    def insert_contents(self, rows: list[dict[str, Any]]) -> None:
        self._insert("aelio_contents", CONTENT_COLUMNS, rows)

    def insert_ingest(self, rows: list[dict[str, Any]]) -> None:
        self._insert("aelio_ingest", INGEST_COLUMNS, rows)

    def _select(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    def fetch_spans(self, service: str | None = None) -> list[dict[str, Any]]:
        cols = ", ".join(SPAN_COLUMNS)
        if service:
            return self._select(f"SELECT {cols} FROM aelio_spans WHERE service_name = ? ORDER BY start_ns, span_id", (service,))
        return self._select(f"SELECT {cols} FROM aelio_spans ORDER BY start_ns, span_id")

    def fetch_contents(self) -> list[dict[str, Any]]:
        return self._select(f"SELECT {', '.join(CONTENT_COLUMNS)} FROM aelio_contents ORDER BY hash")

    def fetch_ingest(self) -> list[dict[str, Any]]:
        return self._select(f"SELECT {', '.join(INGEST_COLUMNS)} FROM aelio_ingest ORDER BY received_at_ms")

    def counts(self) -> dict[str, int]:
        r = self._select("SELECT (SELECT count(*) FROM aelio_spans) AS spans, (SELECT count(*) FROM aelio_contents) AS contents")[0]
        return {"spans": int(r["spans"]), "contents": int(r["contents"])}

    def close(self) -> None:
        with self.lock:
            self.db.close()
