"""Stateful differential testing of the transaction lifecycle (T2).

A Hypothesis state machine drives one real transaction through
random sequences of public actions (including actions that should
be refused) and checks every step against the abstract model in
spec/tx_model_check.py: an action the model enables must succeed
and land in the model's successor state (status, attempts, receipt
presence); an action the model does not enable must raise
TransactionError and leave the record untouched, except the
begin_at_cap escalation, which raises after moving to needs_review
exactly as the model states.

The exhaustive checker proves the model; this machine proves the
implementation follows the model under arbitrary interleavings of
valid and invalid calls, which the per-status conformance table
cannot enumerate.
"""

import itertools
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "spec"))

from tx_model_check import State, actions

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

pytest.importorskip("hypothesis")

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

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


class TxMachine(RuleBasedStateMachine):
    cap = None

    def __init__(self):
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.world = World("tx-stateful", dir=self._tmp.name)
        payload = {"amount": 10}
        if self.cap is not None:
            payload["max_attempts"] = self.cap
        propose(self.world, "tx1", "pay", payload, actor="alice")
        self.model = State("proposed", False, 0, self.cap, False)

    def teardown(self):
        self._tmp.cleanup()

    def _attempt(self, action):
        record = get_transaction(self.world, "tx1")
        receipt = {"idempotency_key": record["idempotency_key"], "outcome": "paid"}
        if action == "authorize":
            authorize(self.world, "tx1", actor="bob")
        elif action == "abort":
            abort(self.world, "tx1", actor="bob")
        elif action == "begin_execution":
            begin_execution(self.world, "tx1", actor="carol")
        elif action == "record_observation":
            record_observation(self.world, "tx1", receipt, actor="carol")
        elif action == "verify_pass":
            verify(self.world, "tx1", lambda r, p: True, actor="vera")
        elif action == "verify_fail":
            verify(self.world, "tx1", lambda r, p: False, actor="vera")
        elif action == "commit":
            commit(self.world, "tx1", actor="carol")
        elif action == "flag_for_review":
            flag_for_review(self.world, "tx1", actor="vera")
        elif action == "reconcile_found":
            reconcile(self.world, "tx1", lambda k: receipt, actor="bob")
        elif action == "reconcile_absent":
            reconcile(self.world, "tx1", lambda k: None, actor="bob")
        elif action == "reconcile_unknown":

            def boom(k):
                raise RuntimeError("lookup unavailable")

            reconcile(self.world, "tx1", boom, actor="bob")

    @rule(action=st.sampled_from(ALL_ACTIONS))
    def step(self, action):
        enabled = dict(actions(self.model))
        # begin_execution at cap is the model's begin_at_cap edge:
        # it raises, but the escalation transition still lands.
        model_action = action
        if action == "begin_execution" and "begin_at_cap" in enabled:
            model_action = "begin_at_cap"
        before = get_transaction(self.world, "tx1")
        if model_action in enabled and model_action != "begin_at_cap":
            self._attempt(action)
            self.model = enabled[model_action]
        elif model_action == "begin_at_cap":
            with pytest.raises(TransactionError):
                self._attempt(action)
            self.model = enabled[model_action]
        else:
            with pytest.raises(TransactionError):
                self._attempt(action)
            after = get_transaction(self.world, "tx1")
            assert after["status"] == before["status"]
            assert after["attempts"] == before["attempts"]
            assert (after.get("receipt") is not None) == (
                before.get("receipt") is not None
            )

    @invariant()
    def record_matches_model(self):
        record = get_transaction(self.world, "tx1")
        assert record["status"] == self.model.status
        # Uncapped model attempts saturate at 4 (see tx_model_check);
        # below saturation they must match exactly.
        if self.model.attempts < 4:
            assert record["attempts"] == self.model.attempts
        else:
            assert record["attempts"] >= 4
        if self.cap is not None:
            assert record["attempts"] <= self.cap
        assert (record.get("receipt") is not None) == self.model.has_receipt
        # History always chains and ends at the claimed status.
        history = record["history"]
        assert history[-1]["to"] == record["status"]
        for previous, entry in itertools.pairwise(history):
            assert entry["from"] == previous["to"]


class TxMachineCapped(TxMachine):
    cap = 2


TestTxMachine = TxMachine.TestCase
TestTxMachine.settings = settings(
    max_examples=25, stateful_step_count=30, deadline=None
)

TestTxMachineCapped = TxMachineCapped.TestCase
TestTxMachineCapped.settings = settings(
    max_examples=25, stateful_step_count=30, deadline=None
)
