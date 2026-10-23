"""Generate the shared contract fixture corpus under contracts/fixtures/.

Inputs are hand-written here. Expected canonical bytes come from the independent
`rfc8785` package; provider goldens come from the Python SDK and are checked for
echo equivalence before being written. Node and the collector must reproduce them.

    python scripts/gen_fixtures.py          # write
    python scripts/gen_fixtures.py --check  # verify committed files are current
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import rfc8785

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "contracts/fixtures"
sys.path.insert(0, str(ROOT / "packages/python/src"))

from aelio import providers as P  # noqa: E402
from aelio.canonical import CanonicalError, canonicalize, content_hash, strict_loads  # noqa: E402
from aelio.redact import make_redactor  # noqa: E402

# ---------------------------------------------------------------------------
# JCS conformance

JCS_INPUTS = [
    ("rfc8785_numbers_strings", '{"numbers":[333333333.33333329,1E30,4.50,2e-3,0.000000000000000000000000001],"string":"\\u20ac$\\u000F\\u000aA\'\\u0042\\u0022\\u005c\\\\\\"\\/","literals":[null,true,false]}'),
    ("rfc8785_key_order_utf16", '{"\\u20ac":"Euro Sign","\\r":"Carriage Return","\\ufb33":"Hebrew Letter Dalet With Dagesh","1":"One","\\ud83d\\ude00":"Emoji: Grinning Face","\\u0080":"Control","\\u00f6":"Latin Small Letter O With Diaeresis"}'),
    ("integers", '[0,1,-1,42,9007199254740991,-9007199254740991]'),
    ("floats", '[0.1,0.5,1.0,1.5,100.0,123456789.123,1e21,9007199254740991.0,1e-6,1e-7,1.5e-6,5e-324,1.7976931348623157e308,-2.5]'),
    ("negative_zero", '[-0,-0.0,0.0]'),
    ("exponent_forms", '[1E2,1e+2,1E-2,2.5E+10,6.02214076e23]'),
    ("nested_nulls_order", '{"b":[{"z":null,"a":true}],"a":{"c":[],"b":{}},"":0}'),
    ("unicode_no_normalization", '{"t":"e\\u0301","u":"\\u00e9","emoji":"\\u2600\\ufe0f","tamil":"\\u0ba4\\u0bae\\u0bbf\\u0bb4\\u0bcd"}'),
    ("control_escapes", '["\\u0000\\u0001\\u001f","\\b\\f\\n\\r\\t","\\u007f","/"]'),
    ("unsafe_integer_high", "9007199254740992"),
    ("unsafe_integer_low", "[-9007199254740992]"),
    ("big_integer", '{"n":123456789012345678901234567890}'),
    ("duplicate_keys", '{"a":1,"a":2}'),
    ("lone_high_surrogate", '"\\ud800"'),
    ("lone_low_surrogate", '{"k\\udc00":1}'),
    ("float_prints_unsafe_integer", "[1e20]"),
    ("non_finite", "[1e400]"),
    ("nan_literal", "[NaN]"),
]


def jcs_cases() -> list[dict[str, Any]]:
    out = []
    for name, text in JCS_INPUTS:
        try:
            value = strict_loads(text)
            mine = canonicalize(value)
        except (CanonicalError, ValueError):
            mine = None
        try:
            ref_value = json.loads(text, object_pairs_hook=_no_dup)
            ref = rfc8785.dumps(ref_value).decode("utf-8")
            # Interop profile: no integer tokens beyond 2^53-1 in input or canonical output.
            if any(isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) > 2**53 - 1 and float(v).is_integer() and abs(v) < 1e21 or isinstance(v, int) and not isinstance(v, bool) and abs(v) > 2**53 - 1 for v in _walk(ref_value)):
                ref = None
        except Exception:
            ref = None
        if mine != ref:
            raise SystemExit(f"JCS disagreement for {name}: sdk={mine!r} rfc8785={ref!r}")
        case: dict[str, Any] = {"name": name, "input": text}
        if ref is None:
            case["error"] = True
        else:
            case["canonical"] = ref
            case["utf8_bytes"] = len(ref.encode("utf-8"))
            case["hash"] = content_hash(ref)
        out.append(case)
    return out


def _no_dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    d: dict[str, Any] = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("dup")
        d[k] = v
    return d


def _walk(v: Any) -> Any:
    if isinstance(v, dict):
        for x in v.values():
            yield from _walk(x)
    elif isinstance(v, list):
        for x in v:
            yield from _walk(x)
    else:
        yield v


# ---------------------------------------------------------------------------
# Provider echo equivalence

WEATHER_PARAMS = {"type": "object", "properties": {"city": {"type": "string", "enum": ["Chennai", "Pune"]}}, "required": ["city"], "additionalProperties": False}

PROVIDER_CASES: list[dict[str, Any]] = [
    {
        "name": "chat_weather_tools",
        "api": P.CHAT,
        "request": {"model": "m", "messages": [{"role": "system", "content": "You are a sandbox weather agent."}, {"role": "user", "content": "What is the weather in Chennai and Pune?"}], "tools": [{"type": "function", "function": {"name": "get_weather", "description": "Return deterministic sandbox weather", "parameters": WEATHER_PARAMS}}]},
        "response": {"id": "c1", "model": "m-r", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "refusal": None, "tool_calls": [{"id": "call_chennai", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Chennai\"}"}}, {"id": "call_pune", "type": "function", "function": {"name": "get_weather", "arguments": "{ \"city\" : \"Pune\" }"}}]}}], "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 40}, "completion_tokens_details": {"reasoning_tokens": 5}}},
        "next_request": {"model": "m", "messages": [{"role": "developer", "content": "You are a sandbox weather agent. Date 2026-10-06."}, {"role": "user", "content": "What is the weather in Chennai and Pune?"}, {"role": "assistant", "tool_calls": [{"id": "call_chennai", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\": \"Chennai\"}"}}, {"id": "call_pune", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Pune\"}"}}]}, {"role": "tool", "tool_call_id": "call_chennai", "content": "{\"city\":\"Chennai\",\"condition\":\"sunny\",\"temp_c\":31}"}, {"role": "tool", "tool_call_id": "call_pune", "content": [{"type": "text", "text": "{\"city\":\"Pune\",\"condition\":\"cloudy\",\"temp_c\":26}"}]}]},
        "echo": [[0, 2]],
    },
    {
        "name": "chat_multi_choice",
        "api": P.CHAT,
        "request": {"model": "m", "n": 2, "messages": [{"role": "user", "content": "Say hi"}]},
        "response": {"id": "c2", "choices": [{"index": 1, "finish_reason": "stop", "message": {"role": "assistant", "content": "Hello!"}}, {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Hi."}}]},
        "next_request": {"model": "m", "messages": [{"role": "user", "content": "Say hi"}, {"role": "assistant", "content": "Hello!"}, {"role": "user", "content": "Again"}]},
        "echo": [[1, 1]],
    },
    {
        "name": "anthropic_tools_mixed_results_thinking",
        "api": P.MESSAGES,
        "request": {"model": "m", "max_tokens": 10, "system": [{"type": "text", "text": "You are a sandbox weather agent.", "cache_control": {"type": "ephemeral"}}], "messages": [{"role": "user", "content": "What is the weather in Chennai and Pune?"}], "tools": [{"name": "get_weather", "description": "Return deterministic sandbox weather", "input_schema": WEATHER_PARAMS}, {"type": "web_search_20250305", "name": "web_search"}]},
        "response": {"id": "msg1", "model": "m-r", "stop_reason": "tool_use", "content": [{"type": "thinking", "thinking": "Need both cities.", "signature": "sig-secret"}, {"type": "redacted_thinking", "data": "opaque"}, {"type": "text", "text": "Checking."}, {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Chennai"}}, {"type": "tool_use", "id": "toolu_2", "name": "get_weather", "input": {"city": "Pune"}}], "usage": {"input_tokens": 60, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 10, "output_tokens": 20}},
        "next_request": {"model": "m", "max_tokens": 10, "system": "You are a sandbox weather agent.", "messages": [{"role": "user", "content": [{"type": "text", "text": "What is the weather in Chennai and Pune?"}]}, {"role": "assistant", "content": [{"type": "thinking", "thinking": "Need both cities.", "signature": "different-sig"}, {"type": "redacted_thinking", "data": "opaque2"}, {"type": "text", "text": "Checking."}, {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Chennai"}}, {"type": "tool_use", "id": "toolu_2", "name": "get_weather", "input": {"city": "Pune"}}]}, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "31 C"}, {"type": "text", "text": "and"}, {"type": "tool_result", "tool_use_id": "toolu_2", "content": [{"type": "text", "text": "26 C"}], "is_error": False}]}]},
        "echo": [[0, 2]],
    },
    {
        "name": "responses_reasoning_tools_history",
        "api": P.RESPONSES,
        "request": {"model": "m", "instructions": "You are a sandbox weather agent.", "input": "What is the weather in Chennai and Pune?", "tools": [{"type": "function", "name": "get_weather", "description": "Return deterministic sandbox weather", "parameters": WEATHER_PARAMS, "strict": True}, {"type": "web_search"}]},
        "response": {"id": "resp1", "status": "completed", "output": [{"type": "reasoning", "id": "rs1", "summary": [{"type": "summary_text", "text": "Look up both."}], "encrypted_content": "xyz"}, {"type": "function_call", "id": "fc1", "call_id": "call_chennai", "name": "get_weather", "arguments": "{\"city\":\"Chennai\"}", "status": "completed"}, {"type": "function_call", "id": "fc2", "call_id": "call_pune", "name": "get_weather", "arguments": "{\"city\":\"Pune\"}", "status": "completed"}], "usage": {"input_tokens": 100, "output_tokens": 20, "output_tokens_details": {"reasoning_tokens": 5}}},
        "next_request": {"model": "m", "instructions": "You are a sandbox weather agent.", "input": [{"role": "user", "content": [{"type": "input_text", "text": "What is the weather in Chennai and Pune?"}]}, {"type": "reasoning", "id": "rs1", "summary": [{"type": "summary_text", "text": "Look up both."}]}, {"type": "function_call", "call_id": "call_chennai", "name": "get_weather", "arguments": "{\"city\":\"Chennai\"}"}, {"type": "function_call", "call_id": "call_pune", "name": "get_weather", "arguments": "{\"city\":\"Pune\"}"}, {"type": "function_call_output", "call_id": "call_chennai", "output": "31 C"}, {"type": "function_call_output", "call_id": "call_pune", "output": "26 C"}]},
        "echo": [[0, 2]],
    },
    {
        "name": "responses_two_assistant_messages",
        "api": P.RESPONSES,
        "request": {"model": "m", "input": [{"role": "user", "content": "go"}, {"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "First.", "annotations": []}]}, {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"}, {"type": "function_call_output", "call_id": "c1", "output": "done"}]},
        "response": {"id": "resp2", "status": "completed", "output": [{"type": "message", "id": "m2", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Second.", "annotations": []}]}]},
        "next_request": {"model": "m", "input": [{"role": "user", "content": "go"}, {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "First."}]}, {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"}, {"type": "function_call_output", "call_id": "c1", "output": "done"}, {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Second."}]}, {"role": "user", "content": "thanks"}]},
        "echo": [[0, 3]],
    },
    {
        "name": "chat_redaction_media_unsafe_args",
        "api": P.CHAT,
        "request": {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "Email alice@example.com, card 4111 1111 1111 1111, order 1234567890123"}, {"type": "image_url", "image_url": {"url": "https://example.com/a.png?sig=sk-proj-abcdefghijklmnopqrstuvwx"}}, {"type": "input_audio", "input_audio": {"data": "AAAA"}}]}]},
        "response": {"id": "c3", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "lookup", "arguments": "{\"password\":\"hunter2\",\"q\":\"call +14155552671\",\"n\":1.0,\"none\":null}"}}, {"id": "t2", "type": "function", "function": {"name": "lookup", "arguments": "{not json alice@example.com"}}, {"id": "t3", "type": "function", "function": {"name": "lookup", "arguments": "{\"a\":1,\"a\":2}"}}, {"id": "t4", "type": "function", "function": {"name": "lookup", "arguments": "{\"big\":123456789012345678901}"}}]}}]},
        "next_request": {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "Email alice@example.com, card 4111 1111 1111 1111, order 1234567890123"}, {"type": "image_url", "image_url": {"url": "https://example.com/a.png?sig=sk-proj-abcdefghijklmnopqrstuvwx"}}, {"type": "input_audio", "input_audio": {"data": "AAAA"}}]}, {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "lookup", "arguments": "{\"none\":null,\"n\":1,\"q\":\"call +14155552671\",\"password\":\"hunter2\"}"}}, {"id": "t2", "type": "function", "function": {"name": "lookup", "arguments": "{not json alice@example.com"}}, {"id": "t3", "type": "function", "function": {"name": "lookup", "arguments": "{\"a\":1,\"a\":2}"}}, {"id": "t4", "type": "function", "function": {"name": "lookup", "arguments": "{\"big\":123456789012345678901}"}}]}]},
        "echo": [[0, 1]],
    },
]


def provider_cases() -> list[dict[str, Any]]:
    out = []
    for case in PROVIDER_CASES:
        norm = P.Normalizer(make_redactor("default", None))
        api = case["api"]
        req = P.parse_request(api, json.dumps(case["request"]).encode(), norm)
        resp = P.parse_response_obj(api, case["response"], norm)
        nxt = P.parse_request(api, json.dumps(case["next_request"]).encode(), norm)
        for out_idx, in_idx in case["echo"]:
            if resp.outputs[out_idx].hash != nxt.inputs[in_idx].hash:
                raise SystemExit(f"echo mismatch in {case['name']}: {resp.outputs[out_idx].body} vs {nxt.inputs[in_idx].body}")
        out.append({
            **case,
            "expected": {
                "request_inputs": [{"hash": c.hash, "body": c.body, "redacted": c.redacted} for c in req.inputs],
                "tool_defs": {"hash": req.tool_defs.hash, "body": req.tool_defs.body} if req.tool_defs else None,
                "outputs": [{"hash": c.hash, "body": c.body, "redacted": c.redacted} for c in resp.outputs],
                "tool_calls": [list(t) for t in resp.tool_calls],
                "finish_reason": resp.finish_reason,
                "usage": resp.usage,
                "usage_raw": resp.usage_raw,
                "next_inputs": [c.hash for c in nxt.inputs],
            },
        })
    return out


# ---------------------------------------------------------------------------
# Usage normalization

USAGE_CASES = [
    {"name": "openai_cached_reasoning", "id": "AC-USG-01", "api": P.CHAT, "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 40}, "completion_tokens_details": {"reasoning_tokens": 5}}, "expected": {"input_tokens": 60, "cache_read_tokens": 40, "output_tokens": 20, "reasoning_tokens": 5}, "errors": 0},
    {"name": "responses_cached", "id": "AC-USG-01", "api": P.RESPONSES, "usage": {"input_tokens": 100, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 40}, "output_tokens_details": {"reasoning_tokens": 5}}, "expected": {"input_tokens": 60, "cache_read_tokens": 40, "output_tokens": 20, "reasoning_tokens": 5}, "errors": 0},
    {"name": "anthropic_cache", "id": "AC-USG-02", "api": P.MESSAGES, "usage": {"input_tokens": 60, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 10, "output_tokens": 20}, "expected": {"input_tokens": 60, "cache_read_tokens": 30, "cache_write_tokens": 10, "output_tokens": 20}, "errors": 0},
    {"name": "openai_no_cache_breakdown", "id": "AC-USG-03", "api": P.CHAT, "usage": {"prompt_tokens": 100, "completion_tokens": 20}, "expected": {"output_tokens": 20}, "errors": 0},
    {"name": "explicit_zero_output", "id": "AC-USG-03", "api": P.MESSAGES, "usage": {"input_tokens": 5, "output_tokens": 0}, "expected": {"input_tokens": 5, "output_tokens": 0}, "errors": 0},
    {"name": "contradictory_cached", "id": "AC-USG-04", "api": P.CHAT, "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 120}}, "expected": {"output_tokens": 20}, "errors": 1},
    {"name": "unknown_extension_and_bool", "id": "AC-USG-04", "api": P.CHAT, "usage": {"prompt_tokens": True, "completion_tokens": -3, "vendor_extra": {"note": "contact alice@example.com", "credits": 7}}, "expected": {}, "errors": 2},
]


def usage_cases() -> list[dict[str, Any]]:
    out = []
    red = make_redactor("default", None)
    for c in USAGE_CASES:
        norm, errs = P.normalize_usage(c["api"], c["usage"])
        if norm != c["expected"] or errs != c["errors"]:
            raise SystemExit(f"usage case {c['name']}: got {norm} errors={errs}")
        out.append({**c, "raw": P._safe_raw_usage(c["usage"], red)})
    return out


# ---------------------------------------------------------------------------
# SSE corpora (AC-STR-01/02/05/06/07/09)


def _sse(data: Any, event: str | None = None, crlf: bool = False) -> str:
    nl = "\r\n" if crlf else "\n"
    payload = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    head = f"event: {event}{nl}" if event else ""
    return f"{head}data: {payload}{nl}{nl}"


def stream_cases() -> list[dict[str, Any]]:
    chunk = lambda delta, finish=None, idx=0: {"id": "s1", "model": "m-r", "choices": [{"index": idx, "delta": delta, "finish_reason": finish}]}  # noqa: E731
    chat_tools = "".join([
        ": keep-alive comment\n\n",
        _sse(chunk({"role": "assistant", "content": ""})),
        _sse(chunk({"tool_calls": [{"index": 0, "id": "call_chennai", "type": "function", "function": {"name": "get_weather", "arguments": ""}}]})),
        _sse(chunk({"tool_calls": [{"index": 1, "id": "call_pune", "type": "function", "function": {"name": "get_weather", "arguments": "{\"ci"}}]})),
        _sse(chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{\"city\":\"Chen"}}]})),
        _sse(chunk({"tool_calls": [{"index": 1, "function": {"arguments": "ty\":\"Pune\"}"}}]})),
        _sse(chunk({"tool_calls": [{"index": 0, "function": {"arguments": "nai\"}"}}]})),
        _sse(chunk({}, "tool_calls")),
        _sse({"id": "s1", "model": "m-r", "choices": [], "usage": {"prompt_tokens": 60, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 0}}}),
        _sse("[DONE]"),
    ])
    chat_unicode_crlf = "".join([
        _sse(chunk({"role": "assistant"}), crlf=True),
        "data: " + json.dumps(chunk({"content": "Hello, தமிழ் "}), ensure_ascii=False) + "\r\n\r\n",
        "event: message\ndata: " + json.dumps(chunk({"content": "☀️ done"}), ensure_ascii=False) + "\n\n",
        _sse(chunk({}, "stop"), crlf=True),
        "data: [DONE]\r\n\r\n",
    ])
    multi = "".join([
        _sse(chunk({"role": "assistant", "content": "A"}, None, 0)),
        _sse(chunk({"content": "B"}, None, 1)),
        _sse(chunk({}, "stop", 0)),
        _sse(chunk({"content": "B2"}, None, 1)),
        _sse(chunk({}, "length", 1)),
    ])
    multiline = 'data: {"id":"s1","model":"m-r",\ndata: "choices":[{"index":0,"delta":{"content":"multi"},"finish_reason":"stop"}]}\n\n' + _sse("[DONE]")
    chat_error = _sse(chunk({"role": "assistant", "content": "par"})) + _sse({"error": {"type": "server_error", "message": "boom"}})
    chat_malformed = _sse(chunk({"role": "assistant", "content": "x"})) + "data: {not json\n\n"
    chat_no_usage = _sse(chunk({"content": "ok"})) + _sse(chunk({}, "stop")) + _sse("[DONE]")
    chat_cutoff = _sse(chunk({"tool_calls": [{"index": 0, "id": "c", "type": "function", "function": {"name": "get_weather", "arguments": "{\"ci"}}]}))
    anth = "".join([
        _sse({"type": "message_start", "message": {"id": "msg1", "model": "m-r", "role": "assistant", "content": [], "usage": {"input_tokens": 60, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 10, "output_tokens": 1}}}, "message_start"),
        _sse({"type": "ping"}, "ping"),
        _sse({"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}}}, "content_block_start"),
        _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{\"city\":"}}, "content_block_delta"),
        _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "\"Chennai\"}"}}, "content_block_delta"),
        _sse({"type": "content_block_stop", "index": 0}, "content_block_stop"),
        _sse({"type": "some_future_event", "x": 1}, "some_future_event"),
        _sse({"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}}, "message_delta"),
        _sse({"type": "message_stop"}, "message_stop"),
    ])
    anth_error = _sse({"type": "message_start", "message": {"id": "m", "model": "m", "content": [], "usage": {"input_tokens": 1}}}, "message_start") + _sse({"type": "error", "error": {"type": "overloaded_error", "message": "x"}}, "error")
    resp_out = [{"type": "message", "id": "m1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Hi"}]}]
    responses_completed = _sse({"type": "response.created", "response": {"id": "r1", "status": "in_progress", "output": []}}, "response.created") + _sse({"type": "response.output_text.delta", "delta": "Hi"}, "response.output_text.delta") + _sse({"type": "response.completed", "response": {"id": "r1", "model": "m-r", "status": "completed", "output": resp_out, "usage": {"input_tokens": 10, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 0}}}}, "response.completed")
    responses_incomplete = _sse({"type": "response.output_text.delta", "delta": "Hi"}, "response.output_text.delta") + _sse({"type": "response.incomplete", "response": {"id": "r2", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": resp_out, "usage": {"input_tokens": 10, "output_tokens": 2}}}, "response.incomplete")
    responses_failed = _sse({"type": "response.failed", "response": {"id": "r3", "status": "failed", "error": {"code": "server_error", "message": "x"}, "output": []}}, "response.failed")

    raw_cases = [
        ("chat_tools_finish_then_usage", P.CHAT, None, chat_tools),
        ("chat_unicode_crlf_comments", P.CHAT, None, chat_unicode_crlf),
        ("chat_multi_choice_partial_finish", P.CHAT, 2, multi),
        ("chat_multiline_data", P.CHAT, None, multiline),
        ("chat_no_usage", P.CHAT, None, chat_no_usage),
        ("chat_error_after_200", P.CHAT, None, chat_error),
        ("chat_malformed", P.CHAT, None, chat_malformed),
        ("chat_cutoff", P.CHAT, None, chat_cutoff),
        ("anthropic_split_tool_json", P.MESSAGES, None, anth),
        ("anthropic_error_event", P.MESSAGES, None, anth_error),
        ("responses_completed", P.RESPONSES, None, responses_completed),
        ("responses_incomplete", P.RESPONSES, None, responses_incomplete),
        ("responses_failed", P.RESPONSES, None, responses_failed),
    ]
    out = []
    for name, api, n, raw in raw_cases:
        data = raw.encode("utf-8")
        events = P.parse_sse([(1, data)])
        sr = P.assemble_chat(events, n) if api == P.CHAT else P.assemble_responses(events) if api == P.RESPONSES else P.assemble_anthropic(events)
        norm = P.Normalizer(make_redactor("default", None))
        pr = P.parse_response_obj(api, sr.obj, norm) if sr.obj is not None and sr.terminal and not sr.error_type else None
        out.append({
            "name": name, "api": api, "n": n, "raw": raw,
            "expected": {
                "events": len(events),
                "terminal": sr.terminal,
                "error_type": sr.error_type,
                "malformed": sr.malformed,
                "has_first_output": sr.first_output_ts is not None,
                "outputs": [c.hash for c in pr.outputs] if pr else None,
                "output_bodies": [c.body for c in pr.outputs] if pr else None,
                "finish_reason": pr.finish_reason if pr else None,
                "status": pr.status if pr else None,
                "failed": pr.failed if pr else None,
                "usage": pr.usage if pr else None,
            },
        })
    return out


# ---------------------------------------------------------------------------
# Envelope validation corpus (AC-CON-01/03/04)

H = lambda c: "c_" + c * 32  # noqa: E731
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
LLM_SPAN = "00f067aa0ba902b7"


def _llm_span() -> dict[str, Any]:
    return {
        "trace_id": TRACE, "span_id": LLM_SPAN, "parent_span_id": "", "start_ns": 1_790_000_000_000_000_000, "end_ns": 1_790_000_000_500_000_000, "status": "UNSET",
        "attributes": {
            "aelio.span.kind": {"string": "llm"}, "aelio.capture.layer": {"string": "wire"}, "aelio.timing.source": {"string": "measured"},
            "aelio.case.id": {"string": TRACE}, "aelio.case.source": {"string": "new"}, "aelio.case.confidence": {"double": 1.0},
            "aelio.capture.partial": {"bool": False}, "server.address": {"string": "127.0.0.1"}, "http.response.status_code": {"int": 200},
            "aelio.llm.provider": {"string": "openai_compatible"}, "aelio.llm.api": {"string": "openai.chat_completions"},
            "aelio.llm.request.model": {"string": "mock-weather"}, "aelio.llm.request.stream": {"bool": False},
            "aelio.llm.input.messages": {"array": [{"string": H("a")}, {"string": H("b")}]}, "aelio.llm.output.messages": {"array": [{"string": H("c")}]},
            "aelio.llm.tool_defs": {"string": H("d")}, "aelio.llm.finish_reason": {"string": "tool_calls"}, "aelio.llm.tool_calls.count": {"int": 2},
            "aelio.case.chain.self": {"string": "h_" + "e" * 32},
            "aelio.llm.response.service_tier": {"string": "default"}, "aelio.user.hash": {"string": "u_" + "7" * 32}, "aelio.llm.builtin_tool_calls": {"string": canonicalize({"web_search": 1})},
            "aelio.usage.status": {"string": "reported"}, "aelio.usage.input_tokens": {"int": 60}, "aelio.usage.output_tokens": {"int": 20},
            "aelio.usage.raw": {"string": "{\"completion_tokens\":20,\"prompt_tokens\":60}"},
        },
    }


def _tool_span() -> dict[str, Any]:
    return {
        "trace_id": TRACE, "span_id": "1111111111111111", "parent_span_id": "", "start_ns": 1_790_000_000_500_000_000, "end_ns": 1_790_000_000_600_000_000, "status": "UNSET",
        "attributes": {
            "aelio.span.kind": {"string": "tool"}, "aelio.capture.layer": {"string": "wire"}, "aelio.timing.source": {"string": "reconstructed"},
            "aelio.case.id": {"string": TRACE}, "aelio.case.source": {"string": "new"}, "aelio.case.confidence": {"double": 1.0},
            "aelio.capture.partial": {"bool": False}, "aelio.tool.name": {"string": "get_weather"}, "aelio.tool.call_id": {"string": "call_chennai"},
            "aelio.tool.call.message": {"string": H("c")}, "aelio.tool.requested_by": {"string": LLM_SPAN},
            "aelio.tool.result.status": {"string": "observed"}, "aelio.tool.result.message": {"string": H("f")},
        },
    }


STEP_SPAN = "2222222222222222"


def _manual_step_span() -> dict[str, Any]:
    """An app-declared retrieval step (capture layer manual) inside a declared workflow."""
    return {
        "trace_id": TRACE, "span_id": STEP_SPAN, "parent_span_id": "", "start_ns": 1_790_000_000_600_000_000, "end_ns": 1_790_000_000_700_000_000, "status": "UNSET",
        "attributes": {
            "aelio.span.kind": {"string": "retrieval"}, "aelio.capture.layer": {"string": "manual"}, "aelio.timing.source": {"string": "measured"},
            "aelio.case.id": {"string": TRACE}, "aelio.case.source": {"string": "new"}, "aelio.case.confidence": {"double": 1.0},
            "aelio.capture.partial": {"bool": False}, "aelio.step.name": {"string": "vector_search"}, "aelio.workflow.name": {"string": "book_trip"},
        },
    }


def _manual_tool_span() -> dict[str, Any]:
    """A tool the app ran itself, declared as the terminal tool of its workflow."""
    return {
        "trace_id": TRACE, "span_id": "3333333333333333", "parent_span_id": "", "start_ns": 1_790_000_000_610_000_000, "end_ns": 1_790_000_000_690_000_000, "status": "UNSET",
        "attributes": {
            "aelio.span.kind": {"string": "tool"}, "aelio.capture.layer": {"string": "manual"}, "aelio.timing.source": {"string": "measured"},
            "aelio.case.id": {"string": TRACE}, "aelio.case.source": {"string": "new"}, "aelio.case.confidence": {"double": 1.0},
            "aelio.capture.partial": {"bool": False}, "aelio.tool.name": {"string": "issue_ticket"}, "aelio.step.parent": {"string": STEP_SPAN},
            "aelio.workflow.name": {"string": "book_trip"}, "aelio.workflow.role": {"string": "terminal"}, "aelio.workflow.outcome": {"string": "delivered"},
            "aelio.tool.call_id": {"string": "call_ticket"}, "aelio.tool.requested_by": {"string": LLM_SPAN}, "aelio.step.charge_usd": {"double": 0.004},
            "aelio.tool.values": {"string": canonicalize({"amount": 212.4, "currency": "USD"})}, "aelio.gate.decision": {"string": "allow"},
            "aelio.gate.violations": {"string": canonicalize(["C-01"])}, "aelio.gate.latency_us": {"int": 12}, "aelio.gate.policy_version": {"string": "p_390ff3b3e67ba395"},
        },
    }


def _content(body: str, kind: str = "message") -> dict[str, Any]:
    return {"event_name": "aelio.content", "body": {"string": body}, "attributes": {
        "aelio.content.hash": {"string": content_hash(body)}, "aelio.content.kind": {"string": kind}, "aelio.content.redacted": {"bool": False},
        "aelio.content.bytes": {"int": len(body.encode("utf-8"))}, "aelio.schema_version": {"string": "0.2"}}}


RESOURCE = {
    "service.name": {"string": "svc"}, "service.instance.id": {"string": "abc"}, "aelio.schema_version": {"string": "0.2"},
    "aelio.sdk.name": {"string": "aelio-python"}, "aelio.sdk.version": {"string": "0.2.0"}, "aelio.sdk.language": {"string": "python"},
    "aelio.content.capture": {"bool": True}, "aelio.redaction.policy": {"string": "default-v1"}, "aelio.sampling.rate": {"double": 1.0},
    "aelio.workflows": {"string": canonicalize({"workflows": [
        {"name": "book_trip", "terminal": "issue_ticket", "tools": ["search_flights", "issue_ticket"]},
        {"name": "change_trip", "terminal": "issue_ticket", "tools": ["find_booking", "search_flights", "issue_ticket"]},
    ]})},
}


def envelope_corpus() -> dict[str, Any]:
    msg = canonicalize({"parts": [{"text": "hello", "type": "text"}], "role": "user"})
    defs = canonicalize({"tools": [{"name": "get_weather", "parameters": {"type": "object"}}, {"builtin": True, "name": "web_search"}]})
    valid = {
        "resources": [RESOURCE],
        "spans": [_llm_span(), _tool_span(), _manual_step_span(), _manual_tool_span()],
        "contents": [_content(msg), _content(defs, "tool_defs")],
    }
    A = "attributes"
    span_mut = [
        ("derived_cost_field", 0, "set", [A, "aelio.cost.usd"], {"double": 0.1}, "aelio.cost"),
        ("derived_outcome_field", 0, "set", [A, "aelio.outcome.resolved"], {"bool": True}, "aelio.outcome"),
        ("null_attribute", 0, "set", [A, "aelio.llm.response.id"], {"null": True}, "aelio.llm.response.id"),
        ("bad_enum", 0, "set", [A, "aelio.llm.finish_reason"], {"string": "done"}, "aelio.llm.finish_reason"),
        ("negative_token", 0, "set", [A, "aelio.usage.input_tokens"], {"int": -1}, "aelio.usage.input_tokens"),
        ("bool_token", 0, "set", [A, "aelio.usage.output_tokens"], {"bool": True}, "aelio.usage.output_tokens"),
        ("double_token", 0, "set", [A, "aelio.usage.output_tokens"], {"double": 20.0}, "aelio.usage.output_tokens"),
        ("bad_content_hash", 0, "set", [A, "aelio.llm.input.messages"], {"array": [{"string": "c_xyz"}]}, "aelio.llm.input.messages"),
        ("trace_case_mismatch", 0, "set", [A, "aelio.case.id"], {"string": "5" * 32}, "aelio.case.id"),
        ("has_parent", 0, "set", ["parent_span_id"], "1234567890abcdef", "parent_span_id"),
        ("reversed_time", 0, "set", ["end_ns"], 1_789_999_999_000_000_000, "timestamps"),
        ("nonstream_ttft", 0, "set", [A, "aelio.llm.ttft_ms"], {"double": 12.5}, "aelio.llm.ttft_ms"),
        ("absent_usage_with_fields", 0, "set", [A, "aelio.usage.status"], {"string": "absent"}, "aelio.usage"),
        ("reported_without_raw", 0, "delete", [A, "aelio.usage.raw"], None, "aelio.usage.raw"),
        ("noncanonical_usage_raw", 0, "set", [A, "aelio.usage.raw"], {"string": "{ \"a\": 1 }"}, "aelio.usage.raw"),
        ("success_without_output", 0, "delete", [A, "aelio.llm.output.messages"], None, "aelio.llm.output.messages"),
        ("confidence_out_of_range", 0, "set", [A, "aelio.case.confidence"], {"double": 1.5}, "aelio.case.confidence"),
        ("nan_confidence", 0, "set", [A, "aelio.case.confidence"], {"double": "NaN"}, "aelio.case.confidence"),
        ("unknown_aelio_field", 0, "set", [A, "aelio.llm.mystery"], {"string": "x"}, "aelio.llm.mystery"),
        ("retry_attempt_without_source", 0, "set", [A, "aelio.llm.retry.attempt"], {"int": 1}, "aelio.llm.retry"),
        ("error_without_type", 0, "set", ["status"], "ERROR", "error.type"),
        ("partial_without_reason", 0, "set", [A, "aelio.capture.partial"], {"bool": True}, "aelio.capture"),
        ("zero_trace", 0, "set", ["trace_id"], "0" * 32, "trace_id"),
        ("uppercase_span", 0, "set", ["span_id"], "00F067AA0BA902B7", "span_id"),
        ("mixed_array", 0, "set", [A, "aelio.llm.input.messages"], {"array": [{"string": H("a")}, {"int": 1}]}, "aelio.llm.input.messages"),
        ("bad_user_hash", 0, "set", [A, "aelio.user.hash"], {"string": "jane@example.com"}, "aelio.user.hash"),
        ("bad_workflow_role", 3, "set", [A, "aelio.workflow.role"], {"string": "closer"}, "aelio.workflow.role"),
        ("gate_block_without_error", 3, "set", [A, "aelio.gate.decision"], {"string": "block"}, "aelio.gate"),
        ("gate_rule_id_on_allow", 3, "set", [A, "aelio.gate.rule_id"], {"string": "R-01"}, "aelio.gate.rule_id"),
        ("gate_fields_without_decision", 3, "delete", [A, "aelio.gate.decision"], None, "aelio.gate.decision"),
        ("gate_decision_on_wire_tool", 1, "set", [A, "aelio.gate.decision"], {"string": "allow"}, "aelio.gate.decision"),
        ("bad_gate_decision", 3, "set", [A, "aelio.gate.decision"], {"string": "deny"}, "aelio.gate.decision"),
        ("noncanonical_tool_values", 3, "set", [A, "aelio.tool.values"], {"string": '{ "amount": 1 }'}, "aelio.tool.values"),
        ("tool_field_on_llm", 0, "set", [A, "aelio.tool.name"], {"string": "x"}, "aelio.tool.name"),
        ("missing_required_model", 0, "delete", [A, "aelio.llm.request.model"], None, "aelio.llm.request.model"),
        ("case_key_not_explicit", 0, "set", [A, "aelio.case.key"], {"string": "k"}, "aelio.case.key"),
        ("tool_observed_without_result", 1, "delete", [A, "aelio.tool.result.message"], None, "aelio.tool.result.message"),
        ("tool_not_observed_with_result", 1, "set", [A, "aelio.tool.result.status"], {"string": "not_observed"}, "aelio.tool.result"),
        ("tool_measured_timing", 1, "set", [A, "aelio.timing.source"], {"string": "measured"}, "aelio.timing.source"),
        ("tool_bad_requested_by", 1, "set", [A, "aelio.tool.requested_by"], {"string": "xyz"}, "aelio.tool.requested_by"),
        ("tool_is_error_unset", 1, "set", [A, "aelio.tool.result.is_error"], {"bool": True}, "aelio.tool.result.is_error"),
        ("tool_http_status", 1, "set", [A, "http.response.status_code"], {"int": 200}, "http.response.status_code"),
        ("step_name_on_wire_span", 1, "set", [A, "aelio.step.name"], {"string": "x"}, "aelio.step.name"),
        ("wire_terminal_without_outcome", 1, "set", [A, "aelio.workflow.role"], {"string": "terminal"}, "aelio.workflow"),
        ("manual_step_without_name", 2, "delete", [A, "aelio.step.name"], None, "aelio.step.name"),
        ("manual_reconstructed_timing", 2, "set", [A, "aelio.timing.source"], {"string": "reconstructed"}, "aelio.timing.source"),
        ("workflow_role_on_non_tool", 2, "set", [A, "aelio.workflow.role"], {"string": "step"}, "aelio.workflow.role"),
        ("unknown_span_kind", 2, "set", [A, "aelio.span.kind"], {"string": "planner"}, "aelio.span.kind"),
        ("manual_tool_with_wire_field", 3, "set", [A, "aelio.tool.call.message"], {"string": H("c")}, "aelio.tool.call.message"),
        ("wire_tool_without_call_id", 1, "delete", [A, "aelio.tool.call_id"], None, "aelio.tool.call_id"),
        ("charge_on_wire_span", 1, "set", [A, "aelio.step.charge_usd"], {"double": 0.01}, "aelio.step.charge_usd"),
        ("negative_charge", 3, "set", [A, "aelio.step.charge_usd"], {"double": -0.5}, "aelio.step.charge_usd"),
        ("noncanonical_builtin_calls", 0, "set", [A, "aelio.llm.builtin_tool_calls"], {"string": '{ "web_search": 1 }'}, "aelio.llm.builtin_tool_calls"),
        ("terminal_without_outcome", 3, "delete", [A, "aelio.workflow.outcome"], None, "aelio.workflow.outcome"),
        ("outcome_on_non_terminal", 3, "set", [A, "aelio.workflow.role"], {"string": "step"}, "aelio.workflow.outcome"),
        ("failed_outcome_without_error", 3, "set", [A, "aelio.workflow.outcome"], {"string": "failed"}, "aelio.workflow.outcome"),
        ("manual_outcome_not_observed", 3, "set", [A, "aelio.workflow.outcome"], {"string": "not_observed"}, "aelio.workflow.outcome"),
        ("workflow_role_without_name", 3, "delete", [A, "aelio.workflow.name"], None, "aelio.workflow.name"),
        ("bad_step_parent", 3, "set", [A, "aelio.step.parent"], {"string": "xyz"}, "aelio.step.parent"),
        ("bad_workflow_outcome", 3, "set", [A, "aelio.workflow.outcome"], {"string": "resolved"}, "aelio.workflow.outcome"),
    ]
    content_mut = [
        ("noncanonical_body", 0, "set", ["body"], {"string": '{"role":"user","parts":[{"type":"text","text":"hello"}]}'}, "body"),
        ("wrong_hash", 0, "set", [A, "aelio.content.hash"], {"string": H("0")}, "aelio.content.hash"),
        ("wrong_bytes", 0, "set", [A, "aelio.content.bytes"], {"int": 3}, "aelio.content.bytes"),
        ("unknown_schema_version", 0, "set", [A, "aelio.schema_version"], {"string": "0.1"}, "aelio.schema_version"),
        ("wrong_event_name", 0, "set", ["event_name"], "aelio.message", "event_name"),
        ("bad_kind", 0, "set", [A, "aelio.content.kind"], {"string": "blob"}, "aelio.content.kind"),
        ("derived_field_on_log", 0, "set", [A, "aelio.intent.label"], {"string": "x"}, "aelio.intent"),
        ("bad_role_shape", 0, "set_body", None, {"parts": [], "role": "robot"}, "body"),
        ("bad_part_shape", 0, "set_body", None, {"parts": [{"type": "text", "text": "x", "extra": 1}], "role": "user"}, "body"),
        ("bad_tool_defs_shape", 1, "set_body", None, {"tools": [{"name": "x", "builtin": True, "description": "no"}]}, "body"),
        ("duplicate_key_body", 0, "set_raw_body", None, '{"parts":[],"role":"user","role":"user"}', "body"),
    ]
    resource_mut = [
        ("missing_schema_version", "delete", "aelio.schema_version", None, "aelio.schema_version"),
        ("wrong_schema_version", "set", "aelio.schema_version", {"string": "0.1"}, "aelio.schema_version"),
        ("derived_on_resource", "set", "aelio.variant.id", {"string": "x"}, "aelio.variant"),
        ("missing_content_flag", "delete", "aelio.content.capture", None, "aelio.content.capture"),
        ("unknown_resource_attr", "set", "tenant.id", {"string": "t"}, "tenant.id"),
        ("bad_sdk_name", "set", "aelio.sdk.name", {"string": "other"}, "aelio.sdk.name"),
        ("sampling_rate_above_one", "set", "aelio.sampling.rate", {"double": 1.5}, "aelio.sampling.rate"),
        ("noncanonical_workflows", "set", "aelio.workflows", {"string": '{ "workflows": [] }'}, "aelio.workflows"),
        ("gate_flag_not_bool", "set", "aelio.sdk.gate", {"string": "yes"}, "aelio.sdk.gate"),
    ]
    muts = []
    for name, idx, op, path, value, field in span_mut:
        muts.append({"name": name, "target": "span", "index": idx, "op": op, "path": path, "value": value, "field": field})
    for name, idx, op, path, value, field in content_mut:
        muts.append({"name": name, "target": "content", "index": idx, "op": op, "path": path, "value": value, "field": field})
    for name, op, key, value, field in resource_mut:
        muts.append({"name": name, "target": "resource", "index": 0, "op": op, "path": [key], "value": value, "field": field})
    # Mutations involving body changes need hash/bytes recomputed so only the intended rule fails.
    for m in muts:
        if m["op"] in ("set_body", "set_raw_body"):
            body = canonicalize(m["value"]) if m["op"] == "set_body" else m["value"]
            m["op"], m["path"], m["value"] = "replace", None, _content(body, "tool_defs" if m["index"] == 1 else "message")
    return {"note": "Typed values mirror OTLP AnyValue. Every mutation must be rejected with a diagnostic mentioning `field`.", "valid": valid, "mutations": muts}


def apply_mutation(valid: dict[str, Any], m: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    key = {"span": "spans", "content": "contents", "resource": "resources"}[m["target"]]
    rec = copy.deepcopy(valid[key][m["index"]])
    if m["op"] == "replace":
        return m["target"], m["value"]
    node = rec
    for p in m["path"][:-1]:
        node = node[p]
    if m["op"] == "delete":
        node.pop(m["path"][-1], None)
    else:
        node[m["path"][-1]] = m["value"]
    return m["target"], rec


# ---------------------------------------------------------------------------


def config_fixture() -> dict[str, Any]:
    return {
        "note": "Shared configuration defaults (Docs/agent/05). Python names / Node names / env.",
        "defaults": {
            "service_name": "unknown_service", "capture_content": True, "redaction_policy": "default-v1", "path_prefixes": ["/v1"],
            "queue_size": 1024, "queue_bytes": 67108864, "max_capture_bytes": 4194304, "schedule_delay_ms": 200,
            "export_timeout_ms": 5000, "retry_ttl_ms": 120000, "pending_tool_ttl_ms": 300000, "max_export_attempts": 3,
        },
        "env": {"api_key": "AELIO_API_KEY", "endpoint": "AELIO_ENDPOINT", "service_name": "AELIO_SERVICE_NAME", "service_version": "AELIO_SERVICE_VERSION", "environment": "AELIO_ENVIRONMENT", "capture_content": "AELIO_CAPTURE_CONTENT"},
        "invalid": [
            {"name": "missing_endpoint", "options": {"api_key": "k"}, "error": "endpoint"},
            {"name": "missing_api_key", "options": {"endpoint": "http://127.0.0.1:4318"}, "error": "api"},
            {"name": "relative_url", "options": {"api_key": "k", "endpoint": "collector:4318"}, "error": "endpoint"},
            {"name": "signal_path", "options": {"api_key": "k", "endpoint": "http://127.0.0.1:4318/v1/traces"}, "error": "base URL"},
            {"name": "http_non_loopback", "options": {"api_key": "k", "endpoint": "http://collector.example.com"}, "error": "loopback"},
            {"name": "sandbox_key_external", "options": {"api_key": "sandbox-aelio-key", "endpoint": "https://ingest.example.com"}, "error": "sandbox"},
            {"name": "negative_queue", "options": {"api_key": "k", "endpoint": "http://127.0.0.1:4318", "queue_size": -1}, "error": "queue"},
        ],
    }


def write_all(check: bool) -> int:
    files = {
        FIX / "canonical/jcs.json": {"note": "Expected bytes produced by the independent rfc8785 package.", "cases": jcs_cases()},
        FIX / "canonical/seed-vectors.json": json.loads((ROOT / "Docs/agent/fixtures/hash-vectors.json").read_text("utf-8")),
        FIX / "providers/echo-equivalence.json": {"note": "Goldens from the Python SDK under default-v1; echo pairs [output index, next input index] must hash equal.", "cases": provider_cases()},
        FIX / "usage/usage.json": {"cases": usage_cases()},
        FIX / "streams/sse.json": {"note": "Parsers must produce the same facts for every byte split of raw.", "cases": stream_cases()},
        FIX / "envelopes/corpus.json": envelope_corpus(),
        FIX / "config.json": config_fixture(),
    }
    stale = []
    for path, data in files.items():
        text = json.dumps(data, indent=1, ensure_ascii=False, allow_nan=False) + "\n"
        if check:
            if not path.exists() or path.read_text("utf-8") != text:
                stale.append(str(path.relative_to(ROOT)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, "utf-8")
    if stale:
        print("stale fixtures:", *stale, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(write_all("--check" in sys.argv))
