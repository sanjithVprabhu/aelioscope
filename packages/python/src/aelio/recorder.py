"""Convert one captured attempt into validated spans and content records."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import providers as P
from .canonical import CHAIN_ROOT, chain_next, explicit_case_id, rolling_chain, sha32
from .cases import CaseTracker, PendingTool, new_span_id
from .context import Scope


@dataclass
class Job:
    route: P.Route
    start_wall_ns: int
    start_mono_ns: int
    request_body: bytes | None
    retry_attempt: int | None
    scope: Scope
    end_mono_ns: int = 0
    status: int | None = None
    content_type: str = ""
    content_encoding: str | None = None
    chunks: list[tuple[int, bytes]] = field(default_factory=list)
    decoded: bool = True
    exc_type: str | None = None
    cancelled: bool = False
    truncated: bool = False
    nbytes: int = 0
    seq: int = 0
    max_capture_bytes: int = 4 << 20


@dataclass
class Envelope:
    seq: int
    spans: list[dict[str, Any]] = field(default_factory=list)
    contents: list[P.Content] = field(default_factory=list)
    failed: bool = False


def _wall(job: Job, mono_ns: int) -> int:
    return job.start_wall_ns + max(0, mono_ns - job.start_mono_ns)


class Recorder:
    def __init__(self, *, tracker: CaseTracker, norm: P.Normalizer, service_name: str, environment: str | None, stats: Any) -> None:
        self.tracker = tracker
        self.norm = norm
        self.service_name = service_name
        self.environment = environment
        self.stats = stats

    # -- parse ---------------------------------------------------------------
    def _parse_response(self, job: Job, pr: P.ParsedRequest) -> P.ParsedResponse:
        api = job.route.api
        body = b"".join(c for _, c in job.chunks)
        if not job.decoded:
            try:
                dec = P.decode_body(body, job.content_encoding, max(0, job.max_capture_bytes - len(job.request_body or b"")))
            except P.DecodeLimitError:
                return P.ParsedResponse(partial=True, reason="limit")
            if dec is None:
                return P.ParsedResponse(partial=True, reason="unsupported_body")
            if dec is not body:
                job.chunks = [(job.chunks[-1][0] if job.chunks else job.end_mono_ns, dec)]
                body = dec
        if job.exc_type is not None and job.status is None:
            return P.ParsedResponse(failed=True, error_type=job.exc_type, partial=True, reason="transport")
        if job.status is not None and job.status >= 400:
            out = P.ParsedResponse(failed=True, error_type=P.error_type_from_body(job.status, body if not job.truncated else None))
            if job.truncated:
                out.partial, out.reason = True, "limit"
            return out
        is_sse = "text/event-stream" in job.content_type.lower()
        if is_sse:
            events = P.parse_sse(job.chunks)
            if api == P.CHAT:
                sr = P.assemble_chat(events, pr.n)
            elif api == P.RESPONSES:
                sr = P.assemble_responses(events)
            else:
                sr = P.assemble_anthropic(events)
            if sr.error_type:
                out = P.parse_response_obj(api, sr.obj, self.norm) if (sr.obj and sr.terminal) else P.ParsedResponse()
                out.outputs, out.alternatives, out.tool_calls, out.usage, out.usage_raw = [], [], [], None, None
                out.failed, out.error_type = True, sr.error_type
                out.ttft_ns = sr.first_output_ts
                return out
            if sr.terminal and sr.obj is not None:
                out = P.parse_response_obj(api, sr.obj, self.norm)
            else:
                out = P.ParsedResponse()
                out.partial = True
                if job.truncated:
                    out.reason = "limit"
                elif sr.malformed:
                    out.reason = "parse_error"
                elif job.exc_type:
                    out.reason = "transport"
                elif job.cancelled:
                    out.reason = "cancelled"
                else:
                    out.reason = "missing_terminal"
            if job.truncated and not out.partial:
                out.partial, out.reason = True, "limit"
            if job.exc_type:
                out.failed, out.error_type = True, job.exc_type
                if not out.partial:
                    out.partial, out.reason = True, "transport"
            out.ttft_ns = sr.first_output_ts
            return out
        if job.exc_type:
            return P.ParsedResponse(failed=True, error_type=job.exc_type, partial=True, reason="transport")
        if job.truncated:
            return P.ParsedResponse(partial=True, reason="limit")
        try:
            obj = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return P.ParsedResponse(partial=True, reason="parse_error")
        return P.parse_response_obj(api, obj, self.norm)

    # -- record ----------------------------------------------------------------
    def record(self, job: Job) -> Envelope:
        env = Envelope(seq=job.seq)
        route = job.route
        pr = P.parse_request(route.api, None if job.truncated and job.request_body is None else job.request_body, self.norm)
        if job.truncated and job.request_body is not None and not pr.ok:
            pr.reason = "limit"
        resp = self._parse_response(job, pr)
        self.stats.add("normalization_errors", resp.normalization_errors)
        if not pr.ok:
            resp.partial = True
            resp.reason = resp.reason or pr.reason or "parse_error"
            resp.outputs, resp.alternatives, resp.tool_calls, resp.usage = [], [], [], None
            self.stats.add("normalization_errors", 1 if pr.reason == "parse_error" else 0)
        if resp.partial:
            self.stats.add("partial_captures", 1)
            resp.usage, resp.usage_raw = None, None

        contents: dict[str, P.Content] = {}
        for c in pr.inputs + resp.outputs + ([pr.tool_defs] if pr.tool_defs else []):
            contents.setdefault(c.hash, c)

        scope = job.scope
        explicit = explicit_case_id(scope.case_key, self.environment, self.service_name) if scope.case_key else None
        endpoint = route.endpoint or route.host
        scope_key = json.dumps([endpoint, route.api, scope.session_id or ""], separators=(",", ":"))
        convo = [c for c in pr.inputs if c.role != "system"]
        history = [c.hash for c in convo]
        chain = rolling_chain(history)
        match_chain = chain if all(not c.match or c.match == c.hash for c in convo) else rolling_chain([c.match or c.hash for c in convo])
        match_parent = None
        for i in range(len(convo) - 1, -1, -1):
            if convo[i].role == "assistant":
                match_parent = match_chain[i]
                break
        # Private in-process retry key (never exported): any deterministic encoding works, so use the C JSON encoder.
        fingerprint = sha32(
            json.dumps(
                {
                    "api": route.api,
                    "endpoint": endpoint,
                    "inputs": [c.match or c.hash for c in pr.inputs],
                    "model": pr.model,
                    "params": [pr.temperature, pr.top_p, pr.max_tokens, pr.tool_choice, pr.stream, pr.n],
                    "previous_response_id": pr.previous_response_id or "",
                    "scope": [scope.case_key or "", scope.session_id or "", scope.prompt_id or "", scope.prompt_version or ""],
                    "tool_defs": (pr.tool_defs.match or pr.tool_defs.hash) if pr.tool_defs else "",
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("ascii")
        )
        assign = self.tracker.assign(
            explicit_case_id=explicit,
            scope=scope_key,
            fingerprint=fingerprint,
            retry_attempt=job.retry_attempt,
            previous_response_id=pr.previous_response_id,
            parent=match_parent if pr.ok else None,
        )
        parent = None
        for i in range(len(convo) - 1, -1, -1):
            if convo[i].role == "assistant":
                parent = chain[i]
                break
        span_id = new_span_id()
        end_mono = job.end_mono_ns or job.start_mono_ns
        start_ns, end_ns = job.start_wall_ns, _wall(job, end_mono)

        # Tool results answered in this request.
        results: list[tuple[str, str, bool | None]] = []
        for c in pr.inputs:
            results.extend((call_id, c.hash, is_error) for call_id, is_error in c.tool_results)
        for tool, result_hash, is_error in self.tracker.match_results(assign.case_id, {c.hash for c in pr.inputs}, results):
            env.spans.append(self._tool_span(tool, observed_end=start_ns, result_hash=result_hash, is_error=is_error))

        a: dict[str, Any] = {
            "aelio.span.kind": "llm",
            "aelio.capture.layer": "wire",
            "aelio.timing.source": "measured",
            "aelio.case.id": assign.case_id,
            "aelio.case.source": assign.source,
            "aelio.case.confidence": float(assign.confidence),
            "aelio.capture.partial": bool(resp.partial),
            "server.address": route.host,
            "aelio.llm.provider": route.provider,
            "aelio.llm.api": route.api,
            "aelio.llm.request.model": pr.model,
            "aelio.llm.request.stream": pr.stream,
            "aelio.llm.input.messages": [c.hash for c in pr.inputs],
            "aelio.usage.status": "absent",
        }
        if assign.source == "explicit":
            a["aelio.case.key"] = scope.case_key
        if scope.session_id:
            a["aelio.session.id"] = scope.session_id
        if scope.prompt_id:
            a["aelio.prompt.id"] = scope.prompt_id
        if scope.prompt_version:
            a["aelio.prompt.version"] = scope.prompt_version
        if resp.partial:
            a["aelio.capture.reason"] = resp.reason or "missing_terminal"
        if job.status is not None:
            a["http.response.status_code"] = job.status
        for key, v in (
            ("aelio.llm.request.temperature", pr.temperature),
            ("aelio.llm.request.top_p", pr.top_p),
            ("aelio.llm.request.max_tokens", pr.max_tokens),
            ("aelio.llm.request.tool_choice", pr.tool_choice),
            ("aelio.llm.request.previous_response_id", pr.previous_response_id),
            ("aelio.llm.response.model", resp.response_model),
            ("aelio.llm.response.id", resp.response_id),
            ("aelio.llm.response.status", resp.status),
        ):
            if v is not None:
                a[key] = v
        if pr.tool_defs:
            a["aelio.llm.tool_defs"] = pr.tool_defs.hash
        if job.retry_attempt is not None:
            a["aelio.llm.retry.attempt"] = job.retry_attempt
            a["aelio.llm.retry.source"] = "sdk_header"
        if parent and pr.ok:
            a["aelio.case.chain.parent"] = parent
        status = "ERROR" if resp.failed else "UNSET"
        if resp.failed:
            a["error.type"] = resp.error_type or "error"
        success = not resp.failed and not resp.partial
        if success:
            a["aelio.llm.output.messages"] = [c.hash for c in resp.outputs]
            if resp.finish_reason:
                a["aelio.llm.finish_reason"] = resp.finish_reason
            if resp.finish_raw:
                a["aelio.llm.finish_reason.raw"] = resp.finish_raw
            if resp.tool_call_count is not None:
                a["aelio.llm.tool_calls.count"] = resp.tool_call_count
            if resp.usage is not None and resp.usage_raw is not None:
                a["aelio.usage.status"] = "reported"
                a["aelio.usage.raw"] = resp.usage_raw
                for k, v in resp.usage.items():
                    a[f"aelio.usage.{k}"] = v
        if pr.stream and resp.ttft_ns is not None and not resp.failed:
            a["aelio.llm.ttft_ms"] = max(0.0, (resp.ttft_ns - job.start_mono_ns) / 1e6)

        match_selves: list[str] = []
        if success and resp.outputs:
            base = chain[-1] if chain else CHAIN_ROOT
            mbase = match_chain[-1] if match_chain else CHAIN_ROOT
            if route.api == P.CHAT:
                chain_selves = [chain_next(base, o.hash) for o in resp.outputs]
                match_selves = [chain_next(mbase, o.match or o.hash) for o in resp.outputs]
                a["aelio.case.chain.self"] = chain_selves[0]
                if len(chain_selves) > 1:
                    a["aelio.case.chain.self_alternatives"] = chain_selves
            else:
                prev, mprev = base, mbase
                for o in resp.outputs:
                    prev = chain_next(prev, o.hash)
                    mprev = chain_next(mprev, o.match or o.hash)
                match_selves = [mprev]
                a["aelio.case.chain.self"] = prev

        env.spans.append(
            {
                "trace_id": assign.case_id,
                "span_id": span_id,
                "parent_span_id": "",
                "name": f"llm {route.api}",
                "kind": 3,
                "start_ns": start_ns,
                "end_ns": max(end_ns, start_ns),
                "status": status,
                "status_message": a.get("error.type", ""),
                "attributes": a,
            }
        )

        if success:
            self.tracker.register_success(scope=scope_key, case_id=assign.case_id, fingerprint=fingerprint, chain_selves=match_selves, response_id=resp.response_id)
            for call_id, name, msg_hash in resp.tool_calls:
                self.tracker.add_pending(
                    PendingTool(
                        assign.case_id, span_id, call_id, name, msg_hash, max(end_ns, start_ns),
                        assign.source, float(assign.confidence), scope.case_key if assign.source == "explicit" else None,
                    )
                )
        elif resp.failed:
            self.tracker.register_failure(fingerprint=fingerprint, case_id=assign.case_id)
        env.contents = list(contents.values())
        return env

    def _tool_span(self, tool: PendingTool, *, observed_end: int, result_hash: str | None, is_error: bool | None, reason: str | None = None) -> dict[str, Any]:
        a: dict[str, Any] = {
            "aelio.span.kind": "tool",
            "aelio.capture.layer": "wire",
            "aelio.timing.source": "reconstructed",
            "aelio.case.id": tool.case_id,
            "aelio.case.source": tool.source,
            "aelio.case.confidence": tool.confidence,
            "aelio.capture.partial": False,
            "aelio.tool.name": tool.name,
            "aelio.tool.call_id": tool.call_id,
            "aelio.tool.call.message": tool.call_message,
            "aelio.tool.requested_by": tool.span_id,
        }
        if tool.case_key:
            a["aelio.case.key"] = tool.case_key
        status = "UNSET"
        if result_hash is not None:
            a["aelio.tool.result.status"] = "observed"
            a["aelio.tool.result.message"] = result_hash
            if isinstance(is_error, bool):
                a["aelio.tool.result.is_error"] = is_error
                if is_error:
                    status = "ERROR"
                    a["error.type"] = "tool_result_error"
        else:
            a["aelio.tool.result.status"] = "not_observed"
            a["aelio.tool.result.reason"] = reason or "ttl_expired"
        return {
            "trace_id": tool.case_id,
            "span_id": new_span_id(),
            "parent_span_id": "",
            "name": f"tool {tool.name}",
            "kind": 1,
            "start_ns": tool.start_ns,
            "end_ns": max(observed_end, tool.start_ns),
            "status": status,
            "status_message": a.get("error.type", ""),
            "attributes": a,
        }

    def expired(self, tools: list[tuple[PendingTool, str]], now_wall_ns: int, seq: int) -> Envelope:
        env = Envelope(seq=seq)
        for tool, reason in tools:
            env.spans.append(self._tool_span(tool, observed_end=now_wall_ns, result_hash=None, is_error=None, reason=reason))
        return env
