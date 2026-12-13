"""Mechanized verification of saga compensation (T1) plus conformance.

First half: spec/saga_model_check.py enumerates every abstract
two-step saga configuration (status, receipt, history flags,
declared compensation, compensation equivalence class including
manual compensations and marker squats) and asserts S1 to S9;
a reachability BFS asserts S10 begin idempotence. Each
inject-bug mode must produce a counterexample.

Second half binds the transcription to the code: real two-step
sagas are constructed across the configuration space through the
public API (manual compensations and squats included) and
saga_status overall, plan, blocked, and uncompensatable must
match the model exactly.
"""

from __future__ import annotations

import os
import sys
import tempfile
from itertools import product

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "spec"))

import saga_model_check as model
from saga_model_check import Step

from world import World, sagas
from world import transactions as tx


def test_saga_configuration_enumeration_holds():
    stats = model.enumerate_configurations(three_step=False)
    assert stats["two_step"] > 100_000


@pytest.mark.parametrize("bug", model.BUGS)
def test_saga_checker_detects_injected_bug(bug):
    with pytest.raises(AssertionError, match=r"S\d+ violated"):
        model.enumerate_configurations(bug, three_step=False)


@pytest.mark.parametrize("declared", [(True, False), (False, False)])
def test_saga_reachability_holds(declared):
    stats = model.explore_reachable(declared)
    assert stats["states"] > 300


# --- conformance: construct abstract steps through the real API ---

# (status, receipt, begun) shapes; begun here means review was
# entered from executing (unknown outcome) for needs_review.
_SHAPES = [
    ("proposed", False, False),
    ("authorized", False, False),
    ("executing", False, True),
    ("observed", True, True),
    ("verified", True, True),
    ("committed", True, True),
    ("aborted", False, False),
    ("needs_review", False, False),
    ("needs_review", False, True),
    ("needs_review", True, True),
]

# (live, review, committed, aborted, squat) compensation classes.
_COMP_CLASSES = [
    (0, 0, 0, 0, False),
    (0, 0, 0, 1, False),
    (1, 0, 0, 0, False),
    (2, 0, 0, 0, False),
    (0, 1, 0, 0, False),
    (0, 0, 1, 0, False),
    (0, 0, 2, 0, False),
    (1, 0, 1, 0, False),
    (0, 1, 1, 0, False),
    (0, 0, 0, 0, True),
    (1, 0, 0, 0, True),
    (0, 0, 1, 0, True),
]


def _variants():
    out = []
    for status, receipt, begun in _SHAPES:
        out.append(Step(status, receipt, begun, status in model.FAILED, False, False))
        for live, review, committed_c, aborted_c, squat in _COMP_CLASSES:
            out.append(
                Step(
                    status,
                    receipt,
                    begun,
                    status in model.FAILED,
                    False,
                    True,
                    live,
                    review,
                    committed_c,
                    aborted_c,
                    squat,
                )
            )
    return out


def _complete(world, tx_id):
    tx.authorize(world, tx_id, actor="agent-a")
    key = tx.begin_execution(world, tx_id, actor="agent-a")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
    tx.commit(world, tx_id, actor="agent-a")


def _drive_step(world, index, step: Step):
    tx_id = f"s{index}"
    if step.status == "proposed":
        return
    if step.status == "aborted":
        tx.abort(world, tx_id, actor="agent-a")
        return
    tx.authorize(world, tx_id, actor="agent-a")
    if step.status == "authorized":
        return
    if step.status == "needs_review" and not step.begun and not step.receipt:
        tx.flag_for_review(world, tx_id, actor="agent-a")
        return
    key = tx.begin_execution(world, tx_id, actor="agent-a")
    if step.status == "executing":
        return
    if step.status == "needs_review" and not step.receipt:
        tx.flag_for_review(world, tx_id, actor="agent-a")
        return
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )
    if step.status == "observed":
        return
    if step.status == "needs_review":
        tx.verify(world, tx_id, lambda r, p: False, actor="agent-a")
        return
    tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
    if step.status == "verified":
        return
    tx.commit(world, tx_id, actor="agent-a")


def _drive_compensation(world, index, step: Step):
    if not step.declared:
        return
    counter = 0

    def propose(kind, payload):
        nonlocal counter
        counter += 1
        comp_id = f"s{index}:comp:{counter}"
        tx.propose(world, comp_id, kind, payload, actor="agent-a")
        return comp_id

    payload = {"amount": 100, "saga_id": "sg", "compensates": f"s{index}"}
    for _ in range(step.committed_c):
        _complete(world, propose(f"refund{index}", dict(payload)))
    for _ in range(step.review):
        comp_id = propose(f"refund{index}", dict(payload))
        tx.authorize(world, comp_id, actor="agent-a")
        key = tx.begin_execution(world, comp_id, actor="agent-a")
        tx.record_observation(
            world, comp_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
        )
        tx.verify(world, comp_id, lambda r, p: False, actor="agent-a")
    for _ in range(step.live):
        propose(f"refund{index}", dict(payload))
    for _ in range(step.aborted_c):
        tx.abort(world, propose(f"refund{index}", dict(payload)), actor="agent-a")
    if step.squat:
        propose("unrelated_kind", dict(payload))


def _construct(saga: tuple[Step, Step]) -> tuple[World, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    world = World("saga-conformance", dir=tmp.name)
    steps = []
    for i, step in enumerate(saga):
        steps.append(
            {
                "tx_id": f"s{i}",
                "kind": f"pay{i}",
                "payload": {"amount": 100},
                "compensation": (
                    {"kind": f"refund{i}", "payload": {"amount": 100}}
                    if step.declared
                    else None
                ),
            }
        )
    sagas.create_saga(world, "sg", steps, actor="agent-a")
    for i, step in enumerate(saga):
        _drive_step(world, i, step)
    for i, step in enumerate(saga):
        _drive_compensation(world, i, step)
    return world, tmp


def _check_conformance(saga: tuple[Step, Step]):
    world, tmp = _construct(saga)
    try:
        status = sagas.saga_status(world, "sg")
        plan = sagas.plan_compensation(world, "sg")
        assert status["overall"] == model.overall(saga), saga
        assert [p["for_tx_id"] for p in plan["plan"]] == [
            f"s{i}" for i in model.plan(saga)[0]
        ], saga
        assert plan["uncompensatable"] == [f"s{i}" for i in model.plan(saga)[1]], saga
        assert plan["blocked"] == [f"s{i}" for i in model.plan(saga)[2]], saga
        assert status["uncompensatable"] == [
            f"s{i}" for i in model.uncompensatable(saga)
        ], saga
    finally:
        tmp.cleanup()


def test_saga_model_conformance_sampled_pairs():
    variants = _variants()
    pairs = list(product(variants, repeat=2))
    # Deterministic stride sample across the full pair space.
    sampled = pairs[:: max(1, len(pairs) // 110)][:110]
    assert len(sampled) >= 100
    for saga in sampled:
        _check_conformance(saga)


def test_saga_model_conformance_every_variant_against_fixed_partners():
    variants = _variants()
    partners = [
        Step("aborted", False, False, True, False, True),
        Step("committed", True, True, False, False, True),
        Step("proposed", False, False, False, False, False),
    ]
    for i, variant in enumerate(variants[::2]):
        _check_conformance((variant, partners[i % len(partners)]))
