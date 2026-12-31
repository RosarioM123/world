"""Escalation benchmark: cheapest-first ladder vs frontier-first.

Simulated, deterministic tasks of graded difficulty run through the
real Kernel loop: a tier succeeds when its capability meets the
task difficulty (plus a fixed hash jitter, so results reproduce
exactly). The comparison is estimated cost at DEFAULT_TIERS
illustrative prices for the escalation ladder against sending
every task straight to the frontier tier. This measures the
routing policy, not any provider's models. Run:

    python tools/bench_kernel_escalation.py [--tasks N] [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from world.contracts import LockedSpec, TestContract
from world.kernel import Kernel, KernelTask
from world.memory import MemoryStore
from world.routing import DEFAULT_TIERS, Router, TaskProfile


def _difficulty(task_id: int) -> int:
    """Deterministic difficulty in [30, 100], skewed easy."""
    digest = hashlib.sha256(f"escalation-task-{task_id}".encode()).digest()
    roll = int.from_bytes(digest[:2], "big") % 100
    # Most builder tasks are routine; few need the frontier.
    return 30 + int(70 * (roll / 100) ** 2)


def bench(tasks: int = 200) -> dict[str, object]:
    profile = TaskProfile(
        est_input_tokens=2_000, est_output_tokens=1_000
    )
    frontier = DEFAULT_TIERS[-1]
    frontier_cost = tasks * frontier.estimate_cost(
        profile.est_input_tokens, profile.est_output_tokens
    )
    accepted = 0
    attempts = 0
    ladder_cost = 0.0
    tiers_used: dict[str, int] = {}
    for task_id in range(tasks):
        difficulty = _difficulty(task_id)

        def make_executor(capability: float, difficulty: int = difficulty):
            def executor(task, tier, recalled, prior):
                return "solved" if capability >= difficulty else "nope"

            return executor

        kernel = Kernel(
            memory=MemoryStore(),
            executors={
                tier.name: make_executor(tier.capability)
                for tier in DEFAULT_TIERS
            },
            router=Router(DEFAULT_TIERS),
            executor_retries=0,
        )
        spec = LockedSpec(
            spec_id=f"bench-{task_id}",
            title=f"Bench task {task_id}",
            requirements=("solve it",),
            acceptance_tests=(TestContract("solved", "output is solved"),),
        )
        run = kernel.run(
            KernelTask(
                spec=spec,
                check=lambda out: {"solved": out == "solved"},
                profile=profile,
            )
        )
        accepted += run.accepted
        attempts += len(run.attempts)
        ladder_cost += run.total_est_cost
        for tier_name in run.tiers_tried:
            tiers_used[tier_name] = tiers_used.get(tier_name, 0) + 1
    return {
        "tasks": tasks,
        "accepted": accepted,
        "mean_attempts": round(attempts / tasks, 3) if tasks else 0.0,
        "tiers_used": tiers_used,
        "ladder_est_cost": round(ladder_cost, 4),
        "frontier_first_est_cost": round(frontier_cost, 4),
        "savings_pct": (
            round(100 * (1 - ladder_cost / frontier_cost), 1)
            if frontier_cost
            else 0.0
        ),
        "note": "simulated difficulties, illustrative tier prices",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=int, default=200)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.tasks <= 0:
        parser.error("--tasks must be positive")
    result = bench(args.tasks)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
