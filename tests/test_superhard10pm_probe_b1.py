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
    world.update(doc, actor="mallory", note="tamper", _allow_reserved={"transactions", "sagas"})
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


# Bug 1: reconcile must pin the executing attempt it looked up.


def test_reconcile_absent_does_not_cancel_newer_attempt(world):
    _executing(world)

    def lookup(key):
        assert tx.reconcile(world, "t1", lambda k: None, actor="bob") == "retryable"
        tx.begin_execution(world, "t1", actor="carol")

    with pytest.raises(tx.TransactionError, match="changed during reconciliation"):
        tx.reconcile(world, "t1", lookup, actor="bob")
    record = tx.get_transaction(world, "t1")
    assert record["status"] == tx.EXECUTING
    assert record["attempts"] == 2


def test_reconcile_found_does_not_land_on_newer_attempt(world):
    key = _executing(world)

    def lookup(k):
        assert tx.reconcile(world, "t1", lambda kk: None, actor="bob") == "retryable"
        tx.begin_execution(world, "t1", actor="carol")
        return {"idempotency_key": key, "outcome": "paid"}

    with pytest.raises(tx.TransactionError, match="changed during reconciliation"):
        tx.reconcile(world, "t1", lookup, actor="bob")
    record = tx.get_transaction(world, "t1")
    assert record["status"] == tx.EXECUTING
    assert record["attempts"] == 2
    assert record["receipt"] is None


def test_reconcile_absent_does_not_erase_flag_during_lookup(world):
    _executing(world)

    def lookup(key):
        tx.flag_for_review(world, "t1", actor="vera", reason="suspect")

    with pytest.raises(tx.TransactionError, match="changed during reconciliation"):
        tx.reconcile(world, "t1", lookup, actor="bob")
    record = tx.get_transaction(world, "t1")
    assert record["status"] == tx.NEEDS_REVIEW
    assert record["review_reason"] == "suspect"


# Bug 2: a valid receipt must land even if flagged during the call,
# and must be recordable from needs_review for a begun attempt.


def test_reconcile_found_lands_after_flag_during_lookup(world):
    key = _executing(world)

    def lookup(k):
        tx.flag_for_review(world, "t1", actor="vera", reason="suspect")
        return {"idempotency_key": key, "outcome": "paid"}

    assert tx.reconcile(world, "t1", lookup, actor="bob") == "observed"
    record = tx.get_transaction(world, "t1")
    assert record["status"] == tx.OBSERVED
    assert record["receipt"]["outcome"] == "paid"
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="bob")


def test_record_observation_lands_after_flag_during_store(world):
    key = _executing(world)

    class Store:
        def get(self, k):
            return None

        def record(self, receipt):
            tx.flag_for_review(world, "t1", actor="vera", reason="suspect")

    record = tx.record_observation(
        world,
        "t1",
        {"idempotency_key": key, "outcome": "paid"},
        actor="carol",
        receipt_store=Store(),
    )
    assert record["status"] == tx.OBSERVED
    assert record["receipt"]["outcome"] == "paid"


def test_record_observation_from_needs_review_begun_attempt(world):
    key = _executing(world)
    tx.flag_for_review(world, "t1", actor="vera", reason="outcome unknown")
    record = tx.record_observation(
        world, "t1", {"idempotency_key": key, "outcome": "paid"}, actor="carol"
    )
    assert record["status"] == tx.OBSERVED
    tx.verify(world, "t1", lambda r, p: True, actor="vera")
    assert tx.commit(world, "t1", actor="carol")["status"] == tx.COMMITTED


def test_record_observation_refused_without_begun_attempt(world):
    tx.propose(world, "t1", "pay", {"amount": 1}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    tx.flag_for_review(world, "t1", actor="vera", reason="hold")
    key = tx.get_transaction(world, "t1")["idempotency_key"]
    with pytest.raises(tx.TransactionError):
        tx.record_observation(
            world, "t1", {"idempotency_key": key, "outcome": "paid"}, actor="carol"
        )


def test_record_observation_cannot_erase_failed_verification(world):
    key = _executing(world)
    receipt = {"idempotency_key": key, "outcome": "paid"}
    tx.record_observation(world, "t1", receipt, actor="carol")
    tx.verify(world, "t1", lambda r, p: False, actor="vera")
    with pytest.raises(tx.TransactionError):
        tx.record_observation(world, "t1", receipt, actor="carol")
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


# Bug 13: undeclared policy fields injected into a step payload.


@pytest.mark.parametrize(
    "field,value", [("requires_approval", True), ("max_attempts", 1)]
)
def test_saga_step_undeclared_policy_field_is_malformed(world, field, value):
    sagas.create_saga(
        world,
        "sg",
        [
            {
                "tx_id": "s0",
                "kind": "pay",
                "payload": {"amount": 1},
                "compensation": None,
            }
        ],
        actor="a",
    )
    doc, _version = world.read()
    doc["transactions"]["s0"]["payload"][field] = value
    world.update(doc, actor="mallory", note="tamper", _allow_reserved={"transactions", "sagas"})
    with pytest.raises(sagas.SagaError, match="malformed"):
        sagas.saga_status(world, "sg")


# Bug 3: an aborted compensation plus a stale flag must not revive
# rollback of a fully completed saga.


def test_aborted_compensation_does_not_revive_completed_saga(world):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.authorize(world, "s1", actor="a")
    tx.flag_for_review(world, "s1", actor="a", reason="hold")
    created = sagas.begin_compensation(world, "sg", actor="a")
    tx.abort(world, created[0], actor="a")
    # The failed step recovers and the saga completes; the
    # compensating flag is still set and the only compensation
    # on record is aborted.
    _complete(world, "s1")
    assert sagas.saga_status(world, "sg")["overall"] == "completed"
    assert sagas.plan_compensation(world, "sg") == {
        "plan": [],
        "uncompensatable": [],
        "blocked": [],
    }
    with pytest.raises(sagas.SagaError, match="no failed step"):
        sagas.begin_compensation(world, "sg", actor="a")


def test_aborted_compensation_retries_while_step_still_failed(world):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    created = sagas.begin_compensation(world, "sg", actor="a")
    tx.abort(world, created[0], actor="a")
    retry = sagas.begin_compensation(world, "sg", actor="a")
    assert retry == ["s0:compensate:2"]


# Bug 20: saga status and plan naming must agree around blocked
# compensation.


def test_status_names_uncompensatable_when_plan_does(world):
    steps = [
        {"tx_id": "s0", "kind": "pay", "payload": {}, "compensation": None},
        {
            "tx_id": "s1",
            "kind": "ship",
            "payload": {},
            "compensation": {"kind": "unship", "payload": {}},
        },
    ]
    sagas.create_saga(world, "sg", steps, actor="a")
    _complete(world, "s0")
    _complete(world, "s1")
    tx.propose(
        world,
        "manual",
        "unship",
        {"saga_id": "sg", "compensates": "s1"},
        actor="a",
    )
    _complete(world, "manual")
    plan = sagas.plan_compensation(world, "sg")
    status = sagas.saga_status(world, "sg")
    assert plan["uncompensatable"] == ["s0"]
    assert status["uncompensatable"] == plan["uncompensatable"]
    assert status["overall"] == "compensation_blocked"


def test_needs_review_compensation_without_receipt_is_blocked(world):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    created = sagas.begin_compensation(world, "sg", actor="a")
    tx.authorize(world, created[0], actor="a")
    tx.flag_for_review(world, created[0], actor="a", reason="hold")
    plan = sagas.plan_compensation(world, "sg")
    assert plan["blocked"] == ["s0"]
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"


def test_plan_not_blocked_after_compensated_despite_squat(world):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    created = sagas.begin_compensation(world, "sg", actor="a")
    _complete(world, created[0])
    tx.propose(
        world,
        "squat",
        "other",
        {"saga_id": "sg", "compensates": "s0"},
        actor="mallory",
    )
    assert sagas.saga_status(world, "sg")["overall"] == "compensated"
    plan = sagas.plan_compensation(world, "sg")
    assert plan == {"plan": [], "uncompensatable": [], "blocked": []}


def test_aborted_only_compensation_status_needs_compensation(world):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    created = sagas.begin_compensation(world, "sg", actor="a")
    tx.abort(world, created[0], actor="a")
    # Flag is set but nothing is in flight; a retry is needed,
    # not compensation in progress.
    assert sagas.saga_status(world, "sg")["overall"] == "needs_compensation"


# Bug 16: begin_compensation must not silently return [] when an
# executing step blocks compensation.


def test_begin_compensation_raises_naming_executing_blocker(world):
    steps = _steps() + [
        {"tx_id": "s2", "kind": "notify", "payload": {}, "compensation": None}
    ]
    sagas.create_saga(world, "sg", steps, actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    tx.authorize(world, "s2", actor="a")
    tx.begin_execution(world, "s2", actor="a")
    assert sagas.plan_compensation(world, "sg")["blocked"] == ["s2"]
    with pytest.raises(sagas.SagaError, match="s2"):
        sagas.begin_compensation(world, "sg", actor="a")
    # Nothing was proposed behind the executing step.
    assert [r["tx_id"] for r in tx.list_transactions(world)] == ["s0", "s1", "s2"]


# Bug 14: begin_compensation is idempotent under concurrency.


def test_begin_compensation_concurrent_winner_is_already_begun(world, monkeypatch):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    real_plan = sagas.plan_compensation

    def racing_plan(w, saga_id):
        plan = real_plan(w, saga_id)
        monkeypatch.setattr(sagas, "plan_compensation", real_plan)
        assert sagas.begin_compensation(w, saga_id, actor="winner") == ["s0:compensate"]
        return plan

    monkeypatch.setattr(sagas, "plan_compensation", racing_plan)
    # The loser planned the same compensation id the winner just
    # created; that is already begun, not an error.
    assert sagas.begin_compensation(world, "sg", actor="loser") == []
    assert tx.get_transaction(world, "s0:compensate")["status"] == tx.PROPOSED
    assert sagas.get_saga(world, "sg")["compensating"] is True


def test_begin_compensation_squatted_id_raises_saga_error(world, monkeypatch):
    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    real_plan = sagas.plan_compensation

    def racing_plan(w, saga_id):
        plan = real_plan(w, saga_id)
        tx.propose(w, "s0:compensate", "unrelated", {}, actor="mallory")
        return plan

    monkeypatch.setattr(sagas, "plan_compensation", racing_plan)
    with pytest.raises(sagas.SagaError, match="s0:compensate"):
        sagas.begin_compensation(world, "sg", actor="a")


# Bug 21: the compensating flag write must not silently give up.


def test_begin_compensation_flag_write_conflict_raises(world, monkeypatch):
    from world.core import ConflictError

    sagas.create_saga(world, "sg", _steps(), actor="a")
    _complete(world, "s0")
    tx.abort(world, "s1", actor="a")
    real_update = world.update

    def conflicting(
        doc,
        actor=None,
        note="",
        expected_version=None,
        idempotency_key=None,
        _allow_reserved=None,
    ):
        if note.startswith("begin compensation"):
            raise ConflictError("forced conflict")
        return real_update(
            doc,
            actor=actor,
            note=note,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
            _allow_reserved=_allow_reserved,
        )

    monkeypatch.setattr(world, "update", conflicting)
    with pytest.raises(sagas.SagaError, match="compensating flag"):
        sagas.begin_compensation(world, "sg", actor="a")
    # The compensation was proposed; a retry must be able to land
    # the flag without proposing a duplicate.
    monkeypatch.setattr(world, "update", real_update)
    assert sagas.begin_compensation(world, "sg", actor="a") == []
    assert sagas.get_saga(world, "sg")["compensating"] is True


# Bug 15: concurrent create_saga must not orphan loser steps, and
# the documented recovery must work.


def test_concurrent_create_saga_loser_steps_aborted_not_orphaned(world, monkeypatch):
    real_propose = tx.propose
    state = {"raced": False}

    def racing_propose(w, tx_id, kind, payload, actor=None, registry=None):
        result = real_propose(w, tx_id, kind, payload, actor=actor, registry=registry)
        if not state["raced"] and payload.get("saga_id") == "sg":
            state["raced"] = True
            sagas.create_saga(
                world,
                "sg",
                [{"tx_id": "w0", "kind": "pay", "payload": {}, "compensation": None}],
                actor="winner",
            )
        return result

    monkeypatch.setattr(sagas.tx, "propose", racing_propose)
    loser_steps = [
        {"tx_id": "l0", "kind": "pay", "payload": {}, "compensation": None},
        {"tx_id": "l1", "kind": "ship", "payload": {}, "compensation": None},
    ]
    with pytest.raises(sagas.SagaError, match="already exists"):
        sagas.create_saga(world, "sg", loser_steps, actor="loser")
    monkeypatch.setattr(sagas.tx, "propose", real_propose)
    # Loser steps are aborted by cleanup, never left proposed
    # where someone could execute them; winner saga is intact.
    assert tx.get_transaction(world, "l0")["status"] == tx.ABORTED
    assert tx.get_transaction(world, "l1")["status"] == tx.ABORTED
    assert sagas.saga_status(world, "sg")["overall"] == "active"
    # Aborted step ids can never be reused, and the error says so.
    with pytest.raises(sagas.SagaError, match="new step tx_ids"):
        sagas.create_saga(world, "sg2", loser_steps, actor="a")
    # Documented recovery: new saga_id and new step tx_ids.
    retry_steps = [
        {"tx_id": "l0-retry", "kind": "pay", "payload": {}, "compensation": None},
        {"tx_id": "l1-retry", "kind": "ship", "payload": {}, "compensation": None},
    ]
    assert sagas.create_saga(world, "sg2", retry_steps, actor="a")["saga_id"] == "sg2"


def test_create_saga_midway_collision_aborts_created_steps(world, monkeypatch):
    real_propose = tx.propose
    state = {"raced": False}

    def racing_propose(w, tx_id, kind, payload, actor=None, registry=None):
        result = real_propose(w, tx_id, kind, payload, actor=actor, registry=registry)
        if not state["raced"] and tx_id == "l0":
            state["raced"] = True
            real_propose(w, "l1", "other", {}, actor="mallory")
        return result

    monkeypatch.setattr(sagas.tx, "propose", racing_propose)
    steps = [
        {"tx_id": "l0", "kind": "pay", "payload": {}, "compensation": None},
        {"tx_id": "l1", "kind": "ship", "payload": {}, "compensation": None},
    ]
    with pytest.raises(tx.TransactionError):
        sagas.create_saga(world, "sg", steps, actor="a")
    monkeypatch.setattr(sagas.tx, "propose", real_propose)
    assert tx.get_transaction(world, "l0")["status"] == tx.ABORTED
