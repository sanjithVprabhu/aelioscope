"""Deterministic OpenAI/Anthropic-shaped mock provider.

    python -m aelio_sandbox.mock_provider --host 127.0.0.1 --port 8081 --scenario weather-two-cities

Scenarios are selected explicitly (CLI flag or POST /debug/scenario), never by prompt keywords.
"""

from __future__ import annotations

import argparse
import gzip
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

PROVIDER_KEY = "sandbox-provider-key"
WEATHER = {
    "Chennai": {"city": "Chennai", "temp_c": 31, "condition": "sunny"},
    "Pune": {"city": "Pune", "temp_c": 26, "condition": "cloudy"},
}
CALLS = [("call_chennai", "Chennai"), ("call_pune", "Pune")]
FINAL_TEXT = "Chennai: 31 C, sunny. Pune: 26 C, cloudy."
PII_TEXT = "Reach alice@example.com or +14155552671; card 4111 1111 1111 1111; key sk-proj-abcdefghijklmnopqrstuvwx."
SCENARIOS = {
    "echo", "weather-two-cities", "retry-429", "http-400", "stream-tools", "stream-no-usage", "stream-cutoff",
    "stream-finish-then-usage", "gzip", "pii", "slow", "unanswered-tool", "stream-error",
}
TOOL_SCENARIOS = {"weather-two-cities", "stream-tools", "stream-no-usage", "stream-finish-then-usage", "gzip", "pii", "slow", "unanswered-tool", "retry-429", "stream-cutoff", "stream-error"}


class State:
    def __init__(self, scenario: str = "weather-two-cities") -> None:
        self.lock = threading.Lock()
        self.set(scenario, {})

    def set(self, scenario: str, options: dict[str, Any]) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown scenario {scenario}")
        with self.lock:
            self.scenario = scenario
            self.options = dict(options)
            self.counter = 0
            self.failures_left = int(options.get("fail_count", 1))
            self.requests: list[dict[str, Any]] = []


# ---------------------------------------------------------------------------
# Request analysis


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    out = []
    for p in content or []:
        if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
            out.append(p.get("text") or "")
    return " ".join(out)


def analyze(api: str, req: dict[str, Any]) -> dict[str, Any]:
    results: set[str] = set()
    user_text = ""
    if api == "chat":
        for m in req.get("messages") or []:
            if m.get("role") == "tool":
                results.add(m.get("tool_call_id"))
            elif m.get("role") == "user":
                user_text = _text_of(m.get("content"))
    elif api == "responses":
        inp = req.get("input")
        if isinstance(inp, str):
            user_text = inp
        for item in inp if isinstance(inp, list) else []:
            if item.get("type") == "function_call_output":
                results.add(item.get("call_id"))
            elif item.get("role") == "user":
                user_text = _text_of(item.get("content"))
    else:
        for m in req.get("messages") or []:
            if m.get("role") != "user":
                continue
            content = m.get("content")
            if isinstance(content, list):
                for b in content:
                    if b.get("type") == "tool_result":
                        results.add(b.get("tool_use_id"))
            t = _text_of(content)
            if t:
                user_text = t
    return {"results": results, "user_text": user_text, "tools": bool(req.get("tools")), "n": len(req.get("messages") or req.get("input") or [])}


def plan(state: State, api: str, req: dict[str, Any]) -> dict[str, Any]:
    info = analyze(api, req)
    sc = state.scenario
    if sc == "http-400":
        return {"kind": "error", "status": 400, "info": info}
    if sc == "retry-429":
        with state.lock:
            if state.failures_left > 0:
                state.failures_left -= 1
                return {"kind": "error", "status": 429, "info": info}
    if sc in TOOL_SCENARIOS and info["tools"]:
        if {"call_chennai", "call_pune"} <= info["results"]:
            text = FINAL_TEXT + (" " + PII_TEXT if sc == "pii" else "")
            return {"kind": "text", "text": text, "info": info}
        return {"kind": "tools", "info": info}
    return {"kind": "text", "text": f"Echo: {info['user_text']}", "info": info}


# ---------------------------------------------------------------------------
# Response builders


def _resolved(model: str) -> str:
    return f"{model}-resolved"


def _usage(api: str, info: dict[str, Any], *, cached: int = 0) -> dict[str, Any]:
    prompt = 40 + 10 * info["n"]
    if api == "chat":
        return {"prompt_tokens": prompt, "completion_tokens": 20, "total_tokens": prompt + 20, "prompt_tokens_details": {"cached_tokens": cached}, "completion_tokens_details": {"reasoning_tokens": 0}}
    if api == "responses":
        return {"input_tokens": prompt, "output_tokens": 20, "total_tokens": prompt + 20, "input_tokens_details": {"cached_tokens": cached}, "output_tokens_details": {"reasoning_tokens": 0}}
    return {"input_tokens": prompt, "output_tokens": 20, "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}


def served_usage(api: str, p: dict[str, Any] | None, req: dict[str, Any], scenario: str) -> dict[str, int] | None:
    """Token counts the mock put on the wire for this request (None when no complete usage was served)."""
    if not p or p.get("kind") == "error" or "info" not in p:
        return None
    if req.get("stream"):
        if scenario in ("stream-no-usage", "stream-cutoff", "stream-error"):
            return None
        if api == "chat" and not (req.get("stream_options") or {}).get("include_usage"):
            return None
    u = _usage(api, p["info"])
    return {"input_tokens": u.get("prompt_tokens", u.get("input_tokens")), "output_tokens": u.get("completion_tokens", u.get("output_tokens"))}


def _args(city: str) -> str:
    return json.dumps({"city": city}, separators=(",", ":"))


def build_json(api: str, p: dict[str, Any], model: str, n: int) -> dict[str, Any]:
    info = p["info"]
    if api == "chat":
        msg: dict[str, Any] = {"role": "assistant", "content": None, "refusal": None}
        if p["kind"] == "tools":
            msg["tool_calls"] = [{"id": cid, "type": "function", "function": {"name": "get_weather", "arguments": _args(city)}} for cid, city in CALLS]
            finish = "tool_calls"
        else:
            msg["content"] = p["text"]
            finish = "stop"
        return {"id": f"chatcmpl-mock-{n}", "object": "chat.completion", "created": 1_790_000_000, "model": _resolved(model), "choices": [{"index": 0, "message": msg, "finish_reason": finish, "logprobs": None}], "usage": _usage(api, info)}
    if api == "responses":
        if p["kind"] == "tools":
            output = [{"type": "function_call", "id": f"fc_{cid}", "call_id": cid, "name": "get_weather", "arguments": _args(city), "status": "completed"} for cid, city in CALLS]
        else:
            output = [{"type": "message", "id": f"msg_mock_{n}", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": p["text"], "annotations": []}]}]
        return _response_obj(n, model, "completed", output, _usage(api, info))
    if p["kind"] == "tools":
        content = [{"type": "tool_use", "id": cid, "name": "get_weather", "input": {"city": city}} for cid, city in CALLS]
        stop = "tool_use"
    else:
        content = [{"type": "text", "text": p["text"]}]
        stop = "end_turn"
    return {"id": f"msg_mock_{n}", "type": "message", "role": "assistant", "model": _resolved(model), "content": content, "stop_reason": stop, "stop_sequence": None, "usage": _usage(api, info)}


def _response_obj(n: int, model: str, status: str, output: list[Any], usage: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "id": f"resp_mock_{n}", "object": "response", "created_at": 1_790_000_000, "status": status, "model": _resolved(model),
        "output": output, "usage": usage, "error": None, "incomplete_details": None, "instructions": None, "metadata": {},
        "parallel_tool_calls": True, "temperature": None, "top_p": None, "tool_choice": "auto", "tools": [], "text": {"format": {"type": "text"}},
    }


def build_error(api: str, status: int) -> dict[str, Any]:
    etype = "rate_limit_error" if status == 429 else "invalid_request_error"
    if api == "anthropic":
        return {"type": "error", "error": {"type": etype, "message": f"mock {status}"}}
    return {"error": {"message": f"mock {status}", "type": etype, "param": None, "code": None}}


def _sse(event: str | None, data: Any) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {payload}\n\n".encode("utf-8")


def _pieces(text: str, k: int = 3) -> list[str]:
    step = max(1, len(text) // k)
    return [text[i:i + step] for i in range(0, len(text), step)]


def build_sse(api: str, p: dict[str, Any], model: str, n: int, req: dict[str, Any], scenario: str) -> list[bytes]:
    info = p["info"]
    cut = scenario == "stream-cutoff"
    with_usage = scenario != "stream-no-usage"
    events: list[bytes] = []
    if api == "chat":
        base = {"id": f"chatcmpl-mock-{n}", "object": "chat.completion.chunk", "created": 1_790_000_000, "model": _resolved(model)}

        def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
            return _sse(None, {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}]})

        events.append(chunk({"role": "assistant", "content": ""}))
        if p["kind"] == "tools":
            for i, (cid, city) in enumerate(CALLS):
                events.append(chunk({"tool_calls": [{"index": i, "id": cid, "type": "function", "function": {"name": "get_weather", "arguments": ""}}]}))
                for frag in _pieces(_args(city), 3):
                    events.append(chunk({"tool_calls": [{"index": i, "function": {"arguments": frag}}]}))
            finish = "tool_calls"
        else:
            for frag in _pieces(p["text"]):
                events.append(chunk({"content": frag}))
            finish = "stop"
        if cut:
            return events[:3]
        if scenario == "stream-error":
            return events[:2] + [_sse(None, {"error": {"type": "server_error", "message": "mock midstream failure"}})]
        events.append(chunk({}, finish))
        if with_usage and (req.get("stream_options") or {}).get("include_usage"):
            events.append(_sse(None, {**base, "choices": [], "usage": _usage(api, info)}))
        events.append(_sse(None, "[DONE]"))
        return events
    if api == "responses":
        seq = iter(range(10_000))
        rid = f"resp_mock_{n}"

        def ev(t: str, **kw: Any) -> bytes:
            return _sse(t, {"type": t, "sequence_number": next(seq), **kw})

        events.append(ev("response.created", response=_response_obj(n, model, "in_progress", [], None)))
        events.append(ev("response.in_progress", response=_response_obj(n, model, "in_progress", [], None)))
        final = build_json(api, p, model, n)
        for idx, item in enumerate(final["output"]):
            if item["type"] == "function_call":
                events.append(ev("response.output_item.added", output_index=idx, item={**item, "arguments": "", "status": "in_progress"}))
                for frag in _pieces(item["arguments"], 3):
                    events.append(ev("response.function_call_arguments.delta", item_id=item["id"], output_index=idx, delta=frag))
                events.append(ev("response.function_call_arguments.done", item_id=item["id"], output_index=idx, arguments=item["arguments"]))
                events.append(ev("response.output_item.done", output_index=idx, item=item))
            else:
                text = item["content"][0]["text"]
                events.append(ev("response.output_item.added", output_index=idx, item={**item, "content": [], "status": "in_progress"}))
                events.append(ev("response.content_part.added", item_id=item["id"], output_index=idx, content_index=0, part={"type": "output_text", "text": "", "annotations": []}))
                for frag in _pieces(text):
                    events.append(ev("response.output_text.delta", item_id=item["id"], output_index=idx, content_index=0, delta=frag, logprobs=[]))
                events.append(ev("response.output_text.done", item_id=item["id"], output_index=idx, content_index=0, text=text, logprobs=[]))
                events.append(ev("response.content_part.done", item_id=item["id"], output_index=idx, content_index=0, part=item["content"][0]))
                events.append(ev("response.output_item.done", output_index=idx, item=item))
        if cut:
            return events[:4]
        if scenario == "stream-error":
            return events[:3] + [ev("error", code="server_error", message="mock midstream failure", param=None)]
        if not with_usage:
            final["usage"] = None
        events.append(ev("response.completed", response=final))
        _ = rid
        return events
    # anthropic
    final = build_json(api, p, model, n)
    start_usage = dict(final["usage"])
    start_usage["output_tokens"] = 1
    events.append(_sse("message_start", {"type": "message_start", "message": {**final, "content": [], "stop_reason": None, "usage": start_usage}}))
    events.append(_sse("ping", {"type": "ping"}))
    for idx, blk in enumerate(final["content"]):
        if blk["type"] == "tool_use":
            events.append(_sse("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {**blk, "input": {}}}))
            for frag in _pieces(json.dumps(blk["input"], separators=(",", ":")), 3):
                events.append(_sse("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": frag}}))
        else:
            events.append(_sse("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}}))
            for frag in _pieces(blk["text"]):
                events.append(_sse("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": frag}}))
        events.append(_sse("content_block_stop", {"type": "content_block_stop", "index": idx}))
    if cut:
        return events[:4]
    if scenario == "stream-error":
        return events[:3] + [_sse("error", {"type": "error", "error": {"type": "overloaded_error", "message": "mock midstream failure"}})]
    events.append(_sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": final["stop_reason"], "stop_sequence": None}, "usage": {"output_tokens": final["usage"]["output_tokens"]}}))
    events.append(_sse("message_stop", {"type": "message_stop"}))
    return events


# ---------------------------------------------------------------------------
# HTTP


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: State

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, socket.timeout):
            # Clients may close early (stream cancel, retries); this is not a server error.
            self.close_connection = True

    def _send_json(self, status: int, obj: Any, headers: dict[str, str] | None = None, compress: bool = False) -> None:
        body = json.dumps(obj).encode("utf-8")
        if compress:
            body = gzip.compress(body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if compress:
            self.send_header("Content-Encoding", "gzip")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _loopback(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send_json(200, {"ok": True, "scenario": self.state.scenario})
        if path == "/debug/requests" and self._loopback():
            with self.state.lock:
                return self._send_json(200, {"requests": list(self.state.requests)})
        if path == "/v1/models":
            return self._send_json(200, {"object": "list", "data": [{"id": "mock-weather", "object": "model", "created": 0, "owned_by": "sandbox"}]})
        self._send_json(404, {"error": {"type": "not_found", "message": "not found"}})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if path in ("/debug/scenario", "/debug/reset"):
            if not self._loopback():
                return self._send_json(403, {})
            payload = json.loads(raw or b"{}")
            try:
                self.state.set(payload.get("scenario", self.state.scenario), payload.get("options", {}))
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            return self._send_json(200, {"scenario": self.state.scenario})
        api = {"/v1/chat/completions": "chat", "/v1/responses": "responses", "/v1/messages": "anthropic"}.get(path)
        if path == "/v1/embeddings":
            return self._send_json(200, {"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.0, 0.1]}], "model": "mock-embed", "usage": {"prompt_tokens": 1, "total_tokens": 1}})
        if api is None:
            return self._send_json(404, {"error": {"type": "not_found", "message": "not found"}})
        auth_ok = self.headers.get("Authorization") == f"Bearer {PROVIDER_KEY}" or self.headers.get("x-api-key") == PROVIDER_KEY
        try:
            req = json.loads(raw)
        except ValueError:
            return self._send_json(400, build_error(api, 400))
        st = self.state
        with st.lock:
            st.counter += 1
            num = st.counter
            scenario, opts = st.scenario, dict(st.options)
        model = str(req.get("model") or "unknown")
        if not auth_ok:
            self._log(num, api, req, 401, False)
            return self._send_json(401, build_error(api, 401))
        p = plan(st, api, req)
        status = p.get("status", 200)
        self._log(num, api, req, status, True, p)
        delay_headers = float(opts.get("delay_headers_ms", 40 if scenario == "slow" else 0)) / 1000
        if delay_headers:
            time.sleep(delay_headers)
        if p["kind"] == "error":
            hdrs = {"retry-after": "0", "x-should-retry": "true"} if status == 429 else {"x-should-retry": "false"}
            return self._send_json(status, build_error(api, status), hdrs)
        if req.get("stream"):
            return self._stream(build_sse(api, p, model, num, req, scenario), opts, scenario)
        self._send_json(200, build_json(api, p, model, num), compress=scenario == "gzip")

    def _stream(self, events: list[bytes], opts: dict[str, Any], scenario: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        payload = b"".join(events)
        split = int(opts.get("split_bytes", 0))
        delay = float(opts.get("delay_chunk_ms", 15 if scenario == "slow" else 0)) / 1000
        pieces = [payload[i:i + split] for i in range(0, len(payload), split)] if split > 0 else events
        try:
            for piece in pieces:
                self.wfile.write(piece)
                self.wfile.flush()
                if delay:
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _log(self, num: int, api: str, req: dict[str, Any], status: int, auth_ok: bool, p: dict[str, Any] | None = None) -> None:
        with self.state.lock:
            self.state.requests.append({
                "n": num, "api": api, "model": req.get("model"), "stream": bool(req.get("stream")), "status": status,
                "auth_ok": auth_ok, "scenario": self.state.scenario, "reply": (p or {}).get("kind"),
                "tool_results": sorted((p or {}).get("info", {}).get("results", set()) - {None}),
                "retry_count": self.headers.get("x-stainless-retry-count"),
                "trace_headers": sorted(h for h in ("traceparent", "tracestate", "baggage") if self.headers.get(h) is not None),
                "usage": served_usage(api, p, req, self.state.scenario),
            })


class MockProvider:
    def __init__(self, host: str = "127.0.0.1", port: int = 0, scenario: str = "weather-two-cities") -> None:
        self.state = State(scenario)
        handler = type("BoundMockHandler", (Handler,), {"state": self.state})
        self.server = ThreadingHTTPServer((host, port), handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, name="mock-provider", daemon=True)

    @property
    def authority(self) -> str:
        host, port = self.server.server_address[:2]
        return f"{host}:{port}"

    @property
    def base_url(self) -> str:
        return f"http://{self.authority}/v1"

    def start(self) -> "MockProvider":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Aelio sandbox mock provider")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--scenario", default="weather-two-cities", choices=sorted(SCENARIOS))
    args = ap.parse_args(argv)
    m = MockProvider(args.host, args.port, args.scenario)
    print(json.dumps({"ready": True, "base_url": m.base_url, "authority": m.authority, "scenario": args.scenario}), flush=True)
    try:
        m.server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
