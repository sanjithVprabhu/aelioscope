"""Serial case assignment and pending-tool state (owned by the single worker)."""

from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Generic, Hashable, Iterable, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class BoundedTTLMap(Generic[K, V]):
    """Insertion/LRU-ordered map bounded by entries, approximate bytes and TTL."""

    def __init__(self, max_entries: int, max_bytes: int, ttl_s: float, clock: Callable[[], float], size: Callable[[K, V], int] = lambda k, v: 256) -> None:
        self._d: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self.max_entries, self.max_bytes, self.ttl_s, self.clock, self._size = max_entries, max_bytes, ttl_s, clock, size
        self.bytes = 0
        self.evicted: list[tuple[K, V, str]] = []

    def __len__(self) -> int:
        return len(self._d)

    def get(self, key: K) -> V | None:
        item = self._d.get(key)
        if item is None:
            return None
        if self.clock() - item[0] > self.ttl_s:
            self._remove(key, "ttl")
            return None
        return item[1]

    def set(self, key: K, value: V) -> None:
        if key in self._d:
            self.bytes -= self._size(key, self._d[key][1])
            del self._d[key]
        self._d[key] = (self.clock(), value)
        self.bytes += self._size(key, value)
        while self._d and (len(self._d) > self.max_entries or self.bytes > self.max_bytes):
            k = next(iter(self._d))
            self._remove(k, "capacity")

    def pop(self, key: K) -> V | None:
        item = self._d.pop(key, None)
        if item is None:
            return None
        self.bytes -= self._size(key, item[1])
        return item[1]

    def _remove(self, key: K, reason: str) -> None:
        item = self._d.pop(key)
        self.bytes -= self._size(key, item[1])
        self.evicted.append((key, item[1], reason))

    def expire(self) -> None:
        now = self.clock()
        while self._d:
            k, (t, _) = next(iter(self._d.items()))
            if now - t <= self.ttl_s:
                break
            self._remove(k, "ttl")

    def drain_evicted(self) -> list[tuple[K, V, str]]:
        out, self.evicted = self.evicted, []
        return out

    def items(self) -> Iterable[tuple[K, V]]:
        return [(k, v) for k, (_, v) in self._d.items()]


def new_trace_id() -> str:
    while True:
        t = os.urandom(16).hex()
        if t != "0" * 32:
            return t


def new_span_id() -> str:
    while True:
        s = os.urandom(8).hex()
        if s != "0" * 16:
            return s


@dataclass
class Assignment:
    case_id: str
    source: str
    confidence: float


@dataclass
class PendingTool:
    case_id: str
    span_id: str
    call_id: str
    name: str
    call_message: str
    start_ns: int
    source: str = "new"
    confidence: float = 1.0
    case_key: str | None = None
    workflow: str | None = None
    user_hash: str | None = None
    values: str | None = None  # canonical JSON of allowlisted call arguments


# Per-entry byte estimates calibrated against measured V8/CPython retention (bench/retained.mjs).
def _case_set_size(_k: Any, v: frozenset[str]) -> int:
    return 576 + 96 * len(v)


def _pending_size(_k: Any, t: PendingTool) -> int:
    return 560 + len(t.name) + len(t.call_id) + len(t.case_key or "")


@dataclass
class CaseTracker:
    clock: Callable[[], float]
    retry_ttl_s: float = 120.0
    tool_ttl_s: float = 300.0
    chain_ttl_s: float = 1800.0
    chains: BoundedTTLMap = field(init=False)
    responses: BoundedTTLMap = field(init=False)
    failed: BoundedTTLMap = field(init=False)
    pending: BoundedTTLMap = field(init=False)
    steps: BoundedTTLMap = field(init=False)

    def __post_init__(self) -> None:
        # Open manual step span id -> (assignment, case key) of the first span recorded inside it.
        self.steps = BoundedTTLMap(50_000, 8 << 20, self.tool_ttl_s, self.clock, size=lambda k, v: 256)
        self.chains = BoundedTTLMap(50_000, 8 << 20, self.chain_ttl_s, self.clock, size=_case_set_size)
        self.responses = BoundedTTLMap(50_000, 8 << 20, self.chain_ttl_s, self.clock, size=_case_set_size)
        self.failed = BoundedTTLMap(10_000, 8 << 20, self.retry_ttl_s, self.clock, size=_case_set_size)
        self.pending = BoundedTTLMap(50_000, 16 << 20, self.tool_ttl_s, self.clock, size=_pending_size)

    @staticmethod
    def _add(m: BoundedTTLMap, key: Hashable, case_id: str) -> None:
        """Sets are capped at two IDs: assignment only distinguishes one case from ambiguous."""
        cur = m.get(key)
        if cur and (case_id in cur or len(cur) >= 2):
            m.set(key, cur)
            return
        s = set(cur) if cur else set()
        s.add(case_id)
        m.set(key, frozenset(s))

    def assign(
        self,
        *,
        explicit_case_id: str | None,
        scope: str,
        fingerprint: str,
        retry_attempt: int | None,
        previous_response_id: str | None,
        parent: str | None,
    ) -> Assignment:
        if explicit_case_id:
            return Assignment(explicit_case_id, "explicit", 1.0)
        failed = self.failed.get(fingerprint)
        if failed:
            if len(failed) == 1:
                return Assignment(next(iter(failed)), "retry", 1.0 if (retry_attempt or 0) > 0 else 0.9)
            return Assignment(new_trace_id(), "ambiguous", 0.0)
        if previous_response_id:
            cands = self.responses.get((scope, previous_response_id))
            if cands:
                if len(cands) == 1:
                    return Assignment(next(iter(cands)), "response_chain", 1.0)
                return Assignment(new_trace_id(), "ambiguous", 0.0)
        if parent:
            cands = self.chains.get((scope, parent))
            if cands:
                if len(cands) == 1:
                    return Assignment(next(iter(cands)), "prefix_chain", 1.0)
                return Assignment(new_trace_id(), "ambiguous", 0.0)
        if not parent and not previous_response_id:
            return Assignment(new_trace_id(), "new", 1.0)
        return Assignment(new_trace_id(), "unmatched_continuation", 0.6)

    def note_step_case(self, step_span_id: str, assign: Assignment, case_key: str | None) -> None:
        if self.steps.get(step_span_id) is None:
            self.steps.set(step_span_id, (assign, case_key))

    def take_step_case(self, step_span_id: str) -> tuple[Assignment, str | None] | None:
        return self.steps.pop(step_span_id)

    def register_success(self, *, scope: str, case_id: str, fingerprint: str, chain_selves: list[str], response_id: str | None) -> None:
        self.failed.pop(fingerprint)
        for h in chain_selves:
            self._add(self.chains, (scope, h), case_id)
        if response_id:
            self._add(self.responses, (scope, response_id), case_id)

    def register_failure(self, *, fingerprint: str, case_id: str) -> None:
        self._add(self.failed, fingerprint, case_id)

    def add_pending(self, tool: PendingTool) -> None:
        self.pending.set((tool.case_id, tool.span_id, tool.call_id), tool)

    def match_results(self, case_id: str, input_hashes: set[str], result_ids: list[tuple[str, str, bool | None]]) -> list[tuple[PendingTool, str, bool | None]]:
        """Close pending calls answered in this input. result_ids: (call_id, result message hash, is_error)."""
        if not result_ids:
            return []
        by_call: dict[str, list[tuple[tuple[str, str, str], PendingTool]]] = {}
        for key, tool in self.pending.items():
            if tool.case_id == case_id and tool.call_message in input_hashes:
                by_call.setdefault(tool.call_id, []).append((key, tool))
        out = []
        seen: set[str] = set()
        for call_id, result_hash, is_error in result_ids:
            if call_id in seen:
                continue
            seen.add(call_id)
            cands = by_call.get(call_id) or []
            if len(cands) != 1:
                continue
            key, tool = cands[0]
            self.pending.pop(key)
            out.append((tool, result_hash, is_error))
        return out

    def expired_tools(self) -> list[tuple[PendingTool, str]]:
        self.pending.expire()
        out = []
        for _, tool, why in self.pending.drain_evicted():
            out.append((tool, "ttl_expired" if why == "ttl" else "capacity"))
        for m in (self.chains, self.responses, self.failed):
            m.expire()
            m.drain_evicted()
        return out

    def drain_all_pending(self) -> list[PendingTool]:
        tools = [t for _, t in self.pending.items()]
        for key, _ in list(self.pending.items()):
            self.pending.pop(key)
        return tools
