"""Unknown-outcome attempts must reconcile, never blindly retry.

Found 2026-12-13 (probe B): begin_execution then flag_for_review
leaves a begun attempt with no receipt. authorize() returned it
to the retry pool for a second execution, and abort() recorded
terminal "never happened", both without proof of absence. The
direct executing-to-authorized path already required reconcile
evidence; flagging first must not launder that requirement.
Reconcile is the resolution path and must accept the flagged
state, including after a failed lookup flagged it.
"""

from __future__ import annotations

import pytest

from world import World
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("unknown-outcome", dir=tmp_path)


def _unknown(world, tx_id="t1"):
    tx.propose(world, tx_id, "pay", {"amount": 10}, actor="alice")
    tx.authorize(world, tx_id, actor="bob")
    key = tx.begin_execution(world, tx_id, actor="carol")
    tx.flag_for_review(world, tx_id, actor="vera", reason="executor crashed")
    return key


def test_unknown_outcome_cannot_reauthorize(world):
    _unknown(world)
    with pytest.raises(tx.TransactionError, match="reconcile"):
        tx.authorize(world, "t1", actor="bob")
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW
    assert tx.get_transaction(world, "t1")["attempts"] == 1


def test_unknown_outcome_cannot_abort(world):
    _unknown(world)
    with pytest.raises(tx.TransactionError, match="reconcile"):
        tx.abort(world, "t1", actor="bob")
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


def test_unknown_outcome_reconcile_absent_is_retryable(world):
    _unknown(world)
    outcome = tx.reconcile(world, "t1", lambda key: None, actor="bob")
    assert outcome == "retryable"
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED


def test_unknown_outcome_reconcile_found_is_observed(world):
    key = _unknown(world)
    outcome = tx.reconcile(
        world,
        "t1",
        lambda k: {"idempotency_key": k, "status": "done"},
        actor="bob",
    )
    assert outcome == "observed"
    rec = tx.get_transaction(world, "t1")
    assert rec["status"] == tx.OBSERVED
    assert rec["receipt"]["idempotency_key"] == key


def test_failed_lookup_flag_can_reconcile_again(world):
    tx.propose(world, "t1", "pay", {"amount": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    tx.begin_execution(world, "t1", actor="carol")

    def boom(key):
        raise ConnectionError("external record unreachable")

    assert tx.reconcile(world, "t1", boom, actor="bob") == "unknown"
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW
    # Still unknown: no blind retry or abort, but a fresh lookup
    # with proof of absence resolves it.
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="bob")
    assert tx.reconcile(world, "t1", lambda key: None, actor="bob") == "retryable"


def test_flagged_before_execution_can_still_authorize_and_abort(world):
    tx.propose(world, "t1", "pay", {"amount": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    tx.flag_for_review(world, "t1", actor="vera")  # attempts == 0
    tx.authorize(world, "t1", actor="bob")
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED
    tx.flag_for_review(world, "t1", actor="vera")
    tx.abort(world, "t1", actor="bob")
    assert tx.get_transaction(world, "t1")["status"] == tx.ABORTED


def test_reconcile_all_includes_unknown_outcome(world):
    _unknown(world, "t1")
    tx.propose(world, "t2", "pay", {"amount": 5}, actor="alice")
    report = tx.reconcile_all(world, lambda key: None, actor="bob")
    assert report["retryable"] == ["t1"]
    assert report["skipped"] == ["t2"]
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED
