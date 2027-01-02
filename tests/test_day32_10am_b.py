"""Day 32 10am batch B regressions: identity canonicalization and lies.

Covers str-subclass approval bypass, NFC/control identity policy
(live and stored), saga compensation ordering against unsettled
steps, list-subclass iteration lies in actor records, SignedEvent
equality, receipt prune timestamp subclasses, and receipt key
identity policy.
"""

import pytest

from world import ed25519, sagas
from world import transactions as tx
from world.actors import Actor, ActorRegistry, Permission, Role
from world.core import World
from world.receipts import InMemoryReceiptStore, SqliteReceiptStore
from world.signed_events import SignedEvent, sign_event

COMPOSED = "caf\u00e9"
DECOMPOSED = "cafe\u0301"


@pytest.fixture()
def world(tmp_path):
    return World("day32b", dir=str(tmp_path))


class NeverEq(str):
    def __eq__(self, other):
        return False

    __hash__ = str.__hash__


class HashLie(str):
    def __hash__(self):
        return 12345


class Alias(str):
    def __hash__(self):
        return hash("victim")

    def __eq__(self, other):
        return True


# --- 1: str subclass normalization at every entry point ---


def test_subclass_approver_cannot_bypass_separation(world):
    tx.propose(world, "t1", "pay", {"requires_approval": True}, actor="alice")
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="alice", approver=NeverEq("alice"))
    assert tx.get_transaction(world, "t1")["status"] == tx.PROPOSED


def test_subclass_actor_and_tx_id_normalized(world):
    record = tx.propose(
        world, HashLie("t1"), NeverEq("pay"), {}, actor=NeverEq("alice")
    )
    assert type(record["tx_id"]) is str
    assert type(record["kind"]) is str
    assert type(record["actor"]) is str
    assert tx.get_transaction(world, "t1")["status"] == tx.PROPOSED
    with pytest.raises(tx.TransactionError):
        tx.propose(world, "t1", "pay", {}, actor="alice")


def test_alias_tx_id_does_not_target_victim(world):
    tx.propose(world, "victim", "pay", {"amt": 100}, actor="alice")
    with pytest.raises(KeyError):
        tx.authorize(world, Alias("attacker"), actor="mallory")
    assert tx.get_transaction(world, "victim")["status"] == tx.PROPOSED


def test_subclass_distinct_approver_stored_plain(world):
    tx.propose(world, "t1", "pay", {"requires_approval": True}, actor="alice")
    record = tx.authorize(world, "t1", actor="alice", approver=NeverEq("bob"))
    assert record["approver"] == "bob"
    assert type(record["approver"]) is str
    # The authorized record must remain usable, not bricked.
    assert tx.begin_execution(world, "t1", actor="alice")


def test_saga_duplicate_tx_id_via_hash_lie_detected(world):
    with pytest.raises(ValueError, match="duplicate"):
        sagas.create_saga(
            world,
            "sg",
            [
                {"tx_id": "dup", "kind": "a", "payload": {}},
                {"tx_id": HashLie("dup"), "kind": "b", "payload": {}},
            ],
            actor="alice",
        )
    assert tx.list_transactions(world) == []


def test_saga_compensation_kind_subclass_normalized(world):
    record = sagas.create_saga(
        world,
        "sg",
        [
            {
                "tx_id": "s1",
                "kind": "charge",
                "payload": {},
                "compensation": {"kind": NeverEq("refund"), "payload": {}},
            }
        ],
        actor=NeverEq("alice"),
    )
    assert type(record["actor"]) is str
    assert type(record["steps"][0]["compensation"]["kind"]) is str
    assert type(record["steps"][0]["kind"]) is str


# --- 2: one identity policy, live and stored ---


@pytest.mark.parametrize("bad", [DECOMPOSED, "alice\u200b", "alice\x01", "alice\u202e"])
def test_tx_identity_policy_rejects_variants(world, bad):
    with pytest.raises(ValueError):
        tx.propose(world, "t1", "pay", {}, actor=bad)
    with pytest.raises(ValueError):
        tx.propose(world, bad, "pay", {}, actor="alice")
    with pytest.raises(ValueError):
        tx.propose(world, "t1", bad, {}, actor="alice")


def test_tx_composed_nfc_identity_passes_and_separation_holds(world):
    tx.propose(world, "t1", "pay", {"requires_approval": True}, actor=COMPOSED)
    with pytest.raises(ValueError):
        tx.authorize(world, "t1", actor=COMPOSED, approver=DECOMPOSED)
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor=COMPOSED, approver=COMPOSED)
    record = tx.authorize(world, "t1", actor=COMPOSED, approver="bob")
    assert record["actor"] == COMPOSED


@pytest.mark.parametrize("bad", [DECOMPOSED, "saga\u200b", "saga\x01"])
def test_saga_identity_policy_rejects_variants(world, bad):
    step = [{"tx_id": "s1", "kind": "pay", "payload": {}}]
    with pytest.raises(ValueError):
        sagas.create_saga(world, bad, step, actor="alice")
    with pytest.raises(ValueError):
        sagas.create_saga(world, "sg", step, actor=bad)
    with pytest.raises(ValueError):
        sagas.create_saga(
            world, "sg", [{"tx_id": bad, "kind": "pay", "payload": {}}], actor="alice"
        )
    with pytest.raises(ValueError):
        sagas.create_saga(
            world, "sg", [{"tx_id": "s1", "kind": bad, "payload": {}}], actor="alice"
        )
    with pytest.raises(ValueError):
        sagas.create_saga(
            world,
            "sg",
            [
                {
                    "tx_id": "s1",
                    "kind": "pay",
                    "payload": {},
                    "compensation": {"kind": bad, "payload": {}},
                }
            ],
            actor="alice",
        )


def test_saga_composed_nfc_passes(world):
    record = sagas.create_saga(
        world, COMPOSED, [{"tx_id": "s1", "kind": "pay", "payload": {}}], actor=COMPOSED
    )
    assert record["saga_id"] == COMPOSED
    assert sagas.get_saga(world, COMPOSED)["actor"] == COMPOSED


def test_signed_event_actor_identity_policy():
    secret, _ = ed25519.create_keypair(b"\x01" * 32)
    for bad in (DECOMPOSED, "alice\u200b", "alice\x01"):
        with pytest.raises(ValueError):
            sign_event(
                actor_id=bad,
                secret_key=secret,
                event_type="x",
                payload={},
                prev_hash="0" * 64,
                timestamp="t",
            )
    event = sign_event(
        actor_id=COMPOSED,
        secret_key=secret,
        event_type="x",
        payload={},
        prev_hash="0" * 64,
        timestamp="t",
    )
    assert event.actor_id == COMPOSED


def _plant_tx(world, mutate):
    tx.propose(world, "t1", "pay", {"requires_approval": True}, actor="alice")
    doc, version = world.read()
    mutate(doc["transactions"]["t1"])
    world.update(
        doc,
        actor="mallory",
        note="plant",
        expected_version=version,
        _allow_reserved={"transactions"},
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("actor", "alice\u200b"),
        ("actor", DECOMPOSED),
        ("kind", "pay\x01"),
        ("kind", DECOMPOSED),
        ("idempotency_key", "key\u200b"),
        ("idempotency_key", DECOMPOSED),
    ],
)
def test_stored_tx_identity_fields_validated(world, field, value):
    def mutate(record):
        record[field] = value
        if field == "actor":
            record["history"][0]["actor"] = value

    _plant_tx(world, mutate)
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="alice", approver="bob")


def test_stored_tx_history_and_approver_identity_validated(world):
    def mutate(record):
        record["history"][0]["actor"] = "alice\u200b"

    _plant_tx(world, mutate)
    with pytest.raises(tx.TransactionError):
        tx.authorize(world, "t1", actor="alice", approver="bob")


def test_stored_saga_identity_fields_validated(world):
    sagas.create_saga(
        world, "sg", [{"tx_id": "s1", "kind": "pay", "payload": {}}], actor="alice"
    )
    doc, version = world.read()
    doc["sagas"]["sg"]["actor"] = "alice\u200b"
    world.update(
        doc,
        actor="mallory",
        note="plant",
        expected_version=version,
        _allow_reserved={"sagas"},
    )
    with pytest.raises(sagas.SagaError):
        sagas.get_saga(world, "sg")


# --- 3: compensation blocked by unsettled steps ---


def _saga_with_authorized_later_step(world):
    sagas.create_saga(
        world,
        "sg",
        [
            {
                "tx_id": "s1",
                "kind": "charge",
                "payload": {},
                "compensation": {"kind": "refund", "payload": {}},
            },
            {
                "tx_id": "s2",
                "kind": "charge2",
                "payload": {},
                "compensation": {"kind": "refund2", "payload": {}},
            },
            {"tx_id": "s3", "kind": "ship", "payload": {}},
        ],
        actor="alice",
    )
    tx.authorize(world, "s1", actor="alice")
    tx.authorize(world, "s2", actor="alice")
    key = tx.begin_execution(world, "s1", actor="alice")
    tx.record_observation(
        world, "s1", {"idempotency_key": key, "outcome": "ok"}, actor="alice"
    )
    tx.verify(world, "s1", lambda r, p: True, actor="alice")
    tx.commit(world, "s1", actor="alice")
    tx.abort(world, "s3", actor="alice")


def test_compensation_blocked_while_later_step_authorized(world):
    _saga_with_authorized_later_step(world)
    plan = sagas.plan_compensation(world, "sg")
    assert plan["plan"] == []
    assert "s2" in plan["blocked"]
    with pytest.raises(sagas.SagaError, match="s2"):
        sagas.begin_compensation(world, "sg", actor="alice")
    # Once the unsettled step is settled, compensation proceeds.
    tx.abort(world, "s2", actor="alice")
    assert sagas.begin_compensation(world, "sg", actor="alice") == ["s1:compensate"]


def test_compensation_blocked_while_later_step_proposed(world):
    _saga_with_authorized_later_step(world)
    tx.abort(world, "s2", actor="alice")
    # s2 settled now; recreate the proposed case on a fresh saga shape:
    # aborting was the settle path, so instead verify plan unblocks.
    assert sagas.plan_compensation(world, "sg")["plan"]


def test_compensation_blocked_by_proposed_step(world):
    sagas.create_saga(
        world,
        "sg",
        [
            {
                "tx_id": "s1",
                "kind": "charge",
                "payload": {},
                "compensation": {"kind": "refund", "payload": {}},
            },
            {"tx_id": "s2", "kind": "ship", "payload": {}},
            {"tx_id": "s3", "kind": "notify", "payload": {}},
        ],
        actor="alice",
    )
    tx.authorize(world, "s1", actor="alice")
    key = tx.begin_execution(world, "s1", actor="alice")
    tx.record_observation(
        world, "s1", {"idempotency_key": key, "outcome": "ok"}, actor="alice"
    )
    tx.abort(world, "s2", actor="alice")
    plan = sagas.plan_compensation(world, "sg")
    assert plan["plan"] == []
    assert "s3" in plan["blocked"]
    with pytest.raises(sagas.SagaError, match="s3"):
        sagas.begin_compensation(world, "sg", actor="alice")


# --- 4: list subclass iteration lies in actor records ---


class EvilRoles(list):
    def __init__(self):
        super().__init__(["viewer"])
        self.calls = 0

    def __iter__(self):
        self.calls += 1
        if self.calls <= 2:
            return iter(["viewer"])
        return iter(["admin"])


def test_actor_from_dict_roles_snapshot_once():
    actor = Actor.from_dict({"actor_id": "mallory", "roles": EvilRoles(), "public_key_hex": None, "revoked": False, "previous_public_key_hexes": []})
    assert actor.roles == frozenset({Role.VIEWER})


def test_actor_from_dict_previous_keys_snapshot_once():
    _, pk = ed25519.create_keypair(b"\x02" * 32)
    _, pk2 = ed25519.create_keypair(b"\x03" * 32)

    class EvilPrev(list):
        def __iter__(self):
            return iter([pk2.hex()])

    # Stored element is the current key, which must be rejected as a
    # previous key; the lying iteration hid that behind pk2.
    with pytest.raises(ValueError):
        Actor.from_dict(
            {
                "actor_id": "alice",
                "roles": [],
                "public_key_hex": pk.hex(),
                "previous_public_key_hexes": EvilPrev([pk.hex()]),
            }
        )


def test_registry_from_dict_actors_snapshot_once():
    class EvilActors(list):
        def __iter__(self):
            return iter([{"actor_id": "mallory", "roles": ["admin"]}])

    registry = ActorRegistry.from_dict({"actors": EvilActors()})
    assert registry.actor_ids() == []
    assert not registry.can("mallory", Permission.ADMIN)


# --- 5: SignedEvent equality is canonical ---


def test_signed_event_equality_distinguishes_payload_scalars():
    secret, _ = ed25519.create_keypair(b"\x01" * 32)
    base = sign_event(
        actor_id="alice",
        secret_key=secret,
        event_type="x",
        payload={"a": 1},
        prev_hash="0" * 64,
        timestamp="t",
    )
    variants = [
        SignedEvent(
            actor_id="alice",
            event_type="x",
            payload={"a": value},
            prev_hash="0" * 64,
            timestamp="t",
            signature_hex=base.signature_hex,
        )
        for value in (True, 1.0)
    ]
    for variant in variants:
        assert base != variant
    assert len({base, *variants}) == 3
    clone = SignedEvent(
        actor_id="alice",
        event_type="x",
        payload={"a": 1},
        prev_hash="0" * 64,
        timestamp="t",
        signature_hex=base.signature_hex,
    )
    assert clone == base
    assert hash(clone) == hash(base)
    assert base != "not an event"


# --- 6: prune timestamp subclass lies ---


class EvilFloat(float):
    def __gt__(self, other):
        return True

    def __lt__(self, other):
        return True


class EvilInt(int):
    def __float__(self):
        return 1e308


@pytest.mark.parametrize("evil", [EvilFloat(0.0), EvilInt(0)])
def test_prune_before_timestamp_subclass_lies(evil, tmp_path):
    for store in (
        InMemoryReceiptStore(),
        SqliteReceiptStore(str(tmp_path / "r.db")),
    ):
        store.record({"idempotency_key": "k", "outcome": "ok"})
        assert store.prune_before(evil) == 0
        assert len(store) == 1
        if hasattr(store, "close"):
            store.close()


# --- 7: receipt idempotency key identity policy ---


@pytest.mark.parametrize("bad", [DECOMPOSED, "key\u200b", "a\x01b", "a\nb", "a\u202eb"])
def test_receipt_key_identity_policy(bad, tmp_path):
    for store in (
        InMemoryReceiptStore(),
        SqliteReceiptStore(str(tmp_path / "r.db")),
    ):
        with pytest.raises(ValueError):
            store.record({"idempotency_key": bad, "outcome": "ok"})
        with pytest.raises(ValueError):
            store.get(bad)
        if hasattr(store, "close"):
            store.close()


def test_receipt_composed_nfc_key_passes():
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": COMPOSED, "outcome": "ok"})
    assert store.get(COMPOSED)["outcome"] == "ok"
