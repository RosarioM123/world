"""Free end-to-end kernel demo: recall -> red gate -> escalate -> resume.

Run with the local semantic stack ($0, downloads ~57 MB once):

    pip install 'world-engine[local]'
    python examples/kernel_free_demo.py

Without the extra it falls back to the hash embedder + lexical
reranker and says so. ``--offline`` forces that fallback (no model
download), which is how CI and the test suite run it. The two builder tiers here are deterministic
stand-ins so the demo runs anywhere; swap them for real free models
with ``world.kernel.free_executors_from_env()`` (Ollama locally, or a
Gemini/Groq free-tier key) and nothing else changes.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from world.contracts import LockedSpec, TestContract
from world.core import World
from world.kernel import Kernel, KernelTask
from world.memory import Embedder, HashEmbedder, MemoryStore, Reranker
from world.routing import TaskProfile


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--offline", action="store_true",
        help="use the hash embedder; never download models",
    )
    args = parser.parse_args(argv)
    embedder: Embedder
    reranker: Reranker | None
    if args.offline:
        embedder, reranker = HashEmbedder(), None
        stack = "hash embedder (--offline)"
    else:
        try:
            from world.local_models import free_local_stack

            embedder, reranker = free_local_stack()
            embedder.ensure_loaded()
            reranker.ensure_loaded()
            stack = "BGE-small embeddings + MiniLM cross-encoder reranker"
        except (ImportError, OSError) as exc:  # missing extra / no network
            embedder, reranker = HashEmbedder(), None
            stack = f"hash embedder fallback ({exc})"
    print(f"semantic stack: {stack}")

    workdir = Path(tempfile.mkdtemp(prefix="world-kernel-demo-"))
    memory = MemoryStore(workdir / "memory.db", embedder=embedder)
    memory.remember(
        "project", "url_style", "hyphenated",
        "Web addresses in this project use lowercase words joined "
        "by hyphens, never underscores or spaces.",
    )
    memory.remember(
        "project", "deploy", "fridays",
        "Deployments happen on Friday afternoons after the review.",
    )

    spec = LockedSpec(
        spec_id="slugify",
        title="Write slugify(text) for project URLs",
        requirements=("lowercase", "words joined by hyphens",
                      "empty input returns empty string"),
        acceptance_tests=(
            TestContract("basic", "slugify('Hello World')"),
            TestContract("empty", "slugify('')"),
        ),
    ).lock()

    def check(output: str | None) -> dict[str, bool]:
        if output is None:
            return {"basic": False, "empty": False}
        namespace: dict = {}
        try:
            exec(output, namespace)  # noqa: S102 - demo stand-in code only
            slugify = namespace["slugify"]
            return {
                "basic": slugify("Hello World") == "hello-world",
                "empty": slugify("") == "",
            }
        except Exception:  # noqa: BLE001 - any builder failure is a fail
            return {"basic": False, "empty": False}

    def cheap_builder(task, tier, recalled, prior):
        # Small-tier stand-in: gets the style, misses the empty case.
        return (
            "def slugify(text):\n"
            "    return '-'.join(text.lower().split()) or 'untitled'\n"
        )

    def mid_builder(task, tier, recalled, prior):
        return (
            "def slugify(text):\n"
            "    return '-'.join(text.lower().split())\n"
        )

    kernel = Kernel(
        memory=memory,
        world=World("kernel-demo", dir=workdir),
        executors={"free-small": cheap_builder, "free-mid": mid_builder},
        reranker=reranker,
    )
    run = kernel.run(KernelTask(
        spec=spec,
        check=check,
        profile=TaskProfile(min_capability=50),
        recall_query="how should titles be formatted in web addresses",
    ))
    print(json.dumps(run.to_state(), indent=2))

    # Simulated restart: brand-new handles, same files on disk.
    reopened = World("kernel-demo", dir=workdir)
    state = reopened.state(checkpoint=run.checkpoint)
    print(
        "after restart, checkpoint state accepted =",
        state["last_kernel_run"]["accepted"],
        "| tiers tried =",
        state["last_kernel_run"]["tiers_tried"],
    )
    print("memory ledger verifies:", memory.verify_ledger())
    # Non-zero exit if the loop did not actually accept, so the demo
    # doubles as a smoke test instead of always looking successful.
    return 0 if run.accepted and memory.verify_ledger() else 1


if __name__ == "__main__":
    raise SystemExit(main())
