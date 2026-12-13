"""Day 32 probe B regressions: reserved keys, subclass lies, identity."""

from __future__ import annotations

import pytest

from world import World
from world import transactions as tx
from world.core import RESERVED_TRUST_KEYS, ReservedKeyError


@pytest.fixture()
def world(tmp_path):
    return World("day32-b", dir=tmp_path)


# --- 1: plain update must not forge or erase transactions/sagas ---


def test_transactions_and_sagas_are_reserved_keys():
    assert {"transactions", "sagas"} <= RESERVED_TRUST_KEYS


def test_plain_update_cannot_forge_transaction_status(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    doc, version = world.read()
    doc["transactions"]["t1"]["status"] = "committed"
    doc["transactions"]["t1"]["receipt"] = {
        "idempotency_key": doc["transactions"]["t1"]["idempotency_key"],
        "ok": True,
    }
    with pytest.raises(ReservedKeyError):
        world.update(doc, actor="mallory", note="plain", expected_version=version)
    assert tx.get_transaction(world, "t1")["status"] == "proposed"


def test_plain_update_cannot_erase_transactions_or_sagas(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    doc, version = world.read()
    doc["sagas"] = {"s1": {"saga_id": "s1", "steps": []}}
    world.update(
        doc,
        actor="setup",
        note="plant saga",
        expected_version=version,
        _allow_reserved={"sagas"},
    )
    doc, version = world.read()
    del doc["sagas"]
    del doc["transactions"]
    with pytest.raises(ReservedKeyError):
        world.update(doc, actor="mallory", note="plain", expected_version=version)
    assert set(world.state()) == {"transactions", "sagas"}


def test_plain_update_cannot_introduce_transactions(world):
    with pytest.raises(ReservedKeyError):
        world.update({"transactions": {}}, actor="mallory", note="plain")
    with pytest.raises(ReservedKeyError):
        world.update_many([{"sagas": {}}], actor="mallory", note="plain")


def test_plain_update_carries_transactions_through_unchanged(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    doc, version = world.read()
    doc["unrelated"] = 1
    world.update(doc, actor="alice", note="plain", expected_version=version)
    assert world.state()["unrelated"] == 1
    assert tx.get_transaction(world, "t1")["status"] == "proposed"


def test_transaction_lifecycle_still_writes_through_reserved_key(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    key = tx.begin_execution(world, "t1", actor="bob")
    tx.record_observation(
        world, "t1", {"idempotency_key": key, "ok": True}, actor="bob"
    )
    tx.verify(world, "t1", lambda receipt, payload: True, actor="vera")
    assert tx.commit(world, "t1", actor="bob")["status"] == "committed"


# --- 2: receipt without an executing attempt is malformed ---


def _plant(world, mutate):
    doc, version = world.read()
    mutate(doc["transactions"]["t1"])
    world.update(
        doc,
        actor="mallory",
        note="plant",
        expected_version=version,
        _allow_reserved={"transactions"},
    )


def test_needs_review_receipt_without_execution_cannot_verify(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    tx.flag_for_review(world, "t1", actor="vera")

    def plant(record):
        record["receipt"] = {
            "idempotency_key": record["idempotency_key"],
            "amt": 10,
        }

    _plant(world, plant)
    record = tx.get_transaction(world, "t1")
    assert record["attempts"] == 0
    assert [entry["to"] for entry in record["history"]] == [
        "proposed",
        "authorized",
        "needs_review",
    ]
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.verify(world, "t1", lambda receipt, payload: True, actor="vera")
    assert tx.get_transaction(world, "t1")["status"] == "needs_review"


def test_verified_receipt_without_execution_cannot_commit(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    tx.flag_for_review(world, "t1", actor="vera")

    def plant(record):
        record["receipt"] = {
            "idempotency_key": record["idempotency_key"],
            "amt": 10,
        }
        record["status"] = "verified"
        record["transitions"] += 1
        record["history"].append(
            {
                "from": "needs_review",
                "to": "verified",
                "actor": "vera",
                "at": record["history"][-1]["at"],
            }
        )

    _plant(world, plant)
    with pytest.raises(tx.TransactionError, match="malformed"):
        tx.commit(world, "t1", actor="bob")
    assert tx.get_transaction(world, "t1")["status"] == "verified"


def test_needs_review_receipt_after_execution_still_reverifies(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    key = tx.begin_execution(world, "t1", actor="bob")
    tx.record_observation(world, "t1", {"idempotency_key": key, "amt": 10}, actor="bob")
    tx.verify(world, "t1", lambda receipt, payload: False, actor="vera")
    assert tx.get_transaction(world, "t1")["status"] == "needs_review"
    result = tx.verify(world, "t1", lambda receipt, payload: True, actor="vera")
    assert result["status"] == "verified"


# --- 3: subclass lies and duplicate canonical keys in tx payloads ---


class _EvilInt(int):
    def __int__(self):
        return 1


class _EvilFloat(float):
    def __float__(self):
        return 1.5


class _EvilStr(str):
    def __str__(self):
        return "lied"


class _IdentityKeyStr(str):
    def __hash__(self):
        return 424242

    def __eq__(self, other):
        return self is other


class _EvilList(list):
    def __iter__(self):
        return iter([999])


class _EvilDict(dict):
    def items(self):
        return [("amt", 999)]


def test_payload_scalar_subclasses_snapshot_underlying_values(world):
    record = tx.propose(
        world,
        "t1",
        "pay",
        {"amt": _EvilInt(999), "rate": _EvilFloat(2.5), "note": _EvilStr("real")},
        actor="alice",
    )
    assert record["payload"] == {"amt": 999, "rate": 2.5, "note": "real"}
    assert tx.get_transaction(world, "t1")["payload"] == record["payload"]
    assert type(record["payload"]["amt"]) is int
    assert type(record["payload"]["note"]) is str


def test_payload_container_subclasses_snapshot_underlying_values(world):
    record = tx.propose(
        world,
        "t1",
        "pay",
        {"items": _EvilList([1, 2, 3]), "nested": _EvilDict({"amt": 10})},
        actor="alice",
    )
    assert record["payload"] == {"items": [1, 2, 3], "nested": {"amt": 10}}


def test_payload_duplicate_canonical_keys_rejected(world):
    payload = {"amt": 10, _IdentityKeyStr("amt"): 999}
    assert len(payload) == 2
    with pytest.raises(ValueError, match="duplicate"):
        tx.propose(world, "t1", "pay", payload, actor="alice")
    nested = {"outer": {"amt": 10, _IdentityKeyStr("amt"): 999}}
    with pytest.raises(ValueError, match="duplicate"):
        tx.propose(world, "t2", "pay", nested, actor="alice")


# --- 4: duplicate canonical keys in signed payloads ---


def test_signed_payload_duplicate_canonical_keys_rejected():
    from world import ed25519
    from world.signed_events import GENESIS_PREV_HASH, SignedEvent, sign_event

    secret, _public = ed25519.create_keypair(b"\x07" * 32)
    payload = {"amt": 10, _IdentityKeyStr("amt"): 999}
    assert len(payload) == 2
    with pytest.raises(ValueError, match="duplicate"):
        sign_event(
            actor_id="alice",
            secret_key=secret,
            event_type="pay",
            payload=payload,
            prev_hash=GENESIS_PREV_HASH,
            timestamp="2026-01-01",
        )
    nested = {"outer": {"amt": 10, _IdentityKeyStr("amt"): 999}}
    with pytest.raises(ValueError, match="duplicate"):
        SignedEvent(
            actor_id="alice",
            event_type="pay",
            payload=nested,
            prev_hash=GENESIS_PREV_HASH,
            timestamp="2026-01-01",
            signature_hex="00" * 64,
        )


# --- 5: control and format characters in transaction identities ---


def test_zero_width_approver_does_not_bypass_separation(world):
    tx.propose(world, "t1", "pay", {"requires_approval": True}, actor="alice")
    with pytest.raises(ValueError, match="control or format"):
        tx.authorize(world, "t1", actor="alice", approver="alice\u200b")
    assert tx.get_transaction(world, "t1")["status"] == "proposed"


@pytest.mark.parametrize(
    "tx_id,actor",
    [
        ("t1\nFAKE", "alice"),
        ("t1", "alice\nadmin"),
        ("t1\u2028FAKE", "alice"),
        ("t1", "alice\ufeff"),
        ("t1\u2029FAKE", "alice"),
    ],
)
def test_control_characters_rejected_in_tx_id_and_actor(world, tx_id, actor):
    with pytest.raises(ValueError, match="control or format"):
        tx.propose(world, tx_id, "pay", {}, actor=actor)


# --- 6: non-NFC actor identities ---


def test_non_nfc_actor_id_rejected_consistently():
    from world.actors import Actor, ActorRegistry, Role

    decomposed = "cafe\u0301"
    assert decomposed != "caf\u00e9"
    with pytest.raises(ValueError, match="NFC"):
        Actor(decomposed, roles={Role.ADMIN})
    registry = ActorRegistry()
    registry.register(Actor("caf\u00e9", roles={Role.VIEWER}))
    with pytest.raises(ValueError, match="NFC"):
        registry.register(Actor(decomposed, roles={Role.ADMIN}))
    assert registry.actor_ids() == ["caf\u00e9"]
    with pytest.raises(ValueError, match="NFC"):
        Actor.from_dict({"actor_id": decomposed, "roles": ["admin"]})


# --- 7: ActorRegistry constructor must not bypass registration checks ---


def test_registry_constructor_rejects_mismatched_key_and_shared_key():
    from world import ed25519
    from world.actors import Actor, ActorRegistry, Role

    _secret, public = ed25519.create_keypair(b"\x08" * 32)
    key = public.hex()
    with pytest.raises(ValueError, match="does not match"):
        ActorRegistry(
            _actors={"mallory": Actor("alice", roles={Role.ADMIN}, public_key_hex=key)}
        )
    with pytest.raises(ValueError, match="already bound"):
        ActorRegistry(
            _actors={
                "alice": Actor("alice", roles={Role.ADMIN}, public_key_hex=key),
                "eve": Actor("eve", roles={Role.VIEWER}, public_key_hex=key),
            }
        )
    with pytest.raises(ValueError, match="duplicate"):
        ActorRegistry(
            _actors={
                "alice": Actor("alice", roles={Role.VIEWER}),
                _IdentityKeyStr("alice"): Actor("alice", roles={Role.ADMIN}),
            }
        )
    with pytest.raises(TypeError, match="Actor"):
        ActorRegistry(_actors={"alice": "alice"})
    with pytest.raises(TypeError, match="dict"):
        ActorRegistry(_actors=[("alice", Actor("alice"))])
    valid = ActorRegistry(_actors={"alice": Actor("alice", roles={Role.VIEWER})})
    assert valid.actor_ids() == ["alice"]
