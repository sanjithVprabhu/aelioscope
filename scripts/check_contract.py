#!/usr/bin/env python3
"""Contract and version consistency gate (M0 / AC-CON-01 support).

    python scripts/check_contract.py

Fails (exit 1) when: a packaged contract copy differs from contracts/; any contract JSON has duplicate keys or is
invalid; schema versions disagree; Python and Node package versions are not the same release.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import sync_contract  # noqa: E402


def _no_dups(pairs: list[tuple[str, object]]) -> dict:
    keys = [k for k, _ in pairs]
    dups = {k for k in keys if keys.count(k) > 1}
    if dups:
        raise ValueError(f"duplicate keys {sorted(dups)}")
    return dict(pairs)


def pep440_to_semver(v: str) -> str:
    m = re.fullmatch(r"(\d+\.\d+\.\d+)(?:\.dev(\d+)|(a|b|rc)(\d+))?", v)
    if not m:
        raise ValueError(f"unsupported Python version {v!r}")
    base, dev, pre, pre_n = m.groups()
    if dev is not None:
        return f"{base}-dev.{dev}"
    if pre is not None:
        return f"{base}-{ {'a': 'alpha', 'b': 'beta', 'rc': 'rc'}[pre] }.{pre_n}"
    return base


def main() -> int:
    problems: list[str] = []
    if sync_contract.main(check=True) != 0:
        problems.append("packaged contract copies are stale")

    files = sorted(ROOT.glob("contracts/**/*.json"))
    for f in files:
        try:
            json.loads(f.read_text(encoding="utf-8"), object_pairs_hook=_no_dups)
        except ValueError as exc:
            problems.append(f"{f.relative_to(ROOT)}: {exc}")

    fields = json.loads((ROOT / "contracts/schema/0.2/fields.json").read_text())
    sys.path.insert(0, str(ROOT / "packages/python/src"))
    from aelio import _version, contract  # noqa: PLC0415

    if fields["schema_version"] != "0.2" or contract.SCHEMA_VERSION != fields["schema_version"]:
        problems.append(f"schema version mismatch: fields.json={fields['schema_version']} python={contract.SCHEMA_VERSION}")
    node_contract = (ROOT / "packages/node/src/contract.ts").read_text()
    m = re.search(r"SCHEMA_VERSION\s*=\s*([^;\n]+)", node_contract)
    if not m or ("fields.schema_version" not in m.group(1) and f"'{fields['schema_version']}'" not in m.group(1) and "FIELDS.schema_version" not in m.group(1)):
        problems.append(f"Node SCHEMA_VERSION is not derived from the contract: {m.group(0) if m else 'missing'}")

    py_version = _version.__version__
    pkg_version = json.loads((ROOT / "packages/node/package.json").read_text())["version"]
    ts_version = re.search(r"VERSION\s*=\s*'([^']+)'", (ROOT / "packages/node/src/version.ts").read_text())
    expected = pep440_to_semver(py_version)
    if pkg_version != expected:
        problems.append(f"Node package.json version {pkg_version} != Python {py_version} ({expected})")
    if not ts_version or ts_version.group(1) != pkg_version:
        problems.append(f"packages/node/src/version.ts {ts_version.group(1) if ts_version else 'missing'} != package.json {pkg_version}")

    if problems:
        print("contract check FAILED:", *problems, sep="\n  - ")
        return 1
    print(f"contract check OK: {len(files)} contract JSON files, schema {fields['schema_version']}, versions python={py_version} node={pkg_version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
