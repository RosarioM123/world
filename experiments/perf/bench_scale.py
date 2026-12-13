"""Scale ceilings: hub graphs, checkpoint growth, concurrent writers.

T5 (2026-12-13). Measures the shapes earlier benches did not:
a hub evidence item bearing on many claims and decisions
(impact blast radius), LangGraph checkpoint accumulation in one
thread (each put rewrites the lineage section into a new ledger
snapshot, so storage growth is quadratic in checkpoint count
until prune), and concurrent OCC writers on one world.

Numbers are wall-clock medians on whatever machine runs this;
a local yardstick with recorded seed-free deterministic inputs,
not a published performance claim.

Usage: .venv/bin/python experiments/perf/bench_scale.py [--quick]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from world import World
from world.adapters import LangGraphCheckpointer
from world.handoff import AgentState, Claim, Decision, Evidence
from world.impact import impact_of_evidence


def _median(fn, repeats: int) -> float:
    times = []
    for _ in range(repeats):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return statistics.median(times)


def bench_hub(claims: int) -> dict:
    state = AgentState(
        objective="hub",
        evidence=[Evidence(claim="hub finding", id="ev-hub")],
        claims=[
            Claim(text=f"claim {i}", id=f"c{i}", evidence_ids=["ev-hub"])
            for i in range(claims)
        ],
        decisions=[
            Decision(text=f"decision {i}", id=f"d{i}", claim_ids=[f"c{i}"])
            for i in range(claims)
        ],
    )
    result = impact_of_evidence(state, "ev-hub")
    seconds = _median(lambda: impact_of_evidence(state, "ev-hub"), 5)
    return {
        "claims": claims,
        "impact_seconds": seconds,
        "affected_claims": len(result["claims"]),
        "affected_decisions": len(result["decisions"]),
    }


def bench_checkpoints(count: int, tmp: Path) -> dict:
    world = World(f"scale-cp-{count}", dir=tmp)
    saver = LangGraphCheckpointer(world)
    config = {"configurable": {"thread_id": "t"}}
    payload = {"channel_values": {"n": 0, "memo": "x" * 200}}
    start = time.perf_counter()
    for i in range(count):
        saver.put(config, {"id": f"cp{i:06d}", **payload}, {"source": "loop"})
    total = time.perf_counter() - start
    db_bytes = (tmp / f"scale-cp-{count}.db").stat().st_size
    list_seconds = _median(lambda: list(saver.list(config)), 3)
    get_seconds = _median(lambda: saver.get_tuple(config), 5)
    # Prune bound: keep_latest collapses the live lineage to one
    # checkpoint; ledger history retains the rest.
    saver.prune(["t"], strategy="keep_latest")
    pruned = len(list(saver.list(config)))
    return {
        "checkpoints": count,
        "put_total_seconds": total,
        "put_mean_ms": total / count * 1000,
        "db_bytes": db_bytes,
        "db_bytes_per_checkpoint": db_bytes / count,
        "list_seconds": list_seconds,
        "get_latest_seconds": get_seconds,
        "after_prune_keep_latest": pruned,
    }


def bench_concurrent_writers(writers: int, per_writer: int, tmp: Path) -> dict:
    world = World(f"scale-writers-{writers}", dir=tmp)
    world.update({"counter": 0}, actor="bench")
    errors: list[str] = []

    def work(writer: int) -> None:
        local = World(f"scale-writers-{writers}", dir=tmp)
        for i in range(per_writer):
            for _attempt in range(200):
                doc, version = local.read()
                doc[f"writer-{writer}"] = i
                try:
                    local.update(
                        doc,
                        actor=f"writer-{writer}",
                        expected_version=version,
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - counted, reported
                    if type(exc).__name__ != "ConflictError":
                        errors.append(f"{type(exc).__name__}: {exc}")
                        return
            else:
                errors.append(f"writer {writer} starved at {i}")
                return

    threads = [threading.Thread(target=work, args=(w,)) for w in range(writers)]
    start = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    total = time.perf_counter() - start
    final = World(f"scale-writers-{writers}", dir=tmp)
    return {
        "writers": writers,
        "per_writer": per_writer,
        "seconds": total,
        "commits": writers * per_writer,
        "final_version": final.version,
        "verify": final.verify(),
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args()
    hub_sizes = [100, 1000] if args.quick else [100, 1000, 5000]
    cp_sizes = [50, 200] if args.quick else [100, 500, 1000]
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        report = {
            "hub_impact": [bench_hub(n) for n in hub_sizes],
            "checkpoints": [bench_checkpoints(n, tmp) for n in cp_sizes],
            "concurrent_writers": [
                bench_concurrent_writers(w, 25, tmp) for w in (2, 8)
            ],
        }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
