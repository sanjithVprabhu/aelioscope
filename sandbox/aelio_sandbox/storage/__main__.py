"""Inspect or fill a telemetry store from the command line.

    python -m aelio_sandbox.storage URL init                      # create tables
    python -m aelio_sandbox.storage URL stats                     # row counts
    python -m aelio_sandbox.storage URL spans [--service NAME] [--limit N]
    python -m aelio_sandbox.storage URL copy-from http://127.0.0.1:4318   # import a running collector's records

URL is clickhouse://user:pass@host:8123/db or sqlite:///path.db (env AELIO_COLLECTOR_STORE if omitted as "-").
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

from . import content_row, open_store, safe_url, span_row


def _get(url: str) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=30) as r:
        return json.loads(r.read())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Aelio sandbox telemetry store")
    ap.add_argument("url", help='store URL, or "-" for $AELIO_COLLECTOR_STORE')
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("stats")
    sp = sub.add_parser("spans")
    sp.add_argument("--service")
    sp.add_argument("--limit", type=int, default=20)
    cp = sub.add_parser("copy-from")
    cp.add_argument("collector", help="base URL of a running sandbox collector")
    a = ap.parse_args(argv)

    url = os.environ.get("AELIO_COLLECTOR_STORE", "") if a.url == "-" else a.url
    store = open_store(url)
    try:
        store.ensure_schema()
        if a.cmd == "init":
            print(f"schema ready in {safe_url(url)}")
        elif a.cmd == "stats":
            print(json.dumps({"store": safe_url(url), **store.counts()}))
        elif a.cmd == "spans":
            for r in store.fetch_spans(a.service)[-a.limit:]:
                print(json.dumps({k: r[k] for k in ("start_ns", "service_name", "span_kind", "llm_model", "tool_name", "duration_ms", "input_tokens", "output_tokens", "trace_id", "span_id")}))
        elif a.cmd == "copy-from":
            base = a.collector.rstrip("/")
            spans = _get(f"{base}/debug/records?kind=spans&limit=1000000")["items"]
            contents = _get(f"{base}/debug/records?kind=contents&limit=1000000")["items"]
            store.insert_contents([content_row(c) for c in contents])
            store.insert_spans([span_row(s) for s in spans])
            print(json.dumps({"copied_spans": len(spans), "copied_contents": len(contents), **store.counts()}))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
