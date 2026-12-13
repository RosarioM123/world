"""Bounded seeded fuzz runner for WORLD parser/verifier boundaries.

Usage:
    python -m fuzz.run_fuzz --iterations 5000 --seed 20261213
    python fuzz/run_fuzz.py --target signed_event --iterations 1000

Exit code is 1 if any target crashes (undocumented exception,
round-trip drift, or verifier false accept). Crash artifacts are
written as JSON under ``fuzz/crashes/`` by default, named by target,
seed, and iteration, so the exact input is preserved for a
regression test. Accepted and rejected counts are reported per
target; a target that accepts everything or rejects everything is
visible in the summary rather than silently passing.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import traceback
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fuzz.mutator import mutate  # noqa: E402
from fuzz.targets import ALLOWED_EXCEPTIONS, Target, all_targets  # noqa: E402


def run_target(
    target: Target, iterations: int, seed: int, crash_dir: Path | None
) -> dict[str, Any]:
    rng = random.Random(f"{seed}:{target.name}")
    accepted = rejected = 0
    crashes: list[dict[str, Any]] = []
    for iteration in range(iterations):
        mutated = mutate(target.seed, rng)
        try:
            target.check(mutated)
            accepted += 1
        except ALLOWED_EXCEPTIONS:
            rejected += 1
        except Exception as exc:  # noqa: BLE001 - a crash is the finding
            crash = {
                "target": target.name,
                "boundary": target.boundary,
                "seed": seed,
                "iteration": iteration,
                "error": f"{type(exc).__name__}: {exc}",
                "input": mutated,
            }
            crashes.append(crash)
            if crash_dir is not None:
                crash_dir.mkdir(parents=True, exist_ok=True)
                path = crash_dir / f"{target.name}-{seed}-{iteration}.json"
                path.write_text(
                    json.dumps(crash, indent=2, default=str) + "\n",
                    encoding="utf-8",
                )
    return {
        "target": target.name,
        "boundary": target.boundary,
        "iterations": iterations,
        "accepted": accepted,
        "rejected": rejected,
        "crashes": crashes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20261213)
    parser.add_argument("--target", action="append", dest="targets")
    parser.add_argument("--crash-dir", default="fuzz/crashes")
    parser.add_argument("--no-crash-dir", action="store_true")
    args = parser.parse_args(argv)

    targets = all_targets()
    if args.targets:
        wanted = set(args.targets)
        targets = [t for t in targets if t.name in wanted]
        missing = wanted - {t.name for t in targets}
        if missing:
            parser.error(f"unknown targets: {sorted(missing)}")

    crash_dir = None if args.no_crash_dir else Path(args.crash_dir)
    total_crashes = 0
    for target in targets:
        result = run_target(target, args.iterations, args.seed, crash_dir)
        total_crashes += len(result["crashes"])
        print(
            f"{result['target']:<24} iterations={result['iterations']} "
            f"accepted={result['accepted']} rejected={result['rejected']} "
            f"crashes={len(result['crashes'])}"
        )
        for crash in result["crashes"][:5]:
            print(
                f"  CRASH iteration={crash['iteration']} {crash['error']}",
                file=sys.stderr,
            )
    if total_crashes:
        print(f"{total_crashes} crash(es); artifacts in {args.crash_dir}")
        return 1
    print("no crashes")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        traceback.print_exc()
        raise SystemExit(1) from None
