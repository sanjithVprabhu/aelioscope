#!/usr/bin/env python3
"""Python SDK benchmark (AC-PER-01 / AC-PER-02), methodology from Docs/agent/09-privacy-and-operations.md.

    python scripts/benchmark.py [--quick] [--duration 60] [--rate 200] [--output artifacts/bench/python.json]

1. admission: caller cost of the instrumented httpx transport vs the same client uninstrumented, with worker
   submission replaced by a bounded sink (deque) that releases admission slots/bytes. Interleaved trials.
2. worker: replay immutable captured jobs through normalize/redact/hash/case/record/validate on a fresh recorder,
   cold (empty memo) and warm (previous turns already seen) 50-message histories reported separately.
3. integrated: live worker + loopback collector subprocess at --rate attempts/s for --duration seconds after warmup;
   host latency, queue occupancy, RSS, exact record/drop/export-failure counts reconciled with the collector.
The provider is an in-memory httpx.MockTransport so provider latency is excluded from every measurement.
"""

from __future__ import annotations

import argparse
import collections
import gc
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx

import aelio
from aelio import runtime as R
from aelio.cases import CaseTracker
from aelio.config import build_config
from aelio.providers import Normalizer
from aelio.recorder import Recorder
from aelio.redact import make_redactor
from aelio.schema import validate_span

ROOT = Path(__file__).resolve().parents[1]
URL = "https://api.openai.com/v1/chat/completions"
HEADERS = {"authorization": "Bearer sandbox-provider-key", "content-type": "application/json"}
WORDS = "weather sandbox synthetic deterministic payload chennai pune forecast humidity breeze".split()


def messages(n: int, tag: str = "") -> list[dict[str, str]]:
    out = [{"role": "system", "content": "You are a sandbox weather agent. " + " ".join(WORDS) * 4}]
    for i in range(1, n):
        role = "user" if i % 2 else "assistant"
        text = f"turn {i} {tag} " + " ".join(WORDS[(i + j) % len(WORDS)] for j in range(70))
        out.append({"role": role, "content": text})
    return out


def body(n: int, tag: str = "") -> bytes:
    return json.dumps({"model": "gpt-bench", "messages": messages(n, tag)}, separators=(",", ":")).encode()


RESPONSE = json.dumps({
    "id": "chatcmpl-bench", "object": "chat.completion", "created": 1_790_000_000, "model": "gpt-bench-resolved",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Chennai: 31 C, sunny. Pune: 26 C, cloudy."}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5000, "completion_tokens": 20, "total_tokens": 5020},
}).encode()


def transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda req: httpx.Response(200, headers={"content-type": "application/json"}, content=RESPONSE))


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def summarize_ms(ns: list[int]) -> dict[str, float]:
    ms = [x / 1e6 for x in ns]
    return {"n": len(ms), "median_ms": round(statistics.median(ms), 4), "p95_ms": round(pct(ms, 95), 4), "p99_ms": round(pct(ms, 99), 4), "mean_ms": round(statistics.fmean(ms), 4)}


def rss_kib() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return 0


def init_sink(endpoint: str = "http://127.0.0.1:9", **kw: Any) -> tuple[R.Runtime, collections.deque]:
    rt = aelio.init(api_key="sandbox-aelio-key", endpoint=endpoint, service_name="bench", **kw)
    sink: collections.deque = collections.deque(maxlen=64)

    def submit(cap: Any) -> None:
        rt._active.discard(cap)
        rt.stats.add("captured", 1)
        sink.append(cap.job)
        rt._release(cap.job.nbytes)

    rt.submit_capture = submit  # type: ignore[method-assign]
    return rt, sink


def bench_admission(warmup: int, ops: int, trials: int) -> dict[str, Any]:
    payload = body(42)
    client = httpx.Client(transport=transport())

    def run(n: int) -> list[int]:
        out = []
        for _ in range(n):
            t0 = time.perf_counter_ns()
            r = client.post(URL, content=payload, headers=HEADERS)
            r.read()
            out.append(time.perf_counter_ns() - t0)
        return out

    rt, sink = init_sink()
    rt.patcher.uninstall()
    run(warmup)
    rt.patcher.install()
    run(warmup)
    base_all: list[int] = []
    on_all: list[int] = []
    per_trial = []
    for _ in range(trials):
        rt.patcher.uninstall()
        gc.collect()
        b = run(ops // trials)
        rt.patcher.install()
        gc.collect()
        e = run(ops // trials)
        base_all += b
        on_all += e
        per_trial.append({"median_delta_ms": round((statistics.median(e) - statistics.median(b)) / 1e6, 4), "p95_delta_ms": round((pct(e, 95) - pct(b, 95)) / 1e6, 4)})
    captured = rt.stats.snapshot()["captured"]
    aelio.shutdown(2.0)
    client.close()
    base, on = summarize_ms(base_all), summarize_ms(on_all)
    deltas = [t["p95_delta_ms"] for t in per_trial]
    return {
        "request_bytes": len(payload), "response_bytes": len(RESPONSE), "messages": 42, "warmup": warmup, "ops_per_arm": len(on_all), "trials": trials,
        "baseline": base, "enabled": on,
        "added_median_ms": round(on["median_ms"] - base["median_ms"], 4), "added_p95_ms": round(on["p95_ms"] - base["p95_ms"], 4),
        "added_p95_trial_spread_ms": [min(deltas), max(deltas)], "per_trial": per_trial,
        "captured_in_sink": captured, "target": "p95 additional caller cost < 0.2 ms",
    }


def collect_jobs(turns: int) -> list[Any]:
    """Capture a growing conversation (turn k sends 2k messages) through the real wire path into the sink."""
    rt, sink = init_sink()
    sink_all: list[Any] = []
    orig = rt.submit_capture

    def keep(cap: Any) -> None:
        orig(cap)
        sink_all.append(cap.job)

    rt.submit_capture = keep  # type: ignore[method-assign]
    with httpx.Client(transport=transport()) as client:
        for k in range(1, turns + 1):
            client.post(URL, content=body(2 * k), headers=HEADERS).read()
    aelio.shutdown(2.0)
    return sink_all


def fresh_recorder(rt_cfg: Any, stats: Any) -> tuple[Recorder, Any]:
    redactor = make_redactor("default", "default-v1")
    tracker = CaseTracker(clock=time.monotonic, retry_ttl_s=rt_cfg.retry_ttl_s, tool_ttl_s=rt_cfg.pending_tool_ttl_s)
    return Recorder(tracker=tracker, norm=Normalizer(redactor), service_name="bench", environment=None, stats=stats), redactor


def bench_worker(samples: int) -> dict[str, Any]:
    jobs = collect_jobs(25)
    last = jobs[-1]
    cfg = build_config(api_key="sandbox-aelio-key", endpoint="http://127.0.0.1:9", service_name="bench")
    stats = R.Stats()

    def record(rec: Recorder, job: Any) -> int:
        t0 = time.perf_counter_ns()
        env = rec.record(job)
        for s in env.spans:
            validate_span(s)
        return time.perf_counter_ns() - t0

    cold, warm = [], []
    for _ in range(samples):
        rec, _ = fresh_recorder(cfg, stats)
        cold.append(record(rec, last))
        rec, _ = fresh_recorder(cfg, stats)
        for j in jobs[:-1]:
            rec.record(j)
        warm.append(record(rec, last))
    return {
        "history_messages": 50, "request_bytes": len(last.request_body or b""), "samples": samples,
        "cold_50_message": summarize_ms(cold), "warm_50_message": summarize_ms(warm),
        "target": "median worker processing < 0.5 ms per 50-message warm-history call",
    }


# Sum of the byte caps in Docs/agent/09 (raw 64, envelopes 32, memo 32, acked 16, pending content 16,
# chain+response 16, pending tools 16, failed 8) plus the 8 MiB redaction memo.
RETAINED_CAPS_KIB = 208 << 10
IDLE_CALLS = 10


def rss_budget(no_sdk: int, sdk_idle: int, peak: int) -> dict[str, Any]:
    return {
        "rss_kib_no_sdk": no_sdk, "rss_kib_sdk_idle": sdk_idle, "runtime_overhead_allowance_kib": sdk_idle - no_sdk,
        "rss_increase_under_load_kib": peak - sdk_idle, "retained_caps_kib": RETAINED_CAPS_KIB,
        "rss_within_caps": peak - sdk_idle <= RETAINED_CAPS_KIB,
    }


def bench_integrated(rate: int, duration: float, warmup_s: float) -> dict[str, Any]:
    proc = subprocess.Popen([sys.executable, "-m", "aelio_sandbox.collector", "--host", "127.0.0.1", "--port", "0"], stdout=subprocess.PIPE, text=True)
    try:
        info = json.loads(proc.stdout.readline())
        gc.collect()
        rss_no_sdk = rss_kib()
        rt = aelio.init(api_key="sandbox-aelio-key", endpoint=info["url"], service_name="bench-integrated")
        client = httpx.Client(transport=transport())
        for i in range(IDLE_CALLS):
            client.post(URL, content=body(10, tag=f"idle{i}"), headers=HEADERS).read()
        aelio.flush(10.0)
        time.sleep(0.5)
        gc.collect()
        rss_sdk_idle = rss_kib()
        lat: list[int] = []
        samples: list[dict[str, Any]] = []
        stop = threading.Event()

        def sampler() -> None:
            while not stop.is_set():
                s = rt.stats.snapshot()
                samples.append({"t": round(time.monotonic() - t_start, 2), "rss_kib": rss_kib(), "pending_jobs": s["pending_jobs"], "queue_bytes": s["queue_bytes"], "pending_exports": s["pending_exports"]})
                stop.wait(1.0)

        total = int(rate * (duration + warmup_s))
        interval = 1.0 / rate
        rss0 = rss_kib()
        t_start = time.monotonic()
        th = threading.Thread(target=sampler, daemon=True)
        th.start()
        for i in range(total):
            target = t_start + i * interval
            now = time.monotonic()
            if target > now:
                time.sleep(target - now)
            t0 = time.perf_counter_ns()
            client.post(URL, content=body(10, tag=str(i)), headers=HEADERS).read()
            if time.monotonic() - t_start >= warmup_s:
                lat.append(time.perf_counter_ns() - t0)
        elapsed = time.monotonic() - t_start
        flushed = aelio.flush(30.0)
        stop.set()
        th.join()
        snap = rt.stats.snapshot()
        deadline = time.monotonic() + 10
        while True:
            with httpx.Client() as c:
                summary = c.get(f"{info['url']}/debug/summary").json()
            if summary["unique_llm_spans"] >= total + IDLE_CALLS or time.monotonic() > deadline:
                break
            time.sleep(0.2)
        aelio.shutdown(5.0)
        client.close()
        steady = [s for s in samples if s["t"] >= warmup_s]
        return {
            "rate_per_s": rate, "duration_s": duration, "warmup_s": warmup_s, "sent": total, "achieved_rate_per_s": round(total / elapsed, 1),
            "host_latency": summarize_ms(lat), "flush": flushed.to_dict(),
            "captured": snap["captured"], "dropped": snap["dropped"], "dropped_by_reason": snap.get("dropped_by_reason"), "export_failures": snap["export_failures"],
            "internal_errors": snap["internal_errors"], "collector_unique_llm_spans": summary["unique_llm_spans"] - IDLE_CALLS, "idle_calls_excluded": IDLE_CALLS, "collector_validation_errors": len(summary["validation_errors"]),
            "rss_kib_start": rss0, "rss_kib_max": max(s["rss_kib"] for s in samples), "rss_kib_end": samples[-1]["rss_kib"] if samples else None,
            **rss_budget(rss_no_sdk, rss_sdk_idle, max(s["rss_kib"] for s in samples)),
            "rss_timeline_kib": [[round(s["t"]), s["rss_kib"]] for k, s in enumerate(samples) if k % 5 == 4],
            "max_pending_jobs": max(s["pending_jobs"] for s in samples), "max_queue_bytes": max(s["queue_bytes"] for s in samples),
            "pending_jobs_last_10s": [s["pending_jobs"] for s in steady[-10:]],
            "ok": snap["dropped"] == 0 and snap["export_failures"] == 0 and summary["unique_llm_spans"] == total + IDLE_CALLS and flushed.completed,
        }
    finally:
        proc.terminate()
        proc.wait(5)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--quick", action="store_true", help="small sample counts for a smoke run (not a qualification result)")
    ap.add_argument("--rate", type=int, default=200)
    ap.add_argument("--duration", type=float, default=60.0)
    ap.add_argument("--skip-integrated", action="store_true")
    ap.add_argument("--only-integrated", action="store_true", help="fresh-process integrated run (clean RSS baseline)")
    ap.add_argument("--output", type=Path, default=ROOT / "artifacts/bench/python.json")
    a = ap.parse_args()
    warmup, ops, trials, samples = (200, 2000, 4, 50) if a.quick else (1000, 10000, 10, 500)
    report: dict[str, Any] = {
        "sdk": "aelio-python", "sdk_version": aelio.__version__, "python": sys.version.split()[0], "httpx": httpx.__version__,
        "platform": platform.platform(), "cpu": platform.processor() or platform.machine(), "cpu_count": os.cpu_count(),
        "gc": gc.isenabled(), "quick": a.quick, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "note": "shared development machine, not a dedicated qualification runner",
    }
    if not a.only_integrated:
        report["admission"] = bench_admission(warmup, ops, trials)
        print(f"admission: added median {report['admission']['added_median_ms']} ms, added p95 {report['admission']['added_p95_ms']} ms", flush=True)
        report["worker"] = bench_worker(samples)
        print(f"worker: warm 50-msg median {report['worker']['warm_50_message']['median_ms']} ms, cold {report['worker']['cold_50_message']['median_ms']} ms", flush=True)
    if not a.skip_integrated:
        report["integrated"] = bench_integrated(a.rate, a.duration, 5.0 if not a.quick else 1.0)
        i = report["integrated"]
        print(f"integrated: sent={i['sent']} collector_llm={i['collector_unique_llm_spans']} dropped={i['dropped']} export_failures={i['export_failures']} p95={i['host_latency']['p95_ms']} ms rss_max={i['rss_kib_max']} KiB ok={i['ok']}", flush=True)
    a.output.parent.mkdir(parents=True, exist_ok=True)
    a.output.write_text(json.dumps(report, indent=1, sort_keys=True))
    print(f"report -> {a.output}")
    return 0 if report.get("integrated", {"ok": True})["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
