"""Scenario runner + strict verifier: positive runs and the negative mutations required by the runbook."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from aelio_sandbox import run, verify


@pytest.fixture(scope="module")
def weather(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("weather")
    assert run.main(["--languages", "python", "--apis", "chat,anthropic", "--scenario", "weather-two-cities", "--output", str(out)]) == 0
    return out


def _copy(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    return dst


def _rows(p: Path) -> list[dict]:
    return verify.read_jsonl(p)


def _write(p: Path, rows: list[dict]) -> None:
    p.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


def test_strict_verify_passes_and_exit_codes(weather, capsys):
    assert verify.main([str(weather), "--strict"]) == 0
    assert "2/2 runs passed (strict)" in capsys.readouterr().out
    assert verify.main([str(weather / "nope")]) == 2


def _strict_fails(d: Path, needle: str) -> None:
    r = verify.verify_run(d, strict=True)
    assert not r["ok"], "mutation was not detected"
    assert any(needle in f for f in r["failures"]), r["failures"]


def test_mutation_deleted_content_record(weather, tmp_path):
    d = _copy(weather / "python/chat", tmp_path / "m")
    rows = _rows(d / "contents.jsonl")
    _write(d / "contents.jsonl", rows[1:])
    _strict_fails(d, "missing_content")


def test_mutation_altered_token_count(weather, tmp_path):
    d = _copy(weather / "python/chat", tmp_path / "m")
    rows = _rows(d / "spans.jsonl")
    llm = next(r for r in rows if r["attributes"]["aelio.span.kind"] == "llm")
    llm["attributes"]["aelio.usage.output_tokens"] += 1
    _write(d / "spans.jsonl", rows)
    _strict_fails(d, "usage_errors")


def test_mutation_changed_trace_id(weather, tmp_path):
    d = _copy(weather / "python/chat", tmp_path / "m")
    rows = _rows(d / "spans.jsonl")
    rows[-1]["trace_id"] = "f" * 32
    _write(d / "spans.jsonl", rows)
    _strict_fails(d, "link_errors")


@pytest.mark.parametrize("api", ["chat", "anthropic"])
def test_mutation_swapped_tool_results(weather, tmp_path, api):
    d = _copy(weather / "python" / api, tmp_path / "m")
    rows = _rows(d / "spans.jsonl")
    tools = [r for r in rows if r["attributes"]["aelio.span.kind"] == "tool"]
    a, b = tools[0]["attributes"], tools[1]["attributes"]
    a["aelio.tool.result.message"], b["aelio.tool.result.message"] = b["aelio.tool.result.message"], a["aelio.tool.result.message"]
    _write(d / "spans.jsonl", rows)
    if api == "anthropic":
        # Anthropic carries both results in one user message: a swap is semantically invisible.
        assert verify.verify_run(d, strict=True)["ok"]
    else:
        _strict_fails(d, "tool_result part")


def test_mutation_tampered_body_and_runner_claims(weather, tmp_path):
    d = _copy(weather / "python/chat", tmp_path / "m")
    rows = _rows(d / "contents.jsonl")
    rows[0]["body"] = rows[0]["body"].replace("Chennai", "Chennay")
    _write(d / "contents.jsonl", rows)
    _strict_fails(d, "hash_errors")

    d2 = _copy(weather / "python/chat", tmp_path / "m2")
    s = json.loads((d2 / "summary.json").read_text())
    s["computed"]["unique_llm_spans"] = 99
    (d2 / "summary.json").write_text(json.dumps(s))
    _strict_fails(d2, "runner summary claims")

    d3 = _copy(weather / "python/chat", tmp_path / "m3")
    (d3 / "provider-requests.jsonl").write_text((d3 / "provider-requests.jsonl").read_text() + json.dumps({"n": 9, "auth_ok": True, "authorization": "Bearer sandbox-provider-key"}) + "\n")
    _strict_fails(d3, "secret marker")


def test_runner_setup_failures_exit_2(tmp_path, capsys):
    assert run.main(["--scenario", "no-such-scenario", "--output", str(tmp_path)]) == 2
    with pytest.raises(SystemExit) as e:
        run.main(["--languages", "ruby", "--output", str(tmp_path)])
    assert e.value.code == 2


def test_expected_counts_hashes_only():
    exp = run.expected("chat", "weather-two-cities", 0, capture=False)["counts"]
    assert exp["unique_message_records"] == 0 and exp["intentionally_suppressed"] == 7


@pytest.mark.parametrize("mutation", ["forbidden", "parent", "bad_enum", "resource", "content_bytes"])
def test_verifier_revalidates_schema_independently_of_saved_summary(weather, tmp_path, mutation):
    d = _copy(weather / "python/chat", tmp_path / mutation)
    path = d / ("contents.jsonl" if mutation == "content_bytes" else "spans.jsonl")
    rows = _rows(path)
    if mutation == "forbidden":
        rows[0]["attributes"]["aelio.cost.usd"] = 123
    elif mutation == "parent":
        rows[0]["parent_span_id"] = "a" * 16
    elif mutation == "bad_enum":
        rows[0]["attributes"]["aelio.case.source"] = "invented"
    elif mutation == "resource":
        rows[0]["resource"]["aelio.schema_version"] = "wrong"
    else:
        rows[0]["bytes"] += 1
    _write(path, rows)
    _strict_fails(d, "schema validation")


def test_empty_provider_attempt_file_is_not_accepted(weather, tmp_path):
    d = _copy(weather / "python/chat", tmp_path / "empty-provider")
    (d / "provider-requests.jsonl").write_text("")
    _strict_fails(d, "provider attempts")


def test_duplicate_span_with_changed_end_time_conflicts(weather, tmp_path):
    d = _copy(weather / "python/chat", tmp_path / "duplicate")
    rows = _rows(d / "spans.jsonl")
    duplicate = json.loads(json.dumps(rows[0]))
    duplicate["end_ns"] = str(int(duplicate["end_ns"]) + 1)
    rows.append(duplicate)
    _write(d / "spans.jsonl", rows)
    _strict_fails(d, "span_conflicts")


def test_parity_checks_bytes_for_equal_hashes(weather, tmp_path):
    import importlib.util
    source = Path(__file__).resolve().parents[2] / "scripts/compare_parity.py"
    spec = importlib.util.spec_from_file_location("compare_parity", source)
    parity = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parity)
    root = tmp_path / "parity"
    _copy(weather / "python/chat", root / "python/chat")
    d = _copy(weather / "python/chat", root / "node/chat")
    rows = _rows(d / "contents.jsonl")
    rows[0]["body"] += " "
    _write(d / "contents.jsonl", rows)
    report = parity.compare(root)
    assert not report["ok"]
    assert any("canonical bodies differ" in diff for diff in report["apis"]["chat"]["diffs"])
