"""Emit Python SDK reference outputs for a JSON corpus on stdin (used by the Node cross-language parity tests).

Input:  {"redact": [str], "requests": [{"api", "body"}], "responses": [{"api", "obj"}], "canonical": [str]}
Output: same keys with Python results.
"""

from __future__ import annotations

import json
import sys

from aelio import providers as P
from aelio.canonical import CanonicalError, canonicalize, strict_loads
from aelio.redact import default_redact, make_redactor


def _content(c: P.Content) -> dict:
    return {"kind": c.kind, "body": c.body, "hash": c.hash, "redacted": c.redacted, "role": c.role, "match": c.match}


def _typed(v: object) -> object:
    """Type-tagged tree of a json.loads result (ints vs floats, float repr, key order, duplicate-key outcome)."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, int):
        return {"int": str(v)}
    if isinstance(v, float):
        return {"float": repr(v)}
    if isinstance(v, list):
        return [_typed(x) for x in v]
    return {"obj": [[k, _typed(x)] for k, x in v.items()]}


def _loads(text: str) -> object:
    try:
        return {"ok": _typed(json.loads(text))}
    except ValueError:
        return {"error": True}


def main() -> None:
    corpus = json.load(sys.stdin)
    out: dict = {"redact": [default_redact(s) for s in corpus.get("redact", [])], "requests": [], "responses": [], "canonical": [], "loads": [_loads(t) for t in corpus.get("loads", [])]}
    for r in corpus.get("requests", []):
        n = P.Normalizer(make_redactor("default", None))
        pr = P.parse_request(r["api"], r["body"].encode("utf-8"), n)
        out["requests"].append({
            "ok": pr.ok, "reason": pr.reason, "model": pr.model, "stream": pr.stream, "n": pr.n,
            "temperature": pr.temperature, "top_p": pr.top_p, "max_tokens": pr.max_tokens, "tool_choice": pr.tool_choice,
            "previous_response_id": pr.previous_response_id,
            "inputs": [_content(c) for c in pr.inputs], "tool_defs": _content(pr.tool_defs) if pr.tool_defs else None,
        })
    for r in corpus.get("responses", []):
        n = P.Normalizer(make_redactor("default", None))
        pr = P.parse_response_obj(r["api"], json.loads(r["text"]) if r.get("text") else r["obj"], n)
        out["responses"].append({
            "outputs": [_content(c) for c in pr.outputs], "alternatives": [_content(c) for c in pr.alternatives],
            "tool_calls": [list(t) for t in pr.tool_calls], "tool_call_count": pr.tool_call_count, "finish_reason": pr.finish_reason,
            "finish_raw": pr.finish_raw, "usage": pr.usage, "usage_raw": pr.usage_raw, "partial": pr.partial, "reason": pr.reason,
            "response_id": pr.response_id, "response_model": pr.response_model, "status": pr.status,
        })
    for s in corpus.get("canonical", []):
        try:
            out["canonical"].append(canonicalize(strict_loads(s)))
        except (CanonicalError, ValueError):
            out["canonical"].append(None)
    json.dump(out, sys.stdout, ensure_ascii=True)


if __name__ == "__main__":
    main()
