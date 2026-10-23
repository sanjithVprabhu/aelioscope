"""Receiver-side validation, independent of the SDKs.

Works on typed values: ("string", s) | ("bool", b) | ("int", i) | ("double", f) |
("array", [typed...]) | ("null", None). Uses the shared registry for field
definitions but its own code and the third-party `rfc8785` package for
canonical bytes, so an SDK bug cannot validate itself.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

import rfc8785

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = json.loads((ROOT / "contracts/schema/0.2/fields.json").read_text("utf-8"))
PATTERNS = {k: re.compile(v) for k, v in REGISTRY["patterns"].items()}
ENUMS = {k: frozenset(v) for k, v in REGISTRY["enums"].items()}
FORBIDDEN = tuple(REGISTRY["forbidden_prefixes"])

Typed = tuple[str, Any]


def any_value_to_typed(av: Any) -> Typed:
    which = av.WhichOneof("value")
    if which is None:
        return ("null", None)
    if which == "string_value":
        return ("string", av.string_value)
    if which == "bool_value":
        return ("bool", av.bool_value)
    if which == "int_value":
        return ("int", av.int_value)
    if which == "double_value":
        return ("double", av.double_value)
    if which == "array_value":
        return ("array", [any_value_to_typed(v) for v in av.array_value.values])
    return (which.replace("_value", ""), None)


def typed_from_fixture(v: dict[str, Any]) -> Typed:
    (t, x), = v.items()
    if t == "array":
        return ("array", [typed_from_fixture(i) for i in x])
    if t == "double":
        return ("double", float(x))
    return (t, x)


def plain(tv: Typed) -> Any:
    t, v = tv
    if t == "array":
        return [plain(i) for i in v]
    return v


def _check(spec: dict[str, Any], tv: Typed) -> str | None:
    t, v = tv
    want = spec["type"]
    if t == "null":
        return "null value"

    def is_hex_str(pat: str) -> bool:
        return t == "string" and bool(PATTERNS[pat].fullmatch(v))

    if want == "string":
        ok = t == "string"
    elif want == "bool":
        ok = t == "bool"
    elif want == "int":
        ok = t == "int"
    elif want == "number":
        ok = t == "int" or (t == "double" and math.isfinite(v))
    elif want == "content_hash":
        ok = is_hex_str("content_hash")
    elif want == "chain_hash":
        ok = is_hex_str("chain_hash")
    elif want in ("content_hash_array", "chain_hash_array"):
        pat = PATTERNS["content_hash" if want.startswith("content") else "chain_hash"]
        ok = t == "array" and all(i[0] == "string" and pat.fullmatch(i[1]) for i in v)
    elif want == "span_id_hex":
        ok = is_hex_str("span_id") and set(v) != {"0"}
    elif want == "case_id":
        ok = is_hex_str("trace_id") and set(v) != {"0"}
    elif want == "json_string":
        ok = t == "string" and canonical_ok(v)
    else:
        return f"unknown type {want}"
    if not ok:
        return f"wrong type: expected {want}, got {t}"
    pv = plain(tv)
    if "enum" in spec and pv not in ENUMS[spec["enum"]]:
        return f"invalid enum value {pv!r}"
    if "pattern" in spec and not PATTERNS[spec["pattern"]].fullmatch(pv):
        return f"does not match {spec['pattern']} pattern"
    if "const" in spec and pv != spec["const"]:
        return f"expected {spec['const']!r}"
    if "min" in spec and isinstance(pv, (int, float)) and pv < spec["min"]:
        return f"below minimum {spec['min']}"
    if "max" in spec and isinstance(pv, (int, float)) and pv > spec["max"]:
        return f"above maximum {spec['max']}"
    return None


class _Dup(ValueError):
    pass


def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    d: dict[str, Any] = {}
    for k, v in pairs:
        if k in d:
            raise _Dup(k)
        d[k] = v
    return d


def _bad_const(name: str) -> Any:
    raise ValueError(name)


def parse_json_strict(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_no_dups, parse_constant=_bad_const)


def canonical_ok(text: str) -> bool:
    try:
        value = parse_json_strict(text)
        return rfc8785.dumps(value).decode("utf-8") == text
    except Exception:
        return False


def _check_attrs(attrs: dict[str, Typed], registry: dict[str, Any], scope: str, layer: str | None = None) -> list[str]:
    errs = []
    for key, tv in attrs.items():
        if key.startswith(FORBIDDEN):
            errs.append(f"{key}: forbidden derived field at {scope} scope")
            continue
        spec = registry.get(key)
        if spec is None:
            errs.append(f"{key}: unknown attribute at {scope} scope")
            continue
        if spec.get("reserved"):
            errs.append(f"{key}: reserved")
            continue
        if "layer" in spec and spec["layer"] != layer:
            errs.append(f"{key}: only allowed on {spec['layer']} spans")
            continue
        e = _check(spec, tv)
        if e:
            errs.append(f"{key}: {e}")
    for key, spec in registry.items():
        needed = (spec.get("required") and spec.get("layer", layer) == layer) or ("required_on" in spec and spec["required_on"] == layer)
        if needed and key not in attrs:
            errs.append(f"{key}: missing required attribute")
    return errs


def validate_resource(attrs: dict[str, Typed]) -> list[str]:
    return _check_attrs(attrs, REGISTRY["resource"], "resource")


def validate_span(span: dict[str, Any]) -> list[str]:
    """span: trace_id, span_id, parent_span_id (hex), start_ns, end_ns, status ('UNSET'|'OK'|'ERROR'), attributes {k: Typed}."""
    attrs: dict[str, Typed] = span["attributes"]
    errs: list[str] = []
    tid, sid, parent = span.get("trace_id", ""), span.get("span_id", ""), span.get("parent_span_id", "")
    if not (PATTERNS["trace_id"].fullmatch(tid or "") and set(tid) != {"0"}):
        errs.append("trace_id: invalid")
    if not (PATTERNS["span_id"].fullmatch(sid or "") and set(sid) != {"0"}):
        errs.append("span_id: invalid")
    if parent:
        errs.append("parent_span_id: must be empty (Aelio spans are roots)")
    s, e = span.get("start_ns"), span.get("end_ns")
    if not isinstance(s, int) or not isinstance(e, int) or s <= 0:
        errs.append("timestamps: missing")
    elif e < s:
        errs.append("timestamps: end before start")
    status = span.get("status", "UNSET")
    if status not in ("UNSET", "ERROR"):
        errs.append(f"status: {status} not allowed")
    kind_tv = attrs.get("aelio.span.kind")
    kind = kind_tv[1] if kind_tv and kind_tv[0] == "string" else None
    reg = dict(REGISTRY["span_common"])
    if kind == "llm":
        reg.update(REGISTRY["llm"])
    elif kind == "tool":
        reg.update(REGISTRY["tool"])
    layer_tv = attrs.get("aelio.capture.layer")
    layer = layer_tv[1] if layer_tv and layer_tv[0] == "string" else None
    errs.extend(_check_attrs(attrs, reg, f"{kind or 'unknown'} span", layer))
    if errs:
        return errs
    a = {k: plain(v) for k, v in attrs.items()}
    rules: list[tuple[bool, str]] = [
        (a["aelio.case.id"] == tid, "aelio.case.id: differs from trace_id"),
        ((status == "ERROR") == ("error.type" in a), "error.type: must be present exactly for ERROR status"),
        (a["aelio.capture.partial"] == ("aelio.capture.reason" in a), "aelio.capture.reason: must accompany partial=true only"),
        ("aelio.case.key" not in a or a["aelio.case.source"] == "explicit", "aelio.case.key: only with explicit source"),
        (a["aelio.case.source"] != "explicit" or a["aelio.case.confidence"] == 1, "aelio.case.confidence: explicit must be 1"),
        (a["aelio.case.source"] != "ambiguous" or a["aelio.case.confidence"] == 0, "aelio.case.confidence: ambiguous must be 0"),
    ]
    if layer == "manual":
        rules += [
            (kind in ENUMS["manual_span_kind"], "aelio.span.kind: llm is wire-captured only"),
            (a["aelio.timing.source"] == "measured", "aelio.timing.source: manual spans must be measured"),
            (kind != "tool" or "aelio.step.name" not in a, "aelio.step.name: manual tool spans use aelio.tool.name"),
            (kind == "tool" or "aelio.step.name" in a, "aelio.step.name: missing on manual span"),
        ]
    else:
        rules.append((kind in ("llm", "tool"), f"aelio.span.kind: {kind} is manual only"))
    decision = a.get("aelio.gate.decision")
    rules += [
        (decision is not None or not any(k.startswith("aelio.gate.") for k in a), "aelio.gate.decision: missing with gate fields"),
        (decision is None or (decision in ("warn", "block")) == ("aelio.gate.rule_id" in a), "aelio.gate.rule_id: must accompany warn/block only"),
        (decision != "block" or (status == "ERROR" and a.get("error.type") == "gate_blocked"), "aelio.gate.decision: block requires ERROR gate_blocked"),
        (decision is None or "aelio.gate.policy_version" in a, "aelio.gate.policy_version: missing with decision"),
    ]
    role, outcome = a.get("aelio.workflow.role"), a.get("aelio.workflow.outcome")
    rules += [
        (not (role or outcome) or "aelio.workflow.name" in a, "aelio.workflow.name: missing with role/outcome"),
        (not (role or outcome) or kind == "tool", "aelio.workflow.role: only on tool spans"),
        ((outcome is not None) == (role == "terminal"), "aelio.workflow.outcome: must be present exactly on terminal tools"),
        (outcome is None or (outcome == "failed") == (status == "ERROR"), "aelio.workflow.outcome: failed must match ERROR status"),
        (outcome is None or layer != "wire" or (outcome == "not_observed") == (a.get("aelio.tool.result.status") == "not_observed"), "aelio.workflow.outcome: not_observed must match unobserved result"),
        (outcome is None or layer != "manual" or outcome != "not_observed", "aelio.workflow.outcome: manual tools observe their result"),
    ]
    if kind == "llm":
        partial = a["aelio.capture.partial"]
        usage_fields = [k for k in a if k.startswith("aelio.usage.") and k != "aelio.usage.status"]
        rules += [
            (a["aelio.timing.source"] == "measured", "aelio.timing.source: llm must be measured"),
            (bool(a["aelio.llm.input.messages"]) or partial, "aelio.llm.input.messages: empty without partial"),
            (status != "UNSET" or partial or "aelio.llm.output.messages" in a, "aelio.llm.output.messages: missing on successful response"),
            (a["aelio.usage.status"] != "absent" or not usage_fields, "aelio.usage.*: present while status absent"),
            (a["aelio.usage.status"] != "reported" or "aelio.usage.raw" in a, "aelio.usage.raw: missing while reported"),
            (a["aelio.usage.status"] != "reported" or not partial, "aelio.usage.status: reported on partial capture"),
            ("aelio.llm.ttft_ms" not in a or a["aelio.llm.request.stream"], "aelio.llm.ttft_ms: on non-streaming request"),
            (("aelio.llm.retry.attempt" in a) == ("aelio.llm.retry.source" in a), "aelio.llm.retry.source: must pair with retry.attempt"),
        ]
    elif kind == "tool" and layer == "wire":
        observed = a["aelio.tool.result.status"] == "observed"
        rules += [
            (a["aelio.timing.source"] == "reconstructed", "aelio.timing.source: wire tool must be reconstructed"),
            ("http.response.status_code" not in a, "http.response.status_code: not allowed on tool"),
            (not observed or "aelio.tool.result.message" in a, "aelio.tool.result.message: missing for observed"),
            (not observed or "aelio.tool.result.reason" not in a, "aelio.tool.result.reason: only for not_observed"),
            (observed or ("aelio.tool.result.message" not in a and "aelio.tool.result.is_error" not in a), "aelio.tool.result.*: result fields on not_observed"),
            (observed or "aelio.tool.result.reason" in a, "aelio.tool.result.reason: missing for not_observed"),
            (observed or status == "UNSET", "status: not_observed must be UNSET"),
            (a.get("aelio.tool.result.is_error") is not True or (status == "ERROR" and a.get("error.type") == "tool_result_error"), "aelio.tool.result.is_error: requires ERROR tool_result_error"),
        ]
    return [msg for ok, msg in rules if not ok]


def _parts_ok(parts: Any, nested: bool = False) -> bool:
    if not isinstance(parts, list):
        return False
    for p in parts:
        if not isinstance(p, dict):
            return False
        t, keys = p.get("type"), set(p)
        if t == "text":
            ok = keys == {"type", "text"} and isinstance(p["text"], str)
        elif t == "tool_call":
            ok = keys == {"type", "id", "name", "args"} and all(isinstance(p[k], str) for k in ("id", "name", "args"))
        elif t == "tool_result":
            ok = not nested and keys - {"is_error"} == {"type", "id", "content"} and isinstance(p["id"], str) and isinstance(p.get("is_error", True), bool) and _parts_ok(p["content"], True)
        elif t == "image":
            ok = keys == {"type", "ref"} and isinstance(p["ref"], str) and bool(PATTERNS["media_ref"].fullmatch(p["ref"]))
        elif t == "reasoning":
            ok = (keys == {"type", "text"} and isinstance(p["text"], str)) or (keys == {"type", "redacted"} and p["redacted"] is True)
        elif t == "other":
            ok = keys == {"type", "raw_type"} and isinstance(p["raw_type"], str)
        else:
            ok = False
        if not ok:
            return False
    return True


def validate_content(event_name: str, body: Typed, attrs: dict[str, Typed]) -> list[str]:
    errs: list[str] = []
    if event_name != REGISTRY["content"]["event_name"]:
        errs.append(f"event_name: {event_name!r} is not aelio.content")
    errs.extend(_check_attrs(attrs, REGISTRY["content"]["attributes"], "content"))
    if body[0] != "string":
        errs.append("body: must be a string")
        return errs
    text = body[1]
    try:
        value = parse_json_strict(text)
        canonical = rfc8785.dumps(value).decode("utf-8")
    except Exception:
        errs.append("body: invalid, duplicate-key or noncanonicalizable JSON")
        return errs
    if canonical != text:
        errs.append("body: not RFC 8785 canonical")
    a = {k: plain(v) for k, v in attrs.items()}
    raw = text.encode("utf-8")
    if a.get("aelio.content.hash") != "c_" + hashlib.sha256(raw).hexdigest()[:32]:
        errs.append("aelio.content.hash: mismatch")
    if a.get("aelio.content.bytes") != len(raw):
        errs.append("aelio.content.bytes: mismatch")
    kind = a.get("aelio.content.kind")
    if kind == "message":
        if not (isinstance(value, dict) and set(value) == {"role", "parts"} and value.get("role") in ENUMS["message_role"] and _parts_ok(value["parts"])):
            errs.append("body: invalid canonical message")
    elif kind == "tool_defs":
        tools = value.get("tools") if isinstance(value, dict) and set(value) == {"tools"} else None
        ok = isinstance(tools, list)
        for t in tools or []:
            if not isinstance(t, dict) or not isinstance(t.get("name"), str):
                ok = False
            elif t.get("builtin") is True:
                ok = ok and set(t) == {"name", "builtin"}
            else:
                ok = ok and set(t) <= {"name", "description", "parameters"}
        if not ok:
            errs.append("body: invalid tool_defs")
    return errs
