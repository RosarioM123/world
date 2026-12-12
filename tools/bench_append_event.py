"""Benchmark append_event cost against signed log length.

append_event re-validates the existing log before extending it.
This script measures whether that makes each append cost grow
with log length (quadratic total) by timing fixed-size segments
of sequential appends from one actor in a temp-dir world.

    python tools/bench_append_event.py [--events N] [--segment N]

Inputs are deterministic (fixed secret seed, payload {"i": i},
timestamp "t{i}"); timings are machine-dependent. Nothing
touches $WORLD_DIR.
"""

import argparse
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from world import World, ed25519
from world import signed_events as se
from world.actors import Actor, ActorRegistry, Role


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=60)
    parser.add_argument("--segment", type=int, default=10)
    args = parser.parse_args()
    if args.events < 1 or args.segment < 1:
        parser.error("--events and --segment must be positive")
    secret, public = ed25519.create_keypair(b"\x01" * 32)
    with tempfile.TemporaryDirectory() as tmp:
        world = World("bench-append", dir=tmp)
        registry = ActorRegistry()
        registry.register(
            Actor("alice", frozenset({Role.ADMIN}), public_key_hex=public.hex())
        )
        doc, version = world.read()
        doc[se.REGISTRY_KEY] = registry.to_dict()
        world.update(doc, actor="bench", expected_version=version)
        print("events  segment_s  ms_per_append  cumulative_s")
        started = time.perf_counter()
        segment_started = started
        segment_count = 0
        for i in range(1, args.events + 1):
            se.append_event(
                world,
                actor_id="alice",
                secret_key=secret,
                event_type="bench",
                payload={"i": i},
                timestamp=f"t{i}",
            )
            segment_count += 1
            if i % args.segment == 0 or i == args.events:
                now = time.perf_counter()
                segment_s = now - segment_started
                print(
                    f"{i:6d}  {segment_s:9.3f}  "
                    f"{1000 * segment_s / segment_count:13.1f}  "
                    f"{now - started:12.3f}"
                )
                segment_started = now
                segment_count = 0
        events = se.load_events(world)
        verify_started = time.perf_counter()
        report = se.verify_chain(events, registry)
        print(
            f"verify_chain: ok={report.ok} checked={report.checked} "
            f"s={time.perf_counter() - verify_started:.3f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
