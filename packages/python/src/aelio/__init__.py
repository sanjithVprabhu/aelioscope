"""Aelio instrumentation SDK for Python.

Initialize before constructing provider clients::

    import aelio
    aelio.init(api_key=..., endpoint=..., service_name=...)
"""

from ._version import __version__
from .config import ConfigError, Workflow
from .context import ScopeError, case, prompt, session, user, workflow
from .requests_adapter import instrument_requests
from .runtime import FlushResult, aflush, ashutdown, flush, init, shutdown, stats
from .policy import Blocked, PolicyError
from .steps import Step, step

__all__ = [
    "__version__",
    "ConfigError",
    "FlushResult",
    "ScopeError",
    "aflush",
    "ashutdown",
    "case",
    "flush",
    "init",
    "instrument_requests",
    "prompt",
    "session",
    "shutdown",
    "stats",
    "Step",
    "step",
    "Workflow",
    "workflow",
    "user",
    "Blocked",
    "PolicyError",
]
