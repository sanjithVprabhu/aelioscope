"""Contract-level checks shared by the Python SDK validator and the independent collector validator."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from aelio import schema as sdk_schema  # noqa: E402
from aelio.canonical import CanonicalError, canonicalize, chain_next, content_hash, explicit_case_id, strict_loads  # noqa: E402
from aelio_sandbox import validate as receiver  # noqa: E402
from gen_fixtures import apply_mutation  # noqa: E402

FIX = ROOT / "contracts/fixtures"
CORPUS = json.loads((FIX / "envelopes/corpus.json").read_text("utf-8"))


def _sdk_validate(target: str, rec: dict) -> list[str]:
    if target == "resource":
        return sdk_schema.validate_resource({k: sdk_schema.from_typed(v) for k, v in rec.items()})
    if target == "span":
        span = {**rec, "attributes": {k: sdk_schema.from_typed(v) for k, v in rec["attributes"].items()}}
        return sdk_schema.validate_span(span)
    return sdk_schema.validate_content(rec["event_name"], sdk_schema.from_typed(rec["body"]), {k: sdk_schema.from_typed(v) for k, v in rec["attributes"].items()})


def _receiver_validate(target: str, rec: dict) -> list[str]:
    if target == "resource":
        return receiver.validate_resource({k: receiver.typed_from_fixture(v) for k, v in rec.items()})
    if target == "span":
        return receiver.validate_span({**rec, "attributes": {k: receiver.typed_from_fixture(v) for k, v in rec["attributes"].items()}})
    return receiver.validate_content(rec["event_name"], receiver.typed_from_fixture(rec["body"]), {k: receiver.typed_from_fixture(v) for k, v in rec["attributes"].items()})


VALID = [("resource", r) for r in CORPUS["valid"]["resources"]] + [("span", s) for s in CORPUS["valid"]["spans"]] + [("content", c) for c in CORPUS["valid"]["contents"]]


@pytest.mark.ac("AC-CON-01")
@pytest.mark.parametrize("validator", [_sdk_validate, _receiver_validate], ids=["sdk", "receiver"])
def test_valid_controls_accepted(validator):
    assert len(VALID) >= 5
    for target, rec in VALID:
        assert validator(target, rec) == [], (target, validator(target, rec))


@pytest.mark.ac("AC-CON-01", "AC-CON-03", "AC-CON-04")
@pytest.mark.parametrize("mutation", CORPUS["mutations"], ids=[m["name"] for m in CORPUS["mutations"]])
@pytest.mark.parametrize("validator", [_sdk_validate, _receiver_validate], ids=["sdk", "receiver"])
def test_mutation_rejected_with_field_diagnostic(validator, mutation):
    target, rec = apply_mutation(copy.deepcopy(CORPUS["valid"]), mutation)
    errs = validator(target, rec)
    assert errs, f"{mutation['name']} accepted"
    assert any(mutation["field"] in e for e in errs), (mutation["field"], errs)


@pytest.mark.ac("AC-CON-02")
def test_jcs_cases_match_independent_goldens():
    cases = json.loads((FIX / "canonical/jcs.json").read_text("utf-8"))["cases"]
    assert len(cases) >= 15
    for c in cases:
        if c.get("error"):
            with pytest.raises((CanonicalError, ValueError)):
                canonicalize(strict_loads(c["input"]))
        else:
            out = canonicalize(strict_loads(c["input"]))
            assert out == c["canonical"], c["name"]
            assert len(out.encode("utf-8")) == c["utf8_bytes"]
            assert content_hash(out) == c["hash"]
            assert receiver.canonical_ok(out)


@pytest.mark.ac("AC-CON-02")
def test_seed_vectors():
    v = json.loads((FIX / "canonical/seed-vectors.json").read_text("utf-8"))
    for c in v["content_vectors"]:
        assert canonicalize(c["value"]) == c["canonical"]
        assert content_hash(c["canonical"]) == c["hash"]
    for c in v["chain_vectors"]:
        assert chain_next(c["previous"], c["content_hash"]) == c["hash"]
    e = v["explicit_case_vector"]
    assert explicit_case_id(e["value"]["case_key"], e["value"]["environment"], e["value"]["service_name"]) == e["trace_id"]


def test_fixtures_and_contract_copies_current():
    import gen_fixtures
    import sync_contract

    assert gen_fixtures.write_all(check=True) == 0
    assert sync_contract.main(check=True) == 0
