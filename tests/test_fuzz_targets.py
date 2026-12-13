"""Bounded structured fuzz pass over parser/verifier boundaries.

The full harness lives in fuzz/ (targets, seeded mutator, runner,
committed corpus). This test runs a bounded deterministic slice in
CI: 800 mutations per target from the recorded seed. A crash here
means an undocumented exception type, a round-trip drift, or a
verifier false accept; reproduce with
``python fuzz/run_fuzz.py --iterations 800 --seed 20261213``.
"""

import json
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fuzz.mutator import mutate  # noqa: E402
from fuzz.run_fuzz import run_target  # noqa: E402
from fuzz.targets import all_targets  # noqa: E402
from world import World  # noqa: E402

SEED = 20261213
ITERATIONS = 800
CORPUS = Path(__file__).resolve().parent.parent / "fuzz" / "corpus"
TARGETS = all_targets()


@pytest.mark.parametrize("target", TARGETS, ids=lambda t: t.name)
def test_bounded_fuzz_no_crashes(target):
    result = run_target(target, ITERATIONS, SEED, crash_dir=None)
    assert result["crashes"] == [], result["crashes"][:3]
    # A target that accepts or rejects everything is not exercising
    # the boundary; both outcomes must occur.
    assert result["accepted"] > 0, result
    assert result["rejected"] > 0, result


@pytest.mark.parametrize("target", TARGETS, ids=lambda t: t.name)
def test_corpus_matches_seed_builders(target):
    corpus = json.loads((CORPUS / f"{target.name}.json").read_text(encoding="utf-8"))
    assert corpus == target.seed


def test_corpus_covers_every_target():
    files = {path.stem for path in CORPUS.glob("*.json")}
    assert files == {target.name for target in TARGETS}


def test_mutator_is_deterministic_for_a_seed():
    seed = {"a": [1, {"b": "c"}], "n": 3}
    first = [mutate(seed, random.Random(42)) for _ in range(5)]
    second = [mutate(seed, random.Random(42)) for _ in range(5)]
    assert first == second
    assert seed == {"a": [1, {"b": "c"}], "n": 3}


def test_verify_inclusion_rejects_unknown_keys(tmp_path):
    # Found by the fuzz harness: extra unauthenticated keys rode on
    # a valid proof and verify_inclusion ignored them, so a proof
    # could carry claims (world, verifier, verdict) that were never
    # authenticated. Sibling records had the same hole.
    world = World("fuzz", dir=str(tmp_path))
    for index in range(5):
        world.update({"n": index})
    proof = world.inclusion_proof(3)
    assert World.verify_inclusion(proof)
    assert not World.verify_inclusion(dict(proof, world="other-world"))
    assert not World.verify_inclusion(dict(proof, verified_by="mallory"))
    siblings = [dict(sibling, note="trust me") for sibling in proof["siblings"]]
    assert not World.verify_inclusion(dict(proof, siblings=siblings))
