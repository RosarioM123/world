"""Mechanized verification of the transaction lifecycle (T1).

Two halves. First, the exhaustive model checker
(spec/tx_model_check.py) explores every reachable abstract state
for several max_attempts caps and asserts T1..T9; inject-bug mode
re-allows authorize-from-executing (the bug fixed 2026-12-12) and
must produce the T9 counterexample, proving the checker has teeth.

Second, conformance: the model's guards are a transcription of the
implementation, so this file drives the real API into every status
(with and without a receipt where both exist) and tries every
public action, comparing enabled-or-refused and the landing status
against the model. If the code and the model drift apart, this
fails.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "spec"))

from tx_model_check import State, actions, check

from world import World
from world.transactions import (
    TransactionError,
    abort,
    authorize,
    begin_execution,
    commit,
    flag_for_review,
    get_transaction,
    propose,
    reconcile,
    record_observation,
    verify,
)


@pytest.mark.parametrize("cap", [None, 1, 2, 3])
def test_lifecycle_model_holds(cap):
    stats = check(cap)
    assert stats["states"] >= 13  # sanity: the space was explored
    assert stats["edges"] > stats["states"]


def test_lifecycle_checker_detects_injected_bug():
    with pytest.raises(AssertionError, match="T9 violated"):
        check(None, inject_bug=True)


def _drive(world, target):
    """Drive tx1 into ``target`` status through the public API."""
    propose(world, "tx1", "pay", {"amount": 10}, actor="alice")
    if target == "proposed":
        return
    if target == "aborted":
        abort(world, "tx1", actor="bob")
        return
    authorize(world, "tx1", actor="bob")
    if target == "authorized":
        return
    if target == "needs_review_no_receipt":
        flag_for_review(world, "tx1", actor="vera")
        return
    key = begin_execution(world, "tx1", actor="carol")
    if target == "executing":
        return
    if target == "needs_review_executed_no_receipt":
        flag_for_review(world, "tx1", actor="vera")
        return
    record_observation(
        world, "tx1", {"idempotency_key": key, "outcome": "paid"}, actor="carol"
    )
    if target == "observed":
        return
    if target == "needs_review_receipt":
        flag_for_review(world, "tx1", actor="vera")
        return
    verify(world, "tx1", lambda receipt, payload: True, actor="vera")
    if target == "verified":
        return
    commit(world, "tx1", actor="carol")
    assert target == "committed", target


# target -> abstract model state the setup must produce (cap None)
SETUPS = {
    "proposed": State("proposed", False, 0, None, False),
    "authorized": State("authorized", False, 0, None, False),
    "executing": State("executing", False, 1, None, False),
    "observed": State("observed", True, 1, None, False),
    "verified": State("verified", True, 1, None, True),
    "committed": State("committed", True, 1, None, True),
    "aborted": State("aborted", False, 0, None, False),
    "needs_review_no_receipt": State("needs_review", False, 0, None, False),
    "needs_review_receipt": State("needs_review", True, 1, None, False),
    "needs_review_executed_no_receipt": State("needs_review", False, 1, None, False, True),
}


def _attempt(world, action):
    """Run one public action; return the landing status or raise."""
    record = get_transaction(world, "tx1")
    key = record["idempotency_key"]
    receipt = {"idempotency_key": key, "outcome": "paid"}
    if action == "authorize":
        authorize(world, "tx1", actor="bob")
    elif action == "abort":
        abort(world, "tx1", actor="bob")
    elif action == "begin_execution":
        begin_execution(world, "tx1", actor="carol")
    elif action == "record_observation":
        record_observation(world, "tx1", receipt, actor="carol")
    elif action == "verify_pass":
        verify(world, "tx1", lambda r, p: True, actor="vera")
    elif action == "verify_fail":
        verify(world, "tx1", lambda r, p: False, actor="vera")
    elif action == "commit":
        commit(world, "tx1", actor="carol")
    elif action == "flag_for_review":
        flag_for_review(world, "tx1", actor="vera")
    elif action == "reconcile_found":
        reconcile(world, "tx1", lambda k: receipt, actor="bob")
    elif action == "reconcile_absent":
        reconcile(world, "tx1", lambda k: None, actor="bob")
    elif action == "reconcile_unknown":

        def boom(k):
            raise RuntimeError("lookup unavailable")

        reconcile(world, "tx1", boom, actor="bob")
    else:  # pragma: no cover - guards the table below
        raise AssertionError(action)
    return get_transaction(world, "tx1")["status"]


ALL_ACTIONS = [
    "authorize",
    "abort",
    "begin_execution",
    "record_observation",
    "verify_pass",
    "verify_fail",
    "commit",
    "flag_for_review",
    "reconcile_found",
    "reconcile_absent",
    "reconcile_unknown",
]


@pytest.mark.parametrize("target", sorted(SETUPS))
@pytest.mark.parametrize("action", ALL_ACTIONS)
def test_model_conformance(tmp_path, target, action):
    world = World(f"conf-{target}-{action}", dir=tmp_path)
    _drive(world, target)
    model_state = SETUPS[target]
    enabled = dict(actions(model_state))
    if action in enabled:
        landing = _attempt(world, action)
        assert landing == enabled[action].status, (
            f"{action} from {target}: code landed in {landing}, "
            f"model says {enabled[action].status}"
        )
    else:
        with pytest.raises(TransactionError):
            _attempt(world, action)
        assert get_transaction(world, "tx1")["status"] == model_state.status, (
            f"refused {action} from {target} still moved the transaction"
        )


def test_model_conformance_at_cap(tmp_path):
    # cap=1, one attempt spent, reconcile_absent returns to
    # authorized at cap: begin_execution escalates to needs_review
    # (model begin_at_cap), authorize from that review is refused,
    # abort stays open because the outcome is known absent, not
    # unknown. Each step checked against the model.
    world = World("conf-cap", dir=tmp_path)
    propose(world, "tx1", "pay", {"amount": 10, "max_attempts": 1}, actor="alice")
    authorize(world, "tx1", actor="bob")
    begin_execution(world, "tx1", actor="carol")
    assert reconcile(world, "tx1", lambda k: None, actor="bob") == "retryable"
    at_cap = State("authorized", False, 1, 1, False)
    assert dict(actions(at_cap))["begin_at_cap"].status == "needs_review"
    with pytest.raises(TransactionError):
        begin_execution(world, "tx1", actor="carol")
    assert get_transaction(world, "tx1")["status"] == "needs_review"
    review_at_cap = State("needs_review", False, 1, 1, False)
    enabled = dict(actions(review_at_cap))
    assert "authorize" not in enabled
    assert enabled["abort"].status == "aborted"
    with pytest.raises(TransactionError):
        authorize(world, "tx1", actor="bob")
    abort(world, "tx1", actor="bob")
    assert get_transaction(world, "tx1")["status"] == "aborted"
