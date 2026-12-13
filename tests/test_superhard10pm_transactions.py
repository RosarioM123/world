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
