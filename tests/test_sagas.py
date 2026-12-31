"""Tests for world.sagas: multi-step actions with compensation (O1).

A saga is an ordered set of transactions, each optionally declaring
the compensating action that undoes it. When a later step fails,
compensation transactions for the completed steps are proposed in
reverse order. Compensation is itself transactional: it is proposed,
authorized, and executed like any other external action, never run
silently by this module.
"""

from __future__ import annotations

import pytest

from world import World, sagas
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("saga-test", dir=tmp_path)


def _steps():
    return [
        {
            "tx_id": "reserve",
            "kind": "reserve_seat",
            "payload": {"seat": "1A"},
            "compensation": {"kind": "release_seat", "payload": {"seat": "1A"}},
        },
        {
            "tx_id": "charge",
            "kind": "charge_card",
            "payload": {"amount": 100},
            "compensation": {"kind": "refund_card", "payload": {"amount": 100}},
        },
        {
            "tx_id": "notify",
            "kind": "send_email",
            "payload": {"to": "x@example.com"},
            "compensation": None,
        },
    ]


def _complete(world, tx_id):
    tx.authorize(world, tx_id, actor="agent-a")
    key = tx.begin_execution(world, tx_id, actor="agent-a")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
    tx.commit(world, tx_id, actor="agent-a")


def test_create_saga_proposes_each_step(world):
    saga = sagas.create_saga(world, "trip-1", _steps(), actor="agent-a")
    assert saga["saga_id"] == "trip-1"
    assert [s["tx_id"] for s in saga["steps"]] == ["reserve", "charge", "notify"]
    for step in saga["steps"]:
        rec = tx.get_transaction(world, step["tx_id"])
        assert rec["status"] == tx.PROPOSED
        assert rec["payload"]["saga_id"] == "trip-1"
    status = sagas.saga_status(world, "trip-1")
    assert status["overall"] == "active"
    assert status["pending"] == ["reserve", "charge", "notify"]


def test_create_saga_validation(world):
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(world, "s1", [], actor="agent-a")
    dup = _steps() + [_steps()[0]]
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(world, "s2", dup, actor="agent-a")
    bad_comp = _steps()
    bad_comp[0]["compensation"] = {"kind": "release_seat"}
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(world, "s3", bad_comp, actor="agent-a")
    sagas.create_saga(world, "s4", _steps(), actor="agent-a")
    with pytest.raises(sagas.SagaError):
        sagas.create_saga(world, "s4", _steps(), actor="agent-a")


def test_completed_saga_status(world):
    sagas.create_saga(world, "trip-1", _steps(), actor="agent-a")
    for tx_id in ("reserve", "charge", "notify"):
        _complete(world, tx_id)
    status = sagas.saga_status(world, "trip-1")
    assert status["overall"] == "completed"
    assert status["completed"] == ["reserve", "charge", "notify"]


def test_compensation_plan_is_reverse_order_of_completed_steps(world):
    sagas.create_saga(world, "trip-1", _steps(), actor="agent-a")
    _complete(world, "reserve")
    _complete(world, "charge")
    tx.abort(world, "notify", actor="agent-a", reason="smtp down")
    plan = sagas.plan_compensation(world, "trip-1")
    assert [p["for_tx_id"] for p in plan["plan"]] == ["charge", "reserve"]
    assert plan["plan"][0]["kind"] == "refund_card"
    assert plan["uncompensatable"] == []
    assert sagas.saga_status(world, "trip-1")["overall"] == "needs_compensation"


def test_uncompensatable_completed_step_is_named_not_hidden(world):
    steps = _steps()
    steps[1]["compensation"] = None
    sagas.create_saga(world, "trip-1", steps, actor="agent-a")
    _complete(world, "reserve")
    _complete(world, "charge")
    tx.abort(world, "notify", actor="agent-a")
    plan = sagas.plan_compensation(world, "trip-1")
    assert [p["for_tx_id"] for p in plan["plan"]] == ["reserve"]
    assert plan["uncompensatable"] == ["charge"]


def test_begin_compensation_proposes_and_is_idempotent(world):
    sagas.create_saga(world, "trip-1", _steps(), actor="agent-a")
    _complete(world, "reserve")
    _complete(world, "charge")
    tx.abort(world, "notify", actor="agent-a")
    created = sagas.begin_compensation(world, "trip-1", actor="agent-b")
    assert created == ["charge:compensate", "reserve:compensate"]
    for comp_id in created:
        rec = tx.get_transaction(world, comp_id)
        assert rec["status"] == tx.PROPOSED
        assert rec["payload"]["compensates"] in {"charge", "reserve"}
    again = sagas.begin_compensation(world, "trip-1", actor="agent-b")
    assert again == []
    assert sagas.saga_status(world, "trip-1")["overall"] == "compensating"


def test_unknown_saga_raises(world):
    with pytest.raises(KeyError):
        sagas.get_saga(world, "nope")


def test_saga_step_actor_must_match_saga_actor(world):
    sagas.create_saga(world, "sg", _steps(), actor="alice")
    doc, version = world.read()
    doc["sagas"]["sg"]["actor"] = "mallory"
    world.update(doc, actor="mallory", expected_version=version,
                 _allow_reserved={"sagas"})
    with pytest.raises(sagas.SagaError, match="actor"):
        sagas.saga_status(world, "sg")


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(created_at=-5),
    lambda r: r.pop("created_at"),
    lambda r: r.pop("compensating"),
])
def test_saga_record_requires_created_at_and_compensating(world, mutate):
    sagas.create_saga(world, "sg", _steps(), actor="alice")
    doc, version = world.read()
    mutate(doc["sagas"]["sg"])
    world.update(doc, actor="mallory", expected_version=version,
                 _allow_reserved={"sagas"})
    with pytest.raises(sagas.SagaError, match="malformed"):
        sagas.get_saga(world, "sg")
