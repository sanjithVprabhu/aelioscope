"""The evidence command must fail closed when qualification is incomplete."""
import importlib.util
import json
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "scripts/acceptance_ledger.py"
spec = importlib.util.spec_from_file_location("acceptance_ledger", SOURCE)
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)


def test_missing_evidence_does_not_exit_success(tmp_path):
    assert ledger.main(["--artifacts", str(tmp_path)]) == 1
    assert ledger.main(["--artifacts", str(tmp_path), "--report-only"]) == 0


def test_skipped_test_cannot_be_hidden_by_other_passing_tests():
    ev = {}
    for source in ("python-pytest", "node-test"):
        ledger.suite_evidence(ev, source, {"AC-CAP-01": {"passed": ["control"], "failed": [], "skipped": ["required-path"]}})
    assert ledger.classify("AC-CAP-01", ev["AC-CAP-01"])[0] == "partial"


def test_benchmark_requires_rss_queue_and_event_loop_evidence(tmp_path):
    bench = tmp_path / "bench"
    bench.mkdir()
    fixture = {"integrated": {"ok": True, "sent": 12000, "collector_unique_llm_spans": 12000,
                              "dropped": 0, "export_failures": 0, "host_latency": {"p95_ms": 1},
                              "max_pending_jobs": 9999, "pending_jobs_last_10s": [100],
                              "added_event_loop_p95_ms": 6}}
    (bench / "node-integrated.json").write_text(json.dumps(fixture))
    ev = {}
    ledger.bench_evidence(ev, tmp_path)
    assert ledger.classify("AC-PER-02", ev["AC-PER-02"])[0] == "fail"
