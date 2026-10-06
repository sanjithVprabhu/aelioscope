"""Pure provider/canonical/stream/usage tests against the shared fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aelio import providers as P
from aelio.redact import default_redact, make_redactor
from aelio.sse import SSEParser

FIX = Path(__file__).resolve().parents[3] / "contracts/fixtures"
PROVIDERS = json.loads((FIX / "providers/echo-equivalence.json").read_text("utf-8"))["cases"]
STREAMS = json.loads((FIX / "streams/sse.json").read_text("utf-8"))["cases"]
USAGE = json.loads((FIX / "usage/usage.json").read_text("utf-8"))["cases"]
REDACTION = json.loads((FIX / "redaction/default-v1.json").read_text("utf-8"))


def norm() -> P.Normalizer:
    return P.Normalizer(make_redactor("default", None))


@pytest.mark.ac("AC-CON-05", "AC-CON-06", "AC-TOL-02")
@pytest.mark.parametrize("case", PROVIDERS, ids=[c["name"] for c in PROVIDERS])
def test_provider_goldens_and_echo_equivalence(case):
    n = norm()
    api = case["api"]
    req = P.parse_request(api, json.dumps(case["request"]).encode(), n)
    resp = P.parse_response_obj(api, case["response"], n)
    nxt = P.parse_request(api, json.dumps(case["next_request"]).encode(), n)
    exp = case["expected"]
    assert [c.body for c in req.inputs] == [c["body"] for c in exp["request_inputs"]]
    assert [c.hash for c in resp.outputs] == [c["hash"] for c in exp["outputs"]]
    assert [list(t) for t in resp.tool_calls] == exp["tool_calls"]
    assert [c.hash for c in nxt.inputs] == exp["next_inputs"]
    for out_idx, in_idx in case["echo"]:
        assert resp.outputs[out_idx].hash == nxt.inputs[in_idx].hash


def test_anthropic_mixed_results_keep_user_role_and_order():
    case = next(c for c in PROVIDERS if c["name"] == "anthropic_tools_mixed_results_thinking")
    nxt = P.parse_request(case["api"], json.dumps(case["next_request"]).encode(), norm())
    last = json.loads(nxt.inputs[-1].body)
    assert last["role"] == "user"
    assert [p["type"] for p in last["parts"]] == ["tool_result", "text", "tool_result"]
    assert last["parts"][2]["is_error"] is False
    assistant = json.loads(nxt.inputs[2].body)
    assert {"redacted": True, "type": "reasoning"} in assistant["parts"]
    assert "sig" not in nxt.inputs[2].body


@pytest.mark.ac("AC-CON-06")
def test_unsafe_tool_args_fall_back_without_rounding():
    case = next(c for c in PROVIDERS if c["name"] == "chat_redaction_media_unsafe_args")
    body = case["expected"]["outputs"][0]["body"]
    assert "123456789012345678901" in body
    assert '{\\"a\\":1,\\"a\\":2}' in body
    assert "hunter2" not in body and "alice@example.com" not in body


@pytest.mark.ac("AC-CON-06")
def test_anthropic_unsafe_object_input_is_partial_not_rounded():
    n = norm()
    obj = {"id": "m", "content": [{"type": "tool_use", "id": "t", "name": "f", "input": {"n": 2**60}}], "stop_reason": "tool_use"}
    pr = P.parse_response_obj(P.MESSAGES, obj, n)
    assert pr.partial and pr.reason == "parse_error" and pr.outputs == []


@pytest.mark.ac("AC-USG-01", "AC-USG-02", "AC-USG-03", "AC-USG-04")
@pytest.mark.parametrize("case", USAGE, ids=[c["name"] for c in USAGE])
def test_usage_normalization(case):
    normd, errs = P.normalize_usage(case["api"], case["usage"])
    assert normd == case["expected"]
    assert errs == case["errors"]
    assert P._safe_raw_usage(case["usage"], make_redactor("default", None)) == case["raw"]


def test_usage_extension_strings_redacted():
    raw = next(c for c in USAGE if c["name"] == "unknown_extension_and_bool")["raw"]
    assert "alice@example.com" not in raw and "[EMAIL]" in raw and '"credits":7' in raw


def _assemble(case, chunks):
    events = P.parse_sse(chunks)
    api = case["api"]
    sr = P.assemble_chat(events, case["n"]) if api == P.CHAT else P.assemble_responses(events) if api == P.RESPONSES else P.assemble_anthropic(events)
    pr = P.parse_response_obj(api, sr.obj, norm()) if sr.obj is not None and sr.terminal and not sr.error_type else None
    return events, sr, pr


@pytest.mark.ac("AC-STR-01", "AC-STR-02", "AC-STR-04", "AC-STR-05", "AC-STR-06", "AC-STR-07", "AC-STR-09")
@pytest.mark.parametrize("case", STREAMS, ids=[c["name"] for c in STREAMS])
def test_sse_every_split_point(case):
    raw = case["raw"].encode("utf-8")
    exp = case["expected"]
    splits = [[(1, raw)]] + [[(1, raw[:i]), (2, raw[i:])] for i in range(1, len(raw))]
    splits.append([(i, raw[i:i + 1]) for i in range(len(raw))])
    for chunks in splits:
        events, sr, pr = _assemble(case, chunks)
        assert len(events) == exp["events"]
        assert sr.terminal == exp["terminal"]
        assert sr.error_type == exp["error_type"]
        assert sr.malformed == exp["malformed"]
        assert (None if pr is None else [c.hash for c in pr.outputs]) == exp["outputs"]
        if pr is not None:
            assert pr.usage == exp["usage"]
            assert pr.finish_reason == exp["finish_reason"]


def test_chat_finish_before_usage_keeps_usage():
    case = next(c for c in STREAMS if c["name"] == "chat_tools_finish_then_usage")
    _, sr, pr = _assemble(case, [(1, case["raw"].encode())])
    assert pr.usage == {"input_tokens": 60, "cache_read_tokens": 0, "output_tokens": 20}
    assert [t[0] for t in pr.tool_calls] == ["call_chennai", "call_pune"]
    body = json.loads(pr.outputs[0].body)
    assert [p["args"] for p in body["parts"]] == ['{"city":"Chennai"}', '{"city":"Pune"}']


def test_multi_choice_needs_all_finishes():
    case = next(c for c in STREAMS if c["name"] == "chat_multi_choice_partial_finish")
    raw = case["raw"].encode()
    cut = raw[: raw.index(b'"content":"B2"')]
    cut = cut[: cut.rindex(b"data:")]
    events = P.parse_sse([(1, cut)])
    assert not P.assemble_chat(events, 2).terminal
    _, sr, pr = _assemble(case, [(1, raw)])
    assert sr.terminal and len(pr.alternatives) == 2


@pytest.mark.ac("AC-STR-08")
def test_ttft_uses_first_output_chunk_timestamp():
    pieces = [
        (10, b'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}\n\n'),
        (20, b": ping\n\n"),
        (30, b'data: {"choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n'),
        (40, b'data: {"choices":[{"index":0,"delta":{"content":" there"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'),
    ]
    sr = P.assemble_chat(P.parse_sse(pieces), None)
    assert sr.first_output_ts == 30 and sr.terminal


def test_sse_parser_split_utf8_and_cr():
    p = SSEParser()
    data = "data: ☀️\r\r".encode()
    out = []
    for i, b in enumerate(data):
        out += p.feed(bytes([b]), i)
    assert [e.data for e in out] == ["☀️"]


@pytest.mark.ac("AC-PRI-01")
def test_redaction_policy_examples():
    for ex in REDACTION["examples"]:
        assert default_redact(ex["input"]) == ex["output"]
    for neg in REDACTION["negative_examples"]:
        assert default_redact(neg) == neg


@pytest.mark.ac("AC-PRI-02")
def test_custom_redactor_failure_marker_never_original():
    def boom(_: str) -> str:
        raise RuntimeError("redactor down")

    r = make_redactor(boom, "custom-v1")
    n = P.Normalizer(r)
    pr = P.parse_request(P.CHAT, json.dumps({"model": "m", "messages": [{"role": "user", "content": "secret text"}]}).encode(), n)
    assert "secret text" not in pr.inputs[0].body
    assert "[REDACTION_FAILED]" in pr.inputs[0].body
    assert r.errors == 1


@pytest.mark.ac("AC-PRI-04")
def test_memo_is_policy_scoped():
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "mail bob@example.com"}]}).encode()
    a = P.parse_request(P.CHAT, body, P.Normalizer(make_redactor("default", None)))
    b = P.parse_request(P.CHAT, body, P.Normalizer(make_redactor(None, None)))
    assert "[EMAIL]" in a.inputs[0].body and "bob@example.com" in b.inputs[0].body


@pytest.mark.ac("AC-PRI-01")
def test_redaction_prefilters_are_necessary_conditions():
    import random

    from aelio.redact import _DEFAULT_RULES

    rng = random.Random(7)
    snippets = ["sk-proj-", "sk-ant-", "AKIA", "ghp_", "xoxb-", "AIza", "eyJ", "eyJhbGciOiJI.eyJzdWIiOjE.", "Bearer ", "bearer ", "API_KEY=", "Password: ", "secret='", "a.b@c.io", "+1 ", "(415) ", "4111 ", "-", ".", " "]
    alphabet = "abcXYZ0123456789_-.:=@+() '\"\n"
    corpus = [e["input"] for e in REDACTION["examples"]] + REDACTION["negative_examples"]
    alnum = "abcdefXYZ0123456789_-"
    for _ in range(4000):
        parts = []
        for _ in range(rng.randint(1, 8)):
            r = rng.random()
            parts.append(rng.choice(snippets) if r < 0.3 else "".join(rng.choices(alnum, k=rng.randint(8, 40))) if r < 0.5 else "".join(rng.choices(alphabet, k=rng.randint(1, 24))))
        corpus.append("".join(parts))
    for rule in _DEFAULT_RULES:
        assert rule.prefilter is not None, rule.name
        hits = 0
        for text in corpus:
            for m in rule.regex.finditer(text):
                hits += 1
                assert rule.prefilter.search(m.group(0)), (rule.name, m.group(0))
        assert hits > 0, rule.name


@pytest.mark.ac("AC-LIF-04")
def test_redaction_memo_is_byte_bounded():
    from aelio.redact import MEMO_MAX_ITEM_CHARS, Redactor

    calls = []
    r = Redactor(policy="t", fn=lambda s: calls.append(s) or s.upper(), memo_max_bytes=64 << 10)
    for i in range(2000):
        assert r.text(f"msg {i} " + "x" * 200) == (f"MSG {i} " + "X" * 200, True)
        assert r._memo_bytes <= 64 << 10
    assert r._memo_bytes == sum(len(k) + len(v) + 200 for k, v in r._memo.items())
    assert 0 < len(r._memo) < 2000 and "msg 0 " + "x" * 200 not in r._memo
    big = "y" * (MEMO_MAX_ITEM_CHARS + 1)
    r.text(big)
    assert big not in r._memo
    n = len(calls)
    r.text("msg 1999 " + "x" * 200)
    assert len(calls) == n


@pytest.mark.ac("AC-PRI-04")
def test_tool_schema_and_args_scrubbed():
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x"}], "tools": [{"type": "function", "function": {"name": "f", "description": "mail ops@example.com", "parameters": {"type": "object", "properties": {"password": {"type": "string", "description": "key sk-proj-abcdefghijklmnopqrstuv"}}}}}]}).encode()
    pr = P.parse_request(P.CHAT, body, norm())
    assert "ops@example.com" not in pr.tool_defs.body and "sk-proj" not in pr.tool_defs.body
    assert '"password":{' in pr.tool_defs.body


def test_route_detection():
    hosts = frozenset({"127.0.0.1:8081"})
    d = lambda m, s, h, port, path: P.detect_route(m, s, h, port, path, hosts, ("/v1",))  # noqa: E731
    assert d("POST", "https", "api.openai.com", None, "/v1/chat/completions").provider == "openai"
    assert d("POST", "https", "api.anthropic.com", 443, "/v1/messages").api == P.MESSAGES
    assert d("POST", "http", "127.0.0.1", 8081, "/v1/responses").provider == "openai_compatible"
    assert d("POST", "http", "127.0.0.1", 8081, "/v1/messages").provider == "anthropic_compatible"


@pytest.mark.ac("AC-CAP-04")
def test_route_exclusions():
    hosts = frozenset({"127.0.0.1:8081"})
    d = lambda m, s, h, port, path: P.detect_route(m, s, h, port, path, hosts, ("/v1",))  # noqa: E731
    assert d("GET", "http", "127.0.0.1", 8081, "/v1/models") is None
    assert d("POST", "http", "127.0.0.1", 8081, "/v1/embeddings") is None
    assert d("POST", "https", "example.com", None, "/v1/messages") is None
    assert d("POST", "http", "127.0.0.1", 9999, "/v1/chat/completions") is None
    assert d("POST", "https", "api.openai.com", None, "/v1/responses/abc") is None
    assert d("POST", "https", "api.openai.com", None, "/v1/messages") is None
    assert d("POST", "http", "127.0.0.1", 8081, "/v2/chat/completions") is None
