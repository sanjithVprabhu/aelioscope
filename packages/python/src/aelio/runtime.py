"""Runtime lifecycle: one serial worker, one export coordinator, reversible hooks."""

from __future__ import annotations

import asyncio
import os
import queue
import threading
import time
import uuid
import weakref
from dataclasses import asdict, dataclass
from typing import Any

from . import contract
from ._version import __version__
from .canonical import canonicalize
from .cases import CaseTracker
from .config import Config, build_config
from .exporter import ExportCoordinator, Marker, content_attrs
from .providers import Normalizer
from .recorder import Envelope, Recorder, StepJob
from .redact import make_redactor
from .schema import validate_content, validate_resource, validate_span
from .wire import Capture, Patcher


@dataclass(frozen=True)
class FlushResult:
    completed: bool
    timed_out: bool
    pending_jobs: int
    pending_exports: int
    failed_exports: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Stats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._c: dict[str, int] = {k: 0 for k in contract.fields()["stats_counters"]}
        self._by_reason: dict[str, int] = {}
        self._by_signal: dict[str, dict[str, int]] = {}

    def add(self, name: str, n: int = 1, signal: str | None = None) -> None:
        if not n:
            return
        with self._lock:
            self._c[name] = self._c.get(name, 0) + n
            if signal:
                d = self._by_signal.setdefault(signal, {})
                d[name] = d.get(name, 0) + n

    def drop(self, reason: str) -> None:
        with self._lock:
            self._c["dropped"] += 1
            self._by_reason[reason] = self._by_reason.get(reason, 0) + 1

    def set(self, name: str, value: int) -> None:
        with self._lock:
            self._c[name] = value

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = dict(self._c)
            out["dropped_by_reason"] = dict(self._by_reason)
            out["by_signal"] = {k: dict(v) for k, v in self._by_signal.items()}
            return out


_STOP = object()


class Runtime:
    CAPTURE_TTL_S = 300

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.stats = Stats()
        self.accepting = True
        self.instance_id = uuid.uuid4().hex
        self.resource: dict[str, Any] = {
            "service.name": cfg.service_name,
            "service.instance.id": self.instance_id,
            "aelio.schema_version": contract.SCHEMA_VERSION,
            "aelio.sdk.name": "aelio-python",
            "aelio.sdk.version": __version__,
            "aelio.sdk.language": "python",
            "aelio.content.capture": cfg.capture_content,
            "aelio.redaction.policy": cfg.redaction_policy,
            # The SDK records every supported call it observes; there is no sampler.
            "aelio.sampling.rate": 1.0,
        }
        self.gate = None
        if cfg.policy:
            from .config import ConfigError  # noqa: PLC0415
            from .policy import Gate, PolicyError  # noqa: PLC0415

            try:
                self.gate = Gate(cfg.policy, on_error=lambda: self.stats.add("internal_errors", 1))
            except (OSError, PolicyError) as exc:
                raise ConfigError(f"policy {cfg.policy}: {exc}") from None
            self.resource["aelio.sdk.gate"] = True
        if cfg.workflows:
            self.resource["aelio.workflows"] = canonicalize({"workflows": [
                {"name": w.name, "terminal": w.terminal, "tools": list(w.tools), **({"reply": list(w.reply)} if w.reply else {})} for w in cfg.workflows
            ]})
        if cfg.service_version:
            self.resource["service.version"] = cfg.service_version
        if cfg.environment:
            self.resource["deployment.environment.name"] = cfg.environment
        errs = validate_resource(self.resource)
        if errs:
            raise ValueError(f"invalid resource: {errs}")
        self._clock = cfg.clock or time.monotonic
        self.redactor = make_redactor(cfg.redact, cfg.redaction_policy)
        self.norm = Normalizer(self.redactor)
        self.tracker = CaseTracker(clock=self._clock, retry_ttl_s=cfg.retry_ttl_s, tool_ttl_s=cfg.pending_tool_ttl_s)
        self.recorder = Recorder(tracker=self.tracker, norm=self.norm, service_name=cfg.service_name, environment=cfg.environment, stats=self.stats,
                                 workflows=cfg.workflows, tool_values=cfg.tool_values,
                                 on_tokens=self.gate.add_tokens if self.gate else None)
        self._q: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self._seq = 0
        self._processed_seq = 0
        self._slots = 0
        self._bytes = 0
        self._active: weakref.WeakSet[Capture] = weakref.WeakSet()
        self._last_reported_seq = 0
        self.exporter = ExportCoordinator(cfg=cfg, resource=self.resource, stats=self.stats, validate=lambda _: True)
        self._worker = threading.Thread(target=self._run, name="aelio-worker", daemon=True)
        self._worker.start()
        self.patcher: Patcher | None = None
        self._shutdown_result: FlushResult | None = None

    # -- admission (caller threads) -------------------------------------------
    def admit_capture(self) -> bool:
        with self._lock:
            if self._slots >= self.cfg.queue_size:
                self.stats.drop("queue_full")
                return False
            self._slots += 1
            return True

    def reserve_bytes(self, n: int) -> bool:
        with self._lock:
            if self._bytes + n > self.cfg.queue_bytes:
                return False
            self._bytes += n
            return True

    def _release(self, nbytes: int) -> None:
        with self._lock:
            self._slots = max(0, self._slots - 1)
            self._bytes = max(0, self._bytes - nbytes)

    def track_active(self, cap: Capture) -> None:
        with self._lock:
            self._active.add(cap)

    def submit_capture(self, cap: Capture) -> None:
        self.stats.add("captured", 1)
        with self._lock:
            self._active.discard(cap)
            self._seq += 1
            cap.job.seq = self._seq
            self._q.put_nowait(cap.job)

    def submit_step(self, job: StepJob) -> None:
        # Same FIFO as captures, so spans recorded inside the step are assigned before the step itself.
        with self._lock:
            self._seq += 1
            job.seq = self._seq
            self._q.put_nowait(job)

    def _submit_control(self, item: Any) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._q.put_nowait(Marker(seq, item))
        return seq

    # -- worker -------------------------------------------------------------------
    def _run(self) -> None:
        delay = max(0.05, self.cfg.schedule_delay_ms / 1000.0)
        while True:
            try:
                item = self._q.get(timeout=delay)
            except queue.Empty:
                self._sweep(0)
                continue
            if item is _STOP:
                return
            try:
                if isinstance(item, Marker):
                    out = self._control(item)
                else:
                    out = self._process(item)
            except Exception:
                self.stats.add("internal_errors", 1)
                self.stats.drop("processing_error")
                out = Marker(getattr(item, "seq", 0), failed=True)
            finally:
                if not isinstance(item, (Marker, StepJob)):
                    self._release(item.nbytes)
                    item.chunks = []
                    item.request_body = None
            with self._lock:
                self._processed_seq = max(self._processed_seq, out.seq)
            self.exporter.submit(out)
            self._sweep(0)

    def _process(self, job: Any) -> Any:
        env = self.recorder.record_step(job) if isinstance(job, StepJob) else self.recorder.record(job)
        self.stats.add("processed", 1)
        self.stats.set("redaction_errors", self.redactor.errors)
        return self._validated(env)

    def _validated(self, env: Envelope) -> Envelope:
        good = []
        for s in env.spans:
            if validate_span(s):
                self.stats.add("internal_errors", 1)
                env.failed = True
            else:
                good.append(s)
        env.spans = good
        if self.cfg.capture_content:
            contents = [c for c in env.contents if not validate_content("aelio.content", c.body, content_attrs(c))]
            if len(contents) != len(env.contents):
                self.stats.add("internal_errors", 1)
                env.failed = True
            env.contents = contents
        else:
            env.contents = []
        return env

    def _sweep(self, seq: int) -> None:
        self._expire_captures(time.monotonic_ns())
        expired = self.tracker.expired_tools()
        if expired:
            self.stats.add("tool_expirations", len(expired))
            with self._lock:
                s = self._processed_seq
            self.exporter.submit(self._validated(self.recorder.expired(expired, time.time_ns(), s)))

    def _expire_captures(self, now_ns: int) -> None:
        with self._lock:
            active = list(self._active)
        for cap in active:
            if now_ns - cap.job.start_mono_ns >= self.CAPTURE_TTL_S * 1_000_000_000:
                cap.expire()

    def _control(self, m: Marker) -> Any:
        if m.payload == "sweep":
            expired = self.tracker.expired_tools()
            if expired:
                self.stats.add("tool_expirations", len(expired))
                return self._validated(self.recorder.expired(expired, time.time_ns(), m.seq))
        if m.payload == "shutdown_tools":
            tools = self.tracker.drain_all_pending()
            if tools:
                self.stats.add("tool_expirations", len(tools))
                return self._validated(self.recorder.expired([(t, "shutdown") for t in tools], time.time_ns(), m.seq))
        return m

    # -- lifecycle ----------------------------------------------------------------
    def flush(self, timeout_s: float) -> FlushResult:
        # Snapshot at entry so concurrent flush callers cannot consume each
        # other's failures while waiting for the same export barrier.
        since = self._last_reported_seq
        deadline = time.monotonic() + max(0.0, timeout_s)
        if self._worker.is_alive():
            target = self._submit_control("sweep")
        else:
            with self._lock:
                target = self._seq
        drained = True
        while True:
            with self._lock:
                if self._processed_seq >= target:
                    break
            if time.monotonic() >= deadline:
                drained = False
                break
            time.sleep(0.005)
        settled = drained and self.exporter.wait_settled(target, deadline)
        with self._lock:
            pending_jobs = max(0, self._seq - self._processed_seq)
        failed = [s for s in self.exporter.failed_seqs if since < s <= target]
        if settled:
            self._last_reported_seq = max(self._last_reported_seq, target)
        res = FlushResult(
            completed=bool(settled and not failed),
            timed_out=not settled,
            pending_jobs=pending_jobs,
            pending_exports=self.exporter.pending(),
            failed_exports=len(failed),
        )
        self.stats.set("pending_jobs", res.pending_jobs)
        self.stats.set("pending_exports", res.pending_exports)
        return res

    def shutdown(self, timeout_s: float) -> FlushResult:
        if self._shutdown_result is not None:
            return self._shutdown_result
        deadline = time.monotonic() + max(0.0, timeout_s)
        self.accepting = False
        with self._lock:
            active = list(self._active)
        for cap in active:
            cap.finish(cancelled=True)
        self._submit_control("shutdown_tools")
        res = self.flush(max(0.0, deadline - time.monotonic()))
        self._q.put_nowait(_STOP)
        self._worker.join(timeout=max(0.0, deadline - time.monotonic()) + 0.1)
        self.exporter.stop(max(0.0, deadline - time.monotonic()) + 0.1)
        if self.patcher is not None:
            self.patcher.uninstall()
        self._shutdown_result = res
        return res

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self.stats.set("pending_jobs", max(0, self._seq - self._processed_seq))
            self.stats.set("queue_bytes", self._bytes)
        self.stats.set("pending_exports", self.exporter.pending())
        self.stats.set("redaction_errors", self.redactor.errors)
        return self.stats.snapshot()


# ---------------------------------------------------------------------------
# Module-level singleton

_RT: Runtime | None = None
_RT_LOCK = threading.RLock()
_LAST_SHUTDOWN: FlushResult | None = None


def get_runtime() -> Runtime | None:
    return _RT


def init(**kwargs: Any) -> Runtime:
    global _RT
    cfg = build_config(**kwargs)
    with _RT_LOCK:
        if _RT is not None and _RT.accepting:
            if _RT.cfg.identity() == cfg.identity():
                return _RT
            from .config import ConfigError

            raise ConfigError("aelio is already initialized with a different configuration; call shutdown() first")
        rt = Runtime(cfg)
        rt.patcher = Patcher(get_runtime)
        _RT = rt
        rt.patcher.install()
        return rt


def flush(timeout_s: float = 5.0) -> FlushResult:
    rt = _RT
    if rt is None:
        return FlushResult(True, False, 0, 0, 0)
    return rt.flush(timeout_s)


def shutdown(timeout_s: float = 5.0) -> FlushResult:
    global _RT, _LAST_SHUTDOWN
    with _RT_LOCK:
        rt = _RT
        if rt is None:
            return _LAST_SHUTDOWN or FlushResult(True, False, 0, 0, 0)
        res = rt.shutdown(timeout_s)
        _RT = None
        _LAST_SHUTDOWN = res
        return res


async def aflush(timeout_s: float = 5.0) -> FlushResult:
    return await asyncio.get_running_loop().run_in_executor(None, flush, timeout_s)


async def ashutdown(timeout_s: float = 5.0) -> FlushResult:
    return await asyncio.get_running_loop().run_in_executor(None, shutdown, timeout_s)


def stats() -> dict[str, Any]:
    rt = _RT
    if rt is None:
        return {k: 0 for k in contract.fields()["stats_counters"]} | {"dropped_by_reason": {}, "by_signal": {}}
    return rt.snapshot()


def _after_fork_in_child() -> None:
    global _RT, _RT_LOCK
    _RT_LOCK = threading.RLock()
    old = _RT
    if old is None or not old.accepting:
        _RT = None
        return
    try:
        fresh = Runtime(old.cfg)
        fresh.patcher = old.patcher
        if fresh.patcher is not None:
            fresh.patcher.get_rt = get_runtime
        _RT = fresh
    except Exception:
        _RT = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
