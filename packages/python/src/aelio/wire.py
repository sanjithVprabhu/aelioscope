"""HTTP boundary adapters. Hot path: route match, references to bytes, timestamps. No parsing."""

from __future__ import annotations

import importlib
import threading
import time
import weakref
from contextvars import ContextVar
from typing import Any, Callable

from .cases import new_span_id
from .context import LAST_LLM, current, suppressed
from .providers import Route, detect_route
from .recorder import Job


class Capture:
    __slots__ = ("rt", "job", "_lock", "_done", "_natural", "__weakref__")

    def __init__(self, rt: Any, job: Job) -> None:
        self.rt = rt
        self.job = job
        self._lock = threading.Lock()
        self._done = False
        self._natural = False

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            if self._done or not chunk or self.job.truncated:
                return
            job = self.job
            room = max(0, self.rt.cfg.max_capture_bytes - job.nbytes)
            n = min(len(chunk), room)
            if not self.rt.reserve_bytes(n):
                job.truncated = True
                return
            if n:
                job.chunks.append((time.monotonic_ns(), bytes(chunk[:n])))
                job.nbytes += n
            if n < len(chunk):
                job.truncated = True

    def expire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.job.truncated = True
        self.finish()

    def mark_natural(self) -> None:
        self._natural = True

    def finish(self, *, exc: BaseException | None = None, cancelled: bool = False) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        job = self.job
        job.end_mono_ns = time.monotonic_ns()
        if exc is not None:
            job.exc_type = type(exc).__name__
        job.cancelled = cancelled and not self._natural
        self.rt.submit_capture(self)

    def abandon(self) -> None:
        self.finish(cancelled=True)


def _retry_header(request: Any) -> int | None:
    try:
        raw = request.headers.get("x-stainless-retry-count")
    except Exception:
        return None
    if raw is not None and raw.isdigit():
        return int(raw)
    return None


def begin(rt: Any, request: Any) -> Capture | None:
    if rt is None or suppressed() or not rt.accepting:
        return None
    url = request.url
    host = url.host
    port = url.port
    authority = (f"{host}:{port}" if port else host).lower()
    if authority == rt.cfg.endpoint_authority:
        return None
    route: Route | None = detect_route(request.method, url.scheme, host, port, url.path, rt.cfg.compatible_hosts, rt.cfg.path_prefixes)
    if route is None:
        return None
    rt.stats.add("observed_requests", 1)
    if not rt.admit_capture():
        return None
    try:
        body = request.content
    except Exception:
        body = None
    job = Job(
        route=route,
        start_wall_ns=time.time_ns(),
        start_mono_ns=time.monotonic_ns(),
        request_body=None,
        retry_attempt=_retry_header(request),
        scope=current(),
        max_capture_bytes=rt.cfg.max_capture_bytes,
        span_id=new_span_id(),
    )
    LAST_LLM.set(job.span_id)
    cap = Capture(rt, job)
    if body is not None:
        n = len(body)
        if n > rt.cfg.max_capture_bytes or not rt.reserve_bytes(n):
            job.truncated = True
        else:
            job.request_body = body
            job.nbytes = n
    rt.track_active(cap)
    return cap


def attach(rt: Any, cap: Capture, response: Any, lib: Any) -> None:
    job = cap.job
    job.status = response.status_code
    job.content_type = response.headers.get("content-type", "")
    job.content_encoding = response.headers.get("content-encoding")
    if hasattr(response, "_content"):
        job.decoded = True
        cap.feed(response._content)
        cap.mark_natural()
        cap.finish()
        return
    job.decoded = False
    stream = response.stream
    if isinstance(stream, lib.SyncByteStream):
        response.stream = _tee_classes(lib)[0](stream, cap)
    elif isinstance(stream, lib.AsyncByteStream):
        response.stream = _tee_classes(lib)[1](stream, cap)
    else:
        cap.finish()
        return
    weakref.finalize(response, cap.abandon)


_TEE_CACHE: dict[int, tuple[type, type]] = {}


def _tee_classes(lib: Any) -> tuple[type, type]:
    cached = _TEE_CACHE.get(id(lib))
    if cached:
        return cached

    class TeeSync(lib.SyncByteStream):  # type: ignore[misc, name-defined]
        def __init__(self, inner: Any, cap: Capture) -> None:
            self._inner = inner
            self._cap = cap

        def __iter__(self) -> Any:
            cap = self._cap
            try:
                for chunk in self._inner:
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
                self._inner.close()
            finally:
                self._cap.finish(cancelled=True)

    class TeeAsync(lib.AsyncByteStream):  # type: ignore[misc, name-defined]
        def __init__(self, inner: Any, cap: Capture) -> None:
            self._inner = inner
            self._cap = cap

        async def __aiter__(self) -> Any:
            cap = self._cap
            try:
                async for chunk in self._inner:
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

        async def aclose(self) -> None:
            try:
                await self._inner.aclose()
            finally:
                self._cap.finish(cancelled=True)

    _TEE_CACHE[id(lib)] = (TeeSync, TeeAsync)
    return TeeSync, TeeAsync


# ---------------------------------------------------------------------------
# Patching

_MARK = "__aelio_wrapped__"
_IN_SEND: ContextVar[bool] = ContextVar("aelio_in_send", default=False)


def _make_sync(orig: Callable[..., Any], lib: Any, get_rt: Callable[[], Any]) -> Callable[..., Any]:
    def send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        rt = get_rt()
        cap = None
        if rt is not None and not _IN_SEND.get():
            try:
                cap = begin(rt, request)
            except Exception:
                rt.stats.add("internal_errors", 1)
        if cap is None:
            return orig(self, request, *args, **kwargs)
        token = _IN_SEND.set(True)
        try:
            response = orig(self, request, *args, **kwargs)
        except BaseException as exc:
            try:
                cap.finish(exc=exc)
            except Exception:
                rt.stats.add("internal_errors", 1)
            raise
        finally:
            _IN_SEND.reset(token)
        try:
            attach(rt, cap, response, lib)
        except Exception:
            rt.stats.add("internal_errors", 1)
            try:
                cap.finish(cancelled=True)
            except Exception:
                rt.stats.add("internal_errors", 1)
        return response

    setattr(send, _MARK, orig)
    send.__wrapped__ = orig  # type: ignore[attr-defined]
    return send


def _make_async(orig: Callable[..., Any], lib: Any, get_rt: Callable[[], Any]) -> Callable[..., Any]:
    async def send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        rt = get_rt()
        cap = None
        if rt is not None and not _IN_SEND.get():
            try:
                cap = begin(rt, request)
            except Exception:
                rt.stats.add("internal_errors", 1)
        if cap is None:
            return await orig(self, request, *args, **kwargs)
        token = _IN_SEND.set(True)
        try:
            response = await orig(self, request, *args, **kwargs)
        except BaseException as exc:
            try:
                cap.finish(exc=exc)
            except Exception:
                rt.stats.add("internal_errors", 1)
            raise
        finally:
            _IN_SEND.reset(token)
        try:
            attach(rt, cap, response, lib)
        except Exception:
            rt.stats.add("internal_errors", 1)
            try:
                cap.finish(cancelled=True)
            except Exception:
                rt.stats.add("internal_errors", 1)
        return response

    setattr(send, _MARK, orig)
    send.__wrapped__ = orig  # type: ignore[attr-defined]
    return send


class Patcher:
    """Installs reversible hooks; restores only functions it still owns."""

    LIBS = ("httpx2", "httpx")

    def __init__(self, get_rt: Callable[[], Any]) -> None:
        self.get_rt = get_rt
        self.installed: list[tuple[type, str, Callable[..., Any], Callable[..., Any]]] = []

    def install(self) -> list[str]:
        names = []
        for name in self.LIBS:
            try:
                lib = importlib.import_module(name)
            except ImportError:
                continue
            for cls_name, maker in (("Client", _make_sync), ("AsyncClient", _make_async)):
                cls = getattr(lib, cls_name, None)
                if cls is None:
                    continue
                current_fn = cls.__dict__.get("send")
                if current_fn is None or getattr(current_fn, _MARK, None) is not None:
                    continue
                wrapper = maker(current_fn, lib, self.get_rt)
                cls.send = wrapper
                self.installed.append((cls, "send", current_fn, wrapper))
            names.append(name)
        return names

    def uninstall(self) -> None:
        for cls, attr, orig, wrapper in reversed(self.installed):
            if cls.__dict__.get(attr) is wrapper:
                setattr(cls, attr, orig)
        self.installed.clear()
