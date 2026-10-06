"""Incremental Server-Sent Events parser tolerant of arbitrary chunk boundaries."""

from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class SSEEvent:
    event: str
    data: str
    ts_ns: int


class SSEParser:
    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buf = ""
        self._event = ""
        self._data: list[str] = []
        self._has_data = False
        self._pending_cr = False

    def feed(self, chunk: bytes, ts_ns: int) -> list[SSEEvent]:
        return self._consume(self._decoder.decode(chunk), ts_ns)

    def close(self, ts_ns: int) -> list[SSEEvent]:
        """Flush decoder. An unterminated trailing event is discarded per the SSE spec."""
        self._consume(self._decoder.decode(b"", final=True), ts_ns)
        return []

    def _consume(self, text: str, ts_ns: int) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        if self._pending_cr and text.startswith("\n"):
            text = text[1:]
        self._pending_cr = False
        self._buf += text
        while True:
            idx_n = self._buf.find("\n")
            idx_r = self._buf.find("\r")
            if idx_n < 0 and idx_r < 0:
                break
            if idx_r >= 0 and (idx_n < 0 or idx_r < idx_n):
                line = self._buf[:idx_r]
                if idx_r + 1 < len(self._buf):
                    skip = 2 if self._buf[idx_r + 1] == "\n" else 1
                else:
                    skip = 1
                    self._pending_cr = True
                self._buf = self._buf[idx_r + skip :]
            else:
                line = self._buf[:idx_n]
                self._buf = self._buf[idx_n + 1 :]
            ev = self._line(line, ts_ns)
            if ev is not None:
                events.append(ev)
        return events

    def _line(self, line: str, ts_ns: int) -> SSEEvent | None:
        if line == "":
            if not self._has_data:
                self._event = ""
                return None
            ev = SSEEvent(self._event or "message", "\n".join(self._data), ts_ns)
            self._event, self._data, self._has_data = "", [], False
            return ev
        if line.startswith(":"):
            return None
        name, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if name == "data":
            self._data.append(value)
            self._has_data = True
        elif name == "event":
            self._event = value
        return None
