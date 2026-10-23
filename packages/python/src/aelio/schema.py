"""Registry-driven validation of Aelio records before they enter an exporter queue.

Attribute values are plain Python values: str, bool, int, float, list. Use
`from_typed` to convert the language-neutral typed fixture form
({"int": 5}, {"double": 0.5}, {"string": "x"}, {"bool": true}, {"array": [...]}, {"null": true}).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from . import contract
from .canonical import CanonicalError, canonicalize, content_hash, strict_loads

_F = contract.fields()
_PAT = {k: re.compile(v) for k, v in _F["patterns"].items()}
_ENUMS = {k: set(v) for k, v in _F["enums"].items()}
SCHEMA_VERSION = _F["schema_version"]


def from_typed(v: Any) -> Any:
    if not isinstance(v, dict) or len(v) != 1:
        raise ValueError("typed value must have exactly one key")
    (t, x), = v.items()
    if t == "array":
        return [from_typed(i) for i in x]
    if t == "null":
        return None
    if t == "double":
        return float(x)
    if t == "int":
        return int(x)
    return x


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _type_ok(spec: dict[str, Any], v: Any) -> str | None:
    t = spec["type"]
    if v is None:
        return "null value"
    if t == "string":
        ok = isinstance(v, str)
    elif t == "bool":
        ok = isinstance(v, bool)
    elif t == "int":
        ok = _is_int(v)
    elif t == "number":
        ok = (_is_int(v) or isinstance(v, float)) and not isinstance(v, bool) and math.isfinite(v)
    elif t == "content_hash":
        ok = isinstance(v, str) and bool(_PAT["content_hash"].match(v))
    elif t == "chain_hash":
        ok = isinstance(v, str) and bool(_PAT["chain_hash"].match(v))
    elif t == "content_hash_array":
        ok = isinstance(v, list) and all(isinstance(i, str) and _PAT["content_hash"].match(i) for i in v)
    elif t == "chain_hash_array":
        ok = isinstance(v, list) and all(isinstance(i, str) and _PAT["chain_hash"].match(i) for i in v)
    elif t == "span_id_hex":
        ok = isinstance(v, str) and bool(_PAT["span_id"].match(v)) and v != "0" * 16
    elif t == "case_id":
        ok = isinstance(v, str) and bool(_PAT["trace_id"].match(v)) and v != "0" * 32
    elif t == "json_string":
        ok = isinstance(v, str)
        if ok:
            try:
                ok = canonicalize(strict_loads(v)) == v
            except (CanonicalError, ValueError):
                ok = False
    else:
        return f"unknown registry type {t}"
    if not ok:
        return f"expected {t}"
    if "enum" in spec and v not in _ENUMS[spec["enum"]]:
        return "value not in enum"
    if "pattern" in spec and not _PAT[spec["pattern"]].match(v):
        return f"must match {spec['pattern']} pattern"
    if "const" in spec and v != spec["const"]:
        return f"must equal {spec['const']}"
    if "min" in spec and isinstance(v, (int, float)) and v < spec["min"]:
        return f"below minimum {spec['min']}"
    if "max" in spec and isinstance(v, (int, float)) and v > spec["max"]:
        return f"above maximum {spec['max']}"
    return None


_FORBIDDEN = tuple(_F["forbidden_prefixes"])
_SPAN_REGS = {
    kind: {**_F["span_common"], **(_F[kind] if kind in ("llm", "tool") else {})} for kind in ("llm", "tool", None)
}
_MANUAL_KINDS = _ENUMS["manual_span_kind"]


def _forbidden(key: str) -> bool:
    return key.startswith(_FORBIDDEN)


def validate_resource(attrs: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    reg = _F["resource"]
    for key, v in attrs.items():
        if _forbidden(key):
            errs.append(f"{key}: forbidden derived field")
            continue
        spec = reg.get(key)
        if spec is None:
            errs.append(f"{key}: unknown resource attribute")
            continue
        e = _type_ok(spec, v)
        if e:
            errs.append(f"{key}: {e}")
    for key, spec in reg.items():
        if spec.get("required") and key not in attrs:
            errs.append(f"{key}: required")
    return errs


def validate_span(span: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    attrs: dict[str, Any] = span.get("attributes") or {}
    tid, sid = span.get("trace_id", ""), span.get("span_id", "")
    if not (isinstance(tid, str) and _PAT["trace_id"].match(tid) and tid != "0" * 32):
        errs.append("trace_id: must be nonzero 32 lowercase hex")
    if not (isinstance(sid, str) and _PAT["span_id"].match(sid) and sid != "0" * 16):
        errs.append("span_id: must be nonzero 16 lowercase hex")
    if span.get("parent_span_id"):
        errs.append("parent_span_id: Aelio spans must be roots")
    start, end = span.get("start_ns"), span.get("end_ns")
    if not (_is_int(start) and _is_int(end) and start > 0):
        errs.append("timestamps: integer nanoseconds required")
    elif end < start:
        errs.append("timestamps: end before start")
    status = span.get("status", "UNSET")
    if status not in ("UNSET", "ERROR"):
        errs.append("status: must be UNSET or ERROR")

    kind = attrs.get("aelio.span.kind")
    layer = attrs.get("aelio.capture.layer")
    reg = _SPAN_REGS[kind if kind in ("llm", "tool") else None]
    for key, v in attrs.items():
        if _forbidden(key):
            errs.append(f"{key}: forbidden derived field")
            continue
        spec = reg.get(key)
        if spec is None:
            errs.append(f"{key}: not allowed on {kind or 'unknown'} span")
            continue
        if spec.get("reserved"):
            errs.append(f"{key}: reserved, not emitted in this release")
            continue
        if "layer" in spec and spec["layer"] != layer:
            errs.append(f"{key}: only allowed on {spec['layer']} spans")
            continue
        e = _type_ok(spec, v)
        if e:
            errs.append(f"{key}: {e}")
    for key, spec in reg.items():
        needed = (spec.get("required") and spec.get("layer", layer) == layer) or ("required_on" in spec and spec["required_on"] == layer)
        if needed and key not in attrs:
            errs.append(f"{key}: required")
    if errs:
        return errs
    errs.extend(_cross(span, attrs, kind, status))
    return errs


def _cross(span: dict[str, Any], a: dict[str, Any], kind: str, status: str) -> list[str]:
    e: list[str] = []
    if a["aelio.case.id"] != span["trace_id"]:
        e.append("aelio.case.id: must equal trace_id")
    if (status == "ERROR") != ("error.type" in a):
        e.append("error.type: required exactly when status is ERROR")
    if a["aelio.capture.partial"] != ("aelio.capture.reason" in a):
        e.append("aelio.capture.reason: present exactly when capture.partial is true")
    src = a["aelio.case.source"]
    if "aelio.case.key" in a and src != "explicit":
        e.append("aelio.case.key: only allowed with explicit case source")
    if src == "explicit" and a["aelio.case.confidence"] != 1:
        e.append("aelio.case.confidence: explicit requires 1.0")
    if src == "ambiguous" and a["aelio.case.confidence"] != 0:
        e.append("aelio.case.confidence: ambiguous requires 0.0")
    layer = a["aelio.capture.layer"]
    if layer == "manual":
        if kind not in _MANUAL_KINDS:
            e.append("aelio.span.kind: llm spans are wire-captured only")
        if a["aelio.timing.source"] != "measured":
            e.append("aelio.timing.source: manual spans are measured")
        if kind == "tool" and "aelio.step.name" in a:
            e.append("aelio.step.name: manual tool spans are named by aelio.tool.name")
        if kind != "tool" and "aelio.step.name" not in a:
            e.append("aelio.step.name: required on manual spans")
    elif kind not in ("llm", "tool"):
        e.append(f"aelio.span.kind: {kind} spans are manual only")
    e.extend(_workflow(a, kind, layer, status))
    e.extend(_gate(a, status))
    if kind == "llm":
        if a["aelio.timing.source"] != "measured":
            e.append("aelio.timing.source: llm spans are measured")
        partial = a["aelio.capture.partial"]
        if not a["aelio.llm.input.messages"] and not partial:
            e.append("aelio.llm.input.messages: empty only when partial")
        if status == "UNSET" and not partial and "aelio.llm.output.messages" not in a:
            e.append("aelio.llm.output.messages: required on successful complete response")
        usage_keys = [k for k in a if k.startswith("aelio.usage.") and k != "aelio.usage.status"]
        if a["aelio.usage.status"] == "absent" and usage_keys:
            e.append("aelio.usage: absent status forbids usage fields")
        if a["aelio.usage.status"] == "reported":
            if "aelio.usage.raw" not in a:
                e.append("aelio.usage.raw: required when usage reported")
            if partial:
                e.append("aelio.usage.status: partial captures must not report usage")
        if "aelio.llm.ttft_ms" in a and not a["aelio.llm.request.stream"]:
            e.append("aelio.llm.ttft_ms: only allowed on streaming requests")
        if ("aelio.llm.retry.attempt" in a) != ("aelio.llm.retry.source" in a):
            e.append("aelio.llm.retry.source: required exactly with retry.attempt")
    elif kind == "tool" and layer == "wire":
        if a["aelio.timing.source"] != "reconstructed":
            e.append("aelio.timing.source: wire tool spans are reconstructed")
        for k in ("http.response.status_code",):
            if k in a:
                e.append(f"{k}: not allowed on tool spans")
        st = a["aelio.tool.result.status"]
        if st == "observed":
            if "aelio.tool.result.message" not in a:
                e.append("aelio.tool.result.message: required when observed")
            if "aelio.tool.result.reason" in a:
                e.append("aelio.tool.result.reason: only when not_observed")
            if a.get("aelio.tool.result.is_error") is True and (status != "ERROR" or a.get("error.type") != "tool_result_error"):
                e.append("aelio.tool.result.is_error: true requires ERROR with error.type=tool_result_error")
        else:
            for k in ("aelio.tool.result.message", "aelio.tool.result.is_error"):
                if k in a:
                    e.append(f"{k}: not allowed when not_observed")
            if "aelio.tool.result.reason" not in a:
                e.append("aelio.tool.result.reason: required when not_observed")
            if status != "UNSET":
                e.append("status: not_observed tool spans stay UNSET")
    return e


def _gate(a: dict[str, Any], status: str) -> list[str]:
    e: list[str] = []
    decision = a.get("aelio.gate.decision")
    if decision is None:
        if any(k.startswith("aelio.gate.") for k in a):
            e.append("aelio.gate.decision: required with any aelio.gate field")
        return e
    if (decision in ("warn", "block")) != ("aelio.gate.rule_id" in a):
        e.append("aelio.gate.rule_id: present exactly when the gate warned or blocked")
    if decision == "block" and (status != "ERROR" or a.get("error.type") != "gate_blocked"):
        e.append("aelio.gate.decision: block requires ERROR with error.type=gate_blocked")
    if "aelio.gate.policy_version" not in a:
        e.append("aelio.gate.policy_version: required with a gate decision")
    return e


def _workflow(a: dict[str, Any], kind: str, layer: str, status: str) -> list[str]:
    e: list[str] = []
    role, outcome = a.get("aelio.workflow.role"), a.get("aelio.workflow.outcome")
    if (role or outcome) and "aelio.workflow.name" not in a:
        e.append("aelio.workflow.name: required with workflow.role or workflow.outcome")
    if (role or outcome) and kind != "tool":
        e.append("aelio.workflow.role: only on tool spans")
    if (outcome is not None) != (role == "terminal"):
        e.append("aelio.workflow.outcome: present exactly on terminal workflow tools")
    if outcome is not None:
        if (outcome == "failed") != (status == "ERROR"):
            e.append("aelio.workflow.outcome: failed exactly when status is ERROR")
        if layer == "wire" and (outcome == "not_observed") != (a.get("aelio.tool.result.status") == "not_observed"):
            e.append("aelio.workflow.outcome: not_observed exactly when the tool result was not observed")
        if layer == "manual" and outcome == "not_observed":
            e.append("aelio.workflow.outcome: manual tools always observe their result")
    return e


_CONTENT = _F["content"]


def _validate_parts(parts: Any, depth: int = 0) -> str | None:
    if not isinstance(parts, list):
        return "parts must be an array"
    for p in parts:
        if not isinstance(p, dict) or p.get("type") not in _ENUMS["part_type"]:
            return "invalid part type"
        t = p["type"]
        keys = set(p)
        if t == "text":
            ok = keys == {"type", "text"} and isinstance(p["text"], str)
        elif t == "tool_call":
            ok = keys == {"type", "id", "name", "args"} and all(isinstance(p[k], str) for k in ("id", "name", "args"))
        elif t == "tool_result":
            ok = keys in ({"type", "id", "content"}, {"type", "id", "content", "is_error"}) and isinstance(p["id"], str)
            ok = ok and isinstance(p.get("is_error", False), bool) and depth == 0 and _validate_parts(p["content"], depth + 1) is None
        elif t == "image":
            ok = keys == {"type", "ref"} and isinstance(p["ref"], str) and bool(_PAT["media_ref"].match(p["ref"]))
        elif t == "reasoning":
            ok = (keys == {"type", "text"} and isinstance(p["text"], str)) or (keys == {"type", "redacted"} and p["redacted"] is True)
        else:
            ok = keys == {"type", "raw_type"} and isinstance(p["raw_type"], str)
        if not ok:
            return f"invalid {t} part shape"
    return None


def validate_content(event_name: str, body: Any, attrs: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if event_name != _CONTENT["event_name"]:
        errs.append("event_name: must be aelio.content")
    reg = _CONTENT["attributes"]
    for key, v in attrs.items():
        if _forbidden(key):
            errs.append(f"{key}: forbidden derived field")
            continue
        spec = reg.get(key)
        if spec is None:
            errs.append(f"{key}: unknown content attribute")
            continue
        e = _type_ok(spec, v)
        if e:
            errs.append(f"{key}: {e}")
    for key, spec in reg.items():
        if spec.get("required") and key not in attrs:
            errs.append(f"{key}: required")
    if not isinstance(body, str):
        errs.append("body: must be a canonical JSON string")
        return errs
    try:
        value = strict_loads(body)
        if canonicalize(value) != body:
            errs.append("body: not RFC 8785 canonical")
    except (CanonicalError, ValueError):
        errs.append("body: invalid JSON")
        return errs
    if attrs.get("aelio.content.hash") != content_hash(body):
        errs.append("aelio.content.hash: does not match body")
    if attrs.get("aelio.content.bytes") != len(body.encode("utf-8")):
        errs.append("aelio.content.bytes: does not match body")
    kind = attrs.get("aelio.content.kind")
    if kind == "message":
        if not (isinstance(value, dict) and set(value) == {"role", "parts"} and value["role"] in _ENUMS["message_role"]):
            errs.append("body: invalid message shape")
        else:
            pe = _validate_parts(value["parts"])
            if pe:
                errs.append(f"body: {pe}")
    elif kind == "tool_defs":
        ok = isinstance(value, dict) and set(value) == {"tools"} and isinstance(value["tools"], list)
        if ok:
            for t in value["tools"]:
                if not isinstance(t, dict) or not isinstance(t.get("name"), str):
                    ok = False
                elif t.get("builtin") is True:
                    ok = ok and set(t) == {"name", "builtin"}
                else:
                    ok = ok and set(t) <= {"name", "description", "parameters"} and isinstance(t.get("description", ""), str) and isinstance(t.get("parameters", {}), dict)
        if not ok:
            errs.append("body: invalid tool_defs shape")
    return errs


def dumps_attr(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)
