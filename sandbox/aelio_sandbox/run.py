"""Scenario runner: loopback collector + mock provider, one isolated agent process per language/API, artifacts.

    python -m aelio_sandbox.run --languages python,node --apis chat,responses,anthropic \
        --scenario weather-two-cities --output artifacts/weather

Exit 0: every scenario assertion passed; 1: assertion failure; 2: harness/configuration/setup failure.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import verify
from .collector import Collector
from .mock_provider import PII_TEXT, SCENARIOS, MockProvider

ROOT = Path(__file__).resolve().parents[2]
PY_AGENT = ROOT / "sandbox/agents/python_agent.py"
NODE_AGENT = ROOT / "sandbox/agents/dist/node-agent.mjs"
LANGUAGES = ("python", "node")
APIS = ("chat", "responses", "anthropic")
SERVICE = {"python": "sandbox-python", "node": "sandbox-node"}

FAULTS: dict[str, list[dict[str, Any]]] = {
    "logs-503-once": [{"route": "logs", "kind": "status", "status": 503, "remaining": 1, "retry_after": None}],
    "traces-503-once": [{"route": "traces", "kind": "status", "status": 503, "remaining": 1, "retry_after": None}],
    "logs-429-retry-after": [{"route": "logs", "kind": "status", "status": 429, "remaining": 1, "retry_after": 0.2}],
    "partial-success-once": [{"route": "logs", "kind": "partial_success", "status": 200, "remaining": 1, "retry_after": None}],
    "disconnect-after-accept-once": [{"route": "traces", "kind": "disconnect_after_accept", "status": 200, "remaining": 1, "retry_after": None}],
    "unavailable": [{"route": "*", "kind": "unavailable", "status": 503, "remaining": -1, "retry_after": None}],
    "auth": [{"route": "*", "kind": "auth", "status": 401, "remaining": -1, "retry_after": None}],
}
FINAL = "Chennai: 31 C, sunny. Pune: 26 C, cloudy."
TOOL_FLOW = {"weather-two-cities", "stream-tools", "stream-no-usage", "stream-finish-then-usage", "gzip", "pii", "slow"}
FLUSH_KEYS = {"timedOut": "timed_out", "pendingJobs": "pending_jobs", "pendingExports": "pending_exports", "failedExports": "failed_exports"}


class HarnessError(Exception):
    pass


def expected(api: str, scenario: str, retries: int, capture: bool) -> dict[str, Any]:
    """Expected answer and unique-record counts derived from the deterministic fixtures in 07."""
    if scenario in TOOL_FLOW:
        out: dict[str, Any] = {"answer": f"{FINAL} {PII_TEXT}" if scenario == "pii" else FINAL, "counts": {"unique_llm_spans": 2, "unique_tool_spans": 2, "unique_cases": 1, "unique_message_records": 5 if api == "anthropic" else 6, "unique_tool_def_records": 1}}
    elif scenario == "unanswered-tool":
        out = {"answer": "tool requested; agent stopped", "counts": {"unique_llm_spans": 1, "unique_tool_spans": 2, "unique_cases": 1, "unique_message_records": 3, "unique_tool_def_records": 1}}
    elif scenario == "echo" or (scenario == "retry-429" and retries >= 1):
        attempts = 2 if scenario == "retry-429" else 1
        out = {"answer": "Echo: Hello sandbox", "counts": {"unique_llm_spans": attempts, "unique_tool_spans": 0, "unique_cases": 1, "unique_message_records": 3, "unique_tool_def_records": 0}}
    elif scenario in ("http-400", "retry-429"):
        out = {"host_exception": True, "counts": {"unique_llm_spans": 1, "unique_tool_spans": 0, "unique_cases": 1, "unique_message_records": 2, "unique_tool_def_records": 0}}
    else:
        return {}
    c = out["counts"]
    c["intentionally_suppressed"] = 0
    if not capture:
        c["intentionally_suppressed"] = c["unique_message_records"] + c["unique_tool_def_records"]
        c["unique_message_records"] = c["unique_tool_def_records"] = 0
    return out


def find_node() -> str:
    """Locate a Node >= 22 binary (explicit AELIO_NODE, PATH, then nvm installs)."""
    candidates = [os.environ.get("AELIO_NODE"), shutil.which("node")]
    candidates += sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/v*/bin/node")), reverse=True)
    for c in candidates:
        if not c or not os.path.exists(c):
            continue
        try:
            ver = subprocess.run([c, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if ver.startswith("v") and int(ver[1:].split(".")[0]) >= 22:
            return c
    raise HarnessError("Node >= 22 not found (set AELIO_NODE)")


def normalize_result(res: dict[str, Any]) -> dict[str, Any]:
    """Map the Node camelCase lifecycle results onto the shared snake_case shape."""
    for key in ("flush", "shutdown"):
        if isinstance(res.get(key), dict):
            res[key] = {FLUSH_KEYS.get(k, k): v for k, v in res[key].items()}
    return res


def _scrub(text: str) -> str:
    for marker in verify.SECRET_MARKERS:
        text = text.replace(marker, "[REDACTED]")
    return text


def _write_jsonl(path: Path, rows: list[Any]) -> None:
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")


class Runner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.collector = Collector("127.0.0.1", args.collector_port).start()
        self.mock = MockProvider("127.0.0.1", args.mock_port, args.scenario).start()
        self.node = find_node() if "node" in args.languages else None

    def close(self) -> None:
        self.collector.stop()
        self.mock.stop()

    def agent_cmd(self, language: str) -> list[str]:
        if language == "python":
            return [sys.executable, str(PY_AGENT)]
        if not NODE_AGENT.exists():
            raise HarnessError(f"{NODE_AGENT.relative_to(ROOT)} not built; run `npm run build:sandbox`")
        return [str(self.node), str(NODE_AGENT)]

    def agent_env(self, api: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        a = self.args
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AELIO_", "AGENT_", "OPENAI_", "ANTHROPIC_"))}
        env.update({
            "AELIO_ENDPOINT": self.collector.url,
            "MOCK_BASE_URL": self.mock.base_url,
            "MOCK_AUTHORITY": self.mock.authority,
            "AGENT_API": api,
            "AGENT_SCENARIO": a.scenario,
            "AGENT_STREAM": "1" if a.stream else "0",
            "AGENT_ASYNC": "1" if a.use_async else "0",
            "AGENT_PROVIDER_MAX_RETRIES": str(a.provider_max_retries),
            "AGENT_CAPTURE_CONTENT": "true" if a.capture_content else "false",
            "AGENT_EXPECT_EXPORT_FAILURE": "1" if a.expect_export_failure else "0",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        })
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env.pop(k, None)
        env.update(extra or {})
        return env

    def reset(self) -> None:
        st = self.collector.store
        st.reset()
        with st.lock:
            st.faults = [dict(f) for f in FAULTS.get(self.args.collector_fault or "", [])]
        self.mock.state.set(self.args.scenario, {})

    def spawn(self, language: str, env: dict[str, str]) -> tuple[int, dict[str, Any] | None, str]:
        try:
            proc = subprocess.run(self.agent_cmd(language), env=env, cwd=ROOT, capture_output=True, text=True, timeout=self.args.timeout)
        except subprocess.TimeoutExpired as exc:
            return 124, None, _scrub(f"agent timed out after {self.args.timeout}s; stderr: {(exc.stderr or '')[-2000:]}")
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        result = None
        if lines:
            try:
                result = normalize_result(json.loads(lines[-1]))
            except ValueError:
                result = None
        return proc.returncode, result, _scrub(proc.stderr[-4000:])

    def run_one(self, language: str, api: str, out: Path) -> int:
        a = self.args
        out.mkdir(parents=True, exist_ok=True)
        for f in out.iterdir():
            if f.is_file():
                f.unlink()
        self.reset()
        exp = expected(api, a.scenario, a.provider_max_retries, a.capture_content)
        started = time.time()
        code, result, stderr = self.spawn(language, self.agent_env(api))
        if result is None:
            (out / "agent-result.json").write_text(json.dumps({"exit_code": code, "result": None, "stderr_tail": stderr}, indent=1, sort_keys=True))
            print(f"SETUP-FAIL {language}/{api}: agent produced no result (exit {code}); see {out / 'agent-result.json'}", file=sys.stderr)
            return 2
        store = self.collector.store
        if a.capture_content and not a.expect_export_failure:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                s = store.reconcile()
                if not s["missing_content"] and not s["link_errors"]:
                    break
                time.sleep(0.05)
        summary_c = store.reconcile()
        spans = store.records("spans", 0, 10**9, None)["items"]
        contents = store.records("contents", 0, 10**9, None)["items"]
        requests = list(self.mock.state.requests)
        manifest = {
            "language": language,
            "api": api,
            "scenario": a.scenario,
            "seed": a.seed,
            "started_at": started,
            "versions": self.versions(language),
            "config": {
                "stream": a.stream,
                "async": a.use_async,
                "provider_max_retries": a.provider_max_retries,
                "capture_content": a.capture_content,
                "collector_fault": a.collector_fault,
                "expect_export_failure": a.expect_export_failure,
                "service_name": SERVICE[language],
                "endpoint": "loopback collector (random port)",
            },
            "expected": exp,
        }
        (out / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
        (out / "agent-result.json").write_text(json.dumps({"exit_code": code, "result": result, "stderr_tail": stderr, "duration_s": round(time.time() - started, 3)}, indent=1, sort_keys=True))
        _write_jsonl(out / "spans.jsonl", spans)
        _write_jsonl(out / "contents.jsonl", contents)
        _write_jsonl(out / "provider-requests.jsonl", requests)
        _write_jsonl(out / "failures.jsonl", summary_c["validation_errors"])
        computed = verify.compute(spans, contents, requests, a.capture_content)
        (out / "summary.json").write_text(json.dumps({"collector": summary_c, "computed": computed, "ok": True, "failures": []}, indent=1, sort_keys=True))
        report = verify.verify_run(out, strict=False)
        (out / "summary.json").write_text(json.dumps({"collector": summary_c, "computed": computed, "ok": report["ok"], "failures": report["failures"]}, indent=1, sort_keys=True))
        counts = " ".join(f"{k.removeprefix('unique_')}={computed[k]}" for k in verify.COUNT_KEYS)
        print(f"{'PASS' if report['ok'] else 'FAIL'} {language}/{api} [{a.scenario}{' stream' if a.stream else ''}]: {counts} flush={result.get('flush', {}).get('completed')}")
        for f in report["failures"]:
            print(f"    - {f}")
        return 0 if report["ok"] else 1

    def run_handoff(self, out: Path) -> int:
        """AC-CAS-08: Python makes the first call and exports history; a Node process continues it."""
        a = self.args
        out.mkdir(parents=True, exist_ok=True)
        self.reset()
        history = out / "history.json"
        code1, r1, err1 = self.spawn("python", self.agent_env("chat", {"AGENT_HISTORY_OUT": str(history)}))
        code2, r2, err2 = self.spawn("node", self.agent_env("chat", {"AGENT_HISTORY_IN": str(history)}))
        self.collector.store.reconcile()
        time.sleep(0.2)
        spans = self.collector.store.records("spans", 0, 10**9, None)["items"]
        contents = self.collector.store.records("contents", 0, 10**9, None)["items"]
        _write_jsonl(out / "spans.jsonl", spans)
        _write_jsonl(out / "contents.jsonl", contents)
        py = [s for s in spans if s["resource"].get("service.name") == "sandbox-python" and s["attributes"]["aelio.span.kind"] == "llm"]
        nd = [s for s in spans if s["resource"].get("service.name") == "sandbox-node" and s["attributes"]["aelio.span.kind"] == "llm"]
        failures: list[str] = []
        if code1 != 0 or not r1 or r1.get("answer") != "history exported":
            failures.append(f"python first call failed (exit {code1}): {err1[-300:]}")
        if code2 != 0 or not r2 or r2.get("answer") != FINAL:
            failures.append(f"node continuation failed (exit {code2}): {err2[-300:]}")
        evidence: dict[str, Any] = {}
        if len(py) == 1 and len(nd) == 1:
            pa, na = py[0]["attributes"], nd[0]["attributes"]
            prefix = list(pa["aelio.llm.input.messages"]) + list(pa["aelio.llm.output.messages"])
            evidence = {
                "python_chain_self": pa.get("aelio.case.chain.self"),
                "node_chain_parent": na.get("aelio.case.chain.parent"),
                "python_case": pa.get("aelio.case.id"),
                "node_case": na.get("aelio.case.id"),
                "node_case_source": na.get("aelio.case.source"),
                "shared_prefix_hashes": na["aelio.llm.input.messages"][: len(prefix)] == prefix,
            }
            if evidence["python_chain_self"] != evidence["node_chain_parent"]:
                failures.append("node continuation chain.parent does not match python chain.self")
            if not evidence["shared_prefix_hashes"]:
                failures.append("node continuation input does not start with python's input+output content hashes")
        else:
            failures.append(f"expected one llm span per process, got python={len(py)} node={len(nd)}")
        tools = [s for s in spans if s["attributes"]["aelio.span.kind"] == "tool"]
        evidence["tool_spans"] = len(tools)
        report = {"ok": not failures, "failures": failures, "evidence": evidence, "note": "local case ids may differ; no production stitcher is claimed"}
        (out / "handoff.json").write_text(json.dumps(report, indent=1, sort_keys=True))
        print(f"{'PASS' if report['ok'] else 'FAIL'} handoff python->node chat: {json.dumps(evidence, sort_keys=True)}")
        for f in failures:
            print(f"    - {f}")
        return 0 if report["ok"] else 1

    def versions(self, language: str) -> dict[str, Any]:
        cache = getattr(self, "_versions", {})
        if language not in cache:
            if language == "python":
                import importlib.metadata as md

                v = {"python": sys.version.split()[0]}
                for pkg in ("aelio", "openai", "anthropic", "httpx"):
                    try:
                        v[pkg] = md.version(pkg)
                    except md.PackageNotFoundError:
                        v[pkg] = None
            else:
                v = {"node": subprocess.run([str(self.node), "--version"], capture_output=True, text=True).stdout.strip()}
                for pkg, rel in (("@aelio/sdk", "packages/node/package.json"), ("openai", "node_modules/openai/package.json"), ("@anthropic-ai/sdk", "node_modules/@anthropic-ai/sdk/package.json")):
                    p = ROOT / rel
                    v[pkg] = json.loads(p.read_text())["version"] if p.exists() else None
            cache[language] = v
            self._versions = cache
        return cache[language]


def _bool(s: str) -> bool:
    if s.lower() in ("true", "1", "yes"):
        return True
    if s.lower() in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError(f"expected true/false, got {s!r}")


def _csv(allowed: tuple[str, ...]):
    def parse(s: str) -> list[str]:
        items = [x.strip() for x in s.split(",") if x.strip()]
        bad = [x for x in items if x not in allowed]
        if bad or not items:
            raise argparse.ArgumentTypeError(f"choose from {','.join(allowed)}; got {s!r}")
        return items

    return parse


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Aelio sandbox scenarios against the local mock provider and collector")
    ap.add_argument("--languages", type=_csv(LANGUAGES), default=["python"])
    ap.add_argument("--apis", type=_csv(APIS), default=["chat"])
    ap.add_argument("--scenario", default="weather-two-cities")
    ap.add_argument("--stream", action="store_true")
    ap.add_argument("--async", dest="use_async", action="store_true", help="Python agents use the async clients")
    ap.add_argument("--provider-max-retries", type=int, default=0)
    ap.add_argument("--capture-content", type=_bool, default=True)
    ap.add_argument("--collector-fault", choices=sorted(FAULTS), default=None)
    ap.add_argument("--expect-export-failure", action="store_true")
    ap.add_argument("--handoff", action="store_true", help="AC-CAS-08: python first call, node continuation from exported history")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--collector-port", type=int, default=0)
    ap.add_argument("--mock-port", type=int, default=0)
    args = ap.parse_args(argv)
    if args.scenario not in SCENARIOS:
        print(f"unknown scenario {args.scenario}; choose from {sorted(SCENARIOS)}", file=sys.stderr)
        return 2
    if args.handoff:
        args.languages = ["python", "node"]
    try:
        runner = Runner(args)
    except (HarnessError, OSError) as exc:
        print(f"setup failure: {exc}", file=sys.stderr)
        return 2
    codes: list[int] = []
    try:
        if args.handoff:
            codes.append(runner.run_handoff(args.output / "handoff" / "chat"))
        else:
            for language in args.languages:
                for api in args.apis:
                    codes.append(runner.run_one(language, api, args.output / language / api))
    except HarnessError as exc:
        print(f"setup failure: {exc}", file=sys.stderr)
        return 2
    finally:
        runner.close()
    worst = 2 if 2 in codes else (1 if 1 in codes else 0)
    print(f"{codes.count(0)}/{len(codes)} runs passed -> {args.output}")
    return worst


if __name__ == "__main__":
    sys.exit(main())
