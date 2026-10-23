"""Policy gate: constraints.yaml parsing, rule validation and in-process evaluation.

The gate runs in the caller's thread when an ``aelio.step("tool", ...)`` starts. It sees this case's history so far
(tools run, when they ended, tokens reported) and decides allow / warn / block from the declared rules. It never
touches provider traffic. Rules are evaluated identically by the Node SDK (contracts/fixtures/policy/*.json).

The YAML reader is a strict subset (mappings, sequences, scalars, flow lists of scalars, comments) so the SDK needs no
YAML dependency; anything outside the subset is an error, never a silent misread.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .canonical import canonicalize


class PolicyError(ValueError):
    pass


# ---------------------------------------------------------------------------------------------- YAML subset

_KEY = re.compile(r'^("(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\'|[A-Za-z0-9_.\-]+)\s*:(?:\s+|$)')
_INT = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
_FLOAT = re.compile(r"^-?(?:0|[1-9][0-9]*)\.[0-9]+$")


def _strip_comment(line: str, lineno: int) -> str:
    out, quote, i = [], None, 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if quote == '"' and ch == "\\" and i + 1 < len(line):
                out.append(line[i + 1])
                i += 1
            elif ch == quote:
                if quote == "'" and i + 1 < len(line) and line[i + 1] == "'":
                    out.append("'")
                    i += 1
                else:
                    quote = None
        elif ch in "\"'" and (not out or out[-1] in " \t-:[,"):
            quote = ch
            out.append(ch)
        elif ch == "#" and (not out or out[-1] in " \t"):
            break
        else:
            out.append(ch)
        i += 1
    if quote:
        raise PolicyError(f"line {lineno}: unterminated quoted string")
    return "".join(out).rstrip()


def _scalar(text: str, lineno: int) -> Any:
    t = text.strip()
    if t == "" or t in ("null", "~"):
        return None
    if t.startswith("["):
        if not t.endswith("]"):
            raise PolicyError(f"line {lineno}: unterminated flow list")
        inner = t[1:-1].strip()
        if not inner:
            return []
        items, buf, quote = [], [], None
        for ch in inner:
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
                buf.append(ch)
            elif ch == ",":
                items.append("".join(buf))
                buf = []
            elif ch in "[]{}":
                raise PolicyError(f"line {lineno}: nested flow collections are not supported")
            else:
                buf.append(ch)
        items.append("".join(buf))
        return [_scalar(x, lineno) for x in items]
    if t.startswith("{") or t.startswith(("|", ">", "&", "*", "!")):
        raise PolicyError(f"line {lineno}: unsupported YAML syntax '{t[0]}'")
    if t[0] == '"':
        if len(t) < 2 or t[-1] != '"':
            raise PolicyError(f"line {lineno}: bad double-quoted string")
        try:
            return json.loads(t)
        except ValueError:
            raise PolicyError(f"line {lineno}: bad double-quoted string") from None
    if t[0] == "'":
        if len(t) < 2 or t[-1] != "'":
            raise PolicyError(f"line {lineno}: bad single-quoted string")
        return t[1:-1].replace("''", "'")
    if t in ("true", "false"):
        return t == "true"
    if _INT.match(t):
        return int(t)
    if _FLOAT.match(t):
        return float(t)
    return t


def _key(raw: str, lineno: int) -> str:
    k = _scalar(raw, lineno) if raw[0] in "\"'" else raw
    if not isinstance(k, str) or not k:
        raise PolicyError(f"line {lineno}: invalid key")
    return k


def parse_yaml(text: str) -> Any:
    """Parse the supported YAML subset into plain values."""
    lines: list[tuple[int, str, int]] = []
    for n, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise PolicyError(f"line {n}: tabs are not allowed for indentation")
        if raw.strip() in ("---", "..."):
            if lines:
                raise PolicyError(f"line {n}: multiple documents are not supported")
            continue
        body = _strip_comment(raw, n)
        if body.strip():
            lines.append((len(body) - len(body.lstrip(" ")), body.strip(), n))
    if not lines:
        raise PolicyError("empty policy file")

    def block(i: int, indent: int) -> tuple[Any, int]:
        ind, content, n = lines[i]
        if ind != indent:
            raise PolicyError(f"line {n}: unexpected indentation")
        if content == "-" or content.startswith("- "):
            return seq(i, indent)
        return mapping(i, indent)

    def mapping(i: int, indent: int, first: str | None = None) -> tuple[dict[str, Any], int]:
        out: dict[str, Any] = {}
        while i < len(lines):
            ind, content, n = lines[i]
            if first is not None:
                content, first = first, None
            elif ind < indent:
                break
            elif ind > indent:
                raise PolicyError(f"line {n}: unexpected indentation")
            elif content == "-" or content.startswith("- "):
                break
            m = _KEY.match(content)
            if not m:
                raise PolicyError(f"line {n}: expected 'key: value'")
            key = _key(m.group(1), n)
            if key in out:
                raise PolicyError(f"line {n}: duplicate key '{key}'")
            rest = content[m.end():]
            i += 1
            if rest.strip():
                out[key] = _scalar(rest, n)
            elif i < len(lines) and (lines[i][0] > indent or (lines[i][0] == indent and (lines[i][1] == "-" or lines[i][1].startswith("- ")))):
                out[key], i = block(i, lines[i][0])
            else:
                out[key] = None
        return out, i

    def seq(i: int, indent: int) -> tuple[list[Any], int]:
        out: list[Any] = []
        while i < len(lines):
            ind, content, n = lines[i]
            if ind != indent or not (content == "-" or content.startswith("- ")):
                if ind > indent:
                    raise PolicyError(f"line {n}: unexpected indentation")
                break
            rest = content[1:].lstrip(" ")
            if not rest:
                i += 1
                if i < len(lines) and lines[i][0] > indent:
                    item, i = block(i, lines[i][0])
                else:
                    item = None
            elif _KEY.match(rest):
                col = indent + (len(content) - len(rest))
                item, i = mapping(i, col, first=rest)
            else:
                item, i = _scalar(rest, n), i + 1
            out.append(item)
        return out, i

    value, i = block(0, lines[0][0])
    if i != len(lines):
        raise PolicyError(f"line {lines[i][2]}: unexpected content after the document")
    return value


# ---------------------------------------------------------------------------------------------- rule schema

MODES = ("observe", "warn", "block")
OPS = ("<", "<=", ">", ">=", "==", "!=")
CASE_SCOPED = frozenset({"precedence", "prohibition", "freshness", "repeat_cap", "cost"})
_FIELDS: dict[str, tuple[set[str], set[str]]] = {  # type -> (required, optional)
    "precedence": ({"require", "before"}, set()),
    "prohibition": ({"tool", "after"}, set()),
    "value": ({"tool", "field", "op"}, {"value", "value_field"}),
    "freshness": ({"tool", "source", "max_age"}, set()),
    "repeat_cap": ({"tool", "max"}, set()),
    "cost": ({"metric", "max"}, set()),
}
_COMMON = {"id", "type", "mode", "message", "meta"}
_DURATION = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)$")
_UNIT_MS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}


def _duration_ms(v: Any, rid: str) -> float:
    m = _DURATION.match(v) if isinstance(v, str) else None
    if not m:
        raise PolicyError(f"rule {rid}: max_age needs a unit, e.g. 120s, 500ms, 2m")
    return float(m.group(1)) * _UNIT_MS[m.group(2)]


def _name(v: Any, what: str, rid: str) -> str:
    if not isinstance(v, str) or not v:
        raise PolicyError(f"rule {rid}: {what} must be a non-empty string")
    return v


def _number(v: Any, what: str, rid: str, *, integer: bool = False) -> Any:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or (integer and not float(v).is_integer()):
        raise PolicyError(f"rule {rid}: {what} must be a non-negative {'integer' if integer else 'number'}")
    return v


@dataclass(frozen=True)
class Rule:
    id: str
    type: str
    mode: str
    spec: dict[str, Any]
    message: str | None

    def statement(self) -> str:
        s = self.spec
        if self.type == "precedence":
            return f"{s['require']} must run before {s['before']}"
        if self.type == "prohibition":
            return f"{s['tool']} must never run after {s['after']}"
        if self.type == "value":
            rhs = s["value_field"] if "value_field" in s else canonicalize(s["value"])
            return f"{s['tool']}.{s['field']} must be {s['op']} {rhs}"
        if self.type == "freshness":
            return f"{s['source']} result must be at most {s['max_age']} old when {s['tool']} runs"
        if self.type == "repeat_cap":
            return f"{s['tool']} at most {s['max']} times in a row"
        return f"at most {s['max']} {s['metric']} per case"


@dataclass(frozen=True)
class Policy:
    rules: tuple[Rule, ...]
    version: str

    @property
    def tools(self) -> frozenset[str]:
        out: set[str] = set()
        for r in self.rules:
            out.update(v for k, v in r.spec.items() if k in ("require", "before", "tool", "after", "source"))
        return frozenset(out)


def load_policy(doc: Any) -> Policy:
    """Validate a parsed constraints document ({version: 1, rules: [...]}) into a Policy."""
    if not isinstance(doc, dict) or set(doc) - {"version", "rules"} or doc.get("version") != 1:
        raise PolicyError("policy must be a mapping with version: 1 and rules")
    raw_rules = doc.get("rules") or []
    if not isinstance(raw_rules, list):
        raise PolicyError("rules must be a list")
    rules: list[Rule] = []
    for r in raw_rules:
        if not isinstance(r, dict):
            raise PolicyError("each rule must be a mapping")
        rid = r.get("id")
        if not isinstance(rid, str) or not rid:
            raise PolicyError("each rule needs an id")
        if any(x.id == rid for x in rules):
            raise PolicyError(f"rule {rid} is declared twice")
        typ = r.get("type")
        if typ not in _FIELDS:
            raise PolicyError(f"rule {rid}: type must be one of {', '.join(_FIELDS)}")
        required, optional = _FIELDS[typ]
        keys = set(r) - _COMMON
        if required - keys:
            raise PolicyError(f"rule {rid}: missing {', '.join(sorted(required - keys))}")
        if keys - required - optional:
            raise PolicyError(f"rule {rid}: unknown field {', '.join(sorted(keys - required - optional))}")
        mode = r.get("mode", "observe")
        if mode not in MODES:
            raise PolicyError(f"rule {rid}: mode must be observe, warn or block")
        message = r.get("message")
        if message is not None and (not isinstance(message, str) or not message):
            raise PolicyError(f"rule {rid}: message must be a non-empty string")
        spec = {k: r[k] for k in keys}
        for k in ("require", "before", "tool", "after", "source", "field", "value_field"):
            if k in spec:
                _name(spec[k], k, rid)
        if typ == "value":
            if spec["op"] not in OPS:
                raise PolicyError(f"rule {rid}: op must be one of {' '.join(OPS)}")
            if ("value" in spec) == ("value_field" in spec):
                raise PolicyError(f"rule {rid}: give exactly one of value or value_field")
            if "value" in spec and (spec["value"] is None or isinstance(spec["value"], (list, dict))):
                raise PolicyError(f"rule {rid}: value must be a number, string or boolean")
        elif typ == "freshness":
            _duration_ms(spec["max_age"], rid)
        elif typ == "repeat_cap":
            _number(spec["max"], "max", rid, integer=True)
            if spec["max"] < 1:
                raise PolicyError(f"rule {rid}: max must be at least 1")
        elif typ == "cost":
            if spec["metric"] not in ("tokens", "spend"):
                raise PolicyError(f"rule {rid}: metric must be tokens or spend")
            _number(spec["max"], "max", rid)
        rules.append(Rule(rid, typ, mode, spec, message))
    version = "p_" + hashlib.sha256(canonicalize(doc).encode("utf-8")).hexdigest()[:16]
    return Policy(tuple(rules), version)


def load_policy_text(text: str) -> Policy:
    return load_policy(parse_yaml(text))


# ---------------------------------------------------------------------------------------------- evaluation

@dataclass
class Execution:
    tool: str
    end_ms: float | None = None  # None while running


@dataclass
class Decision:
    decision: str  # allow | warn | block
    rule_id: str | None
    violations: list[str]
    unscoped: bool
    message: str | None
    mode: str | None


def _compare(a: Any, op: str, b: Any) -> bool | None:
    """None when the operands cannot be compared (the rule is then not evaluated)."""
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)  # noqa: E731
    if num(a) and num(b):
        return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b, "==": a == b, "!=": a != b}[op]
    if op in ("==", "!=") and type(a) is type(b) and isinstance(a, (str, bool)):
        return (a == b) if op == "==" else (a != b)
    return None


def evaluate(policy: Policy, *, tool: str, values: dict[str, Any], history: list[Execution] | None, now_ms: float, tokens: int) -> Decision:
    """Decide for one tool call. ``history`` is this case's earlier executions, or None when the call has no case."""
    violated: list[Rule] = []
    unscoped = False
    for r in policy.rules:
        s = r.spec
        applies = (s.get("before") == tool) if r.type == "precedence" else (r.type == "cost") or s.get("tool") == tool
        if not applies:
            continue
        if r.type in CASE_SCOPED and history is None:
            unscoped = True
            continue
        bad = False
        if r.type == "precedence":
            bad = not any(e.tool == s["require"] for e in history or [])
        elif r.type == "prohibition":
            bad = any(e.tool == s["after"] for e in history or [])
        elif r.type == "value":
            if s["field"] not in values:
                continue
            rhs = values.get(s["value_field"]) if "value_field" in s else s["value"]
            if "value_field" in s and s["value_field"] not in values:
                continue
            ok = _compare(values[s["field"]], s["op"], rhs)
            if ok is None:
                continue
            bad = not ok
        elif r.type == "freshness":
            ends = [e.end_ms for e in history or [] if e.tool == s["source"]]
            if not ends or ends[-1] is None:
                continue
            bad = now_ms - ends[-1] > _duration_ms(s["max_age"], r.id)
        elif r.type == "repeat_cap":
            run = 0
            for e in reversed(history or []):
                if e.tool != tool:
                    break
                run += 1
            bad = run >= s["max"]
        elif r.type == "cost":
            if s["metric"] != "tokens":
                continue  # spend needs prices: evaluated by the backend only
            bad = tokens > s["max"]
        if bad:
            violated.append(r)
    strongest = max((MODES.index(r.mode) for r in violated), default=0)
    decision = MODES[strongest] if strongest else "allow"
    lead = next((r for r in violated if MODES.index(r.mode) == strongest), None) if strongest else None
    message = None
    if lead is not None:
        message = lead.message or (f"Blocked by policy rule {lead.id}: {lead.statement()}" if decision == "block" else f"Policy rule {lead.id}: {lead.statement()}")
    return Decision(decision, lead.id if lead else None, [r.id for r in violated], unscoped, message, lead.mode if lead else None)


class Blocked(Exception):
    """Raised by aelio.step("tool", ...) when a rule in block mode refuses the call. Return ``payload`` to the model."""

    def __init__(self, rule_id: str, message: str) -> None:
        super().__init__(message)
        self.rule_id, self.message = rule_id, message

    @property
    def payload(self) -> dict[str, str]:
        return {"error": "blocked_by_policy", "rule_id": self.rule_id, "message": self.message}


# ---------------------------------------------------------------------------------------------- runtime state

@dataclass
class _CaseState:
    executions: list[Execution] = field(default_factory=list)
    tokens: int = 0


class Gate:
    """Holds the loaded policy and each explicit case's history; thread-safe."""

    MAX_CASES = 10_000
    TTL_S = 1800.0
    RELOAD_EVERY_S = 1.0

    def __init__(self, path: str, on_error: Any = None) -> None:
        self.path = path
        self.on_error = on_error
        self.lock = threading.Lock()
        self.cases: OrderedDict[str, tuple[float, _CaseState]] = OrderedDict()
        self._mtime = os.stat(path).st_mtime_ns
        with open(path, encoding="utf-8") as f:
            self.policy = load_policy_text(f.read())
        self._checked = time.monotonic()

    def _maybe_reload(self) -> None:
        now = time.monotonic()
        if now - self._checked < self.RELOAD_EVERY_S:
            return
        self._checked = now
        try:
            mtime = os.stat(self.path).st_mtime_ns
            if mtime == self._mtime:
                return
            with open(self.path, encoding="utf-8") as f:
                policy = load_policy_text(f.read())
            self.policy, self._mtime = policy, mtime
        except (OSError, PolicyError):
            if self.on_error:
                self.on_error()  # keep enforcing the last valid policy

    def _state(self, case_key: str) -> _CaseState:
        now = time.monotonic()
        while self.cases:
            k, (t, _) = next(iter(self.cases.items()))
            if now - t <= self.TTL_S and len(self.cases) < self.MAX_CASES:
                break
            self.cases.pop(k)
        _, st = self.cases.pop(case_key, (now, _CaseState()))
        self.cases[case_key] = (now, st)
        return st

    def check(self, case_key: str | None, tool: str, values: dict[str, Any]) -> tuple[Decision, Execution | None, str]:
        with self.lock:
            self._maybe_reload()
            st = self._state(case_key) if case_key else None
            d = evaluate(self.policy, tool=tool, values=values, history=st.executions if st else None,
                         now_ms=time.monotonic() * 1000, tokens=st.tokens if st else 0)
            ex = None
            if d.decision != "block" and st is not None:
                ex = Execution(tool)
                st.executions.append(ex)
            return d, ex, self.policy.version

    def finish(self, ex: Execution | None) -> None:
        if ex is not None:
            with self.lock:
                ex.end_ms = time.monotonic() * 1000

    def add_tokens(self, case_key: str, n: int) -> None:
        with self.lock:
            self._state(case_key).tokens += n
