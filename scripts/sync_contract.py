"""Copy the shared contract into each SDK package (packaged resources must not depend on repo paths)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [
    ROOT / "contracts/schema/0.2/fields.json",
    ROOT / "contracts/fixtures/redaction/default-v1.json",
]
TARGETS = [
    ROOT / "packages/python/src/aelio/_contract",
    ROOT / "packages/node/src/contract",
]


def main(check: bool = False) -> int:
    stale = []
    for target in TARGETS:
        target.mkdir(parents=True, exist_ok=True)
        for src in SOURCES:
            dst = target / src.name
            if check:
                if not dst.exists() or dst.read_bytes() != src.read_bytes():
                    stale.append(str(dst.relative_to(ROOT)))
            else:
                shutil.copyfile(src, dst)
    if stale:
        print("stale contract copies (run scripts/sync_contract.py):", *stale, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(check="--check" in sys.argv))
