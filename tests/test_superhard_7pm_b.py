"""Super hard mode 19:00 session, area B regression tests.

Each test pins a confirmed adversarial finding: the repro was
verified against the pre-fix code before the fix landed.
"""

from __future__ import annotations

import pytest

from world import ed25519
from world import transactions as tx
from world.actors import Actor, ActorRegistry, PermissionDenied, Role, save_registry
from world.core import World
from world.receipts import InMemoryReceiptStore
from world.sagas import SagaError, _validate_steps, create_saga, saga_status
from world.signed_events import (
    GENESIS_PREV_HASH,
    SignedEvent,
    append_event,
    make_rotation_certificate,
    verify_rotation_certificate,
)


def _scalar_point(k: int) -> bytes:
    return ed25519._encodepoint(ed25519._scalarmult(ed25519._BASE_EXT, k))


def _forge(k: int, message: bytes) -> bytes:
    """Signature under A = k*B with public discrete log k."""
    public = _scalar_point(k)
    r = 12345
    big_r = _scalar_point(r)
    h = ed25519._hint(big_r + public + message)
    s = (r + h * k) % ed25519._L
    return big_r + s.to_bytes(32, "little")


# --- 1. Small-scalar public keys are forgeable -------------------------


@pytest.mark.parametrize("k", [1, 2, 3, 8, 100, 16384])
def test_small_scalar_public_key_rejected(k):
    public = _scalar_point(k)
    assert not ed25519.is_valid_public_key(public)
    assert not ed25519.checkvalid(_forge(k, b"hi"), b"hi", public)
    with pytest.raises(ValueError, match="not a valid"):
        Actor("mallory", public_key_hex=public.hex())


@pytest.mark.parametrize("k", [1, 2, 8, 16384])
def test_near_order_scalar_public_key_rejected(k):
    # (L - k) * B has discrete log L - k, equally public.
    public = _scalar_point(ed25519._L - k)
    assert not ed25519.is_valid_public_key(public)
    assert not ed25519.checkvalid(_forge(ed25519._L - k, b"hi"), b"hi", public)
    with pytest.raises(ValueError, match="not a valid"):
        Actor("mallory", public_key_hex=public.hex())


def test_legit_keypair_unaffected_by_small_scalar_rejection():
    secret, public = ed25519.create_keypair(b"\x07" * 32)
    assert ed25519.is_valid_public_key(public)
    sig = ed25519.signature(b"hi", secret, public)
    assert ed25519.checkvalid(sig, b"hi", public)
    registry = ActorRegistry()
    registry.register(Actor("alice", public_key_hex=public.hex()))
    assert registry.get("alice") is not None


# --- 2. Idempotency key must be bound to the world ---------------------


def _executing(world, tx_id="t1"):
    tx.propose(world, tx_id, "pay", {"amount": 1}, actor="agent-a")
    tx.authorize(world, tx_id, actor="agent-a")
    return tx.begin_execution(world, tx_id, actor="agent-a")


def test_idempotency_key_includes_world_id(tmp_path):
    world_a = World("world-a", dir=tmp_path)
    world_b = World("world-b", dir=tmp_path)
    key_a = _executing(world_a)
    key_b = _executing(world_b)
    assert world_a.world_id in key_a
    assert world_b.world_id in key_b
    assert key_a != key_b


def test_cross_world_receipt_does_not_reconcile_foreign_tx(tmp_path):
    world_a = World("world-a", dir=tmp_path)
    world_b = World("world-b", dir=tmp_path)
    key_a = _executing(world_a)
    _executing(world_b)
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": key_a, "status": "done"})
    # World B never executed against this receipt; the shared
    # store must not reconcile its same-named transaction.
    result = tx.reconcile(
        world_b, "t1", lambda key: None, actor="agent-a", receipt_store=store
    )
    assert result == "retryable"
    assert tx.get_transaction(world_b, "t1")["status"] == tx.AUTHORIZED
    # World A still reconciles against its own receipt.
    result = tx.reconcile(
        world_a, "t1", lambda key: None, actor="agent-a", receipt_store=store
    )
    assert result == "observed"


def test_legacy_unbound_key_still_honored_on_reconcile(tmp_path):
    # A record stored before world binding carries txkey-{tx_id};
    # reading and reconciling it must keep working under that key.
    world = World("legacy", dir=tmp_path)
    _executing(world)
    doc, version = world.read()
    records = dict(doc[tx.TX_KEY])
    record = dict(records["t1"])
    record["idempotency_key"] = "txkey-t1"
    records["t1"] = record
    new_doc = dict(doc)
    new_doc[tx.TX_KEY] = records
    world.update(
        new_doc,
        actor="agent-a",
        note="legacy record",
        expected_version=version,
        _allow_reserved={"transactions"},
    )
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": "txkey-t1", "status": "done"})
    result = tx.reconcile(
        world, "t1", lambda key: None, actor="agent-a", receipt_store=store
    )
    assert result == "observed"
    assert tx.get_transaction(world, "t1")["receipt"]["status"] == "done"
    out = tx.verify(world, "t1", lambda r, p: True, actor="agent-a")
    assert out["status"] == tx.VERIFIED
    out = tx.commit(world, "t1", actor="agent-a")
    assert out["status"] == tx.COMMITTED


# --- 3. Verify callback failure must sanitize, not propagate -----------


def _observed(world, tx_id="t1"):
    key = _executing(world, tx_id)
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )


def test_verify_callback_surrogate_message_lands_needs_review(tmp_path):
    world = World("verify-surrogate", dir=tmp_path)
    _observed(world)

    def check(receipt, payload):
        raise ValueError("bad \ud800 surrogate")

    out = tx.verify(world, "t1", check, actor="agent-a")
    assert out["status"] == tx.NEEDS_REVIEW
    assert "\ud800" not in out["review_reason"]
    assert "verification check raised" in out["review_reason"]
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


def test_verify_callback_evil_str_lands_needs_review(tmp_path):
    world = World("verify-evil", dir=tmp_path)
    _observed(world)

    class Evil(Exception):
        def __str__(self):
            raise RuntimeError("evil str")

    def check(receipt, payload):
        raise Evil()

    out = tx.verify(world, "t1", check, actor="agent-a")
    assert out["status"] == tx.NEEDS_REVIEW
    assert "Evil" in out["review_reason"]
    assert tx.get_transaction(world, "t1")["status"] == tx.NEEDS_REVIEW


def test_verify_callback_normal_message_preserved(tmp_path):
    world = World("verify-normal", dir=tmp_path)
    _observed(world)

    def check(receipt, payload):
        raise ValueError("amount mismatch")

    out = tx.verify(world, "t1", check, actor="agent-a")
    assert out["status"] == tx.NEEDS_REVIEW
    assert "amount mismatch" in out["review_reason"]


# --- 4. Signed attribution survives bootstrap registry saves -----------


def _registry_with(actor_id, public_hex):
    registry = ActorRegistry()
    registry.register(
        Actor(actor_id, roles={Role.ADMIN, Role.CONTRIBUTOR}, public_key_hex=public_hex)
    )
    return registry


def test_bootstrap_save_cannot_drop_signed_actor(tmp_path):
    world = World("bootstrap-drop", dir=tmp_path)
    secret_a, public_a = ed25519.create_keypair(b"\x11" * 32)
    _secret_b, public_b = ed25519.create_keypair(b"\x12" * 32)
    # Legacy unchecked append: no registry exists yet.
    append_event(
        world,
        actor_id="alice",
        secret_key=secret_a,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    with pytest.raises(PermissionDenied, match="signed"):
        save_registry(world, _registry_with("bob", public_b.hex()), actor="bob")
    with pytest.raises(PermissionDenied, match="signed"):
        save_registry(world, ActorRegistry(), actor="bob")
    # Bootstrap admin gate unchanged: any actor may save a registry
    # that preserves the signed actor under the signing key.
    save_registry(world, _registry_with("alice", public_a.hex()), actor="bob")


def test_bootstrap_save_cannot_rebind_signed_actor(tmp_path):
    world = World("bootstrap-rebind", dir=tmp_path)
    secret_a, _public_a = ed25519.create_keypair(b"\x13" * 32)
    _secret_b, public_b = ed25519.create_keypair(b"\x14" * 32)
    append_event(
        world,
        actor_id="alice",
        secret_key=secret_a,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    with pytest.raises(PermissionDenied, match="signed"):
        save_registry(world, _registry_with("alice", public_b.hex()), actor="alice")
    # No key at all is also dropping the attribution.
    keyless = ActorRegistry()
    keyless.register(Actor("alice", roles={Role.ADMIN}))
    with pytest.raises(PermissionDenied, match="signed"):
        save_registry(world, keyless, actor="alice")


def test_empty_registry_save_cannot_drop_signed_actor(tmp_path):
    world = World("empty-drop", dir=tmp_path)
    secret_a, public_a = ed25519.create_keypair(b"\x15" * 32)
    _secret_b, public_b = ed25519.create_keypair(b"\x16" * 32)
    save_registry(world, _registry_with("alice", public_a.hex()), actor="alice")
    append_event(
        world,
        actor_id="alice",
        secret_key=secret_a,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    # Simulate a stored empty registry beside the signed log.
    doc, version = world.read()
    wiped = dict(doc)
    wiped["actors"] = {"actors": []}
    world.update(
        wiped,
        actor="alice",
        note="wipe registry",
        expected_version=version,
        _allow_reserved={"actors"},
    )
    with pytest.raises(PermissionDenied, match="signed"):
        save_registry(world, _registry_with("bob", public_b.hex()), actor="bob")
    save_registry(world, _registry_with("alice", public_a.hex()), actor="bob")


# --- 5. Internally impossible records are malformed --------------------


def _plant(world, record):
    doc, version = world.read()
    records = dict(doc.get(tx.TX_KEY, {}))
    records[record["tx_id"]] = record
    new_doc = dict(doc)
    new_doc[tx.TX_KEY] = records
    world.update(
        new_doc,
        actor="agent-a",
        note="plant record",
        expected_version=version,
        _allow_reserved={"transactions"},
    )


def _verified_record(world, tx_id="t1", payload=None):
    tx.propose(world, tx_id, "pay", payload or {"amount": 1}, actor="agent-a")
    if payload and payload.get("requires_approval"):
        tx.authorize(world, tx_id, actor="agent-b", approver="agent-b")
    else:
        tx.authorize(world, tx_id, actor="agent-a")
    key = tx.begin_execution(world, tx_id, actor="agent-a")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "status": "done"}, actor="agent-a"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="agent-a")
    return tx.get_transaction(world, tx_id)


def test_verified_with_empty_history_cannot_commit(tmp_path):
    world = World("impossible-empty", dir=tmp_path)
    record = _verified_record(world)
    record["history"] = []
    record["transitions"] = 0
    _plant(world, record)
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.commit(world, "t1", actor="agent-a")


def test_verified_with_inconsistent_history_cannot_commit(tmp_path):
    world = World("impossible-history", dir=tmp_path)
    record = _verified_record(world)
    record["history"] = record["history"][:-1]  # ends at observed
    record["transitions"] = len(record["history"]) - 1
    _plant(world, record)
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.commit(world, "t1", actor="agent-a")


def test_transitions_counter_inconsistent_with_history_rejected(tmp_path):
    world = World("impossible-counter", dir=tmp_path)
    record = _verified_record(world)
    record["transitions"] = 99
    _plant(world, record)
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.commit(world, "t1", actor="agent-a")


def test_attempts_zero_on_verified_rejected(tmp_path):
    world = World("impossible-attempts", dir=tmp_path)
    record = _verified_record(world)
    record["attempts"] = 0
    _plant(world, record)
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.commit(world, "t1", actor="agent-a")


def test_requires_approval_without_approver_cannot_commit(tmp_path):
    world = World("impossible-approver", dir=tmp_path)
    record = _verified_record(world, payload={"requires_approval": True})
    del record["approver"]
    _plant(world, record)
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.commit(world, "t1", actor="agent-a")


def _committed_saga(world, payload=None):
    create_saga(
        world,
        "s1",
        [
            {
                "tx_id": "step-1",
                "kind": "pay",
                "payload": payload or {"amount": 1},
                "compensation": None,
            }
        ],
        actor="agent-a",
    )
    if payload and payload.get("requires_approval"):
        tx.authorize(world, "step-1", actor="agent-b", approver="agent-b")
    else:
        tx.authorize(world, "step-1", actor="agent-a")
    key = tx.begin_execution(world, "step-1", actor="agent-a")
    tx.record_observation(
        world,
        "step-1",
        {"idempotency_key": key, "status": "done"},
        actor="agent-a",
    )
    tx.verify(world, "step-1", lambda r, p: True, actor="agent-a")
    tx.commit(world, "step-1", actor="agent-a")
    return tx.get_transaction(world, "step-1")


def test_committed_saga_step_impossible_records_rejected(tmp_path):
    world = World("saga-impossible", dir=tmp_path)
    record = _committed_saga(world)
    assert saga_status(world, "s1")["overall"] == "completed"
    for mutate in (
        lambda r: r.update(history=[], transitions=0),
        lambda r: r.update(transitions=99),
        lambda r: r.update(attempts=0),
    ):
        broken = dict(record)
        mutate(broken)
        _plant(world, broken)
        with pytest.raises(SagaError, match="malformed"):
            saga_status(world, "s1")
    _plant(world, record)
    assert saga_status(world, "s1")["overall"] == "completed"


def test_committed_saga_step_requires_approval_without_approver(tmp_path):
    world = World("saga-approver", dir=tmp_path)
    record = _committed_saga(world, payload={"requires_approval": True})
    assert saga_status(world, "s1")["overall"] == "completed"
    del record["approver"]
    _plant(world, record)
    with pytest.raises(SagaError, match="malformed"):
        saga_status(world, "s1")


# --- 6. Mixed-type unknown keys raise ValueError, not TypeError --------


def test_mixed_type_unknown_keys_raise_value_error():
    with pytest.raises(ValueError, match="unknown keys"):
        Actor.from_dict({"actor_id": "a", 1: 2, "x": 3})
    with pytest.raises(ValueError, match="unknown keys"):
        ActorRegistry.from_dict({"actors": [], 1: 2, "x": 3})
    with pytest.raises(ValueError, match="unknown keys"):
        SignedEvent.from_dict(
            {
                "actor_id": "a",
                "event_type": "e",
                "payload": {},
                "prev_hash": GENESIS_PREV_HASH,
                "timestamp": "t",
                "signature_hex": "ab" * 64,
                1: 2,
                "x": 3,
            }
        )
    with pytest.raises(ValueError, match="unknown keys"):
        _validate_steps([{"tx_id": "t", "kind": "k", "payload": {}, 1: 2, "x": 3}])
    with pytest.raises(ValueError, match="unknown keys"):
        _validate_steps(
            [
                {
                    "tx_id": "t",
                    "kind": "k",
                    "payload": {},
                    "compensation": {"kind": "k", "payload": {}, 1: 2, "x": 3},
                }
            ]
        )


# --- 7. Rotation certificate canonical lowercase hex -------------------


def test_rotation_certificate_rejects_uppercase_key_fields():
    secret_old, public_old = ed25519.create_keypair(b"\x21" * 32)
    _secret_new, public_new = ed25519.create_keypair(b"\x22" * 32)
    cert = make_rotation_certificate(
        actor_id="alice",
        old_secret_key=secret_old,
        new_public_key_hex=public_new.hex(),
        timestamp="t1",
    )
    assert verify_rotation_certificate(cert, public_old.hex())
    for field in ("old_public_key_hex", "new_public_key_hex", "signature_hex"):
        tampered = dict(cert)
        tampered[field] = tampered[field].upper()
        assert not verify_rotation_certificate(tampered, public_old.hex()), field
    with pytest.raises(ValueError, match="canonical"):
        make_rotation_certificate(
            actor_id="alice",
            old_secret_key=secret_old,
            new_public_key_hex=public_new.hex().upper(),
            timestamp="t1",
        )
