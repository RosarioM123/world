"""Day 31 22:00 super hard session: transaction lifecycle guards.

Confirmed by repro before the fix: authorize() on an executing
transaction succeeded and returned it to authorized with no
reconciliation lookup. A crashed executor may already have
performed the external action; returning to authorized without
proof of absence invites a duplicate execution. reconcile() is
the only documented executing-to-authorized path, and it requires
lookup evidence.
"""

import pytest

from world import World
from world.transactions import (
    TransactionError,
    authorize,
    begin_execution,
    get_transaction,
    propose,
    reconcile,
)


@pytest.fixture()
def world(tmp_path):
    return World("superhard10pm", dir=tmp_path)


def test_authorize_from_executing_is_refused(world):
    propose(world, "tx1", "pay", {"amount": 10}, actor="alice")
    authorize(world, "tx1", actor="bob")
    begin_execution(world, "tx1", actor="carol")
    with pytest.raises(TransactionError):
        authorize(world, "tx1", actor="bob")
    record = get_transaction(world, "tx1")
    assert record["status"] == "executing"
    assert record["attempts"] == 1


def test_executing_returns_to_authorized_only_via_reconcile(world):
    propose(world, "tx1", "pay", {"amount": 10}, actor="alice")
    authorize(world, "tx1", actor="bob")
    begin_execution(world, "tx1", actor="carol")
    # Definitive absence from the external receipt record is the
    # one legitimate path back to authorized.
    assert reconcile(world, "tx1", lambda key: None, actor="bob") == "retryable"
    assert get_transaction(world, "tx1")["status"] == "authorized"


def _forge(world, status, history_tos, receipt, attempts=1):
    import copy

    propose(world, "tx1", "pay", {"amount": 10}, actor="alice")
    doc = world.state()
    record = copy.deepcopy(doc["transactions"]["tx1"])
    history = []
    previous = None
    for index, to_status in enumerate(history_tos):
        history.append(
            {"from": previous, "to": to_status, "actor": "alice", "at": float(index)}
        )
        previous = to_status
    record.update(
        status=status,
        history=history,
        transitions=len(history) - 1,
        attempts=attempts,
        receipt=receipt,
    )
    doc["transactions"]["tx1"] = record
    world.update(doc, actor="mallory", _allow_reserved={"transactions"})
    return record


def test_forged_verified_without_receipt_cannot_be_aborted(world):
    # History claims observed then verified, so the external action
    # happened, but no receipt is on record. Flagging and aborting
    # must not launder that into "it never happened": the record is
    # internally impossible and every mutation refuses it.
    from world.transactions import abort, flag_for_review

    _forge(
        world,
        "verified",
        ["proposed", "authorized", "executing", "observed", "verified"],
        receipt=None,
    )
    with pytest.raises(TransactionError):
        flag_for_review(world, "tx1", actor="vera")
    with pytest.raises(TransactionError):
        abort(world, "tx1", actor="bob")
    assert get_transaction(world, "tx1")["status"] == "verified"


def test_forged_authorized_with_receipt_is_refused(world):
    # A receipt on an authorized record hides a completed action
    # behind a retryable status (model property T4).
    record = _forge(
        world,
        "authorized",
        ["proposed", "authorized"],
        receipt=None,
        attempts=0,
    )
    doc = world.state()
    doc["transactions"]["tx1"]["receipt"] = {
        "idempotency_key": record["idempotency_key"],
        "outcome": "paid",
    }
    world.update(doc, actor="mallory", _allow_reserved={"transactions"})
    with pytest.raises(TransactionError):
        begin_execution(world, "tx1", actor="carol")
    assert get_transaction(world, "tx1")["status"] == "authorized"
