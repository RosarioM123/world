"""Superhard 10pm probe batch B1: transactions and sagas."""

from __future__ import annotations

import pytest

from world import World, sagas
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("probe-b1", dir=tmp_path)


def _executing(world, tx_id="t1", payload=None):
    tx.propose(world, tx_id, "pay", payload or {"amount": 1}, actor="alice")
    tx.authorize(world, tx_id, actor="bob")
    return tx.begin_execution(world, tx_id, actor="carol")


def _complete(world, tx_id):
    tx.authorize(world, tx_id, actor="a")
    key = tx.begin_execution(world, tx_id, actor="a")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "outcome": "done"}, actor="a"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="a")
    tx.commit(world, tx_id, actor="a")


def _steps():
    return [
        {
            "tx_id": "s0",
            "kind": "pay",
            "payload": {},
            "compensation": {"kind": "refund", "payload": {}},
        },
        {
            "tx_id": "s1",
            "kind": "ship",
            "payload": {},
            "compensation": {"kind": "unship", "payload": {}},
        },
    ]


# Bug 7: record actor must match the proposing history actor.


def test_tampered_record_actor_is_malformed(world):
    tx.propose(
        world,
        "t1",
        "pay",
        {"amount": 1, "requires_approval": True},
        actor="alice",
    )
    doc, _version = world.read()
    doc["transactions"]["t1"]["actor"] = "mallory"
    world.update(doc, actor="mallory", note="tamper")
    # Approver alice is the real proposer; separation must not be
    # bypassed by renaming the record actor.
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.authorize(world, "t1", actor="bob", approver="alice")
    assert tx.get_transaction(world, "t1")["status"] == tx.PROPOSED


# Bug 6: verify must pin transitions and review_reason, not only
# status, receipt, and payload.


def test_verify_refuses_flag_raised_during_check(world):
    key = _executing(world)
    tx.record_observation(
        world, "t1", {"idempotency_key": key, "outcome": "paid"}, actor="carol"
    )
    tx.flag_for_review(world, "t1", actor="vera", reason="first")

    def check(receipt, payload):
        tx.flag_for_review(world, "t1", actor="vera", reason="new objection")
        return True

    with pytest.raises(tx.TransactionError, match="changed during verification"):
        tx.verify(world, "t1", check, actor="vera")
    record = tx.get_transaction(world, "t1")
    assert record["status"] == tx.NEEDS_REVIEW
    assert record["review_reason"] == "new objection"
