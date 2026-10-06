"""Independent verifier for scenario-runner artifacts.

    python -m aelio_sandbox.verify artifacts/weather --strict

Recomputes every count and link from the decoded records (spans.jsonl / contents.jsonl / provider-requests.jsonl)
instead of trusting the runner or collector summaries. Exit 0: all runs pass; 1: assertion failure; 2: unreadable or
missing artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from . import validate as V

ARTIFACTS = ("manifest.json", "summary.json", "spans.jsonl", "contents.jsonl", "provider-requests.jsonl", "agent-result.json", "failures.jsonl")
SECRET_MARKERS = ("sandbox-provider-key", "sandbox-aelio-key", "Bearer ")
PII_SENTINELS = ("alice@example.com", "+14155552671", "4111 1111 1111 1111", "4111111111111111")
COUNT_KEYS = ("unique_llm_spans", "unique_tool_spans", "unique_cases", "unique_message_records", "unique_tool_def_records", "intentionally_suppressed")


class SetupError(Exception):
    pass


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def content_hash(body: str) -> str:
    return "c_" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]


def _typed(value: Any) -> V.Typed:
    # Reconstruct types from decoded artifacts; never coerce bool to integer.
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("double", value)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, list):
        return ("array", [_typed(v) for v in value])
    return ("null", None)


def _schema_errors(spans: list[dict], contents: list[dict], capture: bool) -> list[str]:
    errors = []
    for i, span in enumerate(spans):
        try:
            typed = {k: _typed(v) for k, v in span["attributes"].items()}
            record = {**span, "attributes": typed,
                      "start_ns": int(span["start_ns"]), "end_ns": int(span["end_ns"])}
            found = V.validate_span(record)
            resource = span.get("resource", {})
            found += V.validate_resource({k: _typed(v) for k, v in resource.items()})
            if resource.get("aelio.content.capture") is not capture:
                found.append("resource content mode differs from manifest")
            errors.extend(f"span[{i}]: {e}" for e in found)
        except (TypeError, ValueError, KeyError, AttributeError):
            errors.append(f"span[{i}]: malformed decoded record")
    for i, content in enumerate(contents):
        try:
            # Older artifacts retained only these decoded content fields.
            attrs = content.get("attributes", {
                "aelio.content.hash": content["hash"], "aelio.content.kind": content["kind"],
                "aelio.content.redacted": content["redacted"], "aelio.content.bytes": content["bytes"],
                "aelio.schema_version": "0.2",
            })
            found = V.validate_content(content.get("event_name", "aelio.content"), _typed(content["body"]),
                                       {k: _typed(v) for k, v in attrs.items()})
            for field, key in (("hash", "aelio.content.hash"), ("kind", "aelio.content.kind"),
                               ("redacted", "aelio.content.redacted"), ("bytes", "aelio.content.bytes")):
                if content[field] != attrs.get(key):
                    found.append(f"{field}: differs from content attributes")
            if "resource" in content:
                found += V.validate_resource({k: _typed(v) for k, v in content["resource"].items()})
            errors.extend(f"content[{i}]: {e}" for e in found)
        except (TypeError, ValueError, KeyError, AttributeError):
            errors.append(f"content[{i}]: malformed decoded record")
    return errors


def _refs(span: dict[str, Any]) -> list[str]:
    a = span["attributes"]
    out = list(a.get("aelio.llm.input.messages", [])) + list(a.get("aelio.llm.output.messages", []))
    for key in ("aelio.llm.tool_defs", "aelio.tool.call.message", "aelio.tool.result.message"):
        if key in a:
            out.append(a[key])
    return out


def compute(spans: list[dict[str, Any]], contents: list[dict[str, Any]], requests: list[dict[str, Any]], capture: bool) -> dict[str, Any]:
    """Derive counts and integrity findings purely from decoded records."""
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    span_conflicts: list[str] = []
    for s in spans:
        key = (s["trace_id"], s["span_id"])
        if key in unique and unique[key] != s:
            span_conflicts.append(s["span_id"])
        unique.setdefault(key, s)
    spans = sorted(unique.values(), key=lambda s: (int(s["start_ns"]), s["span_id"]))
    by_id = {s["span_id"]: s for s in spans}

    bodies: dict[str, dict[str, Any]] = {}
    hash_errors: list[dict[str, Any]] = []
    for c in contents:
        h = c["hash"]
        if content_hash(c["body"]) != h:
            hash_errors.append({"hash": h, "error": "body does not hash to its content hash"})
        old = bodies.get(h)
        if old is not None and old["body"] != c["body"]:
            hash_errors.append({"hash": h, "error": "same hash, different bytes"})
        bodies.setdefault(h, c)

    referenced: set[str] = set()
    missing: set[str] = set()
    for s in spans:
        for h in _refs(s):
            referenced.add(h)
            if capture and h not in bodies:
                missing.add(h)
    suppressed = referenced if not capture else set()
    unreferenced = sorted(set(bodies) - referenced)

    link_errors: list[dict[str, Any]] = []
    case_traces: dict[str, set[str]] = {}
    trace_cases: dict[str, set[str]] = {}
    for s in spans:
        cid = s["attributes"].get("aelio.case.id")
        case_traces.setdefault(cid, set()).add(s["trace_id"])
        trace_cases.setdefault(s["trace_id"], set()).add(cid)
    for cid, traces in case_traces.items():
        if len(traces) != 1:
            link_errors.append({"case": cid, "error": f"case spans {len(traces)} trace ids"})
    for tid, cases in trace_cases.items():
        if len(cases) != 1:
            link_errors.append({"trace": tid, "error": f"trace carries {len(cases)} case ids"})

    for s in spans:
        a = s["attributes"]
        if a.get("aelio.span.kind") != "tool":
            continue
        call_id = a.get("aelio.tool.call_id")
        req = by_id.get(a.get("aelio.tool.requested_by", ""))
        if req is None:
            link_errors.append({"span_id": s["span_id"], "error": "requested_by span missing"})
        else:
            if req["trace_id"] != s["trace_id"] or req["attributes"].get("aelio.case.id") != a.get("aelio.case.id"):
                link_errors.append({"span_id": s["span_id"], "error": "tool span not in requester case/trace"})
            if a.get("aelio.tool.call.message") not in req["attributes"].get("aelio.llm.output.messages", []):
                link_errors.append({"span_id": s["span_id"], "error": "call message not among requester outputs"})
        for key, ptype in (("aelio.tool.call.message", "tool_call"), ("aelio.tool.result.message", "tool_result")):
            h = a.get(key)
            c = bodies.get(h) if h else None
            if c is None:
                continue
            parts = json.loads(c["body"]).get("parts", [])
            if not any(p.get("type") == ptype and p.get("id") == call_id for p in parts):
                link_errors.append({"span_id": s["span_id"], "error": f"{key} has no {ptype} part for {call_id}"})

    llm = [s for s in spans if s["attributes"].get("aelio.span.kind") == "llm"]
    served = sorted((r for r in requests if r.get("auth_ok")), key=lambda r: r["n"])
    usage_errors: list[dict[str, Any]] = []
    if len(llm) != len(served):
        usage_errors.append({"error": f"{len(llm)} llm spans for {len(served)} provider attempts"})
    else:
        for i, (s, r) in enumerate(zip(llm, served)):
            u, a = r.get("usage"), s["attributes"]
            if u is None:
                continue
            got = (a.get("aelio.usage.input_tokens"), a.get("aelio.usage.output_tokens"))
            if got != (u["input_tokens"], u["output_tokens"]):
                usage_errors.append({"attempt": i, "span_id": s["span_id"], "served": u, "recorded": list(got)})

    kinds = [s["attributes"].get("aelio.span.kind") for s in spans]
    return {
        "unique_llm_spans": kinds.count("llm"),
        "unique_tool_spans": kinds.count("tool"),
        "unique_cases": len(case_traces),
        "unique_message_records": sum(1 for h in referenced if bodies.get(h, {}).get("kind") == "message"),
        "unique_tool_def_records": sum(1 for h in referenced if bodies.get(h, {}).get("kind") == "tool_defs"),
        "intentionally_suppressed": len(suppressed),
        "missing_content": sorted(missing),
        "unreferenced_content": unreferenced,
        "hash_errors": hash_errors,
        "span_conflicts": span_conflicts,
        "link_errors": link_errors,
        "usage_errors": usage_errors,
    }


def verify_run(d: Path, strict: bool = False) -> dict[str, Any]:
    present = {name: (d / name).exists() for name in ARTIFACTS}
    for name in ("manifest.json", "agent-result.json", "spans.jsonl", "contents.jsonl"):
        if not present[name]:
            raise SetupError(f"{d}: missing {name}")
    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    agent = json.loads((d / "agent-result.json").read_text(encoding="utf-8"))
    spans = read_jsonl(d / "spans.jsonl")
    contents = read_jsonl(d / "contents.jsonl")
    requests = read_jsonl(d / "provider-requests.jsonl")
    capture = manifest["config"]["capture_content"]
    expect_fail = manifest["config"]["expect_export_failure"]
    failures: list[str] = []
    failures.extend(f"schema validation: {e}" for e in _schema_errors(spans, contents, capture))

    if strict:
        failures += [f"artifact missing: {n}" for n, ok in present.items() if not ok]

    result = agent.get("result") or {}
    if agent.get("exit_code") != 0:
        failures.append(f"agent exit code {agent.get('exit_code')}")
    exp = manifest.get("expected") or {}
    if "answer" in exp and result.get("answer") != exp["answer"]:
        failures.append(f"answer {result.get('answer')!r} != {exp['answer']!r}")
    if exp.get("host_exception") and not result.get("host_exception"):
        failures.append("expected provider error to reach the host unchanged")
    if not exp.get("host_exception") and result.get("host_exception"):
        failures.append(f"unexpected host exception {result.get('host_exception')}")
    flush = result.get("flush") or {}
    stats = result.get("stats") or {}
    if expect_fail:
        if flush.get("completed") is not False:
            failures.append("expected export failure but flush reported completed")
        if not (stats.get("export_failures", 0) > 0 or flush.get("failed_exports", 0) > 0 or flush.get("pending_exports", 0) > 0):
            failures.append("expected export failure was not reported in flush/stats")
    elif flush.get("completed") is not True:
        failures.append(f"flush incomplete: {flush}")

    computed = compute(spans, contents, requests, capture)
    if not expect_fail:
        for key in ("missing_content", "hash_errors", "span_conflicts", "link_errors", "usage_errors"):
            if computed[key]:
                failures.append(f"{key}: {json.dumps(computed[key])[:600]}")
        if strict and computed["unreferenced_content"]:
            failures.append(f"unreferenced content records: {computed['unreferenced_content'][:5]}")
        counts = exp.get("counts")
        if counts:
            for key, want in counts.items():
                if computed.get(key) != want:
                    failures.append(f"{key}: computed {computed.get(key)} expected {want}")
        if not capture and contents:
            failures.append(f"hashes-only run exported {len(contents)} content records")
        fault = manifest["config"].get("collector_fault")
        if fault and strict and stats.get("export_retries", 0) < 1:
            failures.append(f"collector fault {fault} did not cause an observed export retry")

    if present["summary.json"]:
        summary = json.loads((d / "summary.json").read_text(encoding="utf-8"))
        coll = summary.get("collector") or {}
        for key in ("validation_errors", "hash_conflicts", "span_conflicts"):
            if coll.get(key):
                failures.append(f"collector {key}: {json.dumps(coll[key])[:400]}")
        if strict:
            claimed = summary.get("computed") or {}
            for key in COUNT_KEYS:
                if claimed.get(key) != computed[key]:
                    failures.append(f"runner summary claims {key}={claimed.get(key)} but records give {computed[key]}")
            if summary.get("ok") is not (not summary.get("failures")):
                failures.append("runner summary ok flag inconsistent with its failures")

    for path in sorted(d.iterdir()):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            for marker in SECRET_MARKERS:
                if marker in text:
                    failures.append(f"secret marker {marker.strip()!r} found in {path.name}")
            if path.name in ("spans.jsonl", "contents.jsonl"):
                for s in PII_SENTINELS:
                    if s in text:
                        failures.append(f"PII sentinel found in {path.name}")

    return {"path": str(d), "language": manifest.get("language"), "api": manifest.get("api"), "ok": not failures, "failures": failures, "computed": computed}


def find_runs(root: Path) -> list[Path]:
    return sorted(p.parent for p in root.rglob("manifest.json"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify Aelio sandbox runner artifacts")
    ap.add_argument("path", type=Path)
    ap.add_argument("--strict", action="store_true", help="require every artifact, consistent runner claims and no unreferenced content")
    ap.add_argument("--json", action="store_true", help="print machine-readable results")
    args = ap.parse_args(argv)
    try:
        runs = find_runs(args.path) if args.path.is_dir() else []
        if not runs:
            raise SetupError(f"no runs (manifest.json) under {args.path}")
        results = [verify_run(r, args.strict) for r in runs]
    except (SetupError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"verify setup failure: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(results, indent=1, sort_keys=True))
    else:
        for r in results:
            c = r["computed"]
            counts = " ".join(f"{k.removeprefix('unique_')}={c[k]}" for k in COUNT_KEYS)
            print(f"{'PASS' if r['ok'] else 'FAIL'} {r['language']}/{r['api']}: {counts}")
            for f in r["failures"]:
                print(f"    - {f}")
    ok = all(r["ok"] for r in results)
    print(f"{sum(r['ok'] for r in results)}/{len(results)} runs passed{' (strict)' if args.strict else ''}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
