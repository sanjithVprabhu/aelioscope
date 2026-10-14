"""Interactive sandbox chat with a structured-payload inspector.

    python -m aelio_sandbox.chat [--port 8090]

Starts the mock provider and the validating collector in-process, initializes the Aelio Python SDK
against them, and serves a local web page (loopback only). Each chat turn goes through the real
OpenAI / Anthropic client; the page then shows, as JSON, the provider wire traffic the client
exchanged, the spans and content records the collector received for that turn, and SDK stats.
Synthetic sandbox data and fake keys only; nothing leaves 127.0.0.1.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import aelio

from .collector import Collector
from .mock_provider import MockProvider

PROVIDER_KEY = "sandbox-provider-key"
SYSTEM = "You are a sandbox weather agent."
WEATHER = {
    "Chennai": {"city": "Chennai", "temp_c": 31, "condition": "sunny"},
    "Pune": {"city": "Pune", "temp_c": 26, "condition": "cloudy"},
}
PARAMS = {"type": "object", "properties": {"city": {"type": "string", "enum": list(WEATHER)}}, "required": ["city"], "additionalProperties": False}
CHAT_TOOL = {"type": "function", "function": {"name": "get_weather", "description": "Return deterministic sandbox weather", "parameters": PARAMS}}
RESP_TOOL = {"type": "function", "name": "get_weather", "description": "Return deterministic sandbox weather", "parameters": PARAMS}
ANTH_TOOL = {"name": "get_weather", "description": "Return deterministic sandbox weather", "input_schema": PARAMS}
APIS = ("chat", "responses", "anthropic")
HASH_RE = re.compile(r"^c_[0-9a-f]{32}$")
SECRET_HEADERS = {"authorization", "x-api-key", "cookie", "set-cookie", "proxy-authorization"}
MAX_TOOL_ROUNDS = 3
MAX_KEPT_EXPORTS = 500


def run_tool(name: str, args: str | dict[str, Any]) -> str:
    """Allowlisted constant lookup; never executes model-selected code."""
    if name != "get_weather":
        raise ValueError(f"unknown tool {name!r}")
    a = json.loads(args) if isinstance(args, str) else args
    if set(a) != {"city"} or a["city"] not in WEATHER:
        raise ValueError("unsupported tool arguments")
    return json.dumps(WEATHER[a["city"]], sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Wire recording below the SDK's capture point (transport level)


def _decode_body(raw: bytes, ctype: str) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in ctype:
        events = []
        for block in text.replace("\r\n", "\n").split("\n\n"):
            ev: dict[str, Any] = {}
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev["event"] = line[6:].strip()
                elif line.startswith("data:"):
                    data = line[5:].strip()
                    try:
                        ev["data"] = json.loads(data)
                    except ValueError:
                        ev["data"] = data
            if ev:
                events.append(ev)
        return {"sse_events": events}
    try:
        return json.loads(text)
    except ValueError:
        return text


def _headers(h: Any) -> dict[str, str]:
    return {k: ("[redacted]" if k.lower() in SECRET_HEADERS else v) for k, v in h.items()}


class WireLog:
    """Shared per-turn log; `client(lib)` returns an http client for lib (httpx or httpx2) that records into it."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def client(self, lib: Any) -> Any:
        log = self

        class Tee(lib.SyncByteStream):  # type: ignore[misc, name-defined]
            def __init__(self, inner: Any, entry: dict[str, Any], ctype: str) -> None:
                self.inner, self.entry, self.ctype, self.buf = inner, entry, ctype, bytearray()

            def __iter__(self) -> Iterator[bytes]:
                for chunk in self.inner:
                    self.buf += chunk
                    yield chunk

            def close(self) -> None:
                self.entry["response"]["body"] = _decode_body(bytes(self.buf), self.ctype)
                self.inner.close()

        class Recording(lib.BaseTransport):  # type: ignore[misc, name-defined]
            def __init__(self) -> None:
                self.inner = lib.HTTPTransport()

            def handle_request(self, request: Any) -> Any:
                body = request.read()
                entry: dict[str, Any] = {
                    "request": {"method": request.method, "url": str(request.url), "headers": _headers(request.headers), "body": _decode_body(body, request.headers.get("content-type", ""))},
                }
                log.entries.append(entry)
                t0 = time.perf_counter()
                resp = self.inner.handle_request(request)
                ctype = resp.headers.get("content-type", "")
                entry["response"] = {"status": resp.status_code, "headers": _headers(resp.headers), "body": None, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)}
                return lib.Response(resp.status_code, headers=resp.headers, stream=Tee(resp.stream, entry, ctype), extensions=resp.extensions)

            def close(self) -> None:
                self.inner.close()

        return lib.Client(transport=Recording())


def _provider_client(factory: Any, wire: WireLog, **kw: Any) -> Any:
    import importlib

    last: Exception | None = None
    for name in ("httpx2", "httpx"):
        try:
            return factory(http_client=wire.client(importlib.import_module(name)), **kw)
        except (ImportError, TypeError) as exc:
            last = exc
    raise RuntimeError(f"could not attach the wire recorder: {last}")


# ---------------------------------------------------------------------------
# Provider flows with per-API conversation history


class Session:
    def __init__(self, mock: MockProvider, wire: WireLog) -> None:
        import anthropic
        import openai

        self.wire = wire
        self.openai = _provider_client(openai.OpenAI, wire, api_key=PROVIDER_KEY, base_url=mock.base_url, max_retries=0)
        self.anthropic = _provider_client(anthropic.Anthropic, wire, api_key=PROVIDER_KEY, base_url=mock.base_url.removesuffix("/v1"), max_retries=0)
        self.reset()

    def reset(self) -> None:
        self.history: dict[str, list[Any]] = {"chat": [{"role": "system", "content": SYSTEM}], "responses": [], "anthropic": []}

    def turn(self, api: str, text: str, stream: bool, tools: bool) -> tuple[str, list[dict[str, Any]]]:
        return {"chat": self._chat, "responses": self._responses, "anthropic": self._anthropic}[api](text, stream, tools)

    def _chat(self, text: str, stream: bool, tools: bool) -> tuple[str, list[dict[str, Any]]]:
        msgs = self.history["chat"]
        msgs.append({"role": "user", "content": text})
        steps: list[dict[str, Any]] = []
        for _ in range(MAX_TOOL_ROUNDS + 1):
            kw: dict[str, Any] = {"model": "mock-weather", "messages": msgs, **({"tools": [CHAT_TOOL]} if tools else {})}
            if stream:
                content, calls = "", {}
                with self.openai.chat.completions.create(stream=True, stream_options={"include_usage": True}, **kw) as s:
                    for chunk in s:
                        for ch in chunk.choices:
                            content += ch.delta.content or ""
                            for tc in ch.delta.tool_calls or []:
                                c = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
                                c["id"] = tc.id or c["id"]
                                c["name"] += (tc.function.name or "") if tc.function else ""
                                c["arguments"] += (tc.function.arguments or "") if tc.function else ""
                tool_calls = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for _, c in sorted(calls.items())]
                answer: str | None = content or None
            else:
                m = self.openai.chat.completions.create(**kw).choices[0].message
                tool_calls = [tc.model_dump(exclude_none=True) for tc in m.tool_calls or []]
                answer = m.content
            msgs.append({"role": "assistant", "content": answer, **({"tool_calls": tool_calls} if tool_calls else {})})
            if not tool_calls:
                return answer or "", steps
            for tc in tool_calls:
                out = run_tool(tc["function"]["name"], tc["function"]["arguments"])
                steps.append({"tool": tc["function"]["name"], "call_id": tc["id"], "arguments": json.loads(tc["function"]["arguments"]), "result": json.loads(out)})
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": out})
        return "(stopped after tool rounds limit)", steps

    def _responses(self, text: str, stream: bool, tools: bool) -> tuple[str, list[dict[str, Any]]]:
        items = self.history["responses"]
        items.append({"role": "user", "content": text})
        steps: list[dict[str, Any]] = []
        for _ in range(MAX_TOOL_ROUNDS + 1):
            kw: dict[str, Any] = {"model": "mock-weather", "instructions": SYSTEM, "input": items, **({"tools": [RESP_TOOL]} if tools else {})}
            if stream:
                resp = None
                with self.openai.responses.create(stream=True, **kw) as s:
                    for ev in s:
                        if ev.type == "response.completed":
                            resp = ev.response
                if resp is None:
                    return "(stream ended without response.completed)", steps
            else:
                resp = self.openai.responses.create(**kw)
            items += [o.model_dump(exclude_none=True) for o in resp.output]
            calls = [o for o in resp.output if o.type == "function_call"]
            if not calls:
                return resp.output_text, steps
            for c in calls:
                out = run_tool(c.name, c.arguments)
                steps.append({"tool": c.name, "call_id": c.call_id, "arguments": json.loads(c.arguments), "result": json.loads(out)})
                items.append({"type": "function_call_output", "call_id": c.call_id, "output": out})
        return "(stopped after tool rounds limit)", steps

    def _anthropic(self, text: str, stream: bool, tools: bool) -> tuple[str, list[dict[str, Any]]]:
        msgs = self.history["anthropic"]
        msgs.append({"role": "user", "content": text})
        steps: list[dict[str, Any]] = []
        for _ in range(MAX_TOOL_ROUNDS + 1):
            kw: dict[str, Any] = {"model": "mock-weather", "max_tokens": 256, "system": SYSTEM, "messages": msgs, **({"tools": [ANTH_TOOL]} if tools else {})}
            if stream:
                with self.anthropic.messages.stream(**kw) as s:
                    for _ev in s:
                        pass
                    m = s.get_final_message()
            else:
                m = self.anthropic.messages.create(**kw)
            msgs.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in m.content]})
            uses = [b for b in m.content if b.type == "tool_use"]
            if not uses:
                return "".join(b.text for b in m.content if b.type == "text"), steps
            results = []
            for b in uses:
                out = run_tool(b.name, b.input)
                steps.append({"tool": b.name, "call_id": b.id, "arguments": b.input, "result": json.loads(out)})
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": out})
            msgs.append({"role": "user", "content": results})
        return "(stopped after tool rounds limit)", steps


# ---------------------------------------------------------------------------
# App: SDK lifecycle, turn execution, telemetry lookup


def _refs(value: Any) -> list[str]:
    if isinstance(value, str) and HASH_RE.match(value):
        return [value]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and HASH_RE.match(v)]
    return []


def _parse_json_strings(attrs: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in attrs.items():
        if isinstance(v, str) and v[:1] in "{[":
            try:
                out[k] = json.loads(v)
            except ValueError:
                pass
    return out


class App:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.collector = Collector("127.0.0.1", 0).start()
        self.collector.store.keep_exports = MAX_KEPT_EXPORTS
        self.exports_seen = 0
        self.mock = MockProvider("127.0.0.1", 0, scenario="weather-two-cities").start()
        self.wire = WireLog()
        self.capture_content = True
        self.seen_spans: set[str] = set()
        self.seen_contents: set[str] = set()
        self.turns: list[dict[str, Any]] = []
        self._init_sdk()
        self.session = Session(self.mock, self.wire)

    def _init_sdk(self) -> None:
        aelio.init(
            api_key="sandbox-aelio-key", endpoint=self.collector.url, service_name="sandbox-chat", environment="sandbox",
            capture_content=self.capture_content, compatible_hosts=[self.mock.authority],
        )

    def configure(self, capture_content: bool) -> dict[str, Any]:
        with self.lock:
            if capture_content != self.capture_content:
                aelio.shutdown(timeout_s=5.0)
                self.capture_content = capture_content
                self._init_sdk()
            return self.state()

    def reset(self) -> dict[str, Any]:
        with self.lock:
            aelio.shutdown(timeout_s=5.0)
            self.session.reset()
            self.collector.store.reset()
            self._init_sdk()
            self.seen_spans.clear()
            self.seen_contents.clear()
            self.exports_seen = 0
            self.turns.clear()
            return self.state()

    def state(self) -> dict[str, Any]:
        return {
            "capture_content": self.capture_content, "collector": self.collector.url, "mock": self.mock.base_url,
            "sdk_version": aelio.__version__, "turns": len(self.turns),
        }

    def send(self, text: str, api: str, stream: bool, tools: bool) -> dict[str, Any]:
        if api not in APIS:
            raise ValueError(f"api must be one of {APIS}")
        with self.lock:
            self.wire.entries = []
            t0 = time.perf_counter()
            error = None
            answer, steps = "", []
            try:
                answer, steps = self.session.turn(api, text, stream, tools)
            except Exception as exc:  # surfaced to the UI; the SDK must not have changed it
                error = f"{type(exc).__name__}: {exc}"
            elapsed = round((time.perf_counter() - t0) * 1000, 2)
            flush = aelio.flush(timeout_s=10.0).to_dict()
            spans, contents = self._new_telemetry()
            store = self.collector.store
            with store.lock:
                otlp = [e for e in store.exports if e["seq"] > self.exports_seen]
                self.exports_seen = store.export_seq
            summary = self.collector.store.reconcile(None)
            turn = {
                "index": len(self.turns) + 1, "api": api, "stream": stream, "tools": tools, "capture_content": self.capture_content,
                "user": text, "answer": answer, "error": error, "tool_steps": steps, "elapsed_ms": elapsed,
                "wire": self.wire.entries, "spans": spans, "contents": contents, "otlp": otlp, "flush": flush, "sdk_stats": aelio.stats(),
                "collector": {k: summary.get(k) for k in ("validation_errors", "missing_content", "intentionally_suppressed", "hash_conflicts", "link_errors", "unique_llm_spans", "unique_tool_spans", "unique_cases", "unique_message_records")},
            }
            self.turns.append(turn)
            return turn

    def _new_telemetry(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        store = self.collector.store
        spans = [s for s in store.records("spans", 0, 1_000_000, None)["items"] if s.get("span_id") not in self.seen_spans]
        spans.sort(key=lambda s: s.get("start_ns", 0))
        self.seen_spans.update(s.get("span_id") for s in spans)
        by_hash = {c["hash"]: c for c in store.records("contents", 0, 1_000_000, None)["items"]}
        wanted: dict[str, list[str]] = {}
        for s in spans:
            for k, v in (s.get("attributes") or {}).items():
                for h in _refs(v):
                    wanted.setdefault(h, []).append(f"{s.get('name')} · {k}")
        delivered_now = set(by_hash) - self.seen_contents
        self.seen_contents.update(by_hash)
        contents = []
        for h, used_by in wanted.items():
            c = by_hash.get(h)
            if c is None:
                status = "suppressed: capture_content=false, only the hash is exported" if not self.capture_content else "missing: referenced but not received"
                contents.append({"hash": h, "referenced_by": used_by, "delivery": status})
                continue
            delivery = "delivered this turn" if h in delivered_now else "delivered in an earlier turn (SDK does not re-send acknowledged content)"
            rec = {"hash": h, "delivery": delivery, "referenced_by": used_by, **c}
            try:
                rec["body_parsed"] = json.loads(c.get("body") or "null")
            except ValueError:
                pass
            contents.append(rec)
        out_spans = []
        for s in spans:
            parsed = _parse_json_strings(s.get("attributes") or {})
            out_spans.append({**s, **({"attributes_parsed_json": parsed} if parsed else {})})
        return out_spans, contents


# ---------------------------------------------------------------------------
# HTTP


UI = Path(__file__).with_name("chat_ui.html")


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: Any) -> None:
            self._send(code, json.dumps(obj, default=str).encode("utf-8"))

        def _ok_origin(self) -> bool:
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return False
            origin = self.headers.get("Origin")
            return origin is None or urlsplit(origin).hostname in ("127.0.0.1", "localhost")

        def do_GET(self) -> None:
            if not self._ok_origin():
                return self._send(403, b"")
            path = urlsplit(self.path).path
            if path == "/":
                return self._send(200, UI.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._json(200, app.state())
            if path == "/api/turns":
                return self._json(200, app.turns)
            self._send(404, b"")

        def do_POST(self) -> None:
            if not self._ok_origin():
                return self._send(403, b"")
            path = urlsplit(self.path).path
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 64 * 1024:
                    return self._json(413, {"error": "message too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                if path == "/api/send":
                    text = str(body.get("text") or "").strip()
                    if not text:
                        return self._json(400, {"error": "empty message"})
                    return self._json(200, app.send(text, str(body.get("api", "chat")), bool(body.get("stream")), bool(body.get("tools"))))
                if path == "/api/reset":
                    return self._json(200, app.reset())
                if path == "/api/config":
                    return self._json(200, app.configure(bool(body.get("capture_content", True))))
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            self._send(404, b"")

    return H


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Interactive sandbox chat with a structured-payload inspector")
    ap.add_argument("--port", type=int, default=8090)
    a = ap.parse_args(argv)
    app = App()
    server = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(app))
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(json.dumps({"ready": True, "url": url, "collector": app.collector.url, "mock": app.mock.base_url}), flush=True)
    print(f"Open {url} in a browser (Ctrl+C to stop). Collector dashboard: {app.collector.url}/dashboard", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        aelio.shutdown(timeout_s=5.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
