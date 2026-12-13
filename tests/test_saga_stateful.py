"""Stateful differential testing of saga compensation (T2).

A Hypothesis state machine drives a real two-step saga through
random interleavings of step lifecycle actions, manual
compensation proposals, compensation lifecycle actions, and
begin_compensation calls (including calls that must be refused).
After every step the real saga is abstracted into the model in
spec/saga_model_check.py and checked three ways: the S1 to S9
configuration properties hold, saga_status overall matches the
model, and plan_compensation matches the model plan, blocked,
and uncompensatable lists.

The exhaustive checker proves the model over every abstract
configuration; this machine proves the implementation follows
the model under arbitrary interleavings, which the sampled
conformance pairs cannot enumerate.
"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "spec"))

import saga_model_check as model
from saga_model_check import Step

from world import World, sagas
from world import transactions as tx

pytest.importorskip("hypothesis")

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

STEP_ACTIONS = [
    "authorize",
    "begin",
    "observe",
    "verify_pass",
    "verify_fail",
    "commit",
    "abort",
    "flag",
    "reconcile_absent",
    "reconcile_found",
]


class SagaMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.world = World("saga-stateful", dir=self._tmp.name)
        steps = [
            {
                "tx_id": f"s{i}",
                "kind": f"pay{i}",
                "payload": {"amount": 100},
                "compensation": {"kind": f"refund{i}", "payload": {"amount": 100}},
            }
            for i in range(2)
        ]
        sagas.create_saga(self.world, "sg", steps, actor="agent-a")
        self.manual_counter = 0

    def teardown(self):
        self._tmp.cleanup()

    def _drive(self, tx_id, action):
        world = self.world
        try:
            if action == "authorize":
                tx.authorize(world, tx_id, actor="agent-a")
            elif action == "begin":
                tx.begin_execution(world, tx_id, actor="agent-a")
            elif action == "observe":
                record = tx.get_transaction(world, tx_id)
                tx.record_observation(
                    world,
                    tx_id,
                    {"idempotency_key": record["idempotency_key"], "status": "done"},
                    actor="agent-a",
                )
            elif action == "verify_pass":
                tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
            elif action == "verify_fail":
                tx.verify(world, tx_id, lambda r, p: False, actor="agent-a")
            elif action == "commit":
                tx.commit(world, tx_id, actor="agent-a")
            elif action == "abort":
                tx.abort(world, tx_id, actor="agent-a")
            elif action == "flag":
                tx.flag_for_review(world, tx_id, actor="agent-a")
            elif action == "reconcile_absent":
                tx.reconcile(world, tx_id, lambda k: None, actor="agent-a")
            elif action == "reconcile_found":
                tx.reconcile(
                    world,
                    tx_id,
                    lambda k: {"idempotency_key": k, "status": "done"},
                    actor="agent-a",
                )
        except (tx.TransactionError, sagas.SagaError):
            pass  # refused actions are part of the interleaving space

    @rule(index=st.integers(0, 1), action=st.sampled_from(STEP_ACTIONS))
    def step_action(self, index, action):
        self._drive(f"s{index}", action)

    @rule()
    def begin_compensation(self):
        try:
            created = sagas.begin_compensation(self.world, "sg", actor="agent-a")
        except sagas.SagaError:
            return
        # S10 in the real system: a second begin proposes nothing.
        assert sagas.begin_compensation(self.world, "sg", actor="agent-a") == []
        assert isinstance(created, list)

    @rule(index=st.integers(0, 1))
    def manual_compensation(self, index):
        self.manual_counter += 1
        try:
            tx.propose(
                self.world,
                f"s{index}:manual:{self.manual_counter}",
                f"refund{index}",
                {"amount": 100, "saga_id": "sg", "compensates": f"s{index}"},
                actor="agent-a",
            )
        except tx.TransactionError:
            pass

    @rule(action=st.sampled_from(STEP_ACTIONS))
    def compensation_action(self, action):
        saga = sagas.get_saga(self.world, "sg")
        comp_ids = []
        for step in saga["steps"]:
            for record in sagas._compensation_records(
                self.world, "sg", step, sagas._step_tx_ids(saga)
            ):
                comp_ids.append(record["tx_id"])
        for comp_id in sorted(comp_ids):
            self._drive(comp_id, action)

    def _abstract(self) -> tuple[Step, Step]:
        saga = sagas.get_saga(self.world, "sg")
        records = sagas._step_records(self.world, saga)
        abstract = []
        for step in saga["steps"]:
            record = records[step["tx_id"]]
            comps = sagas._compensation_records(
                self.world, "sg", step, sagas._step_tx_ids(saga)
            )
            live = sum(
                1
                for c in comps
                if c["status"]
                in (tx.PROPOSED, tx.AUTHORIZED, tx.EXECUTING, tx.OBSERVED, tx.VERIFIED)
            )
            abstract.append(
                Step(
                    status=record["status"],
                    receipt=record.get("receipt") is not None,
                    begun=tx._unknown_outcome(record)
                    or (
                        record["status"] != tx.NEEDS_REVIEW
                        and record.get("attempts", 0) >= 1
                    ),
                    was_failed=any(
                        entry.get("to") in (tx.ABORTED, tx.NEEDS_REVIEW)
                        for entry in record.get("history", [])
                    ),
                    recovered=sagas._recovered_after_compensation(
                        self.world, saga, step, record
                    ),
                    declared=step.get("compensation") is not None,
                    live=live,
                    review=sum(1 for c in comps if c["status"] == tx.NEEDS_REVIEW),
                    committed_c=sum(1 for c in comps if c["status"] == tx.COMMITTED),
                    aborted_c=sum(1 for c in comps if c["status"] == tx.ABORTED),
                    squat=bool(
                        sagas._squatted_compensations(
                            self.world, "sg", step, sagas._step_tx_ids(saga)
                        )
                    ),
                )
            )
        return tuple(abstract)  # type: ignore[return-value]

    @invariant()
    def model_agrees(self):
        abstract = self._abstract()
        model.check_configuration(abstract)
        status = sagas.saga_status(self.world, "sg")
        plan = sagas.plan_compensation(self.world, "sg")
        assert status["overall"] == model.overall(abstract), abstract
        assert [p["for_tx_id"] for p in plan["plan"]] == [
            f"s{i}" for i in model.plan(abstract)[0]
        ], abstract
        assert plan["blocked"] == [f"s{i}" for i in model.plan(abstract)[2]], abstract
        assert status["uncompensatable"] == [
            f"s{i}" for i in model.uncompensatable(abstract)
        ], abstract


TestSagaMachine = SagaMachine.TestCase
TestSagaMachine.settings = settings(
    max_examples=12, stateful_step_count=20, deadline=None
)
