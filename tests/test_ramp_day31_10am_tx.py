"""Day 31 10:00 ramp regressions, probe B (transactions and friends).

Each test pins a confirmed failure: needs_review dead ends, saga
compensation claiming success while executed work stayed live,
receipt evidence being overwritten or dual-written divergently,
signature-invalid logs being extended, and malformed stored
records or non-canonical encodings leaking raw errors.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from world import World, actors, ed25519, receipts, sagas
from world import signed_events as se
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("ramp10am-tx", dir=tmp_path)


def _drive(world, tx_id, payload=None, verify=True, amount=100):
    tx.propose(world, tx_id, "pay", payload or {}, actor="agent")
    tx.authorize(world, tx_id, actor="agent")
    key = tx.begin_execution(world, tx_id, actor="agent")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "amount": amount}, actor="agent"
    )
    if verify is not None:
        tx.verify(world, tx_id, lambda r, p: verify, actor="agent")
    return key


def _complete(world, tx_id):
    tx.authorize(world, tx_id, actor="agent")
    key = tx.begin_execution(world, tx_id, actor="agent")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="agent")
    tx.commit(world, tx_id, actor="agent")


def _tamper_tx(world, tx_id, **changes):
    doc, version = world.read()
    record = dict(doc["transactions"][tx_id])
    record.update(changes)
    doc["transactions"] = {**doc["transactions"], tx_id: record}
    # Out-of-band tamper simulation; plain path refuses reserved keys.
    world.update(
        doc, actor="tamper", expected_version=version, _allow_reserved={"transactions"}
    )


def _saga(world, saga_id="s1", compensations=(True, True)):
    steps = []
    for i, comp in enumerate(compensations):
        steps.append(
            {
                "tx_id": f"step{i}",
                "kind": "pay",
                "payload": {"amount": 100},
                "compensation": (
                    {"kind": "refund", "payload": {"amount": 100}} if comp else None
                ),
            }
        )
    return sagas.create_saga(world, saga_id, steps, actor="agent")


# 1. needs_review with a receipt is resolvable, and saga-visible.


def test_needs_review_receipt_can_be_reverified_and_committed(world):
    _drive(world, "t1", verify=False)
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW
    # A second failing check stays in review with the receipt intact.
    tx.verify(world, "t1", lambda r, p: False, actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW
    tx.verify(world, "t1", lambda r, p: True, actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.VERIFIED
    tx.commit(world, "t1", actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.COMMITTED


def test_needs_review_without_receipt_cannot_verify(world):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    tx.flag_for_review(world, "t1", actor="agent", reason="check")
    with pytest.raises(tx.TransactionError):
        tx.verify(world, "t1", lambda r, p: True, actor="agent")


def test_saga_plans_compensation_for_executed_needs_review_step(world):
    _saga(world)
    tx.authorize(world, "step0", actor="agent")
    key = tx.begin_execution(world, "step0", actor="agent")
    tx.record_observation(
        world, "step0", {"idempotency_key": key, "amount": 100}, actor="agent"
    )
    tx.verify(world, "step0", lambda r, p: False, actor="agent")
    tx.abort(world, "step1", actor="agent")
    plan = sagas.plan_compensation(world, "s1")
    assert [e["for_tx_id"] for e in plan["plan"]] == ["step0"]
    assert sagas.saga_status(world, "s1")["overall"] == "needs_compensation"


# 2 and 3. Compensation wedges and false compensated states.


def test_compensation_verify_failure_surfaces_blocked_not_wedged(world):
    _saga(world)
    _complete(world, "step0")
    tx.abort(world, "step1", actor="agent")
    created = sagas.begin_compensation(world, "s1", actor="agent")
    comp = created[0]
    tx.authorize(world, comp, actor="agent")
    key = tx.begin_execution(world, comp, actor="agent")
    tx.record_observation(
        world, comp, {"idempotency_key": key, "amount": 1}, actor="agent"
    )
    tx.verify(world, comp, lambda r, p: False, actor="agent")
    # No duplicate refund is planned, and the saga says blocked,
    # never compensated and never silently compensating forever.
    plan = sagas.plan_compensation(world, "s1")
    assert plan["plan"] == []
    assert plan["blocked"] == ["step0"]
    assert sagas.saga_status(world, "s1")["overall"] == "compensation_blocked"
    # Resolution path: re-verify the compensation, then it completes.
    tx.verify(world, comp, lambda r, p: True, actor="agent")
    tx.commit(world, comp, actor="agent")
    assert sagas.saga_status(world, "s1")["overall"] == "compensated"


def test_saga_not_compensated_while_uncompensatable_step_executed(world):
    _saga(world, compensations=(True, False))
    _complete(world, "step0")
    _complete(world, "step1")
    # A third failure is needed to trigger compensation; use a
    # second saga shape instead: step1 uncompensatable executed,
    # step0 compensated, then a failure marker via needs_review
    # on a fresh saga is covered below. Here abort is impossible
    # post-commit, so assert the plan/status via manual comp.
    tx.propose(
        world,
        "manual-comp",
        "refund",
        {"amount": 100, "saga_id": "s1", "compensates": "step0"},
        actor="agent",
    )
    _complete(world, "manual-comp")
    assert sagas.saga_status(world, "s1")["overall"] != "compensated"


def test_saga_blocked_when_mixed_compensatable_and_uncompensatable(world):
    _saga(world, compensations=(True, False, True))
    _complete(world, "step0")
    _complete(world, "step1")
    tx.abort(world, "step2", actor="agent")
    created = sagas.begin_compensation(world, "s1", actor="agent")
    _complete(world, created[0])
    status = sagas.saga_status(world, "s1")
    assert status["overall"] == "compensation_blocked"
    assert status["uncompensatable"] == ["step1"]


def test_saga_not_compensated_while_duplicate_compensation_live(world):
    _saga(world)
    _complete(world, "step0")
    tx.abort(world, "step1", actor="agent")
    created = sagas.begin_compensation(world, "s1", actor="agent")
    _complete(world, created[0])
    assert sagas.saga_status(world, "s1")["overall"] == "compensated"
    # A duplicate live compensation can still execute a second
    # refund, so compensated must retract until it is resolved.
    tx.propose(
        world,
        "dup-comp",
        "refund",
        {"amount": 100, "saga_id": "s1", "compensates": "step0"},
        actor="agent",
    )
    assert sagas.saga_status(world, "s1")["overall"] == "compensating"
    plan = sagas.plan_compensation(world, "s1")
    assert plan["plan"] == []
    assert "step0" in plan["blocked"]
    tx.abort(world, "dup-comp", actor="agent")
    assert sagas.saga_status(world, "s1")["overall"] == "compensated"


# 4. Saga payload semantics validated before any step is proposed.


def test_saga_semantic_payload_validated_before_any_proposal(world):
    steps = [
        {"tx_id": "a", "kind": "pay", "payload": {}, "compensation": None},
        {
            "tx_id": "b",
            "kind": "pay",
            "payload": {"max_attempts": "three"},
            "compensation": None,
        },
    ]
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(world, "s1", steps, actor="agent")
    assert tx.list_transactions(world) == []


def test_saga_compensation_semantics_validated_upfront(world):
    steps = [
        {
            "tx_id": "a",
            "kind": "pay",
            "payload": {},
            "compensation": {
                "kind": "refund",
                "payload": {"requires_approval": "yes"},
            },
        }
    ]
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(world, "s1", steps, actor="agent")
    assert tx.list_transactions(world) == []


def test_saga_unknown_step_keys_rejected(world):
    steps = [
        {
            "tx_id": "a",
            "kind": "pay",
            "payload": {},
            "compensation": None,
            "surprise": True,
        }
    ]
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(world, "s1", steps, actor="agent")
    assert tx.list_transactions(world) == []


# 5. Stored receipts are never overwritten by observe or reconcile.


def test_observe_refuses_to_overwrite_existing_receipt(world):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    _tamper_tx(world, "t1", receipt={"idempotency_key": key, "amount": 100})
    with pytest.raises(tx.TransactionError):
        tx.record_observation(
            world, "t1", {"idempotency_key": key, "amount": 999}, actor="agent"
        )
    stored = tx.get_transaction(world, "t1")
    assert stored["receipt"]["amount"] == 100
    assert stored["status"] == tx.EXECUTING


def test_reconcile_preserves_existing_receipt_on_conflict_and_absence(world):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    _tamper_tx(world, "t1", receipt={"idempotency_key": key, "amount": 100})
    result = tx.reconcile(
        world, "t1", lambda k: {"idempotency_key": k, "amount": 999}, actor="agent"
    )
    assert result == "unknown"
    stored = tx.get_transaction(world, "t1")
    assert stored["status"] == tx.NEEDS_REVIEW
    assert stored["receipt"]["amount"] == 100


def test_reconcile_absence_with_existing_receipt_is_not_retryable(world):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    _tamper_tx(world, "t1", receipt={"idempotency_key": key, "amount": 100})
    assert tx.reconcile(world, "t1", lambda k: None, actor="agent") == "unknown"
    stored = tx.get_transaction(world, "t1")
    assert stored["status"] == tx.NEEDS_REVIEW
    assert stored["receipt"]["amount"] == 100


# 6. Verify and commit require a real receipt for this transaction.


@pytest.mark.parametrize(
    "receipt",
    [None, {"idempotency_key": "txkey-other", "amount": 1}, {"amount": 1}],
)
def test_verify_refuses_missing_or_foreign_receipt(world, receipt):
    _drive(world, "t1", verify=None)
    _tamper_tx(world, "t1", receipt=receipt)
    called = []
    with pytest.raises(tx.TransactionError):
        tx.verify(world, "t1", lambda r, p: called.append(r) or True, actor="agent")
    assert called == []
    assert tx.get_transaction(world, "t1")["status"] == tx.OBSERVED


@pytest.mark.parametrize(
    "receipt",
    [None, {"idempotency_key": "txkey-other", "amount": 1}],
)
def test_commit_refuses_missing_or_foreign_receipt(world, receipt):
    _drive(world, "t1", verify=True)
    _tamper_tx(world, "t1", receipt=receipt)
    with pytest.raises(tx.TransactionError):
        tx.commit(world, "t1", actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.VERIFIED


# 7. Receipt store dual-write: store failure leaves the tx untouched.


class _FailingStore:
    def get(self, key):
        return None

    def record(self, receipt):
        raise RuntimeError("store unavailable")


def test_observe_store_failure_leaves_transaction_executing(world):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    with pytest.raises(RuntimeError):
        tx.record_observation(
            world,
            "t1",
            {"idempotency_key": key, "amount": 100},
            actor="agent",
            receipt_store=_FailingStore(),
        )
    stored = tx.get_transaction(world, "t1")
    assert stored["status"] == tx.EXECUTING
    assert stored["receipt"] is None


def test_reconcile_store_failure_leaves_transaction_executing(world):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    tx.begin_execution(world, "t1", actor="agent")
    with pytest.raises(RuntimeError):
        tx.reconcile(
            world,
            "t1",
            lambda k: {"idempotency_key": k, "amount": 100},
            actor="agent",
            receipt_store=_FailingStore(),
        )
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_malformed_store_receipt_is_transaction_error(world):
    class BadStore:
        def get(self, key):
            return {"idempotency_key": key, "amount": float("nan")}

        def record(self, receipt):
            return receipt

    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    key = tx.begin_execution(world, "t1", actor="agent")
    with pytest.raises(tx.TransactionError):
        tx.record_observation(
            world,
            "t1",
            {"idempotency_key": key, "amount": 100},
            actor="agent",
            receipt_store=BadStore(),
        )


# 8. append_event refuses to extend a signature-invalid log.


def _registry_with(world, actor_id="alice", seed=b"\x01" * 32):
    secret, public = ed25519.create_keypair(seed)
    registry = actors.ActorRegistry()
    registry.register(
        actors.Actor(
            actor_id,
            roles=frozenset({actors.Role.CONTRIBUTOR}),
            public_key_hex=public.hex(),
        )
    )
    actors.save_registry(world, registry, actor="bootstrap")
    return secret, public


def test_append_event_refuses_signature_invalid_existing_log(world):
    secret, _public = _registry_with(world)
    se.append_event(
        world,
        actor_id="alice",
        secret_key=secret,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    doc, version = world.read()
    events = [dict(e) for e in doc["signed_events"]]
    events[0]["payload"] = {"tampered": True}
    # Keep the claimed hash consistent so only the signature is bad.
    events[0].pop("event_hash")
    doc["signed_events"] = events
    # Simulate out-of-band tampering: the plain path now refuses
    # reserved-key changes, so use the internal escape hatch.
    world.update(
        doc, actor="tamper", expected_version=version, _allow_reserved={"signed_events"}
    )
    with pytest.raises(ValueError, match="corrupt|signature"):
        se.append_event(
            world,
            actor_id="alice",
            secret_key=secret,
            event_type="e",
            payload={},
            timestamp="t2",
        )
    assert len(se.load_events(world)) == 1


def test_append_event_refuses_malformed_signature_without_registry(world):
    secret, _public = ed25519.create_keypair(b"\x02" * 32)
    se.append_event(
        world,
        actor_id="alice",
        secret_key=secret,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    doc, version = world.read()
    events = [dict(e) for e in doc["signed_events"]]
    events[0]["signature_hex"] = "not hex at all"
    doc["signed_events"] = events
    # Simulate out-of-band tampering: the plain path now refuses
    # reserved-key changes, so use the internal escape hatch.
    world.update(
        doc, actor="tamper", expected_version=version, _allow_reserved={"signed_events"}
    )
    with pytest.raises(ValueError, match="corrupt|signature"):
        se.append_event(
            world,
            actor_id="alice",
            secret_key=secret,
            event_type="e",
            payload={},
            timestamp="t2",
        )


# 9. max_attempts coercion and the review loop.


@pytest.mark.parametrize("cap", ["2", True, 1.5, 0, -1])
def test_stored_max_attempts_is_never_coerced(world, cap):
    tx.propose(world, "t1", "pay", {}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    _tamper_tx(world, "t1", payload={"max_attempts": cap})
    with pytest.raises(tx.TransactionError):
        tx.begin_execution(world, "t1", actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED


def test_max_attempts_review_loop_has_no_reauthorize_cycle(world):
    tx.propose(world, "t1", "pay", {"max_attempts": 1}, actor="agent")
    tx.authorize(world, "t1", actor="agent")
    tx.begin_execution(world, "t1", actor="agent")
    assert tx.reconcile(world, "t1", lambda k: None, actor="agent") == "retryable"
    with pytest.raises(tx.TransactionError):
        tx.begin_execution(world, "t1", actor="agent")
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW
    # Re-authorizing would only loop back to needs_review on the
    # next begin; refuse it. Abort remains the clean exit.
    with pytest.raises(tx.TransactionError, match="max_attempts"):
        tx.authorize(world, "t1", actor="agent")
    tx.abort(world, "t1", actor="agent", reason="attempts exhausted")
    assert tx.get_transaction(world, "t1")["status"] == tx.ABORTED


# 10. Outcome-less receipts cannot poison a store.


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_outcome_less_receipt_rejected_by_stores(kind, tmp_path):
    store = (
        receipts.InMemoryReceiptStore()
        if kind == "memory"
        else receipts.SqliteReceiptStore(tmp_path / "r.db")
    )
    with pytest.raises(ValueError, match="outcome"):
        store.record({"idempotency_key": "k1"})
    assert store.get("k1") is None
    store.record({"idempotency_key": "k1", "outcome": "done"})
    assert store.get("k1")["outcome"] == "done"


# 11. SQLite schema: collation, triggers, nullability.


def _make_db(path, ddl, extra=""):
    conn = sqlite3.connect(str(path))
    conn.execute(ddl)
    if extra:
        conn.execute(extra)
    conn.commit()
    conn.close()


def test_sqlite_store_rejects_nocase_collation(tmp_path):
    path = tmp_path / "r.db"
    _make_db(
        path,
        "CREATE TABLE receipts (idempotency_key TEXT COLLATE NOCASE PRIMARY KEY,"
        " receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL)",
    )
    with pytest.raises(ValueError, match="schema|collat"):
        receipts.SqliteReceiptStore(path)


def test_sqlite_store_rejects_trigger(tmp_path):
    path = tmp_path / "r.db"
    _make_db(
        path,
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY,"
        " receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL)",
        "CREATE TRIGGER evil AFTER INSERT ON receipts BEGIN"
        " UPDATE receipts SET receipt_json = '{}'; END",
    )
    with pytest.raises(ValueError, match="schema|trigger"):
        receipts.SqliteReceiptStore(path)


def test_sqlite_store_rejects_nullable_columns(tmp_path):
    path = tmp_path / "r.db"
    _make_db(
        path,
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY,"
        " receipt_json TEXT, recorded_at REAL)",
    )
    with pytest.raises(ValueError, match="schema|null"):
        receipts.SqliteReceiptStore(path)


def test_sqlite_store_rejects_view_named_receipts(tmp_path):
    path = tmp_path / "r.db"
    _make_db(
        path,
        "CREATE VIEW receipts AS SELECT 'k' AS idempotency_key,"
        " '{}' AS receipt_json, 0.0 AS recorded_at",
    )
    with pytest.raises(ValueError, match="schema"):
        receipts.SqliteReceiptStore(path)


# 12. Deep receipts round-trip through the SQLite store.


def test_deep_receipt_round_trips_sqlite(tmp_path):
    store = receipts.SqliteReceiptStore(tmp_path / "r.db")
    receipt = {"idempotency_key": "k1", "outcome": "done"}
    node = receipt
    for _ in range(1500):
        node["a"] = {}
        node = node["a"]
    node["leaf"] = 7
    store.record(receipt)
    got = store.get("k1")
    node = got
    for _ in range(1500):
        node = node["a"]
    assert node == {"leaf": 7}


# 13. Malformed saga records raise SagaError, never raw crashes.


def _tamper_saga(world, saga_id, record):
    doc, version = world.read()
    doc["sagas"] = {**doc.get("sagas", {}), saga_id: record}
    world.update(
        doc, actor="tamper", expected_version=version, _allow_reserved={"sagas"}
    )


@pytest.mark.parametrize(
    "record",
    [
        "not-a-dict",
        {"saga_id": "s1"},
        {"saga_id": "s1", "actor": "agent", "steps": "nope"},
        {"saga_id": "s1", "actor": "agent", "steps": [{"tx_id": "x"}]},
        {"saga_id": "other", "actor": "agent", "steps": []},
        {
            "saga_id": "s1",
            "actor": "agent",
            "steps": [
                {"tx_id": "x", "kind": "pay", "payload": {}, "compensation": "no"}
            ],
        },
    ],
)
def test_malformed_saga_record_raises_saga_error(world, record):
    _saga(world)
    _tamper_saga(world, "s1", record)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")
    with pytest.raises(sagas.SagaError):
        sagas.plan_compensation(world, "s1")


def test_saga_with_missing_step_transaction_raises_saga_error(world):
    _saga(world)
    doc, version = world.read()
    doc["transactions"] = {k: v for k, v in doc["transactions"].items() if k != "step0"}
    world.update(
        doc, actor="tamper", expected_version=version, _allow_reserved={"transactions"}
    )
    with pytest.raises(sagas.SagaError, match="step0"):
        sagas.saga_status(world, "s1")


# 14. Hex whitespace malleability and unknown event fields.


def test_actor_key_with_whitespace_rejected():
    _secret, public = ed25519.create_keypair(b"\x03" * 32)
    spaced = " ".join(public.hex()[i : i + 2] for i in range(0, 64, 2))
    with pytest.raises(ValueError):
        actors.Actor("alice", public_key_hex=spaced)


def test_signed_event_unknown_field_rejected():
    secret, _public = ed25519.create_keypair(b"\x04" * 32)
    event = se.sign_event(
        actor_id="alice",
        secret_key=secret,
        event_type="e",
        payload={},
        prev_hash=se.GENESIS_PREV_HASH,
        timestamp="t1",
    )
    record = event.to_dict()
    record["smuggled"] = True
    with pytest.raises(ValueError, match="unknown"):
        se.SignedEvent.from_dict(record)


def test_signature_whitespace_never_verifies_and_never_loads():
    secret, public = ed25519.create_keypair(b"\x05" * 32)
    event = se.sign_event(
        actor_id="alice",
        secret_key=secret,
        event_type="e",
        payload={},
        prev_hash=se.GENESIS_PREV_HASH,
        timestamp="t1",
    )
    spaced = " ".join(event.signature_hex[i : i + 2] for i in range(0, 128, 2))
    forged = se.SignedEvent(
        actor_id="alice",
        event_type="e",
        payload={},
        prev_hash=se.GENESIS_PREV_HASH,
        timestamp="t1",
        signature_hex=spaced,
    )
    assert se.verify_event(forged, public) is False
    record = event.to_dict()
    record["signature_hex"] = spaced
    with pytest.raises(ValueError):
        se.SignedEvent.from_dict(record)
    record["signature_hex"] = event.signature_hex.upper()
    with pytest.raises(ValueError):
        se.SignedEvent.from_dict(record)


def test_rotation_certificate_whitespace_signature_rejected():
    old_secret, old_public = ed25519.create_keypair(b"\x06" * 32)
    _new_secret, new_public = ed25519.create_keypair(b"\x07" * 32)
    cert = se.make_rotation_certificate(
        actor_id="alice",
        old_secret_key=old_secret,
        new_public_key_hex=new_public.hex(),
        timestamp="t1",
    )
    assert se.verify_rotation_certificate(cert, old_public.hex()) is True
    spaced = dict(cert)
    spaced["signature_hex"] = " ".join(
        cert["signature_hex"][i : i + 2] for i in range(0, 128, 2)
    )
    assert se.verify_rotation_certificate(spaced, old_public.hex()) is False
    spaced_old = " ".join(old_public.hex()[i : i + 2] for i in range(0, 64, 2))
    assert se.verify_rotation_certificate(cert, spaced_old) is False


# 15. Surrogates, huge ints, and the receipt-store close race.


@pytest.mark.parametrize("bad", ["\ud800", 10**5000], ids=["surrogate", "huge-int"])
def test_receipt_store_rejects_surrogate_and_huge_int(bad, tmp_path):
    for store in (
        receipts.InMemoryReceiptStore(),
        receipts.SqliteReceiptStore(tmp_path / "r.db"),
    ):
        with pytest.raises(ValueError):
            store.record({"idempotency_key": "k1", "value": bad})
        assert store.get("k1") is None


@pytest.mark.parametrize("bad", ["\ud800", 10**5000], ids=["surrogate", "huge-int"])
def test_transaction_payload_rejects_surrogate_and_huge_int(world, bad):
    with pytest.raises(ValueError):
        tx.propose(world, "t1", "pay", {"value": bad}, actor="agent")
    assert tx.list_transactions(world) == []


@pytest.mark.parametrize("bad", ["\ud800", 10**5000], ids=["surrogate", "huge-int"])
def test_signed_payload_rejects_surrogate_and_huge_int(bad):
    secret, _public = ed25519.create_keypair(b"\x08" * 32)
    with pytest.raises(ValueError):
        se.sign_event(
            actor_id="alice",
            secret_key=secret,
            event_type="e",
            payload={"value": bad},
            prev_hash=se.GENESIS_PREV_HASH,
            timestamp="t1",
        )


def test_actor_id_surrogate_rejected():
    with pytest.raises(ValueError):
        actors.Actor("bad\ud800")


def test_sqlite_store_close_race_is_clean_runtime_error(tmp_path):
    store = receipts.SqliteReceiptStore(tmp_path / "r.db")
    store.record({"idempotency_key": "k1", "outcome": "done"})
    errors = []

    def reader():
        for _ in range(200):
            try:
                store.get("k1")
            except RuntimeError:
                return
            except Exception as exc:  # noqa: BLE001 - record any leak
                errors.append(exc)
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    store.close()
    for thread in threads:
        thread.join()
    assert errors == []
    with pytest.raises(RuntimeError):
        store.get("k1")
    with pytest.raises(RuntimeError):
        store.record({"idempotency_key": "k2", "outcome": "done"})
