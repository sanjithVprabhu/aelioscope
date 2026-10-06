"""RFC 8785 (JCS) canonical JSON, strict parsing and Aelio hash identities."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

MAX_SAFE_INTEGER = 2**53 - 1


class CanonicalError(ValueError):
    """Value cannot be canonicalized interoperably (unsafe number, invalid Unicode, ...)."""


class DuplicateKeyError(CanonicalError):
    pass


def _reject_constant(name: str) -> Any:
    raise CanonicalError(f"non-finite JSON constant {name}")


def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateKeyError("duplicate object key")
        out[key] = value
    return out


def strict_loads(text: str | bytes) -> Any:
    """Parse JSON rejecting duplicate keys and NaN/Infinity. Large ints stay exact."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8")
    return json.loads(text, object_pairs_hook=_pairs_hook, parse_constant=_reject_constant)


def _es_number(x: float) -> str:
    if math.isnan(x) or math.isinf(x):
        raise CanonicalError("non-finite number")
    if x == 0:
        return "0"
    if x < 0:
        return "-" + _es_number(-x)
    r = repr(x)
    if "e" in r:
        mant, exp_s = r.split("e")
        exp = int(exp_s)
    else:
        mant, exp = r, 0
    ip, _, fp = mant.partition(".")
    digits = ip + fp
    stripped = digits.lstrip("0")
    lead = len(digits) - len(stripped)
    n = len(ip) + exp - lead
    s = stripped.rstrip("0") or "0"
    k = len(s)
    if k <= n <= 21:
        if x > MAX_SAFE_INTEGER:
            raise CanonicalError("number prints as an unsafe integer")
        return s + "0" * (n - k)
    if 0 < n <= 21:
        return s[:n] + "." + s[n:]
    if -6 < n <= 0:
        return "0." + "0" * (-n) + s
    e = n - 1
    sign = "+" if e >= 0 else "-"
    if k == 1:
        return f"{s}e{sign}{abs(e)}"
    return f"{s[0]}.{s[1:]}e{sign}{abs(e)}"


def _check_str(s: str) -> None:
    try:
        s.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CanonicalError("invalid Unicode (lone surrogate)") from exc


def _utf16_key(k: str) -> bytes:
    return k.encode("utf-16-be", "surrogatepass")


def _ser(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalError("integer outside interoperable range")
        out.append(str(value))
    elif isinstance(value, float):
        out.append(_es_number(value))
    elif isinstance(value, str):
        _check_str(value)
        out.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _ser(item, out)
        out.append("]")
    elif isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalError("object key must be a string")
            _check_str(key)
        out.append("{")
        for i, key in enumerate(sorted(value, key=_utf16_key)):
            if i:
                out.append(",")
            out.append(json.dumps(key, ensure_ascii=False))
            out.append(":")
            _ser(value[key], out)
        out.append("}")
    else:
        raise CanonicalError(f"unsupported JSON type {type(value).__name__}")


def canonicalize(value: Any) -> str:
    out: list[str] = []
    _ser(value, out)
    return "".join(out)


def canonical_bytes(value: Any) -> bytes:
    return canonicalize(value).encode("utf-8")


def sha32(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def content_hash(body: str | bytes) -> str:
    if isinstance(body, str):
        body = body.encode("utf-8")
    return "c_" + sha32(body)


def chain_next(previous: str, chash: str) -> str:
    return "h_" + sha32(f"{previous}:{chash}".encode("utf-8"))


CHAIN_ROOT = "h_root"


def rolling_chain(hashes: list[str]) -> list[str]:
    out: list[str] = []
    prev = CHAIN_ROOT
    for h in hashes:
        prev = chain_next(prev, h)
        out.append(prev)
    return out


def media_ref(reference: str) -> str:
    return "r_" + sha32(reference.encode("utf-8"))


def explicit_case_id(key: str, environment: str | None, service_name: str) -> str:
    body = canonical_bytes(
        {"case_key": key, "environment": environment or "", "service_name": service_name}
    )
    return sha32(body)


def is_canonical(body: str) -> bool:
    try:
        return canonicalize(strict_loads(body)) == body
    except (CanonicalError, ValueError):
        return False
