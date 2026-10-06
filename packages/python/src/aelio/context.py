"""Explicit case/session/prompt scopes propagated with contextvars."""

from __future__ import annotations

import contextlib
import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Iterator

from .redact import default_redact


@dataclass(frozen=True)
class Scope:
    case_key: str | None = None
    session_id: str | None = None
    prompt_id: str | None = None
    prompt_version: str | None = None


_SCOPE: ContextVar[Scope] = ContextVar("aelio_scope", default=Scope())
_SUPPRESS: ContextVar[bool] = ContextVar("aelio_suppress", default=False)
_OPAQUE = re.compile(r"^[A-Za-z0-9_.:/@#+=-]{1,256}$")


class ScopeError(ValueError):
    pass


def validate_opaque(kind: str, value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ScopeError(f"{kind} must be a non-empty string")
    if not _OPAQUE.match(value):
        raise ScopeError(f"{kind} must be an opaque identifier (letters, digits, _.:/@#+=-, max 256)")
    if default_redact(value) != value:
        raise ScopeError(f"{kind} looks like it contains a secret or personal data; use an opaque identifier")
    return value


def current() -> Scope:
    return _SCOPE.get()


@contextlib.contextmanager
def _push(**changes: str | None) -> Iterator[None]:
    token = _SCOPE.set(replace(_SCOPE.get(), **changes))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def case(key: str) -> contextlib.AbstractContextManager[None]:
    return _push(case_key=validate_opaque("case key", key))


def session(session_id: str) -> contextlib.AbstractContextManager[None]:
    return _push(session_id=validate_opaque("session id", session_id))


def prompt(prompt_id: str, version: str | None = None) -> contextlib.AbstractContextManager[None]:
    validate_opaque("prompt id", prompt_id)
    if version is not None:
        validate_opaque("prompt version", version)
    return _push(prompt_id=prompt_id, prompt_version=version)


def suppressed() -> bool:
    return _SUPPRESS.get()


@contextlib.contextmanager
def suppress() -> Iterator[None]:
    token = _SUPPRESS.set(True)
    try:
        yield
    finally:
        _SUPPRESS.reset(token)
