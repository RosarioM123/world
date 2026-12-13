"""Day 31 ramp probe-2 regressions: auth, receipts, sagas, transactions.

Each test names the failure it pins. Legitimate stored data (real
keys, signatures, receipts) must keep verifying; only shapes that
were never legitimately producible are rejected.
"""

from __future__ import annotations

import sqlite3

import pytest

from world import World, ed25519, fieldcrypto, sagas
from world import transactions as tx
from world.actors import Actor, ActorRegistry, PermissionDenied, Role, save_registry
from world.receipts import InMemoryReceiptStore, SqliteReceiptStore
from world.signed_events import (
    GENESIS_PREV_HASH,
    SignedEvent,
    append_event,
    sign_event,
    verify_chain,
    verify_event,
)

SK_A = bytes(range(32))
SK_B = bytes(range(32, 64))
SK_C = bytes(range(64, 96))
PK_A = ed25519.publickey(SK_A)
PK_B = ed25519.publickey(SK_B)
PK_C = ed25519.publickey(SK_C)
TS = "2026-12-12T07:00:00Z"


@pytest.fixture()
def world(tmp_path):
    return World("day31-test", dir=tmp_path)


def _executing(world, tx_id="t1"):
    tx.propose(world, tx_id, "pay", {"amount": 10}, actor="alice")
    tx.authorize(world, tx_id, actor="alice")
    return tx.begin_execution(world, tx_id, actor="alice")


def _seed(world, key, value):
    doc, version = world.read()
    new_doc = dict(doc)
    new_doc[key] = value
    # Seeding simulates pre-existing (possibly corrupt) stored
    # state, including reserved sections the plain path now
    # refuses to change.
    world.update(
        new_doc,
        actor="seed",
        note="seed",
        expected_version=version,
        _allow_reserved={key} & {"actors", "signed_events", "transactions", "sagas"},
    )


# 1. Ed25519 small-order forgery (critical) -------------------------------


def test_identity_public_key_cannot_forge_any_message():
    # A = identity, R = 5*B, S = 5 satisfies S*B == R + h*A for every
    # message because h*A is the identity. Never legitimately signable.
    r_point = bytes.fromhex(
        "edc876d6831fd2105d0b4389ca2e283166469289146e2ce06faefe98b22548df"
    )
    sig = r_point + (5).to_bytes(32, "little")
    identity = b"\x01" + b"\x00" * 31
    assert not ed25519.checkvalid(sig, b"anything at all", identity)
    assert not ed25519.checkvalid(sig, b"other", identity)


@pytest.mark.parametrize(
    "key_hex",
    [
        "00" * 32,  # order 4
        "01" + "00" * 31,  # identity
        "ec" + "ff" * 30 + "7f",  # order 2
        "ed" + "ff" * 30 + "7f",  # non-canonical y alias of identity
        "ee" + "ff" * 30 + "7f",  # non-canonical y alias of order 2
        "01" + "00" * 30 + "80",  # negative zero x
    ],
)
def test_small_order_and_noncanonical_keys_rejected(key_hex):
    sig = ed25519.signature(b"m", SK_A, PK_A)
    assert not ed25519.checkvalid(sig, b"m", bytes.fromhex(key_hex))
    with pytest.raises(ValueError):
        Actor("mallory", public_key_hex=key_hex)


def test_small_order_r_component_rejected():
    # R = identity with S chosen for a real key must not verify even
    # if the equation could be arranged; R is never small-order in a
    # legitimately produced signature.
    sig = (b"\x01" + b"\x00" * 31) + (7).to_bytes(32, "little")
    assert not ed25519.checkvalid(sig, b"m", PK_A)


def test_legit_signature_still_verifies():
    sig = ed25519.signature(b"m", SK_A, PK_A)
    assert ed25519.checkvalid(sig, b"m", PK_A)
    assert ed25519.checkvalid(bytearray(sig), bytearray(b"m"), bytearray(PK_A))


# 10. checkvalid contract: False, never raises, on malformed input --------


@pytest.mark.parametrize(
    "sig,message,key",
    [
        ("x" * 64, b"m", PK_A),
        (b"x" * 64, "m", PK_A),
        (b"x" * 64, b"m", "x" * 32),
        (b"x" * 64, 123, PK_A),
        (None, b"m", PK_A),
        (b"x" * 64, None, PK_A),
        (b"x" * 64, b"m", None),
        (123, b"m", PK_A),
    ],
)
def test_checkvalid_never_raises_on_bad_types(sig, message, key):
    assert ed25519.checkvalid(sig, message, key) is False


# 2. Idempotency replay false success --------------------------------------


def test_squatted_idempotency_key_does_not_fake_authorize(world):
    tx.propose(world, "t1", "pay", {}, actor="alice")
    doc, version = world.read()
    # Attacker pre-uses the predictable transition key on an
    # unrelated write. Authorize must not report success while the
    # stored record stays proposed.
    world.update(
        doc,
        actor="mallory",
        note="squat",
        expected_version=version,
        idempotency_key="tx:t1:authorized:1",
    )
    out = tx.authorize(world, "t1", actor="alice")
    assert out["status"] == tx.AUTHORIZED
    assert tx.get_transaction(world, "t1")["status"] == tx.AUTHORIZED


def test_squatted_idempotency_key_does_not_fake_propose(world):
    doc, version = world.read()
    world.update(
        doc,
        actor="mallory",
        note="squat",
        expected_version=version,
        idempotency_key="tx:t9:proposed:0",
    )
    tx.propose(world, "t9", "pay", {}, actor="alice")
    assert tx.get_transaction(world, "t9")["status"] == tx.PROPOSED


def test_squatted_saga_keys_do_not_fake_creation_or_compensation(world):
    doc, version = world.read()
    world.update(
        doc,
        actor="mallory",
        note="squat",
        expected_version=version,
        idempotency_key="saga:s1:created",
    )
    steps = [
        {
            "tx_id": "a",
            "kind": "step",
            "payload": {},
            "compensation": {"kind": "undo", "payload": {"amount": 5}},
        },
        {"tx_id": "b", "kind": "step", "payload": {}, "compensation": None},
    ]
    sagas.create_saga(world, "s1", steps, actor="alice")
    assert sagas.get_saga(world, "s1")["saga_id"] == "s1"
    # Complete a, abort b, squat the compensating flag key.
    tx.authorize(world, "a", actor="alice")
    key = tx.begin_execution(world, "a", actor="alice")
    tx.record_observation(
        world, "a", {"idempotency_key": key, "status": "done"}, actor="alice"
    )
    tx.abort(world, "b", actor="alice")
    doc, version = world.read()
    world.update(
        doc,
        actor="mallory",
        note="squat",
        expected_version=version,
        idempotency_key="saga:s1:compensating",
    )
    created = sagas.begin_compensation(world, "s1", actor="alice")
    assert created
    assert sagas.get_saga(world, "s1")["compensating"] is True


# 3. Saga compensation payload and flag ------------------------------------


def _saga_with_failure(world):
    steps = [
        {
            "tx_id": "a",
            "kind": "charge",
            "payload": {"amount": 100},
            "compensation": {"kind": "refund", "payload": {"amount": 100}},
        },
        {"tx_id": "b", "kind": "notify", "payload": {}, "compensation": None},
    ]
    sagas.create_saga(world, "s1", steps, actor="alice")
    tx.authorize(world, "a", actor="alice")
    key = tx.begin_execution(world, "a", actor="alice")
    tx.record_observation(
        world, "a", {"idempotency_key": key, "status": "done"}, actor="alice"
    )
    tx.abort(world, "b", actor="alice")


def test_wrong_payload_compensation_squat_does_not_block_real_one(world):
    _saga_with_failure(world)
    # Same kind and markers, wrong amount: a squat, not a compensation.
    tx.propose(
        world,
        "a:compensate",
        "refund",
        {"amount": 0, "saga_id": "s1", "compensates": "a"},
        actor="mallory",
    )
    plan = sagas.plan_compensation(world, "s1")
    assert [p["payload"] for p in plan["plan"]] == [{"amount": 100}]
    assert plan["blocked"] == ["a"]
    created = sagas.begin_compensation(world, "s1", actor="alice")
    assert created and created != ["a:compensate"]
    real = tx.get_transaction(world, created[0])
    assert real["payload"]["amount"] == 100


def test_compensating_flag_set_when_compensation_already_proposed(world):
    _saga_with_failure(world)
    created = sagas.begin_compensation(world, "s1", actor="alice")
    assert created
    # Simulate a crash after proposing but before the flag write.
    doc = world.state()
    records = dict(doc["sagas"])
    records["s1"] = {**records["s1"], "compensating": False}
    _seed(world, "sagas", records)
    assert sagas.begin_compensation(world, "s1", actor="alice") == []
    assert sagas.get_saga(world, "s1")["compensating"] is True
    assert sagas.saga_status(world, "s1")["overall"] == "compensating"


# 4. record_observation receipt poisoning ----------------------------------


def test_rejected_observation_does_not_poison_receipt_store(world):
    tx.propose(world, "t1", "pay", {}, actor="alice")
    store = InMemoryReceiptStore()
    receipt = {"idempotency_key": "txkey-t1", "status": "done", "amount": 999}
    # Transaction is only proposed: observation must fail and must
    # not plant the receipt in the durable store.
    with pytest.raises(tx.TransactionError):
        tx.record_observation(world, "t1", receipt, actor="alice", receipt_store=store)
    assert store.get("txkey-t1") is None


def test_conflicting_store_receipt_still_blocks_observation(world):
    key = _executing(world)
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": key, "status": "done", "amount": 1})
    with pytest.raises(tx.TransactionError):
        tx.record_observation(
            world,
            "t1",
            {"idempotency_key": key, "status": "done", "amount": 2},
            actor="alice",
            receipt_store=store,
        )
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_successful_observation_records_into_store(world):
    key = _executing(world)
    store = InMemoryReceiptStore()
    receipt = {"idempotency_key": key, "status": "done"}
    tx.record_observation(world, "t1", receipt, actor="alice", receipt_store=store)
    assert store.get(key) == receipt


# 5. reconcile_all sweep abort ---------------------------------------------


def test_reconcile_all_continues_past_permission_denied_flag(world):
    # Executor may reconcile but may not flag for review; a failing
    # lookup for the first transaction must not abort the sweep.
    registry = ActorRegistry()
    registry.register(Actor("exec", roles={Role.EXECUTOR}))
    _executing(world, "a-bad")
    _executing(world, "z-good")

    def lookup(key):
        if key == f"txkey-{world.world_id}-a-bad":
            raise RuntimeError("external record unreachable")

    report = tx.reconcile_all(world, lookup, actor="exec", registry=registry)
    assert report["unknown"] == ["a-bad"]
    assert report["retryable"] == ["z-good"]


def test_reconcile_all_continues_past_malformed_executing_record(world):
    _executing(world, "z-good")
    records = dict(world.state()["transactions"])
    records["a-bad"] = {
        "tx_id": "a-bad",
        "status": "executing",
        # no idempotency_key, transitions, payload: malformed
    }
    _seed(world, "transactions", records)
    report = tx.reconcile_all(world, lambda k: None, actor="alice")
    assert report["unknown"] == ["a-bad"]
    assert report["retryable"] == ["z-good"]


# 6 and 11. Frozen payload mutation and deep payloads ----------------------


def _event(payload):
    return sign_event(
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload=payload,
        prev_hash=GENESIS_PREV_HASH,
        timestamp=TS,
    )


def test_frozen_payload_refuses_ior_and_reinit():
    event = _event({"a": {"b": 1}, "items": [1]})
    with pytest.raises(TypeError):
        event.payload |= {"c": 2}
    with pytest.raises(TypeError):
        event.payload["a"] |= {"c": 2}
    with pytest.raises(TypeError):
        event.payload.__init__({"c": 2})
    with pytest.raises(TypeError):
        event.payload["items"].__init__([9])
    assert event.payload == {"a": {"b": 1}, "items": [1]}


def test_deep_payload_signs_verifies_and_round_trips():
    payload: dict = {}
    cursor = payload
    for _ in range(2000):
        cursor["n"] = {}
        cursor = cursor["n"]
    cursor["leaf"] = 1
    event = _event(payload)
    assert verify_event(event, PK_A)
    restored = SignedEvent.from_dict(event.to_dict())
    assert restored.event_hash == event.event_hash
    assert verify_event(restored, PK_A)


# 7. Retired-key ordering ----------------------------------------------------


def test_older_retired_key_after_newer_retired_key_fails():
    # Rotation order: SK_A retired first, then SK_B, current SK_C.
    registry = ActorRegistry()
    registry.register(
        Actor(
            "alice",
            public_key_hex=PK_C.hex(),
            previous_public_key_hexes=(PK_A.hex(), PK_B.hex()),
        )
    )
    first = sign_event(
        actor_id="alice",
        secret_key=SK_B,
        event_type="note",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp=TS,
    )
    second = sign_event(
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={},
        prev_hash=first.event_hash,
        timestamp=TS,
    )
    report = verify_chain([first, second], registry)
    assert not report.ok
    assert any("retired" in failure for failure in report.failures)


def test_retired_keys_in_rotation_order_still_verify():
    registry = ActorRegistry()
    registry.register(
        Actor(
            "alice",
            public_key_hex=PK_C.hex(),
            previous_public_key_hexes=(PK_A.hex(), PK_B.hex()),
        )
    )
    events = []
    prev = GENESIS_PREV_HASH
    for secret in (SK_A, SK_B, SK_C):
        event = sign_event(
            actor_id="alice",
            secret_key=secret,
            event_type="note",
            payload={},
            prev_hash=prev,
            timestamp=TS,
        )
        events.append(event)
        prev = event.event_hash
    assert verify_chain(events, registry).ok


# 8. append_event on a corrupt log ------------------------------------------


def test_append_event_refuses_corrupt_existing_log(world):
    append_event(
        world,
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={},
        timestamp=TS,
    )
    raw = list(world.state()["signed_events"])
    raw.insert(0, {"actor_id": "mallory", "garbage": True})
    _seed(world, "signed_events", raw)
    before = world.state()["signed_events"]
    with pytest.raises((TypeError, ValueError)):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK_A,
            event_type="note",
            payload={},
            timestamp=TS,
        )
    assert world.state()["signed_events"] == before


def test_append_event_refuses_broken_linkage_log(world):
    first = append_event(
        world,
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={},
        timestamp=TS,
    )
    orphan = sign_event(
        actor_id="alice",
        secret_key=SK_A,
        event_type="note",
        payload={},
        prev_hash="f" * 64,
        timestamp=TS,
    )
    _seed(
        world,
        "signed_events",
        [first.to_dict(), orphan.to_dict()],
    )
    with pytest.raises((TypeError, ValueError)):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK_A,
            event_type="note",
            payload={},
            timestamp=TS,
        )


# 9. Malformed transaction records ------------------------------------------


@pytest.mark.parametrize(
    "record",
    [
        {"tx_id": "t1", "status": "bogus", "transitions": 0, "payload": {}},
        {"tx_id": "t1", "status": "proposed", "transitions": "0", "payload": {}},
        {"tx_id": "t1", "status": "proposed", "transitions": True, "payload": {}},
        {"tx_id": "t1", "status": "proposed", "transitions": 0, "payload": []},
        {"tx_id": "other", "status": "proposed", "transitions": 0, "payload": {}},
        "not-a-record",
        42,
    ],
)
def test_malformed_tx_record_fails_with_transaction_error(world, record):
    _seed(world, "transactions", {"t1": record})
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="alice")


def test_malformed_tx_record_begin_execution_and_verify(world):
    _seed(
        world,
        "transactions",
        {"t1": {"tx_id": "t1", "status": "authorized", "transitions": 1}},
    )
    with pytest.raises(tx.TransactionError):
        tx.begin_execution(world, "t1", actor="alice")


# 12. verify_chain malformed input ------------------------------------------


def test_verify_chain_reports_malformed_events_not_crash():
    registry = ActorRegistry()
    registry.register(Actor("alice", public_key_hex=PK_A.hex()))
    good = _event({})
    report = verify_chain([good, {"actor_id": "alice"}, None, "junk"], registry)
    assert not report.ok
    assert report.checked == 4
    assert any("malformed" in failure for failure in report.failures)


def test_verify_chain_malformed_registry_fails_closed():
    report = verify_chain([_event({})], None)  # type: ignore[arg-type]
    assert not report.ok


def test_verify_event_malformed_event_is_false():
    assert verify_event({"actor_id": "alice"}, PK_A) is False  # type: ignore[arg-type]
    assert verify_event(_event({}), "not-bytes") is False  # type: ignore[arg-type]


# 13. save_registry revoked rebind ------------------------------------------


def _registry_with_revoked():
    registry = ActorRegistry()
    registry.register(Actor("root", roles={Role.ADMIN}, public_key_hex=PK_C.hex()))
    registry.register(
        Actor("alice", roles={Role.CONTRIBUTOR}, public_key_hex=PK_A.hex())
    )
    registry.revoke("alice")
    return registry


def test_save_registry_cannot_rebind_revoked_actors_key(world):
    save_registry(world, _registry_with_revoked(), actor="root")
    replacement = ActorRegistry()
    replacement.register(Actor("root", roles={Role.ADMIN}, public_key_hex=PK_C.hex()))
    # Alice stays revoked on paper but her key moves to mallory and
    # alice gets a different key: revocation of the key is erased.
    replacement.register(
        Actor(
            "alice", roles={Role.CONTRIBUTOR}, public_key_hex=PK_B.hex(), revoked=True
        )
    )
    replacement.register(
        Actor("mallory", roles={Role.CONTRIBUTOR}, public_key_hex=PK_A.hex())
    )
    with pytest.raises(PermissionDenied):
        save_registry(world, replacement, actor="root")


def test_save_registry_preserving_revoked_record_still_works(world):
    save_registry(world, _registry_with_revoked(), actor="root")
    replacement = _registry_with_revoked()
    replacement.register(Actor("bob", roles={Role.VIEWER}, public_key_hex=PK_B.hex()))
    save_registry(world, replacement, actor="root")


# 14. Whitespace identities ---------------------------------------------------


def test_padded_actor_id_rejected():
    with pytest.raises(ValueError):
        Actor(" alice")
    with pytest.raises(ValueError):
        Actor("alice ")


def test_whitespace_tx_and_actor_rejected(world):
    with pytest.raises((TypeError, ValueError)):
        tx.propose(world, " t1", "pay", {}, actor="alice")
    with pytest.raises((TypeError, ValueError)):
        tx.propose(world, "t1", "pay", {}, actor="   ")
    with pytest.raises((TypeError, ValueError)):
        tx.propose(world, "t1", " ", {}, actor="alice")


def test_whitespace_saga_and_receipt_keys_rejected(world):
    with pytest.raises((TypeError, ValueError)):
        sagas.create_saga(
            world,
            " s1",
            [{"tx_id": "a", "kind": "step", "payload": {}}],
            actor="alice",
        )
    store = InMemoryReceiptStore()
    with pytest.raises((TypeError, ValueError)):
        store.record({"idempotency_key": "  ", "status": "done"})
    with pytest.raises((TypeError, ValueError)):
        store.record({"idempotency_key": " key", "status": "done"})


def test_padded_signed_event_actor_rejected():
    with pytest.raises(ValueError):
        sign_event(
            actor_id=" alice",
            secret_key=SK_A,
            event_type="note",
            payload={},
            prev_hash=GENESIS_PREV_HASH,
            timestamp=TS,
        )


# 15. SQLite receipt rows and fieldcrypto encode_value ----------------------


def test_sqlite_corrupt_receipt_row_fails_loudly(tmp_path):
    path = tmp_path / "receipts.db"
    store = SqliteReceiptStore(path)
    store.record({"idempotency_key": "k1", "status": "done"})
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO receipts VALUES (?, ?, ?)", ("bad-json", "not json", 0.0))
    conn.execute(
        "INSERT INTO receipts VALUES (?, ?, ?)",
        ("wrong-key", '{"idempotency_key": "other", "status": "done"}', 0.0),
    )
    conn.execute("INSERT INTO receipts VALUES (?, ?, ?)", ("not-dict", '["k"]', 0.0))
    conn.commit()
    conn.close()
    for key in ("bad-json", "wrong-key", "not-dict"):
        with pytest.raises(ValueError):
            store.get(key)
    assert store.get("k1") == {"idempotency_key": "k1", "status": "done"}
    store.close()


@pytest.mark.parametrize(
    "value",
    [{1: "a"}, {"1": "a", 1: "b"}, (1, 2), float("nan"), float("inf"), {True: 1}, b"x"],
)
def test_encode_value_rejects_coercive_values(value):
    with pytest.raises((TypeError, ValueError)):
        fieldcrypto.encode_value(value)


def test_encode_value_round_trips_strict_json():
    for value in [{"a": [1, 2.5, None, True]}, "text", 3, [1], None]:
        assert fieldcrypto.decode_value(fieldcrypto.encode_value(value)) == value


def test_decode_value_rejects_non_json_constants_and_types():
    with pytest.raises((TypeError, ValueError)):
        fieldcrypto.decode_value(b"NaN")
    with pytest.raises((TypeError, ValueError)):
        fieldcrypto.decode_value('{"a": 1}')  # type: ignore[arg-type]


def test_previous_only_actor_events_do_not_verify():
    registry = ActorRegistry()
    registry.register(
        Actor("alice", public_key_hex=None, previous_public_key_hexes=(PK_A.hex(),))
    )
    report = verify_chain([_event({})], registry)
    assert not report.ok


def test_saga_status_compensated_without_flag_when_compensation_committed(world):
    _saga_with_failure(world)
    # Correct compensation proposed and committed manually; the
    # compensating flag was never set.
    tx.propose(
        world,
        "a:compensate",
        "refund",
        {"amount": 100, "saga_id": "s1", "compensates": "a"},
        actor="alice",
    )
    tx.authorize(world, "a:compensate", actor="alice")
    key = tx.begin_execution(world, "a:compensate", actor="alice")
    tx.record_observation(
        world, "a:compensate", {"idempotency_key": key, "status": "done"}, actor="alice"
    )
    tx.verify(world, "a:compensate", lambda r, p: True, actor="alice")
    tx.commit(world, "a:compensate", actor="alice")
    assert sagas.get_saga(world, "s1")["compensating"] is False
    assert sagas.saga_status(world, "s1")["overall"] == "compensated"


def test_save_registry_cannot_rewrite_revoked_roles(world):
    save_registry(world, _registry_with_revoked(), actor="root")
    replacement = ActorRegistry()
    replacement.register(Actor("root", roles={Role.ADMIN}, public_key_hex=PK_C.hex()))
    replacement.register(
        Actor("alice", roles={Role.ADMIN}, public_key_hex=PK_A.hex(), revoked=True)
    )
    with pytest.raises(PermissionDenied):
        save_registry(world, replacement, actor="root")


def test_sqlite_incompatible_table_fails_at_init(tmp_path):
    path = tmp_path / "bad.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE receipts (whatever TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises((ValueError, RuntimeError)):
        SqliteReceiptStore(path)
