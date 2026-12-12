"""Reproducible simulated benchmark instrument check (T8).

Prints the simulated report as JSON. No model runs; the scripted
agent exists to check the instrument end to end before any
credentialed live run. See docs/benchmarks/PREREGISTRATION.md.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from world.benchmarks import run_simulated, seed_tasks


def build_report() -> dict[str, Any]:
    return run_simulated(seed_tasks())


def main() -> int:
    print(json.dumps(build_report(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
