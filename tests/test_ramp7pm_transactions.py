"""Day 30 19:00 ramp: transaction, saga, receipt hardening.

Each test pins a failure mode confirmed by adversarial probing:
a receipt-bearing transaction could be re-executed, the RBAC gate
checked the approver string instead of the caller, several
transitions could not be gated at all, one malformed stored record
crashed batch reconciliation for everyone, saga compensation ran
on a fully successful saga and could block silently forever, and
receipt conflict detection conflated 1, True, and 1.0.
"""

import pytest

from world import World
from world.actors import Actor, ActorRegistry, PermissionDenied, Role
from world.receipts import (
    InMemoryReceiptStore,
    ReceiptConflictError,
    SqliteReceiptStore,
)
from world.sagas import (
    SagaError,
    begin_compensation,
    create_saga,
    plan_compensation,
    saga_status,
)
from world.transactions import (
    TransactionError,
    abort,
    authorize,
    begin_execution,
    commit,
    flag_for_review,
    get_transaction,
    live_transactions,
    propose,
    reconcile,
    reconcile_all,
    record_observation,
    stale_executing,
    verify,
)


@pytest.fixture()
def world(tmp_path):
    return World("ramp7pm", dir=tmp_path)


@pytest.fixture()
def registry():
    reg = ActorRegistry()
    reg.register(Actor("alice", roles={Role.CONTRIBUTOR}))
    reg.register(Actor("bob", roles={Role.APPROVER}))
    reg.register(Actor("carol", roles={Role.EXECUTOR}))
    reg.register(Actor("vera", roles={Role.VERIFIER}))
    return reg


def _observed(world, tx_id="tx1", amount=10):
    propose(world, tx_id, "pay", {"amount": amount}, actor="alice")
    authorize(world, tx_id, actor="bob")
    key = begin_execution(world, tx_id, actor="carol")
    record_observation(
        world, tx_id, {"idempotency_key": key, "amount": amount}, actor="carol"
    )
    return key


def _committed_step(world, tx_id):
    propose(world, tx_id, "step", {}, actor="alice")
    authorize(world, tx_id, actor="bob")
    key = begin_execution(world, tx_id, actor="carol")
    record_observation(world, tx_id, {"idempotency_key": key, "ok": True}, actor="carol")
    verify(world, tx_id, lambda r, p: True, actor="vera")
    commit(world, tx_id, actor="carol")


# --- receipt-bearing transactions must never re-execute ---


def test_verified_then_flagged_cannot_reauthorize(world):
    _observed(world)
    verify(world, "tx1", lambda r, p: True, actor="vera")
    flag_for_review(world, "tx1", actor="vera", reason="second look")
    with pytest.raises(TransactionError):
        authorize(world, "tx1", actor="bob")
    assert get_transaction(world, "tx1")["receipt"]["amount"] == 10


def test_failed_verify_cannot_reauthorize_or_overwrite_receipt(world):
    _observed(world)
    verify(world, "tx1", lambda r, p: False, actor="vera")
    with pytest.raises(TransactionError):
        authorize(world, "tx1", actor="bob")
    record = get_transaction(world, "tx1")
    assert record["status"] == "needs_review"
    assert record["receipt"]["amount"] == 10
    assert record["attempts"] == 1


def test_receipt_bearing_tx_cannot_abort(world):
    _observed(world)
    flag_for_review(world, "tx1", actor="vera")
    with pytest.raises(TransactionError):
        abort(world, "tx1", actor="bob", reason="pretend it never happened")


def test_needs_review_without_receipt_can_reauthorize(world):
    # The legitimate retry path stays open: no receipt, no execution
    # outcome recorded, re-authorization is the documented recovery.
    propose(world, "tx1", "pay", {}, actor="alice")
    authorize(world, "tx1", actor="bob")
    flag_for_review(world, "tx1", actor="vera")
    authorize(world, "tx1", actor="bob")
    assert get_transaction(world, "tx1")["status"] == "authorized"


# --- RBAC gate parity ---


def test_authorize_checks_caller_not_only_approver_string(world, registry):
    propose(
        world,
        "tx1",
        "pay",
        {"requires_approval": True},
        actor="alice",
        registry=registry,
    )
    with pytest.raises(PermissionDenied):
        authorize(world, "tx1", actor="eve-unknown", approver="bob", registry=registry)
    assert get_transaction(world, "tx1")["status"] == "proposed"


def test_authorize_checks_approver_permission_too(world, registry):
    propose(
        world,
        "tx1",
        "pay",
        {"requires_approval": True},
        actor="alice",
        registry=registry,
    )
    with pytest.raises(PermissionDenied):
        authorize(world, "tx1", actor="bob", approver="carol", registry=registry)


def test_observe_abort_flag_reconcile_are_gateable(world, registry):
    propose(world, "tx1", "pay", {}, actor="alice", registry=registry)
    authorize(world, "tx1", actor="bob", registry=registry)
    key = begin_execution(world, "tx1", actor="carol", registry=registry)
    with pytest.raises(PermissionDenied):
        record_observation(
            world,
            "tx1",
            {"idempotency_key": key, "amount": 1},
            actor="mallory",
            registry=registry,
        )
    with pytest.raises(PermissionDenied):
        flag_for_review(world, "tx1", actor="mallory", registry=registry)
    with pytest.raises(PermissionDenied):
        reconcile(world, "tx1", lambda k: None, actor="mallory", registry=registry)
    record_observation(
        world,
        "tx1",
        {"idempotency_key": key, "amount": 1},
        actor="carol",
        registry=registry,
    )
    propose(world, "tx2", "pay", {}, actor="alice", registry=registry)
    with pytest.raises(PermissionDenied):
        abort(world, "tx2", actor="mallory", registry=registry)
    abort(world, "tx2", actor="bob", registry=registry)


def test_reconcile_all_is_gateable(world, registry):
    with pytest.raises(PermissionDenied):
        reconcile_all(world, lambda k: None, actor="mallory", registry=registry)


def test_saga_create_and_compensate_are_gateable(world, registry):
    steps = [{"tx_id": "a", "kind": "step", "payload": {}}]
    with pytest.raises(PermissionDenied):
        create_saga(world, "s1", steps, actor="mallory", registry=registry)
    create_saga(world, "s1", steps, actor="alice", registry=registry)
    with pytest.raises(PermissionDenied):
        begin_compensation(world, "s1", actor="mallory", registry=registry)


# --- malformed stored records ---


def _seed_records(world, records):
    doc, version = world.read()
    new_doc = dict(doc)
    new_doc["transactions"] = records
    # Seed simulates stored state; plain path refuses reserved keys.
    world.update(
        new_doc,
        actor="seed",
        note="seed",
        expected_version=version,
        _allow_reserved={"transactions"},
    )


def test_reconcile_all_isolates_malformed_records(world):
    propose(world, "zz-good", "pay", {}, actor="alice")
    authorize(world, "zz-good", actor="bob")
    begin_execution(world, "zz-good", actor="carol")
    doc = world.state()
    records = dict(doc["transactions"])
    records["aa-bad"] = {"status": "executing"}  # no tx_id
    records["ab-worse"] = "not-a-record"
    _seed_records(world, records)
    report = reconcile_all(world, lambda k: None, actor="carol")
    assert report["retryable"] == ["zz-good"]
    assert "aa-bad" in report["unknown"]
    assert "ab-worse" in report["unknown"]
    assert get_transaction(world, "zz-good")["status"] == "authorized"


def test_live_transactions_skips_malformed_records(world):
    propose(world, "tx1", "pay", {}, actor="alice")
    records = dict(world.state()["transactions"])
    records["bad"] = 42
    _seed_records(world, records)
    assert [r["tx_id"] for r in live_transactions(world)] == ["tx1"]


def test_stale_executing_unknown_age_for_bad_timestamps(world):
    propose(world, "tx1", "pay", {}, actor="alice")
    authorize(world, "tx1", actor="bob")
    begin_execution(world, "tx1", actor="carol")
    for bad in ("yesterday", True, 9999999999.0):  # NaN cannot be stored
        records = dict(world.state()["transactions"])
        records["tx1"] = {**records["tx1"], "executing_since": bad}
        _seed_records(world, records)
        stale = stale_executing(world, max_age_seconds=60, now=1_800_000_000.0)
        assert [r["tx_id"] for r in stale] == ["tx1"], bad
        assert stale[0]["age_seconds"] is None, bad


def test_stale_executing_rejects_bad_now_and_max_age(world):
    with pytest.raises((TypeError, ValueError)):
        stale_executing(world, max_age_seconds=float("nan"))
    with pytest.raises((TypeError, ValueError)):
        stale_executing(world, max_age_seconds=60, now=float("inf"))


# --- sagas ---


def _saga(world, saga_id="s1"):
    create_saga(
        world,
        saga_id,
        [
            {
                "tx_id": "a",
                "kind": "step",
                "payload": {},
                "compensation": {"kind": "undo", "payload": {}},
            },
            {
                "tx_id": "b",
                "kind": "step",
                "payload": {},
                "compensation": {"kind": "undo", "payload": {}},
            },
        ],
        actor="alice",
    )


def test_compensation_refused_on_completed_saga(world):
    _saga(world)
    for tx_id in ("a", "b"):
        authorize(world, tx_id, actor="bob")
        key = begin_execution(world, tx_id, actor="carol")
        record_observation(
            world, tx_id, {"idempotency_key": key, "ok": True}, actor="carol"
        )
        verify(world, tx_id, lambda r, p: True, actor="vera")
        commit(world, tx_id, actor="carol")
    assert saga_status(world, "s1")["overall"] == "completed"
    with pytest.raises(SagaError):
        begin_compensation(world, "s1", actor="mallory")
    assert plan_compensation(world, "s1")["plan"] == []


def test_compensation_refused_on_active_saga_without_failure(world):
    _saga(world)
    with pytest.raises(SagaError):
        begin_compensation(world, "s1", actor="alice")


def test_aborted_compensation_can_be_retried(world):
    _saga(world)
    # a completes, b fails: compensation for a is needed.
    authorize(world, "a", actor="bob")
    key = begin_execution(world, "a", actor="carol")
    record_observation(world, "a", {"idempotency_key": key, "ok": True}, actor="carol")
    verify(world, "a", lambda r, p: True, actor="vera")
    commit(world, "a", actor="carol")
    abort(world, "b", actor="bob", reason="failed")
    created = begin_compensation(world, "s1", actor="alice")
    assert created == ["a:compensate"]
    abort(world, "a:compensate", actor="bob", reason="compensation itself failed")
    # The aborted compensation must not silently block retry forever.
    plan = plan_compensation(world, "s1")
    assert plan["plan"], plan
    created2 = begin_compensation(world, "s1", actor="alice")
    assert created2 and created2 != ["a:compensate"]
    assert get_transaction(world, created2[0])["status"] == "proposed"


def test_squatted_compensation_id_is_named_blocked(world):
    _saga(world)
    authorize(world, "a", actor="bob")
    key = begin_execution(world, "a", actor="carol")
    record_observation(world, "a", {"idempotency_key": key, "ok": True}, actor="carol")
    verify(world, "a", lambda r, p: True, actor="vera")
    commit(world, "a", actor="carol")
    abort(world, "b", actor="bob")
    propose(world, "a:compensate", "unrelated", {}, actor="mallory")
    plan = plan_compensation(world, "s1")
    assert "a" in plan["blocked"] or plan["plan"], plan


# --- receipts: strict type identity ---


@pytest.mark.parametrize("other", [True, 1.0, "1"])
def test_receipt_conflict_is_type_strict_in_memory(other):
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": "k", "amt": 1})
    with pytest.raises(ReceiptConflictError):
        store.record({"idempotency_key": "k", "amt": other})


@pytest.mark.parametrize("other", [True, 1.0])
def test_receipt_conflict_is_type_strict_sqlite(tmp_path, other):
    store = SqliteReceiptStore(tmp_path / "receipts.db")
    try:
        store.record({"idempotency_key": "k", "amt": 1})
        with pytest.raises(ReceiptConflictError):
            store.record({"idempotency_key": "k", "amt": other})
        # Identical receipt still returns the stored copy.
        assert store.record({"idempotency_key": "k", "amt": 1})["amt"] == 1
    finally:
        store.close()


def test_saga_reports_compensated_when_compensation_commits(world):
    _saga(world)
    authorize(world, "a", actor="bob")
    key = begin_execution(world, "a", actor="carol")
    record_observation(world, "a", {"idempotency_key": key, "ok": True}, actor="carol")
    verify(world, "a", lambda r, p: True, actor="vera")
    commit(world, "a", actor="carol")
    abort(world, "b", actor="bob")
    created = begin_compensation(world, "s1", actor="alice")
    assert saga_status(world, "s1")["overall"] == "compensating"
    authorize(world, created[0], actor="bob")
    ckey = begin_execution(world, created[0], actor="carol")
    record_observation(
        world, created[0], {"idempotency_key": ckey, "ok": True}, actor="carol"
    )
    verify(world, created[0], lambda r, p: True, actor="vera")
    commit(world, created[0], actor="carol")
    assert saga_status(world, "s1")["overall"] == "compensated"
