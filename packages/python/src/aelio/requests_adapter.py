"""Optional `requests` boundary adapter. Activate explicitly after init::

    aelio.init(...)
    aelio.instrument_requests()

Hooks `requests.Session.send`. Bytes are observed as the application consumes the decoded body
(`.content`, `.json()`, `.text`, `.iter_content()`, `.iter_lines()`); urllib3-internal retries that
never cross `Session.send` are not individually visible.
"""

from __future__ import annotations

import weakref
from typing import Any
from urllib.parse import urlsplit

from .wire import _IN_SEND, _MARK, Capture, begin


class _URL:
    __slots__ = ("scheme", "host", "port", "path")

    def __init__(self, url: str) -> None:
        u = urlsplit(url)
        self.scheme = u.scheme
        self.host = u.hostname or ""
        self.port = u.port
        self.path = u.path or "/"


class _Req:
    """Presents a PreparedRequest through the attributes `wire.begin` reads."""

    __slots__ = ("method", "url", "headers", "content")

    def __init__(self, prepared: Any) -> None:
        self.method = (prepared.method or "GET").upper()
        self.url = _URL(prepared.url or "")
        self.headers = prepared.headers
        body = prepared.body
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.content = body if isinstance(body, (bytes, bytearray)) else None


class _RawTee:
    """Delegating proxy over urllib3's response that tees decoded stream chunks into a capture."""

    def __init__(self, raw: Any, cap: Capture) -> None:
        self._raw = raw
        self._cap = cap

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    def stream(self, amt: int = 2**16, decode_content: bool | None = None) -> Any:
        cap = self._cap
        try:
            for chunk in self._raw.stream(amt, decode_content=decode_content):
                try:
                    cap.feed(chunk)
                except Exception:
                    cap.rt.stats.add("internal_errors", 1)
                yield chunk
            cap.mark_natural()
        except GeneratorExit:
            raise
        except BaseException as exc:
            cap.finish(exc=exc)
            raise
        finally:
            if cap._natural:
                cap.finish()

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            self._cap.finish(cancelled=True)


def _make_send(orig: Any, get_rt: Any) -> Any:
    def send(self: Any, request: Any, **kwargs: Any) -> Any:
        rt = get_rt()
        cap = None
        if rt is not None and not _IN_SEND.get():
            try:
                cap = begin(rt, _Req(request))
            except Exception:
                rt.stats.add("internal_errors", 1)
        if cap is None:
            return orig(self, request, **kwargs)
        token = _IN_SEND.set(True)
        try:
            response = orig(self, request, **kwargs)
        except BaseException as exc:
            try:
                cap.finish(exc=exc)
            except Exception:
                rt.stats.add("internal_errors", 1)
            raise
        finally:
            _IN_SEND.reset(token)
        try:
            _attach(cap, response)
        except Exception:
            rt.stats.add("internal_errors", 1)
        return response

    setattr(send, _MARK, orig)
    send.__wrapped__ = orig  # type: ignore[attr-defined]
    return send


def _attach(cap: Capture, response: Any) -> None:
    job = cap.job
    job.status = response.status_code
    job.content_type = response.headers.get("content-type", "")
    job.content_encoding = None
    job.decoded = True
    if response._content_consumed and isinstance(response._content, bytes):
        cap.feed(response._content)
        cap.mark_natural()
        cap.finish()
        return
    if response.raw is None or not hasattr(response.raw, "stream"):
        cap.finish()
        return
    response.raw = _RawTee(response.raw, cap)
    weakref.finalize(response, cap.abandon)


def instrument_requests() -> bool:
    """Patch requests.Session.send for the active runtime. Returns False if requests is absent."""
    from .runtime import get_runtime

    try:
        import requests
    except ImportError:
        return False
    rt = get_runtime()
    if rt is None:
        raise RuntimeError("call aelio.init() before instrument_requests()")
    cls = requests.Session
    current = cls.__dict__.get("send")
    if current is None or getattr(current, _MARK, None) is not None:
        return True
    wrapper = _make_send(current, get_runtime)
    cls.send = wrapper
    if rt.patcher is not None:
        rt.patcher.installed.append((cls, "send", current, wrapper))
    return True
