"""Policy gate: shared YAML/rule fixtures, enforcement through aelio.step("tool", ...), and allowlisted tool values."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import aelio
from aelio.policy import Execution, Gate, PolicyError, evaluate, load_policy_text, parse_yaml

from test_integration_capture import run_flow

FIX = Path(__file__).resolve().parents[3] / "contracts/fixtures/policy"
YAML = json.loads((FIX / "yaml.json").read_text("utf-8"))
RULES = json.loads((FIX / "rules.json").read_text("utf-8"))


@pytest.mark.parametrize("case", YAML["ok"], ids=[c["name"] for c in YAML["ok"]])
def test_yaml_subset_parses(case):
    assert parse_yaml(case["yaml"]) == case["value"]


@pytest.mark.parametrize("case", YAML["errors"], ids=[c["name"] for c in YAML["errors"]])
def test_yaml_subset_rejects(case):
    with pytest.raises(PolicyError) as e:
        parse_yaml(case["yaml"])
    assert str(e.value) == case["error"]


@pytest.mark.parametrize("case", RULES["errors"], ids=[c["name"] for c in RULES["errors"]])
def test_policy_validation_errors(case):
    with pytest.raises(PolicyError) as e:
        load_policy_text(case["yaml"])
    assert str(e.value) == case["error"]


def test_policy_version_and_statements():
    p = load_policy_text(RULES["policy_yaml"])
    assert p.version == RULES["policy_version"]
    assert {r.id: r.statement() for r in p.rules} == RULES["statements"]


@pytest.mark.parametrize("case", RULES["gate"], ids=[c["name"] for c in RULES["gate"]])
def test_gate_decisions(case):
    p = load_policy_text(RULES["policy_yaml"])
    hist = None if case["history"] is None else [Execution(h["tool"], h["end_ms"]) for h in case["history"]]
    d = evaluate(p, tool=case["tool"], values=case["values"], history=hist, now_ms=case["now_ms"], tokens=case["tokens"])
    assert {"decision": d.decision, "rule_id": d.rule_id, "violations": d.violations, "unscoped": d.unscoped, "message": d.message} == case["expect"]


POLICY = """version: 1
rules:
  - id: R-01
    type: precedence
    require: verify_eligibility
    before: issue_refund
    mode: block
  - id: R-02
    type: prohibition
    tool: issue_refund
    after: close_ticket
    mode: warn
  - id: R-03
    type: value
    tool: issue_refund
    field: amount
    op: "<="
    value: 500
    mode: block
  - id: C-01
    type: cost
    metric: tokens
    max: 10
"""


def _write(tmp_path: Path, text: str = POLICY) -> str:
    p = tmp_path / "constraints.yaml"
    p.write_text(text, "utf-8")
    return str(p)


def _tool_spans(sb):
    return sorted(sb.c.tools(), key=lambda s: s["start_ns"])


def test_gate_blocks_warns_and_allows(sb, tmp_path):
    sb.scenario("echo")
    sb.init(policy=_write(tmp_path), tool_values={"issue_refund": ["amount", "currency"]})
    with aelio.case("ticket-77"):
        with sb.openai() as client:  # 60+20 echo tokens > C-01's 10, observed only
            client.chat.completions.create(model="mock-weather", messages=[{"role": "user", "content": "refund please"}])
        sb.flush()  # token counts reach the gate once the worker has processed the call (cost rules lag one call)
        with pytest.raises(aelio.Blocked) as blocked:
            with aelio.step("tool", "issue_refund", values={"amount": 120, "currency": "USD", "card": "4111 1111 1111 1111"}):
                pytest.fail("a blocked tool must not run")
        assert blocked.value.rule_id == "R-01"
        assert blocked.value.payload == {"error": "blocked_by_policy", "rule_id": "R-01", "message": "Blocked by policy rule R-01: verify_eligibility must run before issue_refund"}
        with aelio.step("tool", "verify_eligibility"):
            pass
        with pytest.raises(aelio.Blocked) as over:
            with aelio.step("tool", "issue_refund", values={"amount": 900}):
                pass
        assert over.value.rule_id == "R-03"
        with aelio.step("tool", "issue_refund") as ok:
            ok.values(amount=200)
            assert ok.warning is None
        with aelio.step("tool", "close_ticket"):
            pass
        with aelio.step("tool", "issue_refund", values={"amount": 50}) as late:
            assert late.warning == "Policy rule R-02: issue_refund must never run after close_ticket"
    with aelio.step("tool", "issue_refund", values={"amount": 50}):  # no case: case rules are not evaluated
        pass
    sb.flush()
    sb.c.assert_clean()
    spans = _tool_spans(sb)
    got = [(s["attributes"]["aelio.tool.name"], s["attributes"]["aelio.gate.decision"], s["attributes"].get("aelio.gate.rule_id"),
            json.loads(s["attributes"]["aelio.gate.violations"]), s["status"], s["attributes"].get("aelio.tool.values")) for s in spans]
    assert got == [
        ("issue_refund", "block", "R-01", ["R-01", "C-01"], "ERROR", '{"amount":120,"currency":"USD"}'),
        ("verify_eligibility", "allow", None, ["C-01"], "UNSET", None),
        ("issue_refund", "block", "R-03", ["R-03", "C-01"], "ERROR", '{"amount":900}'),
        ("issue_refund", "allow", None, ["C-01"], "UNSET", '{"amount":200}'),
        ("close_ticket", "allow", None, ["C-01"], "UNSET", None),
        ("issue_refund", "warn", "R-02", ["R-02", "C-01"], "UNSET", '{"amount":50}'),
        ("issue_refund", "allow", None, [], "UNSET", '{"amount":50}'),
    ]
    assert spans[0]["attributes"]["error.type"] == "gate_blocked"
    assert spans[-1]["attributes"]["aelio.gate.unscoped"] is True and "aelio.gate.unscoped" not in spans[0]["attributes"]
    version = load_policy_text(POLICY).version
    assert {s["attributes"]["aelio.gate.policy_version"] for s in spans} == {version}
    assert all(s["attributes"]["aelio.gate.latency_us"] >= 0 for s in spans)
    assert spans[0]["resource"]["aelio.sdk.gate"] is True
    assert "4111" not in json.dumps(spans)  # the card number was passed in values but is not allowlisted


def test_policy_reloads_when_the_file_changes(sb, tmp_path, monkeypatch):
    monkeypatch.setattr(Gate, "RELOAD_EVERY_S", 0.0)
    path = _write(tmp_path)
    sb.init(policy=path)
    with aelio.case("ticket-reload"):
        with pytest.raises(aelio.Blocked):
            with aelio.step("tool", "issue_refund"):
                pass
        Path(path).write_text(POLICY.replace("    mode: block\n  - id: R-02", "    mode: observe\n  - id: R-02", 1), "utf-8")
        import os
        os.utime(path, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns + 1_000_000))
        with aelio.step("tool", "issue_refund"):
            pass
        Path(path).write_text("version: 1\nrules: [oops\n", "utf-8")  # invalid: the last valid policy stays in force
        os.utime(path, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns + 2_000_000))
        with aelio.step("tool", "issue_refund"):
            pass
    sb.flush()
    decisions = [s["attributes"]["aelio.gate.decision"] for s in _tool_spans(sb)]
    assert decisions == ["block", "allow", "allow"]
    assert aelio.stats()["internal_errors"] >= 1


def test_invalid_policy_fails_init(sb, tmp_path):
    with pytest.raises(aelio.ConfigError, match="max_age needs a unit"):
        sb.init(policy=_write(tmp_path, "version: 1\nrules:\n  - id: R-04\n    type: freshness\n    tool: a\n    source: b\n    max_age: 120\n"))
    with pytest.raises(aelio.ConfigError, match="existing constraints.yaml"):
        sb.init(policy=str(tmp_path / "missing.yaml"))
    with pytest.raises(aelio.ConfigError, match="tool_values"):
        sb.init(tool_values={"issue_refund": ["amount", "bad-field"]})


def test_model_called_tool_values_from_arguments(sb):
    sb.init(tool_values={"get_weather": ["city", "units"]})
    run_flow(sb, "chat")
    sb.flush()
    sb.c.assert_clean()
    assert sorted(t["attributes"]["aelio.tool.values"] for t in sb.c.tools()) == ['{"city":"Chennai"}', '{"city":"Pune"}']


def test_model_called_tool_values_without_content_capture(sb):
    sb.init(tool_values={"get_weather": ["city"]}, capture_content=False)
    run_flow(sb, "chat")
    sb.flush()
    assert sorted(t["attributes"]["aelio.tool.values"] for t in sb.c.tools()) == ['{"city":"Chennai"}', '{"city":"Pune"}']
