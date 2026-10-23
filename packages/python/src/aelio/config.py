"""Immutable SDK configuration: explicit arguments > environment > defaults."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

SANDBOX_KEYS = frozenset({"sandbox-aelio-key", "sandbox-provider-key"})
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


class ConfigError(ValueError):
    """Invalid configuration supplied to aelio.init()."""


@dataclass(frozen=True)
class Workflow:
    """A feature: the tools that make it up and the tool whose delivery is its outcome."""

    name: str
    tools: tuple[str, ...]
    terminal: str
    reply: tuple[str, ...] = ()  # tools that deliver something to the user


_FIELD = __import__("re").compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _tool_values(raw: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Allowlist of argument fields copied into aelio.tool.values: {tool: [field, ...]}."""
    from .context import ScopeError, validate_opaque  # noqa: PLC0415

    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError("tool_values must be a mapping of tool name to a list of argument field names")
    out = []
    for tool, fields in raw.items():
        try:
            validate_opaque("tool name", tool)
        except ScopeError as exc:
            raise ConfigError(str(exc)) from None
        if not isinstance(fields, (list, tuple)) or not fields or not all(isinstance(f, str) and _FIELD.match(f) for f in fields) or len(set(fields)) != len(fields):
            raise ConfigError(f"tool_values[{tool!r}] must be a non-empty list of distinct field names (letters, digits, _)")
        out.append((tool, tuple(fields)))
    return tuple(sorted(out))


def _policy_path(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not os.path.isfile(raw):
        raise ConfigError("policy must be the path of an existing constraints.yaml file")
    return os.path.abspath(raw)


def _user_hash_key(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or len(raw) < 16:
        raise ConfigError("user_hash_key must be a secret string of at least 16 characters")
    return raw


def _workflows(raw: Any) -> tuple[Workflow, ...]:
    from .context import ScopeError, validate_opaque  # noqa: PLC0415

    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("workflows must be a list of {name, tools, terminal}")
    out: list[Workflow] = []
    for w in raw:
        if isinstance(w, Workflow):
            w = {"name": w.name, "tools": list(w.tools), "terminal": w.terminal, "reply": list(w.reply)}
        if not isinstance(w, dict) or not {"name", "tools", "terminal"} <= set(w) <= {"name", "tools", "terminal", "reply"}:
            raise ConfigError("each workflow must be a dict with name, tools, terminal and optionally reply")
        try:
            name = validate_opaque("workflow name", w["name"])
            tools = tuple(validate_opaque("workflow tool", t) for t in (w["tools"] if isinstance(w["tools"], (list, tuple)) else ()))
        except ScopeError as exc:
            raise ConfigError(str(exc)) from None
        if not tools or len(set(tools)) != len(tools):
            raise ConfigError(f"workflow {name!r} needs a non-empty list of distinct tool names")
        if w["terminal"] not in tools:
            raise ConfigError(f"workflow {name!r}: terminal must be one of its tools")
        reply = w.get("reply") or []
        if not isinstance(reply, (list, tuple)) or len(set(reply)) != len(reply) or any(t not in tools for t in reply):
            raise ConfigError(f"workflow {name!r}: reply must be a list of distinct tools of the workflow")
        if any(o.name == name for o in out):
            raise ConfigError(f"workflow {name!r} is declared twice")
        out.append(Workflow(name, tools, w["terminal"], tuple(reply)))
    return tuple(out)


def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    low = raw.strip().lower()
    if low in ("true", "1"):
        return True
    if low in ("false", "0"):
        return False
    raise ConfigError(f"{name} must be one of true/false/1/0")


def _nonneg(name: str, v: Any, *, integer: bool = False, positive: bool = False) -> Any:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"{name} must be a number")
    if not math.isfinite(v) or v < 0 or (positive and v == 0):
        raise ConfigError(f"{name} must be a finite {'positive' if positive else 'non-negative'} number")
    if integer and int(v) != v:
        raise ConfigError(f"{name} must be an integer")
    return int(v) if integer else float(v)


def is_loopback(host: str | None) -> bool:
    return (host or "").lower() in _LOOPBACK


@dataclass(frozen=True)
class Config:
    api_key: str = field(repr=False)
    endpoint: str
    service_name: str
    service_version: str | None
    environment: str | None
    capture_content: bool
    redact: Any = field(compare=False, repr=False)
    redaction_policy: str
    compatible_hosts: frozenset[str]
    path_prefixes: tuple[str, ...]
    queue_size: int
    queue_bytes: int
    max_capture_bytes: int
    schedule_delay_ms: float
    export_timeout_s: float
    retry_ttl_s: float
    pending_tool_ttl_s: float
    max_export_attempts: int
    workflows: tuple[Workflow, ...] = ()
    user_hash_key: str | None = field(default=None, repr=False)
    tool_values: tuple[tuple[str, tuple[str, ...]], ...] = ()
    policy: str | None = None
    span_exporter: Any = field(default=None, compare=False, repr=False)
    log_exporter: Any = field(default=None, compare=False, repr=False)
    clock: Callable[[], float] | None = field(default=None, compare=False, repr=False)

    @property
    def endpoint_authority(self) -> str:
        return urlsplit(self.endpoint).netloc.lower()

    def identity(self) -> tuple[Any, ...]:
        """Comparable identity for repeated-init detection (credentials compared, never printed)."""
        return (
            self.api_key, self.endpoint, self.service_name, self.service_version, self.environment,
            self.capture_content, self.redaction_policy, id(self.redact) if callable(self.redact) else self.redact,
            self.compatible_hosts, self.path_prefixes, self.queue_size, self.queue_bytes, self.max_capture_bytes,
            self.schedule_delay_ms, self.export_timeout_s, self.retry_ttl_s, self.pending_tool_ttl_s,
            self.max_export_attempts, self.workflows, self.user_hash_key, self.tool_values, self.policy, id(self.span_exporter), id(self.log_exporter),
        )


_UNSET: Any = object()


def build_config(
    *,
    api_key: str | None = None,
    endpoint: str | None = None,
    service_name: str | None = None,
    service_version: str | None = None,
    environment: str | None = None,
    capture_content: bool | None = None,
    redact: Any = _UNSET,
    redaction_policy: str | None = None,
    compatible_hosts: list[str] | tuple[str, ...] | None = None,
    path_prefixes: list[str] | tuple[str, ...] | None = None,
    queue_size: int = 1024,
    queue_bytes: int = 64 << 20,
    max_capture_bytes: int = 4 << 20,
    schedule_delay_ms: float = 200,
    export_timeout_s: float = 5.0,
    retry_ttl_s: float = 120.0,
    pending_tool_ttl_s: float = 300.0,
    max_export_attempts: int = 3,
    workflows: Any = None,
    user_hash_key: str | None = None,
    tool_values: Any = None,
    policy: str | None = None,
    span_exporter: Any = None,
    log_exporter: Any = None,
    clock: Callable[[], float] | None = None,
) -> Config:
    key = api_key if api_key is not None else os.environ.get("AELIO_API_KEY")
    if not key or not isinstance(key, str):
        raise ConfigError("api_key is required (argument or AELIO_API_KEY)")
    ep = endpoint if endpoint is not None else os.environ.get("AELIO_ENDPOINT")
    if not ep or not isinstance(ep, str):
        raise ConfigError("endpoint is required (argument or AELIO_ENDPOINT); there is no default ingest URL")
    parts = urlsplit(ep)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError("endpoint must be an absolute http(s) URL")
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError("endpoint must not contain credentials, query or fragment")
    path = parts.path.rstrip("/")
    if path.endswith("/v1/traces") or path.endswith("/v1/logs"):
        raise ConfigError("endpoint is a base URL; do not include /v1/traces or /v1/logs")
    loop = is_loopback(parts.hostname)
    if parts.scheme == "http" and not loop:
        raise ConfigError("plain http endpoints are only allowed for loopback sandbox collectors")
    if key in SANDBOX_KEYS and not loop:
        raise ConfigError("sandbox credentials may only be used with a loopback endpoint")
    ep = f"{parts.scheme}://{parts.netloc}{path}"

    svc = service_name or os.environ.get("AELIO_SERVICE_NAME") or "unknown_service"
    ver = service_version if service_version is not None else (os.environ.get("AELIO_SERVICE_VERSION") or None)
    env = environment if environment is not None else (os.environ.get("AELIO_ENVIRONMENT") or None)
    for name, v in (("service_name", svc), ("service_version", ver), ("environment", env)):
        if v is not None and (not isinstance(v, str) or len(v) > 256):
            raise ConfigError(f"{name} must be a string of at most 256 characters")
    cc = capture_content if capture_content is not None else _env_bool("AELIO_CAPTURE_CONTENT")
    if cc is None:
        cc = True
    if not isinstance(cc, bool):
        raise ConfigError("capture_content must be a bool")

    if redact is _UNSET:
        redact = "default"
    if redact == "default":
        rpolicy = redaction_policy or "default-v1"
    elif redact is None:
        rpolicy = redaction_policy or "none"
    elif callable(redact):
        if not redaction_policy:
            raise ConfigError("a custom redact callable requires a versioned redaction_policy name")
        rpolicy = redaction_policy
    else:
        raise ConfigError("redact must be 'default', None or a callable")

    hosts = []
    for h in compatible_hosts or ():
        if not isinstance(h, str) or not h or "/" in h or " " in h:
            raise ConfigError("compatible_hosts entries must be host or host:port strings")
        hosts.append(h.lower())
    prefixes = tuple(path_prefixes) if path_prefixes is not None else ("/v1",)
    for p in prefixes:
        if not isinstance(p, str) or not p.startswith("/"):
            raise ConfigError("path_prefixes entries must start with '/'")
    if clock is not None and not callable(clock):
        raise ConfigError("clock must be callable")

    return Config(
        api_key=key,
        endpoint=ep,
        service_name=svc,
        service_version=ver,
        environment=env,
        capture_content=cc,
        redact=redact,
        redaction_policy=rpolicy,
        compatible_hosts=frozenset(hosts),
        path_prefixes=prefixes,
        queue_size=_nonneg("queue_size", queue_size, integer=True, positive=True),
        queue_bytes=_nonneg("queue_bytes", queue_bytes, integer=True, positive=True),
        max_capture_bytes=_nonneg("max_capture_bytes", max_capture_bytes, integer=True, positive=True),
        schedule_delay_ms=_nonneg("schedule_delay_ms", schedule_delay_ms),
        export_timeout_s=_nonneg("export_timeout_s", export_timeout_s, positive=True),
        retry_ttl_s=_nonneg("retry_ttl_s", retry_ttl_s),
        pending_tool_ttl_s=_nonneg("pending_tool_ttl_s", pending_tool_ttl_s),
        max_export_attempts=_nonneg("max_export_attempts", max_export_attempts, integer=True, positive=True),
        workflows=_workflows(workflows),
        tool_values=_tool_values(tool_values),
        policy=_policy_path(policy if policy is not None else os.environ.get("AELIO_POLICY")),
        user_hash_key=_user_hash_key(user_hash_key if user_hash_key is not None else os.environ.get("AELIO_USER_HASH_KEY")),
        span_exporter=span_exporter,
        log_exporter=log_exporter,
        clock=clock,
    )
