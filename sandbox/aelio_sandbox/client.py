"""Test client for the sandbox collector and mock provider (loopback HTTP, proxy-free)."""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Callable

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(method: str, url: str, payload: Any = None, timeout: float = 5.0) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"null")


def wait_until(pred: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


class CollectorClient:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def healthz(self) -> Any:
        return http_json("GET", f"{self.base}/healthz")

    def reset(self) -> int:
        return http_json("POST", f"{self.base}/debug/reset", {})["epoch"]

    def faults(self, *faults: dict[str, Any]) -> Any:
        return http_json("POST", f"{self.base}/debug/faults", {"faults": list(faults)})

    def summary(self, service: str | None = None) -> dict[str, Any]:
        q = f"?service={service}" if service else ""
        return http_json("GET", f"{self.base}/debug/summary{q}")

    def spans(self, service: str | None = None) -> list[dict[str, Any]]:
        q = f"&service={service}" if service else ""
        return http_json("GET", f"{self.base}/debug/records?kind=spans&limit=100000{q}")["items"]

    def contents(self) -> list[dict[str, Any]]:
        return http_json("GET", f"{self.base}/debug/records?kind=contents&limit=100000")["items"]

    def llm(self, service: str | None = None) -> list[dict[str, Any]]:
        return [s for s in self.spans(service) if s["attributes"]["aelio.span.kind"] == "llm"]

    def tools(self, service: str | None = None) -> list[dict[str, Any]]:
        return [s for s in self.spans(service) if s["attributes"]["aelio.span.kind"] == "tool"]

    def message(self, h: str) -> dict[str, Any] | None:
        for c in self.contents():
            if c["hash"] == h:
                return json.loads(c["body"])
        return None

    def missing_content(self) -> list[str]:
        return self.summary()["missing_content"]

    def hash_conflicts(self) -> list[Any]:
        return self.summary()["hash_conflicts"]

    def wait_reconciled(self, timeout: float = 5.0) -> dict[str, Any]:
        state: dict[str, Any] = {}

        def ok() -> bool:
            state["s"] = self.summary()
            return not state["s"]["missing_content"] and not state["s"]["link_errors"]

        wait_until(ok, timeout)
        return state["s"]

    def assert_clean(self) -> dict[str, Any]:
        s = self.wait_reconciled()
        problems = {k: s[k] for k in ("validation_errors", "hash_conflicts", "span_conflicts", "missing_content", "link_errors") if s[k]}
        assert not problems, json.dumps(problems, indent=2)[:4000]
        return s


class MockClient:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/").removesuffix("/v1")

    def scenario(self, name: str, **options: Any) -> Any:
        return http_json("POST", f"{self.base}/debug/scenario", {"scenario": name, "options": options})

    def requests(self) -> list[dict[str, Any]]:
        return http_json("GET", f"{self.base}/debug/requests")["requests"]
