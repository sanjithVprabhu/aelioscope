"""Manual spans for work the wire layer cannot see: agents, retrieval, guardrails, and tools the app runs itself.

    with aelio.step("retrieval", "vector_search"):
        docs = index.search(query)

    with aelio.step("tool", "skills_roadmap_build") as s:
        result = build_roadmap(...)
        s.charge(0.004)                 # what the tool itself cost, in USD (a paid API, a GPU job...)
        if not result.ok:
            s.fail("build_rejected")

    with aelio.step("tool", "web_lookup", call_id=tool_call.id):  # executing a tool the model called
        ...

    try:                                                            # with init(policy="policy/constraints.yaml")
        with aelio.step("tool", "issue_refund", values={"amount": 212.40}) as s:
            if s.warning:
                log.info(s.warning)                                 # a rule in warn mode was broken; the call still runs
            refund(...)
    except aelio.Blocked as b:
        return b.payload                                            # a rule in block mode refused the call

LLM calls and nested steps made inside a step carry ``aelio.step.parent`` and join the step's case. An exception
leaving the block marks the span ERROR with the exception class name and is re-raised unchanged. A tool step links
to the last LLM call made before it in the same context (``aelio.tool.requested_by``).
"""

from __future__ import annotations

import contextlib
import math
import time
from dataclasses import replace
from typing import Any, Iterator

from . import contract
from .cases import new_span_id
from .context import _SCOPE, LAST_LLM, ScopeError, current, suppressed, validate_opaque
from .policy import Blocked

MANUAL_KINDS = frozenset(contract.fields()["enums"]["manual_span_kind"])


class Step:
    """Handle for an open step; ``fail()`` records a failure that did not raise."""

    __slots__ = ("kind", "name", "span_id", "error_type", "charge_usd", "warning", "_values")

    def __init__(self, kind: str, name: str, span_id: str) -> None:
        self.kind, self.name, self.span_id = kind, name, span_id
        self.error_type: str | None = None
        self.charge_usd: float | None = None
        self.warning: str | None = None  # set when a policy rule in warn mode was broken by this call
        self._values: dict[str, Any] = {}

    def values(self, **fields: Any) -> None:
        """Record argument values of this tool call. Only fields allowlisted in init(tool_values=...) are exported."""
        self._values.update(fields)

    def charge(self, usd: float) -> None:
        """Report what this step itself cost, in US dollars. Repeated calls add up."""
        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd < 0:
            raise ScopeError("charge must be a finite, non-negative number of US dollars")
        self.charge_usd = (self.charge_usd or 0.0) + float(usd)

    def fail(self, error_type: str = "error") -> None:
        if not isinstance(error_type, str) or not error_type:
            raise ScopeError("error_type must be a non-empty string")
        self.error_type = error_type[:128]


@contextlib.contextmanager
def step(kind: str, name: str, *, call_id: str | None = None, values: dict[str, Any] | None = None) -> Iterator[Step]:
    if kind not in MANUAL_KINDS:
        raise ScopeError(f"step kind must be one of {sorted(MANUAL_KINDS)}; llm spans come from the wire")
    validate_opaque("step name", name)
    if call_id is not None:
        if kind != "tool":
            raise ScopeError("call_id is only for tool steps")
        validate_opaque("tool call id", call_id)
    if values is not None and (kind != "tool" or not isinstance(values, dict)):
        raise ScopeError("values must be a dict, and only for tool steps")
    outer = current()
    requested_by = LAST_LLM.get() if kind == "tool" else None
    s = Step(kind, name, new_span_id())
    if values:
        s._values.update(values)
    start_wall, start_mono = time.time_ns(), time.monotonic_ns()
    from .runtime import get_runtime  # noqa: PLC0415  (runtime imports this module's siblings)

    rt = get_runtime()
    live = rt is not None and rt.accepting and not suppressed()
    gate_info, execution = None, None
    if live and kind == "tool" and rt.gate is not None:
        t0 = time.perf_counter_ns()
        d, execution, version = rt.gate.check(outer.case_key, name, dict(s._values))
        gate_info = {"decision": d.decision, "rule_id": d.rule_id, "violations": d.violations, "unscoped": d.unscoped,
                     "policy_version": version, "latency_us": (time.perf_counter_ns() - t0) // 1000}
        if d.decision == "warn":
            s.warning = d.message
        elif d.decision == "block":
            from .recorder import StepJob  # noqa: PLC0415

            rt.submit_step(StepJob(kind, name, s.span_id, outer, start_wall, start_mono, time.monotonic_ns(), "gate_blocked",
                                   call_id=call_id, requested_by=requested_by, values=dict(s._values), gate=gate_info))
            raise Blocked(d.rule_id or "", d.message or "blocked by policy")
    token = _SCOPE.set(replace(outer, step_parent=s.span_id))
    try:
        yield s
    except BaseException as exc:
        if s.error_type is None:
            s.fail(type(exc).__name__)
        raise
    finally:
        _SCOPE.reset(token)
        end_mono = time.monotonic_ns()
        if execution is not None:
            rt.gate.finish(execution)
        if live:
            from .recorder import StepJob  # noqa: PLC0415

            rt.submit_step(StepJob(kind, name, s.span_id, outer, start_wall, start_mono, end_mono, s.error_type,
                                   call_id=call_id, requested_by=requested_by, charge_usd=s.charge_usd,
                                   values=dict(s._values) if kind == "tool" else None, gate=gate_info))
