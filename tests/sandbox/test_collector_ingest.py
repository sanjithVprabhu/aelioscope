"""Collector ingest records: D3 (received vs mapped records) and S3 (last ingest, ingest errors), live and persisted."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as trace_svc
from opentelemetry.proto.common.v1 import common_pb2
from opentelemetry.proto.trace.v1 import trace_pb2

from aelio_sandbox.collector import Collector

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _kv(k, v):
    av = common_pb2.AnyValue(bool_value=v) if isinstance(v, bool) else common_pb2.AnyValue(double_value=v) if isinstance(v, float) else common_pb2.AnyValue(string_value=v)
    return common_pb2.KeyValue(key=k, value=av)


RESOURCE = {
    "service.name": "ingest-test", "service.instance.id": "i1", "aelio.schema_version": "0.2", "aelio.sdk.name": "aelio-python",
    "aelio.sdk.version": "0.2.0", "aelio.sdk.language": "python", "aelio.content.capture": True, "aelio.redaction.policy": "default-v1",
    "aelio.sampling.rate": 1.0,
}


def _request(spans: list[dict]) -> bytes:
    req = trace_svc.ExportTraceServiceRequest()
    rs = req.resource_spans.add()
    rs.resource.attributes.extend(_kv(k, v) for k, v in RESOURCE.items())
    ss = rs.scope_spans.add()
    for s in spans:
        ss.spans.append(trace_pb2.Span(
            trace_id=bytes.fromhex(s["trace"]), span_id=bytes.fromhex(s["span"]), name=s["name"], kind=1,
            start_time_unix_nano=1_790_000_000_000_000_000, end_time_unix_nano=1_790_000_000_100_000_000,
            attributes=[_kv(k, v) for k, v in s["attrs"].items()],
        ))
    return req.SerializeToString()


def _step(span: str, **extra) -> dict:
    trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    attrs = {"aelio.span.kind": "retrieval", "aelio.capture.layer": "manual", "aelio.timing.source": "measured", "aelio.case.id": trace,
             "aelio.case.source": "new", "aelio.case.confidence": 1.0, "aelio.capture.partial": False, "aelio.step.name": "lookup", **extra}
    return {"trace": trace, "span": span, "name": "retrieval lookup", "attrs": attrs}


def _post(url: str, body: bytes, key: str = "sandbox-aelio-key") -> int:
    req = urllib.request.Request(url + "/v1/traces", body, {"Content-Type": "application/x-protobuf", "Authorization": f"Bearer {key}"})
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _get(url: str, path: str) -> dict:
    return json.loads(OPENER.open(url + path, timeout=10).read())


@pytest.mark.parametrize("store", [None, "sqlite"])
def test_unmapped_records_and_ingest_errors(tmp_path, store):
    c = Collector(store_url=f"sqlite:///{tmp_path}/ingest.db" if store else None).start()
    try:
        good, bad = _step("1111111111111111"), _step("2222222222222222")
        del bad["attrs"]["aelio.step.name"]  # violates the contract: manual spans need a step name
        assert _post(c.url, _request([good, bad])) == 200
        assert _post(c.url, _request([good])) == 200  # redelivery: a duplicate, still mapped
        assert _post(c.url, _request([good]), key="wrong-key") == 401
        live = _get(c.url, "/debug/summary")["ingest"]
        assert (live["raw_spans"], live["mapped_spans"], live["unmapped_spans"]) == (3, 2, 1)
        assert live["ingest_errors"] == 2 and live["last_error"] == "authentication failed"
        (src,) = live["sources"]
        assert (src["service_name"], src["sdk_name"], src["requests"]) == ("ingest-test", "aelio-python", 2)
        assert live["last_ingest_ms"] == src["last_ingest_ms"]
        if store:
            assert c.store.persist.flush(10)
            saved = _get(c.url, "/debug/summary?source=store")
            assert saved["ingest"] == live
            assert saved["requests"] == {"traces:200": 2, "traces:401": 1} and saved["auth_failures"] == 1
    finally:
        c.stop()
