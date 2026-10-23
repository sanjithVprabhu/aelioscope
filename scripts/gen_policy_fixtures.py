#!/usr/bin/env python3
"""Generate contracts/fixtures/policy/*.json from the Python reference implementation (aelio.policy).

    python scripts/gen_policy_fixtures.py

The Node SDK must reproduce every expected value; tests in both packages load these files.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages/python/src"))

from aelio.policy import Execution, PolicyError, evaluate, load_policy, load_policy_text, parse_yaml  # noqa: E402

YAML_OK = {
    "block_mapping_and_sequence": "version: 1\nrules:\n  - id: R-01\n    type: precedence\n    require: verify_eligibility\n    before: issue_refund\n",
    "sequence_at_parent_indent": "rules:\n- id: C-02\n  max: 2\n- id: C-03\n",
    "scalars": "a: 1\nb: -2\nc: 0.5\nd: true\ne: false\nf: null\ng: ~\nh: plain text here\ni: \"quoted: # not a comment\"\nj: 'it''s'\nk: 120s\nl: \"\"\n",
    "comments_and_blank_lines": "# policy\n\nversion: 1 # inline\n\nrules: []   # none yet\n",
    "flow_lists": "tools: [search_kb, \"close_ticket\", 'send_reply']\nempty: []\nnums: [1, 2.5]\n",
    "nested_mappings": "rule:\n  meta:\n    owner: ops\n    tags: [a, b]\n  mode: warn\n",
    "dash_then_block": "items:\n  -\n    a: 1\n  - 2\n",
    "document_marker": "---\nversion: 1\n",
    "url_value": "link: https://example.com/a:b\n",
}
YAML_ERR = {
    "tab_indent": "a:\n\tb: 1\n",
    "bad_indent": "a: 1\n   b: 2\n",
    "duplicate_key": "a: 1\na: 2\n",
    "flow_mapping": "a: {b: 1}\n",
    "block_scalar": "a: |\n  text\n",
    "anchor": "a: &x 1\n",
    "unterminated_quote": "a: \"oops\n",
    "nested_flow": "a: [[1]]\n",
    "two_documents": "a: 1\n---\nb: 2\n",
    "empty": "# nothing\n",
    "not_key_value": "just a line\n",
}

FULL = """version: 1
rules:
  - id: R-01
    type: precedence
    require: verify_eligibility
    before: issue_refund
    mode: block
    message: Verify eligibility before refunding.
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
  - id: R-05
    type: value
    tool: issue_refund
    field: amount
    op: "<="
    value_field: order_total
  - id: R-04
    type: freshness
    tool: send_reply
    source: check_shipping
    max_age: 120s
    mode: warn
  - id: C-01
    type: cost
    metric: tokens
    max: 40000
  - id: C-02
    type: repeat_cap
    tool: search_kb
    max: 2
    mode: warn
  - id: C-03
    type: cost
    metric: spend
    max: 0.5
    mode: block
"""

POLICY_ERR = {
    "wrong_version": "version: 2\nrules: []\n",
    "unknown_type": "version: 1\nrules:\n  - id: X\n    type: magic\n",
    "missing_field": "version: 1\nrules:\n  - id: X\n    type: precedence\n    require: a\n",
    "unknown_field": "version: 1\nrules:\n  - id: X\n    type: repeat_cap\n    tool: a\n    max: 2\n    limit: 3\n",
    "bad_mode": "version: 1\nrules:\n  - id: X\n    type: repeat_cap\n    tool: a\n    max: 2\n    mode: enforce\n",
    "duration_without_unit": "version: 1\nrules:\n  - id: X\n    type: freshness\n    tool: a\n    source: b\n    max_age: 120\n",
    "both_value_and_field": "version: 1\nrules:\n  - id: X\n    type: value\n    tool: a\n    field: f\n    op: \"<\"\n    value: 1\n    value_field: g\n",
    "bad_op": "version: 1\nrules:\n  - id: X\n    type: value\n    tool: a\n    field: f\n    op: \"=~\"\n    value: 1\n",
    "duplicate_id": "version: 1\nrules:\n  - id: X\n    type: repeat_cap\n    tool: a\n    max: 2\n  - id: X\n    type: repeat_cap\n    tool: b\n    max: 2\n",
    "repeat_cap_zero": "version: 1\nrules:\n  - id: X\n    type: repeat_cap\n    tool: a\n    max: 0\n",
    "bad_metric": "version: 1\nrules:\n  - id: X\n    type: cost\n    metric: dollars\n    max: 1\n",
}


def ex(*items):
    return [{"tool": t, "end_ms": e} for t, e in items]


GATE = [
    ("precedence_violated_blocks", "issue_refund", {"amount": 10}, ex(("lookup_order", 1000)), 5000, 0),
    ("precedence_satisfied", "issue_refund", {"amount": 10}, ex(("verify_eligibility", 1000)), 5000, 0),
    ("prohibition_warns", "issue_refund", {"amount": 10}, ex(("verify_eligibility", 1000), ("close_ticket", 2000)), 5000, 0),
    ("value_over_limit_blocks", "issue_refund", {"amount": 900}, ex(("verify_eligibility", 1000)), 5000, 0),
    ("value_field_compare_observe", "issue_refund", {"amount": 90, "order_total": 50}, ex(("verify_eligibility", 1000)), 5000, 0),
    ("value_missing_field_not_evaluated", "issue_refund", {}, ex(("verify_eligibility", 1000)), 5000, 0),
    ("value_wrong_type_not_evaluated", "issue_refund", {"amount": "lots"}, ex(("verify_eligibility", 1000)), 5000, 0),
    ("freshness_stale_warns", "send_reply", {}, ex(("check_shipping", 1000)), 200_000, 0),
    ("freshness_fresh", "send_reply", {}, ex(("check_shipping", 1000)), 100_000, 0),
    ("freshness_source_running", "send_reply", {}, ex(("check_shipping", None)), 900_000, 0),
    ("repeat_cap_third_in_a_row", "search_kb", {}, ex(("search_kb", 1), ("search_kb", 2)), 10, 0),
    ("repeat_cap_broken_run", "search_kb", {}, ex(("search_kb", 1), ("lookup_order", 2), ("search_kb", 3)), 10, 0),
    ("cost_tokens_over_observe", "lookup_order", {}, ex(), 10, 40_001),
    ("several_rules_strongest_wins", "issue_refund", {"amount": 900}, ex(("close_ticket", 1)), 10, 50_000),
    ("no_case_unscoped", "issue_refund", {"amount": 900}, None, 10, 0),
    ("no_case_no_case_rules", "lookup_order", {}, None, 10, 0),
    ("tool_without_rules", "lookup_order", {}, ex(), 10, 0),
]


def main() -> int:
    out = ROOT / "contracts/fixtures/policy"
    out.mkdir(parents=True, exist_ok=True)
    yaml_ok = [{"name": k, "yaml": v, "value": parse_yaml(v)} for k, v in YAML_OK.items()]
    yaml_err = []
    for k, v in YAML_ERR.items():
        try:
            parse_yaml(v)
        except PolicyError as e:
            yaml_err.append({"name": k, "yaml": v, "error": str(e)})
        else:
            raise SystemExit(f"{k} parsed")
    pol_err = []
    for k, v in POLICY_ERR.items():
        try:
            load_policy_text(v)
        except PolicyError as e:
            pol_err.append({"name": k, "yaml": v, "error": str(e)})
        else:
            raise SystemExit(f"{k} loaded")
    policy = load_policy_text(FULL)
    cases = []
    for name, tool, values, history, now, tokens in GATE:
        hist = None if history is None else [Execution(h["tool"], h["end_ms"]) for h in history]
        d = evaluate(policy, tool=tool, values=values, history=hist, now_ms=now, tokens=tokens)
        cases.append({"name": name, "tool": tool, "values": values, "history": history, "now_ms": now, "tokens": tokens,
                      "expect": {"decision": d.decision, "rule_id": d.rule_id, "violations": d.violations, "unscoped": d.unscoped, "message": d.message}})
    files = {
        "yaml.json": {"note": "Strict YAML subset shared by both SDKs: parsed values and rejected inputs (error text must match).", "ok": yaml_ok, "errors": yaml_err},
        "rules.json": {"note": "constraints.yaml validation and gate decisions; both SDKs must match exactly.", "policy_yaml": FULL,
                       "policy_version": policy.version, "statements": {r.id: r.statement() for r in policy.rules}, "errors": pol_err, "gate": cases},
    }
    for name, doc in files.items():
        (out / name).write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(files)} policy fixture files; version {policy.version}")
    _ = load_policy  # re-exported for tests
    return 0


if __name__ == "__main__":
    sys.exit(main())
