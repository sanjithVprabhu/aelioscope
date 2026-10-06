"""Root pytest plugin: acceptance-ID markers and a machine-readable acceptance result file."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
_RESULTS: dict[str, dict[str, list[str]]] = {}


def pytest_configure(config):
    config.addinivalue_line("markers", "ac(*ids): acceptance criteria covered by the test")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when != "call" and not (rep.when == "setup" and rep.outcome != "passed"):
        return
    for m in item.iter_markers("ac"):
        for ac in m.args:
            bucket = _RESULTS.setdefault(ac, {"passed": [], "failed": [], "skipped": []})
            bucket[rep.outcome].append(item.nodeid)


def pytest_sessionfinish(session, exitstatus):
    out = os.environ.get("AELIO_AC_RESULTS", str(ROOT / "artifacts/acceptance/python-pytest.json"))
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(_RESULTS, indent=1, sort_keys=True))
