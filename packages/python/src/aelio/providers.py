"""Provider route detection and wire-format normalization (pure functions, no export)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from .canonical import MAX_SAFE_INTEGER, CanonicalError, canonicalize, content_hash, media_ref, strict_loads
from .redact import Redactor
from .sse import SSEEvent, SSEParser

CHAT = "openai.chat_completions"
RESPONSES = "openai.responses"
MESSAGES = "anthropic.messages"

_ROUTES = {"/chat/completions": CHAT, "/responses": RESPONSES, "/messages": MESSAGES}
_OFFICIAL = {"api.openai.com": ("openai", {CHAT, RESPONSES}), "api.anthropic.com": ("anthropic", {MESSAGES})}
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


@dataclass(frozen=True)
class Route:
    provider: str
    api: str
    host: str
    endpoint: str = ""


def detect_route(
    method: str,
    scheme: str,
    host: str,
    port: int | None,
    path: str,
    compatible_hosts: frozenset[str],
    path_prefixes: tuple[str, ...],
) -> Route | None:
    if method.upper() != "POST":
        return None
    host = host.lower()
    default_port = 443 if scheme == "https" else 80
    authority = host if port in (None, default_port) else f"{host}:{port}"
    official = _OFFICIAL.get(host) if port in (None, default_port) and scheme == "https" else None
    compatible = authority in compatible_hosts or (port in (None, default_port) and host in compatible_hosts)
    if not official and not compatible:
        return None
    for prefix in path_prefixes:
        pre = prefix.rstrip("/")
        if not path.startswith(pre + "/"):
            continue
        api = _ROUTES.get(path[len(pre):])
        if api is None:
            continue
        if official and api in official[1]:
            return Route(official[0], api, host, f"{scheme}://{authority}{path}")
        if compatible:
            return Route("anthropic_compatible" if api == MESSAGES else "openai_compatible", api, host, f"{scheme}://{authority}{path}")
    return None


# ---------------------------------------------------------------------------
# Canonical content


@dataclass(frozen=True)
class Content:
    kind: str
    body: str
    hash: str
    redacted: bool
    role: str | None = None
    # Private in-process correlation key; differs from `hash` only when redaction changed text,
    # so distinct originals that collapse to the same redacted body never chain together.
    match: str = ""
    tool_results: tuple[tuple[str, Any], ...] = ()

    @property
    def nbytes(self) -> int:
        return len(self.body.encode("utf-8"))


class UnsupportedContent(Exception):
    """A provider object cannot be canonicalized interoperably."""


class _Builder:
    """Accumulates redaction-changed state while building one canonical value."""

    def __init__(self, r: Redactor) -> None:
        self.r = r
        self.changed = False
        self.originals: list[str] = []

    def text(self, value: Any) -> str:
        s = value if isinstance(value, str) else str(value)
        out, c = self.r.text(s)
        if c:
            self.changed = True
            self.originals.append(s)
        return out

    def _json_changed(self, original: Any) -> None:
        self.changed = True
        self.originals.append(json.dumps(original, sort_keys=True, ensure_ascii=False, default=str))

    def text_part(self, value: Any) -> dict[str, Any] | None:
        if value is None or value == "":
            return None
        return {"type": "text", "text": self.text(value)}

    def args(self, raw: Any) -> str:
        if isinstance(raw, str):
            try:
                parsed = strict_loads(raw)
            except (CanonicalError, ValueError):
                return self.text(raw)
            red, c = self.r.json_value(parsed)
            try:
                out = canonicalize(red)
            except CanonicalError:
                return self.text(raw)
            if c:
                self._json_changed(parsed)
            return out
        if raw is None:
            raw = {}
        red, c = self.r.json_value(raw)
        try:
            out = canonicalize(red)
        except CanonicalError as exc:
            raise UnsupportedContent("tool input not canonicalizable") from exc
        if c:
            self._json_changed(raw)
        return out

    def media(self, ref: Any) -> dict[str, Any]:
        return {"type": "image", "ref": media_ref(self.text(str(ref or "")))}

    @staticmethod
    def other(raw_type: Any) -> dict[str, Any]:
        return {"type": "other", "raw_type": str(raw_type or "unknown")}


def _finalize(role: str, parts: list[dict[str, Any]]) -> dict[str, Any]:
    if role in ("system", "developer"):
        role = "system"
    elif role not in ("user", "assistant", "tool"):
        role = "user"
    if parts and all(p.get("type") == "tool_result" for p in parts):
        role = "tool"
    return {"parts": parts, "role": role}


class Normalizer:
    """Policy-bound normalizer with a bounded memo of immutable canonical results."""

    def __init__(self, redactor: Redactor, max_entries: int = 100_000, max_bytes: int = 32 << 20) -> None:
        self.r = redactor
        self._memo: OrderedDict[tuple[str, str], Content] = OrderedDict()
        self._memo_bytes = 0
        self.max_entries = max_entries
        self.max_bytes = max_bytes

    def content(self, kind: str, value: dict[str, Any], redacted: bool, originals: list[str] | None = None) -> Content:
        body = canonicalize(value)
        h = content_hash(body)
        match = h
        if originals:
            digest = hashlib.sha256("\x00".join(originals).encode("utf-8", "surrogatepass")).hexdigest()
            match = "m_" + hashlib.sha256(f"{h}:{digest}".encode()).hexdigest()[:32]
        results = tuple((p["id"], p.get("is_error")) for p in value.get("parts") or () if isinstance(p, dict) and p.get("type") == "tool_result" and p.get("id"))
        return Content(kind, body, h, redacted, value.get("role"), match, results)

    def memo(self, tag: str, raw: Any, fn: Callable[[_Builder, Any], dict[str, Any] | None]) -> Content | None:
        # repr of a JSON-decoded value is injective over JSON types; a collision could only alias identical values.
        try:
            key = (tag, repr(raw))
        except (TypeError, ValueError, RecursionError):
            key = None
        if key is not None:
            hit = self._memo.get(key)
            if hit is not None:
                self._memo.move_to_end(key)
                return hit
        b = _Builder(self.r)
        try:
            value = fn(b, raw)
        except CanonicalError as exc:
            raise UnsupportedContent(str(exc)) from exc
        if value is None:
            return None
        try:
            c = self.content("message" if tag != "tool_defs" else "tool_defs", value, b.changed, b.originals)
        except CanonicalError as exc:
            raise UnsupportedContent(str(exc)) from exc
        if key is not None:
            self._memo[key] = c
            self._memo_bytes += len(key[1]) + len(c.body) + 200
            while self._memo and (len(self._memo) > self.max_entries or self._memo_bytes > self.max_bytes):
                (k, old) = self._memo.popitem(last=False)
                self._memo_bytes -= len(k[1]) + len(old.body) + 200
        return c


# --- Chat Completions ------------------------------------------------------


def _chat_parts(b: _Builder, content: Any) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        p = b.text_part(content)
        return [p] if p else []
    parts: list[dict[str, Any]] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t == "text":
                p = b.text_part(item.get("text"))
                if p:
                    parts.append(p)
            elif t == "refusal":
                p = b.text_part(item.get("refusal"))
                if p:
                    parts.append(p)
            elif t == "image_url":
                img = item.get("image_url")
                parts.append(b.media(img.get("url") if isinstance(img, dict) else img))
            else:
                parts.append(b.other(t))
    return parts


def _chat_message(b: _Builder, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _finalize("user", [b.other(type(raw).__name__)])
    role = str(raw.get("role") or "user")
    if role in ("tool", "function"):
        cid = raw.get("tool_call_id") if role == "tool" else raw.get("name")
        return _finalize("tool", [{"content": _chat_parts(b, raw.get("content")), "id": str(cid or ""), "type": "tool_result"}])
    parts = _chat_parts(b, raw.get("content"))
    if raw.get("refusal"):
        p = b.text_part(raw.get("refusal"))
        if p:
            parts.append(p)
    for tc in raw.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        if tc.get("type", "function") == "function":
            fn = tc.get("function") or {}
            parts.append({"args": b.args(fn.get("arguments")), "id": str(tc.get("id") or ""), "name": str(fn.get("name") or ""), "type": "tool_call"})
        else:
            parts.append(b.other(tc.get("type")))
    return _finalize(role, parts)


def _chat_tools(b: _Builder, tools: Any) -> dict[str, Any] | None:
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type", "function") == "function" and isinstance(t.get("function"), dict):
            out.append(_tool_def(b, t["function"].get("name"), t["function"], "parameters"))
        else:
            name = (t.get(t.get("type") or "") or {}).get("name") if isinstance(t.get(t.get("type") or ""), dict) else None
            out.append({"builtin": True, "name": str(name or t.get("type") or "unknown")})
    return {"tools": out} if out else None


def _tool_def(b: _Builder, name: Any, spec: dict[str, Any], params_key: str) -> dict[str, Any]:
    d: dict[str, Any] = {"name": str(name or "")}
    if isinstance(spec.get("description"), str):
        d["description"] = b.text(spec["description"])
    if isinstance(spec.get(params_key), dict):
        red, c = b.r.json_value(spec[params_key], keys=False)
        if c:
            b._json_changed(spec[params_key])
        d["parameters"] = red
    return d


# --- Responses -------------------------------------------------------------

_ASSISTANT_ITEM_TYPES = {"function_call", "reasoning", "web_search_call", "file_search_call", "computer_call", "custom_tool_call", "image_generation_call", "code_interpreter_call", "local_shell_call", "mcp_call"}


def _resp_content_parts(b: _Builder, content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        p = b.text_part(content)
        return [p] if p else []
    parts: list[dict[str, Any]] = []
    for item in content or []:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        if t in ("input_text", "output_text", "text"):
            p = b.text_part(item.get("text"))
            if p:
                parts.append(p)
        elif t == "refusal":
            p = b.text_part(item.get("refusal"))
            if p:
                parts.append(p)
        elif t == "input_image":
            parts.append(b.media(item.get("image_url") or item.get("file_id")))
        else:
            parts.append(b.other(t))
    return parts


def _resp_assistant_parts(b: _Builder, item: dict[str, Any]) -> list[dict[str, Any]]:
    t = item.get("type") or "message"
    if t == "message":
        return _resp_content_parts(b, item.get("content"))
    if t == "function_call":
        return [{"args": b.args(item.get("arguments")), "id": str(item.get("call_id") or ""), "name": str(item.get("name") or ""), "type": "tool_call"}]
    if t == "reasoning":
        parts = []
        for s in item.get("summary") or []:
            if isinstance(s, dict) and s.get("text"):
                parts.append({"text": b.text(s["text"]), "type": "reasoning"})
        for s in item.get("content") or []:
            if isinstance(s, dict) and s.get("type") == "reasoning_text" and s.get("text"):
                parts.append({"text": b.text(s["text"]), "type": "reasoning"})
        if not parts and item.get("encrypted_content"):
            parts.append({"redacted": True, "type": "reasoning"})
        return parts
    return [b.other(t)]


def _is_assistant_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    t = item.get("type") or ("message" if "role" in item else None)
    if t == "message":
        return item.get("role") == "assistant"
    return t in _ASSISTANT_ITEM_TYPES


def _resp_group(b: _Builder, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    parts: list[dict[str, Any]] = []
    for item in items:
        parts.extend(_resp_assistant_parts(b, item))
    if not parts:
        return None
    return _finalize("assistant", parts)


def _resp_single(b: _Builder, item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return _finalize("user", [b.other(type(item).__name__)])
    t = item.get("type") or ("message" if "role" in item else None)
    if t == "message":
        return _finalize(str(item.get("role") or "user"), _resp_content_parts(b, item.get("content")))
    if t == "function_call_output":
        out = item.get("output")
        content = _resp_content_parts(b, out) if not isinstance(out, str) else ([p] if (p := b.text_part(out)) else [])
        return _finalize("tool", [{"content": content, "id": str(item.get("call_id") or ""), "type": "tool_result"}])
    if isinstance(t, str) and t.endswith("_output"):
        return _finalize("tool", [{"content": [b.other(t)], "id": str(item.get("call_id") or ""), "type": "tool_result"}])
    return _finalize("user", [b.other(t)])


def _resp_items(norm: Normalizer, items: list[Any]) -> list[Content]:
    out: list[Content] = []
    group: list[dict[str, Any]] = []

    def flush() -> None:
        if group:
            c = norm.memo("responses.group", list(group), _resp_group)
            if c is not None:
                out.append(c)
            group.clear()

    for item in items:
        if _is_assistant_item(item):
            group.append(item)
            continue
        flush()
        c = norm.memo("responses.item", item, _resp_single)
        if c is not None:
            out.append(c)
    flush()
    return out


def _resp_tools(b: _Builder, tools: Any) -> dict[str, Any] | None:
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function":
            out.append(_tool_def(b, t.get("name"), t, "parameters"))
        else:
            out.append({"builtin": True, "name": str(t.get("name") or t.get("type") or "unknown")})
    return {"tools": out} if out else None


# --- Anthropic -------------------------------------------------------------


def _anth_blocks(b: _Builder, content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        p = b.text_part(content)
        return [p] if p else []
    parts: list[dict[str, Any]] = []
    for blk in content or []:
        if not isinstance(blk, dict):
            continue
        t = blk.get("type")
        if t == "text":
            p = b.text_part(blk.get("text"))
            if p:
                parts.append(p)
        elif t == "image":
            src = blk.get("source") or {}
            parts.append(b.media(src.get("data") or src.get("url") or src.get("file_id")))
        elif t == "tool_use":
            raw_args = blk.get("_raw_args")
            args = b.args(raw_args) if isinstance(raw_args, str) else b.args(blk.get("input"))
            parts.append({"args": args, "id": str(blk.get("id") or ""), "name": str(blk.get("name") or ""), "type": "tool_call"})
        elif t == "tool_result":
            p2: dict[str, Any] = {"content": _anth_blocks(b, blk.get("content")), "id": str(blk.get("tool_use_id") or ""), "type": "tool_result"}
            if isinstance(blk.get("is_error"), bool):
                p2["is_error"] = blk["is_error"]
            parts.append(p2)
        elif t == "thinking":
            if blk.get("thinking"):
                parts.append({"text": b.text(blk["thinking"]), "type": "reasoning"})
        elif t == "redacted_thinking":
            parts.append({"redacted": True, "type": "reasoning"})
        else:
            parts.append(b.other(t))
    return parts


def _anth_message(b: _Builder, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _finalize("user", [b.other(type(raw).__name__)])
    return _finalize(str(raw.get("role") or "user"), _anth_blocks(b, raw.get("content")))


def _anth_system(b: _Builder, raw: Any) -> dict[str, Any] | None:
    parts = _anth_blocks(b, raw)
    return {"parts": parts, "role": "system"} if parts else None


def _anth_tools(b: _Builder, tools: Any) -> dict[str, Any] | None:
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") in (None, "custom") and "input_schema" in t:
            out.append(_tool_def(b, t.get("name"), t, "input_schema"))
        else:
            out.append({"builtin": True, "name": str(t.get("name") or t.get("type") or "unknown")})
    return {"tools": out} if out else None


# ---------------------------------------------------------------------------
# Parsed call model


@dataclass
class ParsedRequest:
    model: str = "unknown"
    stream: bool = False
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    tool_choice: str | None = None
    previous_response_id: str | None = None
    n: int | None = None
    inputs: list[Content] = field(default_factory=list)
    tool_defs: Content | None = None
    ok: bool = True
    reason: str | None = None


@dataclass
class ParsedResponse:
    outputs: list[Content] = field(default_factory=list)
    alternatives: list[Content] = field(default_factory=list)
    tool_calls: list[tuple[str, str, str]] = field(default_factory=list)  # (call_id, name, message hash)
    tool_call_count: int | None = None
    response_id: str | None = None
    response_model: str | None = None
    finish_reason: str | None = None
    finish_raw: str | None = None
    status: str | None = None
    usage: dict[str, int] | None = None
    usage_raw: str | None = None
    error_type: str | None = None
    failed: bool = False
    partial: bool = False
    reason: str | None = None
    ttft_ns: int | None = None
    normalization_errors: int = 0
    service_tier: str | None = None
    builtin_calls: dict[str, int] = field(default_factory=dict)


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _nonneg_int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_SAFE_INTEGER else None


def _tool_choice(api: str, tc: Any) -> str | None:
    if tc is None:
        return None
    if isinstance(tc, str):
        return tc if tc in ("auto", "none", "required") else "other"
    if isinstance(tc, dict):
        t = tc.get("type")
        if api == MESSAGES:
            if t in ("auto", "none"):
                return t
            if t == "any":
                return "required"
            if t == "tool" and tc.get("name"):
                return f"function:{tc['name']}"
            return "other"
        if t == "function":
            name = tc.get("name") or (tc.get("function") or {}).get("name")
            if name:
                return f"function:{name}"
        if t in ("auto", "none", "required"):
            return t
    return "other"


def _messages(req: dict[str, Any]) -> list[Any]:
    msgs = req.get("messages")
    if msgs is None:
        return []
    if not isinstance(msgs, list):
        raise UnsupportedContent("messages must be a list")
    return msgs


def parse_request(api: str, body: bytes | None, norm: Normalizer) -> ParsedRequest:
    pr = ParsedRequest()
    if body is None:
        pr.ok, pr.reason = False, "unsupported_body"
        return pr
    try:
        req = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        pr.ok, pr.reason = False, "parse_error"
        return pr
    if not isinstance(req, dict):
        pr.ok, pr.reason = False, "parse_error"
        return pr
    pr.model = str(req.get("model") or "unknown")
    pr.stream = req.get("stream") is True
    pr.temperature = _num(req.get("temperature"))
    pr.top_p = _num(req.get("top_p"))
    pr.tool_choice = _tool_choice(api, req.get("tool_choice"))
    try:
        if api == CHAT:
            pr.max_tokens = _nonneg_int(req.get("max_completion_tokens", req.get("max_tokens")))
            pr.n = _nonneg_int(req.get("n"))
            for m in _messages(req):
                c = norm.memo("chat", m, _chat_message)
                if c is not None:
                    pr.inputs.append(c)
            pr.tool_defs = norm.memo("tool_defs", ["chat", req.get("tools")], lambda b, r: _chat_tools(b, r[1]))
        elif api == RESPONSES:
            pr.max_tokens = _nonneg_int(req.get("max_output_tokens"))
            if isinstance(req.get("previous_response_id"), str):
                pr.previous_response_id = req["previous_response_id"]
            instr = req.get("instructions")
            if isinstance(instr, str) and instr:
                c = norm.memo("responses.instructions", instr, lambda b, r: {"parts": [{"text": b.text(r), "type": "text"}], "role": "system"})
                if c is not None:
                    pr.inputs.append(c)
            inp = req.get("input")
            if isinstance(inp, str):
                c = norm.memo("responses.input_text", inp, lambda b, r: _finalize("user", [p] if (p := b.text_part(r)) else []))
                if c is not None:
                    pr.inputs.append(c)
            elif isinstance(inp, list):
                pr.inputs.extend(_resp_items(norm, inp))
            pr.tool_defs = norm.memo("tool_defs", ["responses", req.get("tools")], lambda b, r: _resp_tools(b, r[1]))
        elif api == MESSAGES:
            pr.max_tokens = _nonneg_int(req.get("max_tokens"))
            if req.get("system"):
                c = norm.memo("anthropic.system", req["system"], _anth_system)
                if c is not None:
                    pr.inputs.append(c)
            for m in _messages(req):
                c = norm.memo("anthropic", m, _anth_message)
                if c is not None:
                    pr.inputs.append(c)
            pr.tool_defs = norm.memo("tool_defs", ["anthropic", req.get("tools")], lambda b, r: _anth_tools(b, r[1]))
    except UnsupportedContent:
        pr.ok, pr.reason, pr.inputs, pr.tool_defs = False, "parse_error", [], None
    return pr


# --- usage ------------------------------------------------------------------


def _safe_raw_usage(u: dict[str, Any], r: Redactor) -> str | None:
    def clean(v: Any) -> Any:
        if isinstance(v, str):
            return r.text(v)[0]
        if isinstance(v, dict):
            return {k: clean(x) for k, x in v.items()}
        if isinstance(v, list):
            return [clean(x) for x in v]
        return v

    try:
        return canonicalize(clean(u))
    except CanonicalError:
        return None


def normalize_usage(api: str, u: Any) -> tuple[dict[str, int], int]:
    """Return (normalized fields, normalization error count)."""
    out: dict[str, int] = {}
    errors = 0
    if not isinstance(u, dict):
        return out, 1

    def take(src: dict[str, Any], key: str) -> int | None:
        nonlocal errors
        if key not in src or src[key] is None:
            return None
        v = _nonneg_int(src[key])
        if v is None:
            errors += 1
        return v

    if api == MESSAGES:
        for src_key, dst in (("input_tokens", "input_tokens"), ("cache_read_input_tokens", "cache_read_tokens"), ("cache_creation_input_tokens", "cache_write_tokens"), ("output_tokens", "output_tokens")):
            v = take(u, src_key)
            if v is not None:
                out[dst] = v
        details = u.get("output_tokens_details")
        if isinstance(details, dict):
            v = take(details, "reasoning_tokens")
            if v is not None:
                out["reasoning_tokens"] = v
        return out, errors
    if api == CHAT:
        in_key, out_key, in_det, out_det = "prompt_tokens", "completion_tokens", "prompt_tokens_details", "completion_tokens_details"
    else:
        in_key, out_key, in_det, out_det = "input_tokens", "output_tokens", "input_tokens_details", "output_tokens_details"
    total = take(u, in_key)
    det = u.get(in_det) if isinstance(u.get(in_det), dict) else {}
    cached = take(det, "cached_tokens")
    if total is not None and cached is not None:
        if cached <= total:
            out["input_tokens"] = total - cached
            out["cache_read_tokens"] = cached
        else:
            errors += 1
    elif cached is not None:
        out["cache_read_tokens"] = cached
    v = take(u, out_key)
    if v is not None:
        out["output_tokens"] = v
    odet = u.get(out_det) if isinstance(u.get(out_det), dict) else {}
    v = take(odet, "reasoning_tokens")
    if v is not None:
        out["reasoning_tokens"] = v
    return out, errors


# --- responses ----------------------------------------------------------------

_CHAT_FINISH = {"stop": "stop", "length": "length", "tool_calls": "tool_calls", "function_call": "tool_calls", "content_filter": "content_filter"}
_ANTH_FINISH = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length", "refusal": "refusal", "model_context_window_exceeded": "length"}


def _safe(v: Any) -> str | None:
    return v if isinstance(v, str) and _SAFE_TOKEN.match(v) else None


def _apply_usage(api: str, pr: ParsedResponse, u: Any, r: Redactor) -> None:
    if not isinstance(u, dict):
        return
    raw = _safe_raw_usage(u, r)
    if raw is None:
        pr.normalization_errors += 1
        return
    norm, errs = normalize_usage(api, u)
    pr.usage, pr.usage_raw = norm, raw
    pr.normalization_errors += errs


def _register_tool_calls(pr: ParsedResponse, msg: Content) -> None:
    for part in json.loads(msg.body)["parts"]:
        if part.get("type") == "tool_call" and part.get("id") and part.get("name"):
            pr.tool_calls.append((part["id"], part["name"], msg.hash))


# Responses output items the client executes; every other *_call item is a provider-run (built-in) tool.
_CLIENT_CALL_ITEMS = frozenset({"function_call", "custom_tool_call", "computer_call", "local_shell_call", "shell_call", "apply_patch_call"})


def _builtin_calls(api: str, obj: dict[str, Any]) -> dict[str, int]:
    """Provider-run tool invocations in a response, by tool, counted from the response itself (not from content)."""
    out: dict[str, int] = {}
    if api == RESPONSES:
        for item in obj.get("output") or []:
            t = item.get("type") if isinstance(item, dict) else None
            if isinstance(t, str) and t.endswith("_call") and t not in _CLIENT_CALL_ITEMS and _safe(t):
                out[t[: -len("_call")]] = out.get(t[: -len("_call")], 0) + 1
    elif api == MESSAGES:
        for b in obj.get("content") or []:
            if not isinstance(b, dict):
                continue
            name = _safe(b.get("name")) if b.get("type") == "server_tool_use" else "mcp" if b.get("type") == "mcp_tool_use" else None
            if name:
                out[name] = out.get(name, 0) + 1
    return out


def parse_response_obj(api: str, obj: Any, norm: Normalizer) -> ParsedResponse:
    pr = ParsedResponse()
    if not isinstance(obj, dict):
        pr.partial, pr.reason = True, "parse_error"
        return pr
    pr.response_id = obj.get("id") if isinstance(obj.get("id"), str) else None
    pr.response_model = obj.get("model") if isinstance(obj.get("model"), str) else None
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    pr.service_tier = _safe(obj.get("service_tier")) or (_safe(usage.get("service_tier")) if api == MESSAGES else None)
    pr.builtin_calls = _builtin_calls(api, obj)
    try:
        if api == CHAT:
            choices = sorted((c for c in obj.get("choices") or [] if isinstance(c, dict)), key=lambda c: c.get("index", 0))
            msgs = []
            for ch in choices:
                c = norm.memo("chat", ch.get("message") or {"role": "assistant"}, _chat_message)
                if c is not None:
                    msgs.append(c)
            pr.outputs = msgs
            pr.alternatives = msgs if len(msgs) > 1 else []
            if choices:
                raw = choices[0].get("finish_reason")
                pr.finish_reason = _CHAT_FINISH.get(raw, "other") if raw else None
                pr.finish_raw = _safe(raw)
            if msgs:
                _register_tool_calls(pr, msgs[0])
                pr.tool_call_count = len(pr.tool_calls)
            _apply_usage(api, pr, obj.get("usage"), norm.r)
        elif api == RESPONSES:
            pr.outputs = _resp_items(norm, [i for i in obj.get("output") or []])
            for m in pr.outputs:
                _register_tool_calls(pr, m)
            pr.tool_call_count = len(pr.tool_calls)
            status = obj.get("status")
            pr.status = _safe(status)
            if status == "completed":
                pr.finish_reason = "tool_calls" if pr.tool_calls else "stop"
                pr.finish_raw = "completed"
            elif status == "incomplete":
                reason = (obj.get("incomplete_details") or {}).get("reason")
                pr.finish_reason = {"max_output_tokens": "length", "content_filter": "content_filter"}.get(reason, "other")
                pr.finish_raw = _safe(reason) or "incomplete"
            elif status == "failed":
                pr.failed = True
                err = obj.get("error") or {}
                pr.error_type = _safe(err.get("code")) or _safe(err.get("type")) or "response_failed"
            _apply_usage(api, pr, obj.get("usage"), norm.r)
        elif api == MESSAGES:
            c = norm.memo("anthropic", {"content": obj.get("content") or [], "role": "assistant"}, _anth_message)
            pr.outputs = [c] if c is not None else []
            if c is not None:
                _register_tool_calls(pr, c)
            pr.tool_call_count = len(pr.tool_calls)
            raw = obj.get("stop_reason")
            pr.finish_reason = _ANTH_FINISH.get(raw, "other") if raw else None
            pr.finish_raw = _safe(raw)
            _apply_usage(api, pr, obj.get("usage"), norm.r)
    except UnsupportedContent:
        pr.outputs, pr.alternatives, pr.tool_calls = [], [], []
        pr.partial, pr.reason = True, "parse_error"
        pr.normalization_errors += 1
    return pr


def error_type_from_body(status: int, body: bytes | None) -> str:
    try:
        obj = json.loads(body or b"")
    except (ValueError, UnicodeDecodeError):
        obj = None
    if isinstance(obj, dict):
        err = obj.get("error")
        if isinstance(err, dict):
            for k in ("type", "code"):
                s = _safe(err.get(k))
                if s:
                    return s
    return f"http_{status}"


# --- streaming --------------------------------------------------------------


@dataclass
class StreamResult:
    obj: dict[str, Any] | None
    terminal: bool
    error_type: str | None
    malformed: bool
    first_output_ts: int | None


def _nonempty(v: Any) -> bool:
    return isinstance(v, str) and v != ""


def assemble_chat(events: list[SSEEvent], n: int | None) -> StreamResult:
    choices: dict[int, dict[str, Any]] = {}
    meta: dict[str, Any] = {}
    usage = None
    done = False
    error = None
    malformed = False
    first = None
    for ev in events:
        if ev.data.strip() == "[DONE]":
            done = True
            continue
        try:
            d = json.loads(ev.data)
        except ValueError:
            malformed = True
            continue
        if not isinstance(d, dict):
            continue
        if isinstance(d.get("error"), dict):
            error = _safe(d["error"].get("type")) or _safe(d["error"].get("code")) or "stream_error"
            continue
        for k in ("id", "model", "service_tier"):
            if isinstance(d.get(k), str):
                meta[k] = d[k]
        if isinstance(d.get("usage"), dict):
            usage = d["usage"]
        for ch in d.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            idx = ch.get("index", 0)
            st = choices.setdefault(idx, {"content": None, "refusal": None, "tools": {}, "finish": None})
            delta = ch.get("delta") or {}
            if _nonempty(delta.get("content")):
                st["content"] = (st["content"] or "") + delta["content"]
                first = first if first is not None else ev.ts_ns
            if _nonempty(delta.get("refusal")):
                st["refusal"] = (st["refusal"] or "") + delta["refusal"]
                first = first if first is not None else ev.ts_ns
            for tc in delta.get("tool_calls") or []:
                ti = tc.get("index", 0)
                t = st["tools"].setdefault(ti, {"id": None, "name": "", "args": ""})
                if tc.get("id"):
                    t["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    t["name"] += fn["name"]
                if _nonempty(fn.get("arguments")):
                    t["args"] += fn["arguments"]
                    first = first if first is not None else ev.ts_ns
            if ch.get("finish_reason"):
                st["finish"] = ch["finish_reason"]
    all_finished = bool(choices) and all(c["finish"] for c in choices.values()) and (n is None or len(choices) >= n)
    terminal = done or all_finished
    obj = {
        "id": meta.get("id"),
        "model": meta.get("model"),
        "service_tier": meta.get("service_tier"),
        "choices": [
            {
                "index": i,
                "finish_reason": c["finish"],
                "message": {
                    "role": "assistant",
                    "content": c["content"],
                    "refusal": c["refusal"],
                    "tool_calls": [
                        {"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": t["args"]}}
                        for _, t in sorted(c["tools"].items())
                    ] or None,
                },
            }
            for i, c in sorted(choices.items())
        ],
        "usage": usage,
    }
    return StreamResult(obj, terminal, error, malformed, first)


_RESP_OUTPUT_DELTAS = {"response.output_text.delta", "response.function_call_arguments.delta", "response.reasoning_summary_text.delta", "response.reasoning_text.delta", "response.refusal.delta"}


def assemble_responses(events: list[SSEEvent]) -> StreamResult:
    final = None
    terminal = False
    error = None
    malformed = False
    first = None
    for ev in events:
        try:
            d = json.loads(ev.data)
        except ValueError:
            malformed = True
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type") or ev.event
        if t in _RESP_OUTPUT_DELTAS and _nonempty(d.get("delta")):
            first = first if first is not None else ev.ts_ns
        elif t in ("response.completed", "response.incomplete", "response.failed"):
            terminal = True
            final = d.get("response") if isinstance(d.get("response"), dict) else None
        elif t == "error":
            error = _safe(d.get("code")) or _safe((d.get("error") or {}).get("type") if isinstance(d.get("error"), dict) else None) or "stream_error"
    return StreamResult(final, terminal, error, malformed, first)


def assemble_anthropic(events: list[SSEEvent]) -> StreamResult:
    msg: dict[str, Any] = {}
    blocks: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    stop = None
    terminal = False
    error = None
    malformed = False
    first = None
    for ev in events:
        try:
            d = json.loads(ev.data)
        except ValueError:
            malformed = True
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type") or ev.event
        if t == "message_start":
            m = d.get("message") or {}
            msg = {"id": m.get("id"), "model": m.get("model")}
            if isinstance(m.get("usage"), dict):
                usage.update({k: v for k, v in m["usage"].items() if v is not None})
        elif t == "content_block_start":
            blk = dict(d.get("content_block") or {})
            if blk.get("type") == "tool_use":
                blk["_json"] = ""
            blocks[d.get("index", 0)] = blk
        elif t == "content_block_delta":
            blk = blocks.setdefault(d.get("index", 0), {"type": "text", "text": ""})
            delta = d.get("delta") or {}
            dt = delta.get("type")
            if dt == "text_delta":
                blk["text"] = blk.get("text", "") + (delta.get("text") or "")
                if _nonempty(delta.get("text")):
                    first = first if first is not None else ev.ts_ns
            elif dt == "input_json_delta":
                blk["_json"] = blk.get("_json", "") + (delta.get("partial_json") or "")
                if _nonempty(delta.get("partial_json")):
                    first = first if first is not None else ev.ts_ns
            elif dt == "thinking_delta":
                blk["thinking"] = blk.get("thinking", "") + (delta.get("thinking") or "")
                if _nonempty(delta.get("thinking")):
                    first = first if first is not None else ev.ts_ns
        elif t == "message_delta":
            delta = d.get("delta") or {}
            if delta.get("stop_reason"):
                stop = delta["stop_reason"]
            if isinstance(d.get("usage"), dict):
                usage.update({k: v for k, v in d["usage"].items() if v is not None})
        elif t == "message_stop":
            terminal = True
        elif t == "error":
            error = _safe((d.get("error") or {}).get("type") if isinstance(d.get("error"), dict) else None) or "stream_error"
    content = []
    for _, blk in sorted(blocks.items()):
        blk = dict(blk)
        if blk.get("type") == "tool_use":
            js = blk.pop("_json", "")
            if js:
                try:
                    blk["input"] = strict_loads(js)
                except (CanonicalError, ValueError):
                    blk["_raw_args"] = js
        content.append(blk)
    obj = {"id": msg.get("id"), "model": msg.get("model"), "content": content, "stop_reason": stop, "usage": usage or None}
    return StreamResult(obj, terminal, error, malformed, first)


class DecodeLimitError(ValueError):
    pass


def decode_body(body: bytes, encoding: str | None, max_bytes: int = 4 << 20) -> bytes | None:
    enc = (encoding or "identity").lower().strip()
    if enc in ("identity", ""):
        if len(body) > max_bytes:
            raise DecodeLimitError("decoded capture exceeds limit")
        return body
    def bounded_inflate(wbits: int) -> bytes:
        decoder = zlib.decompressobj(wbits)
        result = decoder.decompress(body, max_bytes + 1)
        if len(result) > max_bytes:
            raise DecodeLimitError("decoded capture exceeds limit")
        if not decoder.eof:
            raise zlib.error("incomplete compressed capture")
        return result
    try:
        if enc == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                result = stream.read(max_bytes + 1)
            if len(result) > max_bytes:
                raise DecodeLimitError("decoded capture exceeds limit")
            return result
        if enc == "deflate":
            try:
                return bounded_inflate(zlib.MAX_WBITS)
            except zlib.error:
                return bounded_inflate(-zlib.MAX_WBITS)
    except (OSError, zlib.error, EOFError):
        return None
    return None


def parse_sse(chunks: list[tuple[int, bytes]]) -> list[SSEEvent]:
    p = SSEParser()
    events: list[SSEEvent] = []
    for ts, data in chunks:
        events.extend(p.feed(data, ts))
    if chunks:
        p.close(chunks[-1][0])
    return events
