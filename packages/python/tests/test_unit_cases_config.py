"""Case tracker, scopes and configuration unit tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import aelio
from aelio.cases import CaseTracker, PendingTool
from aelio.config import ConfigError, build_config
from aelio.context import ScopeError, current

CONFIG_FIX = json.loads((Path(__file__).resolve().parents[3] / "contracts/fixtures/config.json").read_text("utf-8"))


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _assign(t: CaseTracker, **kw):
    base = dict(explicit_case_id=None, scope="s", fingerprint="fp", retry_attempt=None, previous_response_id=None, parent=None)
    base.update(kw)
    return t.assign(**base)


def test_precedence_new_prefix_ambiguous():
    t = CaseTracker(clock=Clock())
    a = _assign(t)
    assert a.source == "new" and a.confidence == 1.0
    t.register_success(scope="s", case_id=a.case_id, fingerprint="fp", chain_selves=["h_1"], response_id="r1")
    assert _assign(t, parent="h_1").case_id == a.case_id
    assert _assign(t, previous_response_id="r1").source == "response_chain"
    b = _assign(t, fingerprint="fp2")
    t.register_success(scope="s", case_id=b.case_id, fingerprint="fp2", chain_selves=["h_1"], response_id=None)
    amb = _assign(t, parent="h_1")
    assert amb.source == "ambiguous" and amb.confidence == 0.0 and amb.case_id not in (a.case_id, b.case_id)


@pytest.mark.ac("AC-LIF-04")
def test_shared_chain_head_stays_bounded_and_ambiguous():
    t = CaseTracker(clock=Clock())
    for i in range(5000):
        t.register_success(scope="s", case_id=f"{i:032x}", fingerprint="fp", chain_selves=["h_shared"], response_id="r_shared")
    assert len(t.chains.get(("s", "h_shared"))) == 2 and len(t.responses.get(("s", "r_shared"))) == 2
    assert t.chains.bytes == 576 + 96 * 2
    assert _assign(t, parent="h_shared").source == "ambiguous"
    assert _assign(t, previous_response_id="r_shared").source == "ambiguous"


@pytest.mark.ac("AC-CAS-03")
def test_unknown_previous_response_is_unmatched():
    t = CaseTracker(clock=Clock())
    a = _assign(t, previous_response_id="resp_unknown")
    assert a.source == "unmatched_continuation" and a.confidence == 0.6


@pytest.mark.ac("AC-CAS-05")
def test_retry_unique_vs_simultaneous_and_scope_isolation():
    clock = Clock()
    t = CaseTracker(clock=clock)
    a = _assign(t)
    t.register_failure(fingerprint="fp", case_id=a.case_id)
    r = _assign(t, retry_attempt=1)
    assert (r.source, r.confidence, r.case_id) == ("retry", 1.0, a.case_id)
    assert _assign(t, retry_attempt=0).confidence == 0.9
    assert _assign(t, fingerprint="other").source == "new"
    t.register_failure(fingerprint="fp", case_id="f" * 32)
    assert _assign(t).source == "ambiguous"
    clock.t += 121
    assert _assign(t).source == "new"
    assert _assign(t, parent="h_x", scope="other").source == "unmatched_continuation"


@pytest.mark.ac("AC-TOL-02", "AC-TOL-03")
def test_pending_tools_keyed_by_case_and_ttl():
    clock = Clock()
    t = CaseTracker(clock=clock, tool_ttl_s=300)
    t.add_pending(PendingTool("a" * 32, "1" * 16, "call_1", "f", "c_m1", 1))
    t.add_pending(PendingTool("b" * 32, "2" * 16, "call_1", "f", "c_m2", 1))
    closed = t.match_results("a" * 32, {"c_m1"}, [("call_1", "c_r", None)])
    assert [c[0].case_id for c in closed] == ["a" * 32]
    assert t.match_results("a" * 32, {"c_m2"}, [("call_1", "c_r", None)]) == []
    clock.t += 301
    expired = t.expired_tools()
    assert [(e[0].case_id, e[1]) for e in expired] == [("b" * 32, "ttl_expired")]
    assert t.expired_tools() == []


@pytest.mark.ac("AC-CAS-01")
def test_nested_scopes_restore_and_isolate():
    with aelio.case("ticket-1"):
        with aelio.session("conv-9"):
            with aelio.prompt("weather-policy", "v1"):
                s = current()
                assert (s.case_key, s.session_id, s.prompt_id, s.prompt_version) == ("ticket-1", "conv-9", "weather-policy", "v1")
            with pytest.raises(RuntimeError):
                with aelio.case("ticket-2"):
                    raise RuntimeError("boom")
            assert current().case_key == "ticket-1"
    assert current().case_key is None

    async def worker(key: str) -> str | None:
        with aelio.case(key):
            await asyncio.sleep(0.01)
            return current().case_key

    async def main() -> list[str | None]:
        return await asyncio.gather(*(worker(f"k{i}") for i in range(5)))

    assert asyncio.run(main()) == [f"k{i}" for i in range(5)]


@pytest.mark.ac("AC-PRI-04")
def test_scope_rejects_pii_keys():
    for bad in ("alice@example.com", "sk-proj-abcdefghijklmnopqrstuvwx", "has space", ""):
        with pytest.raises(ScopeError):
            aelio.case(bad)


@pytest.mark.ac("AC-CFG-01")
@pytest.mark.parametrize("case", CONFIG_FIX["invalid"], ids=[c["name"] for c in CONFIG_FIX["invalid"]])
def test_invalid_config(case, monkeypatch):
    for v in CONFIG_FIX["env"].values():
        monkeypatch.delenv(v, raising=False)
    with pytest.raises(ConfigError) as ei:
        build_config(**case["options"])
    assert case["error"].lower() in str(ei.value).lower()
    assert "sandbox-aelio-key" not in str(ei.value)


@pytest.mark.ac("AC-CFG-01")
def test_config_defaults_and_precedence(monkeypatch):
    monkeypatch.setenv("AELIO_API_KEY", "env-key")
    monkeypatch.setenv("AELIO_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("AELIO_SERVICE_NAME", "env-svc")
    monkeypatch.setenv("AELIO_CAPTURE_CONTENT", "0")
    cfg = build_config(service_name="explicit-svc")
    d = CONFIG_FIX["defaults"]
    assert cfg.service_name == "explicit-svc" and cfg.capture_content is False and cfg.api_key == "env-key"
    assert (cfg.queue_size, cfg.queue_bytes, cfg.max_capture_bytes, cfg.max_export_attempts) == (d["queue_size"], d["queue_bytes"], d["max_capture_bytes"], d["max_export_attempts"])
    assert cfg.path_prefixes == tuple(d["path_prefixes"]) and cfg.redaction_policy == d["redaction_policy"]
    assert "env-key" not in repr(cfg)
    monkeypatch.setenv("AELIO_CAPTURE_CONTENT", "yes")
    with pytest.raises(ConfigError):
        build_config()
