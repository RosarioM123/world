"""Saga status must never hide compensation activity.

Found 2026-12-13 while building the saga model checker
(spec/saga_model_check.py): a manually committed compensation
for an executed step read as overall "active" while another step
was still pending, and a compensation committed for a step that
never executed (a refund without a charge) read as plain
"failed". Compensation activity is exactly the state an operator
must see; active and failed claim nothing of the sort happened.
"""

from __future__ import annotations

import pytest

from world import World, sagas
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("saga-visibility", dir=tmp_path)


def _complete(world, tx_id):
    tx.authorize(world, tx_id, actor="agent-a")
    key = tx.begin_execution(world, tx_id, actor="agent-a")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
    tx.commit(world, tx_id, actor="agent-a")


def _steps():
    return [
        {
            "tx_id": "pay",
            "kind": "charge_card",
            "payload": {"amount": 100},
            "compensation": {"kind": "refund_card", "payload": {"amount": 100}},
        },
        {
            "tx_id": "ship",
            "kind": "ship_item",
            "payload": {},
            "compensation": None,
        },
    ]


def _manual_compensation(world):
    tx.propose(
        world,
        "pay:compensate",
        "refund_card",
        {"amount": 100, "saga_id": "sg", "compensates": "pay"},
        actor="agent-a",
    )


def test_committed_compensation_with_pending_step_is_not_active(world):
    sagas.create_saga(world, "sg", _steps(), actor="agent-a")
    _complete(world, "pay")
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    status = sagas.saga_status(world, "sg")
    assert status["overall"] == "compensating"
    assert status["pending"] == ["ship"]


def test_live_compensation_for_unexecuted_step_is_not_failed(world):
    sagas.create_saga(world, "sg", _steps()[:1], actor="agent-a")
    tx.abort(world, "pay", actor="agent-a")  # never executed
    _manual_compensation(world)
    assert sagas.saga_status(world, "sg")["overall"] == "compensating"


def test_committed_compensation_for_unexecuted_step_is_blocked(world):
    sagas.create_saga(world, "sg", _steps()[:1], actor="agent-a")
    tx.abort(world, "pay", actor="agent-a")  # never executed
    _manual_compensation(world)
    _complete(world, "pay:compensate")  # refund without a charge
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"


def test_committed_compensation_partial_undo_no_failure_needs_more(world):
    steps = _steps()
    steps[1]["compensation"] = {"kind": "recall_item", "payload": {}}
    sagas.create_saga(world, "sg", steps, actor="agent-a")
    _complete(world, "pay")
    _complete(world, "ship")
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    # All steps committed but only one undone: already covered by
    # the completed branch; pin it beside the new branches.
    assert sagas.saga_status(world, "sg")["overall"] == "needs_compensation"


def _compensated_saga_with_anomalous_comp(world, mode):
    steps = _steps()
    steps[1]["compensation"] = {"kind": "recall_item", "payload": {}}
    steps.append(
        {"tx_id": "notify", "kind": "send_email", "payload": {}, "compensation": None}
    )
    sagas.create_saga(world, "sg", steps, actor="agent-a")
    _complete(world, "pay")
    tx.abort(world, "ship", actor="agent-a")  # never executed
    tx.abort(world, "notify", actor="agent-a")  # failure trigger
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    tx.propose(
        world,
        "ship:compensate",
        "recall_item",
        {"saga_id": "sg", "compensates": "ship"},
        actor="agent-a",
    )
    if mode == "committed":
        _complete(world, "ship:compensate")
    else:
        tx.authorize(world, "ship:compensate", actor="agent-a")
        key = tx.begin_execution(world, "ship:compensate", actor="agent-a")
        tx.record_observation(
            world,
            "ship:compensate",
            {"idempotency_key": key, "status": "done"},
            actor="agent-a",
        )
        tx.verify(world, "ship:compensate", lambda r, p: False, actor="agent-a")


def test_review_compensation_for_unexecuted_step_blocks_compensated(world):
    _compensated_saga_with_anomalous_comp(world, "review")
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"


def test_committed_compensation_for_unexecuted_step_blocks_compensated(world):
    _compensated_saga_with_anomalous_comp(world, "committed")
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"


def test_live_compensation_for_unexecuted_step_blocks_compensated(world):
    steps = _steps()
    steps[1]["compensation"] = {"kind": "recall_item", "payload": {}}
    sagas.create_saga(world, "sg", steps, actor="agent-a")
    _complete(world, "pay")
    tx.abort(world, "ship", actor="agent-a")  # never executed, failure trigger
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    tx.propose(
        world,
        "ship:compensate",
        "recall_item",
        {"saga_id": "sg", "compensates": "ship"},
        actor="agent-a",
    )
    # A live compensation for a step that never executed may still
    # refund money that never moved; compensated must not hide it.
    assert sagas.saga_status(world, "sg")["overall"] == "compensating"


def _executed_into_review(world, tx_id):
    tx.authorize(world, tx_id, actor="agent-a")
    key = tx.begin_execution(world, tx_id, actor="agent-a")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )
    tx.verify(world, tx_id, lambda r, p: False, actor="agent-a")


def test_both_steps_recovered_after_compensation_is_compensated(world):
    steps = _steps()
    steps[1]["compensation"] = {"kind": "recall_item", "payload": {}}
    sagas.create_saga(world, "sg", steps, actor="agent-a")
    _executed_into_review(world, "pay")
    _executed_into_review(world, "ship")
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    tx.propose(
        world,
        "ship:compensate",
        "recall_item",
        {"saga_id": "sg", "compensates": "ship"},
        actor="agent-a",
    )
    _complete(world, "ship:compensate")
    # Both steps then re-verify and commit, each after the other
    # step's compensation committed: both recovered. Nothing is
    # left to undo, so needs_compensation forever is wrong.
    for tx_id in ("pay", "ship"):
        tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
        tx.commit(world, tx_id, actor="agent-a")
    assert sagas.plan_compensation(world, "sg")["plan"] == []
    assert sagas.saga_status(world, "sg")["overall"] == "compensated"


def test_double_committed_compensation_is_blocked_not_compensated(world):
    sagas.create_saga(world, "sg", _steps(), actor="agent-a")
    _complete(world, "pay")
    tx.abort(world, "ship", actor="agent-a")
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    tx.propose(
        world,
        "pay:compensate:2",
        "refund_card",
        {"amount": 100, "saga_id": "sg", "compensates": "pay"},
        actor="agent-a",
    )
    _complete(world, "pay:compensate:2")  # double refund
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"
    assert "pay" in sagas.plan_compensation(world, "sg")["blocked"]


def test_unknown_outcome_step_blocks_compensation_and_compensated(world):
    sagas.create_saga(world, "sg", _steps(), actor="agent-a")
    _complete(world, "pay")
    tx.authorize(world, "ship", actor="agent-a")
    tx.begin_execution(world, "ship", actor="agent-a")
    tx.flag_for_review(world, "ship", actor="agent-a")  # outcome unknown
    plan = sagas.plan_compensation(world, "sg")
    assert plan["plan"] == []
    assert plan["blocked"] == ["ship"]
    with pytest.raises(sagas.SagaError, match="ship"):
        sagas.begin_compensation(world, "sg", actor="agent-a")
    # Even a manually committed compensation for pay must not let
    # the saga claim compensated while ship may have executed.
    _manual_compensation(world)
    _complete(world, "pay:compensate")
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"
