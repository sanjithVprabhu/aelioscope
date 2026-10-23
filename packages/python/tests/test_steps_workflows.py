"""Manual steps (agent, retrieval, app-run tools...), declared workflows and their terminal outcome, sampling rate."""

from __future__ import annotations

import json

import pytest

import aelio
from aelio.canonical import explicit_case_id

from test_integration_capture import run_flow

WORKFLOW = {"name": "skills_roadmap", "tools": ["skills_roadmap_generate", "skills_roadmap_build"], "terminal": "skills_roadmap_build"}


def _chat(sb, text: str = "Hello sandbox") -> str:
    with sb.openai() as client:
        r = client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": text}])
    return r.choices[0].message.content


def _by_kind(spans):
    out: dict[str, list] = {}
    for s in spans:
        out.setdefault(s["attributes"]["aelio.span.kind"], []).append(s)
    return out


def test_app_run_tools_form_a_workflow_with_outcome(sb):
    """Dev's shape: the LLM answers in JSON and the app runs the tool itself."""
    sb.scenario("echo")
    sb.init(workflows=[WORKFLOW])
    with aelio.case("conv-42"), aelio.session("sess-7"), aelio.workflow("skills_roadmap"):
        _chat(sb)
        with aelio.step("tool", "skills_roadmap_generate"):
            pass
        with aelio.step("tool", "skills_roadmap_build"):
            pass
    sb.flush()
    sb.c.assert_clean()
    kinds = _by_kind(sb.c.spans())
    (llm,) = kinds["llm"]
    gen, build = sorted(kinds["tool"], key=lambda s: s["start_ns"])
    case = explicit_case_id("conv-42", "sandbox", "pytest-python")
    for s in (llm, gen, build):
        assert s["trace_id"] == case and s["attributes"]["aelio.case.source"] == "explicit"
        assert s["attributes"]["aelio.workflow.name"] == "skills_roadmap"
        assert s["attributes"]["aelio.session.id"] == "sess-7"
    assert "aelio.workflow.role" not in llm["attributes"]
    g, b = gen["attributes"], build["attributes"]
    assert (g["aelio.capture.layer"], g["aelio.timing.source"], g["aelio.workflow.role"]) == ("manual", "measured", "step")
    assert "aelio.workflow.outcome" not in g
    assert (b["aelio.tool.name"], b["aelio.workflow.role"], b["aelio.workflow.outcome"]) == ("skills_roadmap_build", "terminal", "delivered")
    assert llm["resource"]["aelio.sampling.rate"] == 1.0


def test_failed_terminal_tool(sb):
    sb.init(workflows=[WORKFLOW])
    with aelio.case("conv-fail"):
        with pytest.raises(ValueError):
            with aelio.step("tool", "skills_roadmap_build"):
                raise ValueError("node pipeline rejected the intake")
        with aelio.step("tool", "skills_roadmap_build") as s:
            s.fail("build_rejected")
    sb.flush()
    sb.c.assert_clean()
    raised, marked = sorted(sb.c.tools(), key=lambda s: s["start_ns"])
    for span, err in ((raised, "ValueError"), (marked, "build_rejected")):
        a = span["attributes"]
        assert span["status"] == "ERROR" and a["error.type"] == err and a["aelio.workflow.outcome"] == "failed"


def test_steps_nest_and_join_the_case_of_their_calls(sb):
    """Without an explicit case, a step takes the case of the first span recorded inside it."""
    sb.scenario("echo")
    sb.init()
    with aelio.step("agent", "planner") as agent_step:
        with aelio.step("retrieval", "vector_search") as retrieval:
            _chat(sb)
        with aelio.step("guardrail", "pii_check"):
            pass
    sb.flush()
    sb.c.assert_clean()
    kinds = _by_kind(sb.c.spans())
    (llm,) = kinds["llm"]
    (agent_span,), (retr,), (guard,) = kinds["agent"], kinds["retrieval"], kinds["guardrail"]
    assert agent_span["span_id"] == agent_step.span_id and retr["span_id"] == retrieval.span_id
    assert llm["attributes"]["aelio.step.parent"] == retrieval.span_id
    assert retr["attributes"]["aelio.step.parent"] == agent_step.span_id
    assert guard["attributes"]["aelio.step.parent"] == agent_step.span_id
    assert retr["trace_id"] == llm["trace_id"] == agent_span["trace_id"]
    assert retr["attributes"]["aelio.case.source"] == llm["attributes"]["aelio.case.source"] == "new"
    assert agent_span["attributes"]["aelio.step.name"] == "planner"
    assert retr["start_ns"] <= llm["start_ns"] and llm["end_ns"] <= retr["end_ns"]
    assert agent_span["start_ns"] <= retr["start_ns"] and retr["end_ns"] <= agent_span["end_ns"]


def test_wire_tool_calls_carry_declared_workflow(sb):
    """When the model calls the tools, the reconstructed tool spans get the same workflow fields."""
    sb.init(workflows=[{"name": "weather_report", "tools": ["get_weather"], "terminal": "get_weather"}])
    run_flow(sb, "chat")
    sb.flush()
    sb.c.assert_clean()
    tools = sb.c.tools()
    assert len(tools) == 2
    for t in tools:
        a = t["attributes"]
        assert a["aelio.capture.layer"] == "wire"
        assert (a["aelio.workflow.name"], a["aelio.workflow.role"], a["aelio.workflow.outcome"]) == ("weather_report", "terminal", "delivered")


SHARED = [
    {"name": "skills_roadmap", "tools": ["profile_lookup", "skills_roadmap_build"], "terminal": "skills_roadmap_build"},
    {"name": "upskilling", "tools": ["profile_lookup", "upskilling_build"], "terminal": "upskilling_build"},
    {"name": "resume_review", "tools": ["resume_parse", "profile_lookup"], "terminal": "profile_lookup"},
]


def test_shared_tool_resolves_by_scope_or_stays_ambiguous(sb):
    sb.init(workflows=SHARED)
    with aelio.case("conv-shared"):
        with aelio.workflow("upskilling"):
            with aelio.step("tool", "profile_lookup"):
                pass
        with aelio.workflow("resume_review"):
            with aelio.step("tool", "profile_lookup"):
                pass
        with aelio.step("tool", "profile_lookup"):  # three candidate workflows, no scope: ambiguous
            pass
        with aelio.workflow("not_declared"):
            with aelio.step("tool", "profile_lookup"):  # scope is not one of its workflows: still ambiguous, tagged with the feature
                pass
        with aelio.step("tool", "upskilling_build"):  # only one workflow: no scope needed
            pass
    sb.flush()
    sb.c.assert_clean()
    spans = sorted(sb.c.tools(), key=lambda s: s["start_ns"])
    got = [tuple(s["attributes"].get(k) for k in ("aelio.workflow.name", "aelio.workflow.role", "aelio.workflow.outcome")) for s in spans]
    assert got == [
        ("upskilling", "step", None),
        ("resume_review", "terminal", "delivered"),
        (None, None, None),
        ("not_declared", None, None),
        ("upskilling", "terminal", "delivered"),
    ]
    declared = json.loads(spans[0]["resource"]["aelio.workflows"])["workflows"]
    assert declared == [{"name": w["name"], "terminal": w["terminal"], "tools": w["tools"]} for w in SHARED]


def test_steps_are_noops_without_init_and_validate_input(sb):
    with aelio.step("retrieval", "lookup") as s:
        assert s.span_id
    with pytest.raises(aelio.ScopeError):
        with aelio.step("llm", "manual_llm"):
            pass
    with pytest.raises(aelio.ScopeError):
        with aelio.step("planner", "x"):
            pass
    with pytest.raises(aelio.ScopeError):
        with aelio.step("tool", "jane@example.com"):
            pass


@pytest.mark.parametrize(
    "workflows, message",
    [
        ([{"name": "w", "tools": ["a"], "terminal": "b"}], "terminal must be one of its tools"),
        ([{"name": "w", "tools": ["a"], "terminal": "a"}, {"name": "w", "tools": ["b"], "terminal": "b"}], "declared twice"),
        ([{"name": "w", "tools": ["a", "a"], "terminal": "a"}], "distinct"),
        ([{"name": "w", "tools": [], "terminal": "a"}], "non-empty"),
        ([{"name": "w", "tools": ["a"]}], "name, tools, terminal and optionally reply"),
        ({"name": "w"}, "must be a list"),
    ],
)
def test_workflow_config_errors(sb, workflows, message):
    with pytest.raises(aelio.ConfigError, match=message):
        sb.init(workflows=workflows)


def test_tool_charge_call_id_and_link_to_triggering_llm_call(sb):
    sb.scenario("echo")
    sb.init()
    with aelio.case("conv-cost"):
        _chat(sb)
        with aelio.step("tool", "get_weather", call_id="call_pune") as s:
            s.charge(0.0015)
            s.charge(0.0005)
        with aelio.step("retrieval", "paid_search") as r:
            r.charge(0.01)
    sb.flush()
    sb.c.assert_clean()
    kinds = _by_kind(sb.c.spans())
    (llm,), (tool,), (retr,) = kinds["llm"], kinds["tool"], kinds["retrieval"]
    t = tool["attributes"]
    assert t["aelio.tool.requested_by"] == llm["span_id"] and t["aelio.tool.call_id"] == "call_pune"
    assert t["aelio.step.charge_usd"] == pytest.approx(0.002)
    assert retr["attributes"]["aelio.step.charge_usd"] == 0.01 and "aelio.tool.requested_by" not in retr["attributes"]


def test_charge_and_call_id_validation():
    with aelio.step("tool", "x") as s:
        for bad in (-1, float("nan"), float("inf"), True, "0.1"):
            with pytest.raises(aelio.ScopeError):
                s.charge(bad)
    with pytest.raises(aelio.ScopeError):
        with aelio.step("retrieval", "x", call_id="call_1"):
            pass


def test_service_tier_and_builtin_tool_calls_parsed_from_responses():
    from aelio.providers import CHAT, MESSAGES, RESPONSES, Normalizer, parse_response_obj
    from aelio.redact import make_redactor

    norm = Normalizer(make_redactor("default", "default-v1"))
    chat = parse_response_obj(CHAT, {"id": "c", "model": "m", "service_tier": "flex", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}]}, norm)
    assert (chat.service_tier, chat.builtin_calls) == ("flex", {})
    resp = parse_response_obj(RESPONSES, {"id": "r", "model": "m", "status": "completed", "service_tier": "priority", "output": [
        {"type": "web_search_call", "id": "ws1", "status": "completed"}, {"type": "web_search_call", "id": "ws2", "status": "completed"},
        {"type": "file_search_call", "id": "fs1", "status": "completed"}, {"type": "function_call", "call_id": "c1", "name": "f", "arguments": "{}"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]}, norm)
    assert resp.service_tier == "priority" and resp.builtin_calls == {"web_search": 2, "file_search": 1}
    anth = parse_response_obj(MESSAGES, {"id": "a", "model": "m", "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1, "service_tier": "standard"}, "content": [
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "x"}}, {"type": "text", "text": "ok"}]}, norm)
    assert anth.service_tier == "standard" and anth.builtin_calls == {"web_search": 1}


USER_KEY = "0123456789abcdef-test-key"


def test_user_hash_vector_matches_node():
    from aelio.context import user_hash

    assert user_hash(USER_KEY, "whatsapp:+919900000000") == "u_ec6032d4cda5bce96e1c6f83f19afb5e"


def test_user_scope_turn_and_reply(sb):
    """A user message handled as a turn: the reply delivery and the terminal tool, all tagged with the hashed user."""
    sb.scenario("echo")
    sb.init(user_hash_key=USER_KEY, workflows=[{"name": "support", "tools": ["send_reply", "close_ticket"], "terminal": "close_ticket", "reply": ["send_reply"]}])
    with aelio.case("ticket-9"), aelio.user("whatsapp:+919900000000"):
        with aelio.step("turn", "user_message"):
            _chat(sb)
            with aelio.step("reply", "whatsapp_send"):
                pass
            with aelio.step("tool", "send_reply"):
                pass
            with aelio.step("tool", "close_ticket"):
                pass
    sb.flush()
    sb.c.assert_clean()
    spans = sb.c.spans()
    assert {s["attributes"]["aelio.user.hash"] for s in spans} == {"u_ec6032d4cda5bce96e1c6f83f19afb5e"}
    assert "919900000000" not in json.dumps(spans)  # the raw user id never leaves the process
    kinds = _by_kind(spans)
    (turn,), (reply,) = kinds["turn"], kinds["reply"]
    assert reply["attributes"]["aelio.step.parent"] == turn["span_id"] and turn["trace_id"] == reply["trace_id"]
    roles = {t["attributes"]["aelio.tool.name"]: t["attributes"]["aelio.workflow.role"] for t in kinds["tool"]}
    assert roles == {"send_reply": "reply", "close_ticket": "terminal"}
    declared = json.loads(spans[0]["resource"]["aelio.workflows"])["workflows"]
    assert declared == [{"name": "support", "reply": ["send_reply"], "terminal": "close_ticket", "tools": ["send_reply", "close_ticket"]}]


def test_user_scope_requires_hash_key(sb):
    with pytest.raises(aelio.ConfigError, match="user_hash_key"):
        aelio.user("u1")  # not initialized
    sb.init()
    with pytest.raises(aelio.ConfigError, match="user_hash_key"):
        aelio.user("u1")
    with pytest.raises(aelio.ConfigError, match="at least 16"):
        aelio.shutdown()
        sb.init(user_hash_key="short")
    with pytest.raises(aelio.ConfigError, match="reply must be"):
        aelio.shutdown()
        sb.init(workflows=[{"name": "w", "tools": ["a"], "terminal": "a", "reply": ["b"]}])
