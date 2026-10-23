"""Explicit case/session/prompt scopes propagated with contextvars."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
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
    workflow: str | None = None
    step_parent: str | None = None
    user_hash: str | None = None  # keyed hash of the end user's id; the raw id is never kept  # span id of the enclosing aelio.step(), if any


_SCOPE: ContextVar[Scope] = ContextVar("aelio_scope", default=Scope())
_SUPPRESS: ContextVar[bool] = ContextVar("aelio_suppress", default=False)
# Span id of the last LLM call made in this context; a later app-run tool step links to it (aelio.tool.requested_by).
LAST_LLM: ContextVar[str | None] = ContextVar("aelio_last_llm", default=None)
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


def workflow(name: str) -> contextlib.AbstractContextManager[None]:
    """Attribute everything inside to a feature (a workflow declared in init(workflows=...) or any opaque name)."""
    return _push(workflow=validate_opaque("workflow name", name))


USER_HASH_VERSION = "aelio.user.v1:"


def user_hash(key: str, user_id: str) -> str:
    """HMAC-SHA256 of the user id under the service's secret key; stable per user, unreadable without the key."""
    return "u_" + hmac.new(key.encode("utf-8"), (USER_HASH_VERSION + user_id).encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def user(user_id: str) -> contextlib.AbstractContextManager[None]:
    """Attribute everything inside to one end user, for repeat-contact and per-user views. Requires user_hash_key."""
    from .config import ConfigError  # noqa: PLC0415
    from .runtime import get_runtime  # noqa: PLC0415

    if not isinstance(user_id, str) or not user_id or len(user_id) > 1024:
        raise ScopeError("user id must be a non-empty string of at most 1024 characters")
    rt = get_runtime()
    key = rt.cfg.user_hash_key if rt is not None else None
    if not key:
        raise ConfigError("aelio.user() needs aelio.init(user_hash_key=...) (or AELIO_USER_HASH_KEY): user ids are only sent as keyed hashes")
    return _push(user_hash=user_hash(key, user_id))


def suppressed() -> bool:
    return _SUPPRESS.get()


@contextlib.contextmanager
def suppress() -> Iterator[None]:
    token = _SUPPRESS.set(True)
    try:
        yield
    finally:
        _SUPPRESS.reset(token)
