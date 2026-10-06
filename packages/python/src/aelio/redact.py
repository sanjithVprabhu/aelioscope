"""In-process redaction policies. Redaction always precedes hashing."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from . import contract

FAILURE_MARKER = "[REDACTION_FAILED]"


def _luhn(text: str) -> bool:
    digits = [int(c) for c in text if "0" <= c <= "9"]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _digits_10_13(text: str) -> bool:
    return 10 <= sum("0" <= c <= "9" for c in text) <= 13


_VALIDATORS: dict[str, Callable[[str], bool]] = {"luhn": _luhn, "digits_10_13": _digits_10_13}


@dataclass(frozen=True)
class _Rule:
    name: str
    marker: str
    regex: re.Pattern[str]
    prefilter: re.Pattern[str] | None
    validator: Callable[[str], bool] | None
    prefix_group: bool


def _compile_rules(spec: dict[str, Any]) -> tuple[_Rule, ...]:
    rules = []
    for r in spec["rules"]:
        flags = re.ASCII | (re.IGNORECASE if "i" in r.get("flags", "") else 0)
        rules.append(
            _Rule(
                name=r["name"],
                marker=r["marker"],
                regex=re.compile(r["pattern"], flags),
                prefilter=re.compile(r["prefilter"], flags) if r.get("prefilter") else None,
                validator=_VALIDATORS[r["validator"]] if r.get("validator") else None,
                prefix_group=bool(r.get("prefix_group")),
            )
        )
    return tuple(rules)


_DEFAULT_SPEC = contract.load_json("default-v1.json")
_DEFAULT_RULES = _compile_rules(_DEFAULT_SPEC)
SENSITIVE_KEYS = frozenset(k.lower() for k in _DEFAULT_SPEC["sensitive_keys"])
SENSITIVE_REPLACEMENT = _DEFAULT_SPEC["sensitive_key_replacement"]


def default_redact(text: str) -> str:
    for rule in _DEFAULT_RULES:
        if rule.prefilter is not None and rule.prefilter.search(text) is None:
            continue

        def repl(m: re.Match[str], rule: _Rule = rule) -> str:
            whole = m.group(0)
            if rule.validator is not None and not rule.validator(whole):
                return whole
            if rule.prefix_group:
                return m.group(1) + rule.marker
            return rule.marker

        text = rule.regex.sub(repl, text)
    return text


MEMO_MAX_BYTES = 8 << 20
MEMO_MAX_ENTRIES = 50_000
MEMO_MAX_ITEM_CHARS = 64 << 10


def _memo_size(value: str, out: str) -> int:
    return len(value) + len(out) + 200


@dataclass
class Redactor:
    """Policy-bound redactor. `fn` is None when text redaction is explicitly disabled."""

    policy: str
    fn: Callable[[str], str] | None
    errors: int = 0
    memo_max_bytes: int = MEMO_MAX_BYTES
    _memo: dict[str, str] = field(default_factory=dict)
    _memo_bytes: int = 0

    def text(self, value: str) -> tuple[str, bool]:
        if self.fn is None or not value:
            return value, False
        cached = self._memo.get(value)
        if cached is None:
            try:
                out = self.fn(value)
                if not isinstance(out, str):
                    raise TypeError("redactor must return str")
            except Exception:
                self.errors += 1
                return FAILURE_MARKER, True
            if len(value) <= MEMO_MAX_ITEM_CHARS:
                self._memo[value] = out
                self._memo_bytes += _memo_size(value, out)
                while self._memo and (len(self._memo) > MEMO_MAX_ENTRIES or self._memo_bytes > self.memo_max_bytes):
                    k = next(iter(self._memo))
                    self._memo_bytes -= _memo_size(k, self._memo.pop(k))
            cached = out
        return cached, cached != value

    def json_value(self, value: Any, *, keys: bool = True) -> tuple[Any, bool]:
        """Redact string leaves; values under sensitive keys become a fixed marker."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            changed = False
            out_list = []
            for item in value:
                v, c = self.json_value(item, keys=keys)
                changed |= c
                out_list.append(v)
            return out_list, changed
        if isinstance(value, dict):
            changed = False
            out_dict: dict[str, Any] = {}
            for k, v in value.items():
                if keys and self.fn is not None and k.lower() in SENSITIVE_KEYS and v is not None:
                    if v != SENSITIVE_REPLACEMENT:
                        changed = True
                    out_dict[k] = SENSITIVE_REPLACEMENT
                    continue
                nv, c = self.json_value(v, keys=keys)
                changed |= c
                out_dict[k] = nv
            return out_dict, changed
        return value, False


def make_redactor(redact: Any, policy: str | None) -> Redactor:
    if redact == "default":
        return Redactor(policy=policy or "default-v1", fn=default_redact)
    if redact is None:
        return Redactor(policy=policy or "none", fn=None)
    if callable(redact):
        if not policy:
            raise ValueError("custom redact callable requires a versioned redaction_policy")
        return Redactor(policy=policy, fn=redact)
    raise ValueError("redact must be 'default', None or a callable")
