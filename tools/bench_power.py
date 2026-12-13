"""Reproducible benchmark power table (T8).

Prints, as JSON, what the seed dataset can and cannot detect:
Wilson interval widths for rates, analytic paired minimum
detectable effects, and simulated bootstrap CI widths for a
Beta(8, 2) score distribution (mean 0.8) at each dataset size.
Seeded throughout; simulated score draws are an instrument
calculation, not model results. See
docs/benchmarks/PREREGISTRATION.md.
"""

from __future__ import annotations

import json
import random
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from world.benchmarks import (
    bootstrap_mean_ci,
    minimum_detectable_effect,
    wilson_interval,
)

SIZES = (12, 24, 48, 96, 192)
SEED = 20261213
REPS = 200


def build_report() -> dict[str, Any]:
    rng = random.Random(SEED)
    rows = []
    for n in SIZES:
        lo, hi = wilson_interval(n // 2, n)
        widths = []
        for _ in range(REPS):
            scores = [rng.betavariate(8.0, 2.0) for _ in range(n)]
            c_lo, c_hi = bootstrap_mean_ci(scores, seed=0, resamples=500)
            widths.append(c_hi - c_lo)
        rows.append(
            {
                "tasks": n,
                "wilson_width_at_p50": round(hi - lo, 4),
                "paired_mde_sd_0.25": round(minimum_detectable_effect(n, 0.25), 4),
                "paired_mde_sd_0.15": round(minimum_detectable_effect(n, 0.15), 4),
                "simulated_mean_ci_width_median": round(statistics.median(widths), 4),
            }
        )
    return {
        "simulated": True,
        "note": (
            "Power calculation over simulated score draws; no model ran these tasks."
        ),
        "seed": SEED,
        "reps_per_size": REPS,
        "score_distribution": "Beta(8, 2), mean 0.8",
        "alpha": 0.05,
        "power": 0.80,
        "rows": rows,
    }


def main() -> int:
    print(json.dumps(build_report(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
