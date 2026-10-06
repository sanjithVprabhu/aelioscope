"""Build the acceptance ledger for every AC ID in Docs/agent/06-acceptance-and-tests.md.

Evidence is read from artifacts produced by the test suites, the sandbox runner (re-verified here
in strict mode), the parity comparer, the benchmarks and the wheel smoke. Nothing is inferred
from the absence of a failure: an AC ID without evidence is reported as not_run.

    python scripts/acceptance_ledger.py [--artifacts artifacts] [--output artifacts/acceptance/ledger.json]
                                        [--markdown Docs/agent/acceptance-ledger.md]

Exit status: 0 only when every AC ID passes with no unknown IDs; 1 for failed,
partial or missing evidence. Use --report-only for an informational report.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sandbox"))
from aelio_sandbox.verify import find_runs, verify_run  # noqa: E402

SPEC = ROOT / "Docs/agent/06-acceptance-and-tests.md"

# Runner artifact sets (scripts/run_matrix.sh) and the AC IDs whose end-to-end behaviour they exercise.
RUNNER_SETS: dict[str, tuple[str, ...]] = {
    "weather": ("AC-CAP-02", "AC-TOL-01", "AC-EXP-01"),
    "weather-stream": ("AC-CAP-02", "AC-STR-01", "AC-STR-05"),
    "stream": ("AC-STR-01",),
    "stream-tools": ("AC-STR-01", "AC-STR-05"),
    "stream-no-usage": ("AC-STR-02",),
    "finish-then-usage": ("AC-STR-01",),
    "gzip": ("AC-CAP-05",),
    "echo": ("AC-CAP-01",),
    "http-400": ("AC-ERR-01",),
    "retry": ("AC-ERR-02", "AC-CAS-05"),
    "retry-all": ("AC-ERR-02", "AC-CAS-05"),
    "recovery": ("AC-EXP-02",),
    "recovery-traces": ("AC-EXP-02",),
    "recovery-429": ("AC-EXP-02",),
    "outage": ("AC-EXP-04",),
    "hashes-only": ("AC-PRI-03",),
    "hashes-only-all": ("AC-PRI-03",),
    "pii": ("AC-PRI-01",),
    "unanswered-tool": ("AC-TOL-03",),
    "python-async": ("AC-CAP-02",),
}
NODE_ONLY = "AC-NOD-"
PYTHON_ONLY = "AC-PYT-"
NON_SDK = {"AC-PAR-01", "AC-CAS-08", "AC-PER-01", "AC-PER-02"}


def spec_ids() -> dict[str, str]:
    out = {}
    for line in SPEC.read_text("utf-8").splitlines():
        m = re.match(r"\| (AC-[A-Z]{3}-\d\d) \| (.*?) \| (.*?) \|$", line)
        if m:
            out[m.group(1)] = m.group(3)
    return out


def load(path: Path) -> Any:
    return json.loads(path.read_text("utf-8")) if path.is_file() else None


def suite_evidence(ev: dict[str, list[dict[str, Any]]], name: str, data: dict[str, Any] | None) -> None:
    for ac, r in (data or {}).items():
        passed, failed = len(r.get("passed", [])), len(r.get("failed", []))
        skipped = len(r.get("skipped", []))
        ev.setdefault(ac, []).append({"source": name, "ok": failed == 0 and (passed > 0 or skipped > 0), "skipped": skipped,
                                      "detail": f"{passed} passed, {failed} failed, {skipped} skipped"})


def runner_evidence(ev: dict[str, list[dict[str, Any]]], art: Path) -> None:
    for name, acs in RUNNER_SETS.items():
        d = art / name
        runs = find_runs(d) if d.is_dir() else []
        if not runs:
            continue
        results = [verify_run(r, strict=True) for r in runs]
        ok = all(r["ok"] for r in results)
        detail = f"runner set '{name}': {sum(r['ok'] for r in results)}/{len(results)} runs pass strict verify"
        for ac in acs:
            ev.setdefault(ac, []).append({"source": "runner", "ok": ok, "detail": detail})
    parity = [(p.parent.name, load(p)) for p in sorted(art.glob("*/parity.json"))]
    if parity:
        bad = [n for n, p in parity if not p.get("ok")]
        ev.setdefault("AC-PAR-01", []).append({"source": "parity", "ok": not bad, "detail": f"{len(parity) - len(bad)}/{len(parity)} two-language artifact sets equal" + (f"; failing: {bad}" if bad else "")})
    for h in sorted(art.glob("handoff/**/handoff.json")):
        r = load(h)
        e = r.get("evidence", {})
        ev.setdefault("AC-CAS-08", []).append({"source": "runner", "ok": bool(r.get("ok")), "detail": f"node chain.parent == python chain.self: {e.get('node_chain_parent') == e.get('python_chain_self')}; shared prefix hashes: {e.get('shared_prefix_hashes')}"})


def bench_evidence(ev: dict[str, list[dict[str, Any]]], art: Path) -> None:
    b = art / "bench"
    for lang in ("python", "node"):
        full = load(b / f"{lang}.json")
        if full and "admission" in full and not full.get("quick"):
            p95 = full["admission"]["added_p95_ms"]
            warm = full["worker"]["warm_50_message"]["median_ms"]
            met = p95 < 0.2 and warm < 0.5
            ev.setdefault("AC-PER-01", []).append({
                "source": f"bench-{lang}", "ok": met, "qualified": False,
                "detail": f"added caller p95 {p95} ms (<0.2), warm worker median {warm} ms (<0.5), cold median {full['worker']['cold_50_message']['median_ms']} ms; {full.get('note', '')}",
            })
        integ = load(b / f"{lang}-integrated.json") or full
        i = (integ or {}).get("integrated")
        if not i:
            continue
        bounded = i.get("rss_within_caps")
        tail = i.get("pending_jobs_last_10s")
        queues = bool(tail) and max(tail) <= 4
        event_loop = lang != "node" or (isinstance(i.get("added_event_loop_p95_ms"), (int, float)) and i["added_event_loop_p95_ms"] <= 5)
        ok = bool(i["ok"]) and i["sent"] >= 12000 and bounded is True and queues and event_loop
        extra = f"; Node event-loop p95 {i['added_event_loop_p95_ms']:+.3f} ms vs no-SDK baseline" if "added_event_loop_p95_ms" in i else ""
        rss = (f"; RSS +{i['rss_increase_under_load_kib'] // 1024} MiB over SDK-idle baseline vs {i['retained_caps_kib'] // 1024} MiB caps (runtime allowance {i['runtime_overhead_allowance_kib'] // 1024} MiB)"
               if bounded is not None else "; RSS budget not recorded")
        ev.setdefault("AC-PER-02", []).append({
            "source": f"bench-{lang}", "ok": ok, "qualified": False,
            "detail": f"sent {i['sent']}, collector {i['collector_unique_llm_spans']}, dropped {i['dropped']}, export failures {i['export_failures']}, host p95 {i['host_latency']['p95_ms']} ms{extra}{rss}",
        })


def wheel_evidence(ev: dict[str, list[dict[str, Any]]], art: Path) -> None:
    w = load(art / "python/wheel-smoke.json")
    if w:
        ev.setdefault("AC-PYT-01", []).append({"source": "wheel-smoke", "ok": bool(w.get("ok")), "detail": f"installed {w.get('version')} from site-packages; sync/async/requests LLM spans {w.get('llm_spans')}"})


def classify(ac: str, items: list[dict[str, Any]]) -> tuple[str, str]:
    if not items:
        return "not_run", "no evidence artifact"
    if any(not i["ok"] for i in items):
        return "fail", "at least one evidence source failed"
    if any(i.get("skipped", 0) for i in items):
        return "partial", "one or more acceptance tests were skipped"
    sources = {i["source"] for i in items}
    if ac in ("AC-PER-01", "AC-PER-02"):
        if not {"bench-python", "bench-node"} <= sources:
            return "partial", "benchmark missing for one language"
        return "partial", "targets met on a shared development machine; 09 requires a nominated dedicated runner"
    if ac.startswith(NODE_ONLY):
        return ("pass", "") if "node-test" in sources else ("partial", "node evidence missing")
    if ac.startswith(PYTHON_ONLY):
        return ("pass", "") if "python-pytest" in sources else ("partial", "python evidence missing")
    if ac in NON_SDK:
        return "pass", ""
    missing = {"python-pytest", "node-test"} - sources
    if missing:
        return "partial", f"missing {sorted(missing)}"
    return "pass", ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--artifacts", type=Path, default=ROOT / "artifacts")
    ap.add_argument("--output", type=Path, default=None)
    ap.add_argument("--markdown", type=Path, default=None)
    ap.add_argument("--report-only", action="store_true", help="write the ledger without using it as a release gate")
    a = ap.parse_args(argv)
    art = a.artifacts
    ids = spec_ids()
    ev: dict[str, list[dict[str, Any]]] = {}
    suite_evidence(ev, "python-pytest", load(art / "acceptance/python-pytest.json"))
    suite_evidence(ev, "node-test", load(art / "acceptance/node-test.json"))
    runner_evidence(ev, art)
    bench_evidence(ev, art)
    wheel_evidence(ev, art)
    unknown = sorted(set(ev) - set(ids))
    rows = []
    for ac, criteria in ids.items():
        status, note = classify(ac, ev.get(ac, []))
        rows.append({"id": ac, "status": status, "note": note, "criteria": criteria, "evidence": ev.get(ac, [])})
    counts = {s: sum(r["status"] == s for r in rows) for s in ("pass", "partial", "fail", "not_run")}
    report = {"total": len(rows), "counts": counts, "unknown_ids_in_evidence": unknown, "rows": rows}
    out = a.output or art / "acceptance/ledger.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1) + "\n", "utf-8")
    if a.markdown:
        lines = [
            "# Acceptance ledger",
            "",
            "Generated by `python scripts/acceptance_ledger.py --markdown Docs/agent/acceptance-ledger.md` from the artifacts listed in `STATUS.md`. Do not edit by hand.",
            "",
            f"Total {len(rows)}: " + ", ".join(f"{k} {v}" for k, v in counts.items()) + ".",
            "",
            "| AC | Status | Evidence | Note |",
            "|---|---|---|---|",
        ]
        for r in rows:
            evs = "<br>".join(f"{e['source']}: {e['detail']}" for e in r["evidence"]) or "none"
            lines.append(f"| {r['id']} | {r['status']} | {evs.replace('|', '/')} | {r['note']} |")
        a.markdown.write_text("\n".join(lines) + "\n", "utf-8")
    print(f"ledger: {len(rows)} AC IDs: " + ", ".join(f"{k}={v}" for k, v in counts.items()) + f" -> {out}")
    if unknown:
        print(f"warning: evidence for IDs not in the spec: {unknown}")
    for r in rows:
        if r["status"] != "pass":
            print(f"  {r['id']}: {r['status']} ({r['note']})")
    incomplete = unknown or any(counts[s] for s in ("fail", "partial", "not_run"))
    return 0 if a.report_only or not incomplete else 1


if __name__ == "__main__":
    sys.exit(main())
