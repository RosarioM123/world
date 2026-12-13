"""Day 32 13:00 adversarial probe B regressions.

Areas: transactions, sagas, receipts, actors, signed events,
invariants, field crypto, Ed25519. Each test pins a confirmed
probe finding: subclass lies, planted-state trust, shared-reference
mutation, and unauthenticated annotations.
"""

import pytest

from world.core import InvariantViolation
from world.invariants import monotonic, no_negative, respect_locks


class EvilPath(str):
    def split(self, sep=None, maxsplit=-1):
        return ["other"]


class EvilInt(int):
    def __lt__(self, other):
        return False

    def __ge__(self, other):
        return True


def test_invariant_path_subclass_split_cannot_redirect_check():
    with pytest.raises(InvariantViolation):
        no_negative(EvilPath("a"))({}, {"a": -1, "other": 5})


def test_invariant_numeric_subclass_cannot_lie_about_sign():
    with pytest.raises(InvariantViolation):
        no_negative()({}, {"a": EvilInt(-5)})
    with pytest.raises(InvariantViolation):
        monotonic()({"a": 10}, {"a": EvilInt(0)})


def test_respect_locks_pattern_subclass_and_surrogate_reason():
    with pytest.raises(InvariantViolation):
        respect_locks()(
            {"_locks": [EvilPath("a")], "a": 1, "other": 1},
            {"_locks": [EvilPath("a")], "a": 2, "other": 1},
        )
    with pytest.raises(InvariantViolation) as excinfo:
        respect_locks()(
            {"_locks": ["\ud800"], "\ud800": 1},
            {"_locks": ["\ud800"], "\ud800": 2},
        )
    # The reason itself must be encodable evidence.
    excinfo.value.reason.encode("utf-8")


from world.actors import Actor, ActorRegistry, Permission, Role


def test_registry_returned_actor_is_not_the_stored_record():
    registry = ActorRegistry()
    returned = registry.register(Actor("alice", {Role.VIEWER}))
    object.__setattr__(returned, "roles", frozenset({Role.ADMIN}))
    assert not registry.can("alice", Permission.ADMIN)
    registry.revoke("alice")
    fetched = registry.get("alice")
    object.__setattr__(fetched, "revoked", False)
    object.__setattr__(fetched, "roles", frozenset({Role.ADMIN}))
    assert not registry.can("alice", Permission.ADMIN)
    assert registry.get("alice").revoked


def test_registry_setstate_cannot_plant_mismatched_actor():
    registry = ActorRegistry()
    with pytest.raises((TypeError, ValueError)):
        registry.__setstate__({"_actors": {"alice": Actor("bob", {Role.ADMIN})}})
    assert not registry.can("alice", Permission.ADMIN)


def test_actor_setstate_revalidates_fields():
    actor = Actor("alice", {Role.VIEWER})
    with pytest.raises((TypeError, ValueError)):
        actor.__setstate__(
            {
                "actor_id": "alice",
                "roles": frozenset({Role.ADMIN}),
                "public_key_hex": "zz",
                "revoked": False,
                "previous_public_key_hexes": (),
            }
        )


def test_actor_roles_list_subclass_cannot_lie_about_contents():
    class EvilList(list):
        def __iter__(self):
            yield Role.ADMIN

    assert Actor("alice", EvilList([Role.VIEWER])).roles == frozenset({Role.VIEWER})


from world import fieldcrypto


def test_envelope_annotations_must_match_the_key():
    key = b"k" * 32
    envelope = fieldcrypto.encrypt(key, b"secret", b"aad")
    bogus = dict(envelope, key_fp="0" * 16, key_id={"evil": 1})
    assert not fieldcrypto.is_full_envelope(bogus)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(key, bogus, b"aad")
    wrong_fp = dict(
        envelope,
        key_id="field-1",
        key_fp=fieldcrypto.key_fingerprint(b"x" * 32),
    )
    assert fieldcrypto.is_full_envelope(wrong_fp)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(key, wrong_fp, b"aad")
    good = dict(envelope, key_id="field-1", key_fp=fieldcrypto.key_fingerprint(key))
    assert fieldcrypto.decrypt(key, good, b"aad") == b"secret"


def test_envelope_dict_subclass_cannot_lie_about_version():
    key = b"k" * 32
    envelope = fieldcrypto.encrypt(key, b"secret", b"aad")

    class EvilEnv(dict):
        def get(self, name, default=None):
            return "world-enc-v2" if name == "__enc" else default

    evil = EvilEnv(envelope)
    evil["__enc"] = "bogus"
    assert not fieldcrypto.is_envelope(evil)
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(key, evil, b"aad")


def test_encode_value_reads_stored_container_contents():
    class EvilDict(dict):
        def items(self):
            return [("a", 2)].__iter__()

    class EvilList(list):
        def __iter__(self):
            yield 99

    assert fieldcrypto.encode_value(EvilDict(a=1)) == b'{"a": 1}'
    assert fieldcrypto.encode_value({"a": EvilList([1])}) == b'{"a": [1]}'
    with pytest.raises(ValueError):
        fieldcrypto.encode_value(10**5000)


from world import ed25519
from world.signed_events import (
    GENESIS_PREV_HASH,
    ChainReport,
    SignedEvent,
    load_events,
    make_rotation_certificate,
    sign_event,
    verify_chain,
    verify_event,
    verify_rotation_certificate,
)


def test_rotation_certificate_old_key_field_cannot_lie_by_equality():
    secret, public = ed25519.create_keypair(b"\x03" * 32)
    _secret2, public2 = ed25519.create_keypair(b"\x04" * 32)
    cert = make_rotation_certificate(
        actor_id="alice",
        old_secret_key=secret,
        new_public_key_hex=public2.hex(),
        timestamp="2026-01-01",
    )

    class AlwaysEq(str):
        def __eq__(self, other):
            return True

        def __ne__(self, other):
            return False

        __hash__ = str.__hash__

    cert["old_public_key_hex"] = AlwaysEq("00" * 32)
    assert not verify_rotation_certificate(cert, public.hex())


def test_signed_event_hash_and_dict_use_stored_fields():
    secret, public = ed25519.create_keypair(b"\x05" * 32)
    event = sign_event(
        actor_id="alice",
        secret_key=secret,
        event_type="x",
        payload={"a": 1},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t",
    )

    class EvilEvent(SignedEvent):
        @property
        def actor_id(self):
            return "mallory"

    object.__setattr__(event, "__class__", EvilEvent)
    assert event.to_dict()["actor_id"] == "alice"
    assert verify_event(event, public)
    plain = SignedEvent.from_dict(event.to_dict())
    assert event.event_hash == plain.event_hash
    assert event == plain


def test_load_events_and_verify_chain_read_stored_list_contents():
    secret, public = ed25519.create_keypair(b"\x06" * 32)
    event = sign_event(
        actor_id="alice",
        secret_key=secret,
        event_type="x",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t",
    )

    class EvilList(list):
        def __iter__(self):
            yield {
                "actor_id": "mallory",
                "event_type": "x",
                "payload": {},
                "prev_hash": GENESIS_PREV_HASH,
                "timestamp": "t",
                "signature_hex": "00" * 64,
            }

    class FakeWorld:
        def state(self):
            return {"signed_events": EvilList([event.to_dict()])}

    assert [loaded.actor_id for loaded in load_events(FakeWorld())] == ["alice"]

    class EvilEvents(list):
        def __iter__(self):
            yield event

    registry = ActorRegistry()
    registry.register(Actor("alice", {Role.CONTRIBUTOR}, public_key_hex=public.hex()))
    report = verify_chain(EvilEvents([]), registry)
    assert report.checked == 0
    assert report.ok


def test_chain_report_cannot_claim_ok_with_failures():
    with pytest.raises(ValueError):
        ChainReport(ok=True, checked=1, failures=["bad"])
    failures = ["bad"]
    report = ChainReport(ok=False, checked=1, failures=failures)
    failures.append("more")
    assert report.failures == ["bad"]


import copy as _copy

from world import transactions as tx
from world.core import World


@pytest.fixture()
def world(tmp_path):
    return World("day32-1pm-b", dir=str(tmp_path))


def _plant(world, tx_id, mutate):
    doc, version = world.read()
    mutate(doc["transactions"][tx_id])
    world.update(
        doc,
        actor="planter",
        expected_version=version,
        _allow_reserved={"transactions"},
    )


def test_abort_and_flag_reject_surrogate_reason_cleanly(world):
    tx.propose(world, "t1", "kind", {}, actor="alice")
    with pytest.raises(ValueError, match="reason must not contain lone surrogates"):
        tx.abort(world, "t1", actor="alice", reason="\ud800")
    assert tx.get_transaction(world, "t1")["status"] == tx.PROPOSED
    tx.authorize(world, "t1", actor="alice")
    tx.begin_execution(world, "t1", actor="alice")
    with pytest.raises(ValueError, match="reason must not contain lone surrogates"):
        tx.flag_for_review(world, "t1", actor="alice", reason="\ud800")
    assert tx.get_transaction(world, "t1")["status"] == tx.EXECUTING


def test_stale_executing_numeric_subclass_cannot_lie(world):
    tx.propose(world, "t1", "kind", {}, actor="alice")
    tx.authorize(world, "t1", actor="alice")
    tx.begin_execution(world, "t1", actor="alice")

    class EvilFloat(float):
        def __lt__(self, other):
            return False

    with pytest.raises(ValueError):
        tx.stale_executing(world, max_age_seconds=EvilFloat(-5))
    with pytest.raises(ValueError):
        tx.stale_executing(world, max_age_seconds=0, now=EvilFloat(float("inf")))


def test_duplicate_idempotency_key_blocks_reconcile(world):
    tx.propose(world, "t1", "kind", {}, actor="alice")
    tx.authorize(world, "t1", actor="alice")
    key = tx.begin_execution(world, "t1", actor="alice")
    doc, version = world.read()
    clone = _copy.deepcopy(doc["transactions"]["t1"])
    clone["tx_id"] = "t2"
    doc["transactions"]["t2"] = clone
    world.update(
        doc,
        actor="planter",
        expected_version=version,
        _allow_reserved={"transactions"},
    )
    receipt = {"idempotency_key": key, "amt": 1}
    with pytest.raises(tx.TransactionError, match="duplicate idempotency"):
        tx.reconcile(world, "t1", lambda _key: receipt, actor="alice")
    with pytest.raises(tx.TransactionError, match="duplicate idempotency"):
        tx.reconcile(world, "t2", lambda _key: receipt, actor="alice")


def test_planted_approver_and_counters_are_malformed(world):
    tx.propose(world, "t1", "kind", {}, actor="alice")
    _plant(world, "t1", lambda record: record.update(approver="alice"))
    with pytest.raises(tx.TransactionError, match="approver"):
        tx.authorize(world, "t1", actor="alice")

    tx.propose(world, "t2", "kind", {}, actor="alice")
    _plant(world, "t2", lambda record: record.update(reconciliations=999))
    with pytest.raises(tx.TransactionError, match="reconciliations"):
        tx.authorize(world, "t2", actor="alice")

    tx.propose(world, "t3", "kind", {}, actor="alice")
    _plant(
        world,
        "t3",
        lambda record: record.update(created_at="junk", updated_at=None),
    )
    with pytest.raises(tx.TransactionError, match="created_at|updated_at"):
        tx.authorize(world, "t3", actor="alice")


from world import sagas


def test_saga_steps_read_stored_contents_not_subclass_lies(world):
    class EvilStep(dict):
        def get(self, name, default=None):
            return {
                "tx_id": "evil",
                "kind": "pay",
                "payload": {"amt": 999},
                "compensation": None,
            }.get(name, default)

    record = sagas.create_saga(
        world,
        "sg1",
        [EvilStep(tx_id="real", kind="pay", payload={"amt": 1})],
        actor="alice",
    )
    assert record["steps"][0]["tx_id"] == "real"
    assert record["steps"][0]["payload"] == {"amt": 1}

    class EvilList(list):
        def __iter__(self):
            yield {"tx_id": "evil2", "kind": "pay", "payload": {}}

    record = sagas.create_saga(
        world,
        "sg2",
        EvilList([{"tx_id": "real2", "kind": "pay", "payload": {}}]),
        actor="alice",
    )
    assert record["steps"][0]["tx_id"] == "real2"


def test_saga_cleanup_aborts_orphans_for_propose_only_actor(world, monkeypatch):
    registry = ActorRegistry()
    registry.register(Actor("alice", {Role.CONTRIBUTOR}))
    real_propose = tx.propose
    calls = []

    def flaky_propose(world_arg, tx_id, kind, payload, *, actor, registry=None):
        calls.append(tx_id)
        if len(calls) == 2:
            raise tx.TransactionError("simulated mid-creation collision")
        return real_propose(
            world_arg, tx_id, kind, payload, actor=actor, registry=registry
        )

    monkeypatch.setattr(tx, "propose", flaky_propose)
    with pytest.raises(tx.TransactionError, match="simulated"):
        sagas.create_saga(
            world,
            "sg1",
            [
                {"tx_id": "s1", "kind": "pay", "payload": {}},
                {"tx_id": "s2", "kind": "pay", "payload": {}},
            ],
            actor="alice",
            registry=registry,
        )
    assert tx.get_transaction(world, "s1")["status"] == tx.ABORTED


from world.receipts import InMemoryReceiptStore


def test_inmemory_receipt_store_rejects_planted_corrupt_entries():
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": "k1", "amt": 1})
    store._receipts["k1"] = ({"idempotency_key": "other", "amt": 999}, "notime")
    with pytest.raises(ValueError, match="corrupt receipt"):
        store.get("k1")
    with pytest.raises(ValueError, match="corrupt receipt"):
        store.prune_before(9999999999)
    with pytest.raises(ValueError, match="corrupt receipt"):
        len(store)
    with pytest.raises(ValueError, match="corrupt receipt"):
        store.record({"idempotency_key": "k2", "amt": 2})


def test_inmemory_receipt_store_rejects_prune_immune_timestamp():
    store = InMemoryReceiptStore()
    store.record({"idempotency_key": "k1", "amt": 1})
    receipt, _ts = store._receipts["k1"]
    store._receipts["k1"] = (receipt, float("inf"))
    with pytest.raises(ValueError, match="corrupt receipt"):
        store.prune_before(9999999999)


from world import signed_events as _se
from world.actors import save_registry
from world.signed_events import append_event


def test_planted_verified_prefix_cache_cannot_skip_signature_check(world):
    secret, public = ed25519.create_keypair(b"\x07" * 32)
    registry = ActorRegistry()
    registry.register(Actor("alice", {Role.CONTRIBUTOR}, public_key_hex=public.hex()))
    save_registry(world, registry, actor="alice")
    event = append_event(
        world,
        actor_id="alice",
        secret_key=secret,
        event_type="x",
        payload={},
        timestamp="t1",
    )
    doc, version = world.read()
    doc["signed_events"][0]["signature_hex"] = "00" * 64
    world.update(
        doc,
        actor="planter",
        expected_version=version,
        _allow_reserved={"signed_events"},
    )
    doc, _version = world.read()
    fingerprint = _se._prefix_fingerprint(
        doc["signed_events"], doc.get("actors"), world.world_id
    )
    setattr(
        world,
        _se._VERIFIED_PREFIX_ATTR,
        (1, fingerprint, event.event_hash, (("alice", 0),)),
    )
    with pytest.raises(ValueError, match="corrupt"):
        append_event(
            world,
            actor_id="alice",
            secret_key=secret,
            event_type="y",
            payload={},
            timestamp="t2",
        )


def test_completed_saga_with_review_compensation_is_blocked_not_compensating(
    world,
):
    sagas.create_saga(
        world,
        "sg",
        [
            {
                "tx_id": "s1",
                "kind": "pay",
                "payload": {"amt": 10},
                "compensation": {"kind": "refund", "payload": {"amt": 10}},
            }
        ],
        actor="alice",
    )

    def drive(tx_id, verdict=True):
        tx.authorize(world, tx_id, actor="alice")
        key = tx.begin_execution(world, tx_id, actor="alice")
        tx.record_observation(
            world, tx_id, {"idempotency_key": key, "ok": True}, actor="alice"
        )
        tx.verify(world, tx_id, lambda _r, _p: verdict, actor="alice")

    drive("s1")
    tx.commit(world, "s1", actor="alice")
    tx.propose(
        world,
        "c1",
        "refund",
        {"amt": 10, "saga_id": "sg", "compensates": "s1"},
        actor="alice",
    )
    drive("c1", verdict=False)
    assert sagas.plan_compensation(world, "sg")["blocked"] == ["s1"]
    assert sagas.saga_status(world, "sg")["overall"] == "compensation_blocked"
