"""Access to the packaged copy of the shared contract (contracts/ in the repository)."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any

SCHEMA_VERSION = "0.2"


@lru_cache(maxsize=None)
def load_json(name: str) -> Any:
    data = resources.files("aelio").joinpath("_contract", name).read_text("utf-8")
    return json.loads(data)


def fields() -> dict[str, Any]:
    return load_json("fields.json")
