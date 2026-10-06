#!/usr/bin/env python3
"""Cross-language parity (AC-PAR-01) over scenario-runner artifacts.

    python scripts/compare_parity.py artifacts/weather

For every API with both python/ and node/ runs: canonical content bodies and hash sets must be equal, and the
normalized semantic fields of each LLM/tool span must match position by position. Span/trace/case IDs and timestamps
are compared structurally (same linkage shape), never literally. Exit 0 equal, 1 differences, 2 missing artifacts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

LLM_FIELDS = (
    "aelio.llm.provider", "aelio.llm.api", "aelio.llm.request.model", "aelio.llm.response.model", "aelio.llm.response.id",
    "aelio.llm.request.stream", "aelio.llm.request.max_tokens", "aelio.llm.input.messages", "aelio.llm.output.messages",
    "aelio.llm.tool_defs", "aelio.llm.tool_calls.count", "aelio.llm.finish_reason", "aelio.llm.finish_reason.raw",
    "aelio.llm.response.status", "aelio.llm.retry.attempt", "aelio.case.chain.parent", "aelio.case.chain.self",
    "aelio.case.source", "aelio.capture.partial", "aelio.capture.reason", "aelio.usage.status", "aelio.usage.input_tokens",
    "aelio.usage.output_tokens", "aelio.usage.cache_read_tokens", "aelio.usage.reasoning_tokens", "http.response.status_code",
    "error.type", "server.address",
)
TOOL_FIELDS = (
    "aelio.tool.name", "aelio.tool.call_id", "aelio.tool.call.message", "aelio.tool.result.message", "aelio.tool.result.status",
    "aelio.tool.result.is_error", "aelio.tool.result.reason", "aelio.case.source",
)
# Values that legitimately differ by implementation language (documented in the support matrix).
LANGUAGE_SPECIFIC = {"error.type"}


def _jsonl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def _shape(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace IDs with positional indices so linkage can be compared without literal ID equality."""
    spans = sorted(spans, key=lambda s: (s["attributes"]["aelio.span.kind"] != "llm", int(s["start_ns"]), s["attributes"].get("aelio.tool.call_id", "")))
    idx = {s["span_id"]: i for i, s in enumerate(spans)}
    cases: dict[str, int] = {}
    out = []
    for s in spans:
        a = s["attributes"]
        kind = a["aelio.span.kind"]
        fields = LLM_FIELDS if kind == "llm" else TOOL_FIELDS
        row = {"kind": kind, "case": cases.setdefault(a.get("aelio.case.id"), len(cases)), "status": s["status"], "parent": idx.get(s["parent_span_id"])}
        row.update({f: a.get(f) for f in fields if f not in LANGUAGE_SPECIFIC})
        if kind == "tool":
            row["requested_by"] = idx.get(a.get("aelio.tool.requested_by"))
        out.append(row)
    return out


def compare(root: Path) -> dict[str, Any]:
    report: dict[str, Any] = {"apis": {}, "ok": True}
    apis = sorted({p.name for lang in ("python", "node") for p in (root / lang).glob("*") if p.is_dir()})
    if not apis:
        raise FileNotFoundError(f"no python/ or node/ runs under {root}")
    for api in apis:
        py, nd = root / "python" / api, root / "node" / api
        if not (py / "spans.jsonl").exists() or not (nd / "spans.jsonl").exists():
            report["apis"][api] = {"ok": False, "diffs": ["missing python or node run"]}
            report["ok"] = False
            continue
        diffs: list[str] = []
        pc = {c["hash"]: c["body"] for c in _jsonl(py / "contents.jsonl")}
        nc = {c["hash"]: c["body"] for c in _jsonl(nd / "contents.jsonl")}
        for h in sorted(set(pc) ^ set(nc)):
            side = "python" if h in pc else "node"
            diffs.append(f"content {h} only in {side}: {(pc.get(h) or nc.get(h))[:160]}")
        for h in sorted(set(pc) & set(nc)):
            if pc[h] != nc[h]:
                diffs.append(f"content {h}: canonical bodies differ")
        ps, ns = _shape(_jsonl(py / "spans.jsonl")), _shape(_jsonl(nd / "spans.jsonl"))
        if len(ps) != len(ns):
            diffs.append(f"span count python={len(ps)} node={len(ns)}")
        for i, (a, b) in enumerate(zip(ps, ns)):
            for k in sorted(set(a) | set(b)):
                if a.get(k) != b.get(k):
                    diffs.append(f"span[{i}] {a.get('kind')} {k}: python={a.get(k)!r} node={b.get(k)!r}")
        pr, nr = (json.loads((d / "agent-result.json").read_text())["result"] for d in (py, nd))
        if pr.get("answer") != nr.get("answer"):
            diffs.append(f"answer python={pr.get('answer')!r} node={nr.get('answer')!r}")
        report["apis"][api] = {"ok": not diffs, "diffs": diffs, "content_records": len(pc), "spans": len(ps)}
        report["ok"] = report["ok"] and not diffs
    return report


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: compare_parity.py ARTIFACT_DIR", file=sys.stderr)
        return 2
    root = Path(argv[0])
    try:
        report = compare(root)
    except (OSError, ValueError, KeyError) as exc:
        print(f"parity setup failure: {exc}", file=sys.stderr)
        return 2
    (root / "parity.json").write_text(json.dumps(report, indent=1, sort_keys=True))
    for api, r in report["apis"].items():
        print(f"{'EQUAL' if r['ok'] else 'DIFF '} {api}: {r.get('content_records')} content records, {r.get('spans')} spans")
        for d in r["diffs"][:40]:
            print(f"    - {d}")
    print(f"parity {'OK' if report['ok'] else 'FAILED'} -> {root / 'parity.json'}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
