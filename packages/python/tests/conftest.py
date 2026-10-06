"""Loopback sandbox fixtures: in-process collector and mock provider, per-test SDK lifecycle."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Iterator

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "sandbox/agents"))

import aelio  # noqa: E402
from aelio_sandbox.client import CollectorClient, MockClient  # noqa: E402
from aelio_sandbox.collector import Collector  # noqa: E402
from aelio_sandbox.mock_provider import MockProvider  # noqa: E402

PROVIDER_KEY = "sandbox-provider-key"
AELIO_KEY = "sandbox-aelio-key"


@pytest.fixture(scope="session")
def collector() -> Iterator[Collector]:
    c = Collector().start()
    yield c
    c.stop()


@pytest.fixture(scope="session")
def mock() -> Iterator[MockProvider]:
    m = MockProvider().start()
    yield m
    m.stop()


class Sandbox:
    def __init__(self, collector: Collector, mock: MockProvider) -> None:
        self.collector = collector
        self.mock = mock
        self.c = CollectorClient(collector.url)
        self.m = MockClient(mock.base_url)
        self.c.reset()
        self.m.scenario("weather-two-cities")

    def init(self, **kw: Any) -> Any:
        opts: dict[str, Any] = dict(
            api_key=AELIO_KEY,
            endpoint=self.collector.url,
            service_name="pytest-python",
            environment="sandbox",
            compatible_hosts=[self.mock.authority],
            schedule_delay_ms=20,
            export_timeout_s=2.0,
        )
        opts.update(kw)
        return aelio.init(**opts)

    def scenario(self, name: str, **options: Any) -> None:
        self.m.scenario(name, **options)

    def openai(self, **kw: Any) -> Any:
        import openai

        return openai.OpenAI(api_key=PROVIDER_KEY, base_url=self.mock.base_url, max_retries=kw.pop("max_retries", 0), **kw)

    def aopenai(self, **kw: Any) -> Any:
        import openai

        return openai.AsyncOpenAI(api_key=PROVIDER_KEY, base_url=self.mock.base_url, max_retries=kw.pop("max_retries", 0), **kw)

    def anthropic(self, **kw: Any) -> Any:
        import anthropic

        return anthropic.Anthropic(api_key=PROVIDER_KEY, base_url=self.mock.base_url.removesuffix("/v1"), max_retries=kw.pop("max_retries", 0), **kw)

    def aanthropic(self, **kw: Any) -> Any:
        import anthropic

        return anthropic.AsyncAnthropic(api_key=PROVIDER_KEY, base_url=self.mock.base_url.removesuffix("/v1"), max_retries=kw.pop("max_retries", 0), **kw)

    def flush(self) -> Any:
        res = aelio.flush(timeout_s=10.0)
        assert res.completed, res
        return res

    @staticmethod
    def agent_env(api: str, scenario: str = "weather-two-cities", stream: bool = False) -> Any:
        return types.SimpleNamespace(api=api, scenario=scenario, stream=stream, history_out=None, history_in=None)


@pytest.fixture
def sb(collector: Collector, mock: MockProvider) -> Iterator[Sandbox]:
    aelio.shutdown(timeout_s=2.0)
    s = Sandbox(collector, mock)
    yield s
    aelio.shutdown(timeout_s=5.0)
