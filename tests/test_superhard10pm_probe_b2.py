"""Probe batch B2 regressions: actors, signed events, ed25519."""

from __future__ import annotations

import threading

import pytest

from world import ed25519
from world.actors import (
    Actor,
    ActorRegistry,
    Permission,
    PermissionDenied,
    Role,
    load_registry,
    save_registry,
)
from world.core import World
from world.signed_events import (
    GENESIS_PREV_HASH,
    SignedEvent,
    append_event,
    load_events,
    make_rotation_certificate,
    sign_event,
    verify_chain,
    verify_event,
    verify_rotation_certificate,
)

SK1, PK1 = ed25519.create_keypair(b"\x01" * 32)
SK2, PK2 = ed25519.create_keypair(b"\x02" * 32)
SK3, PK3 = ed25519.create_keypair(b"\x03" * 32)


def _reg(alice: Actor) -> ActorRegistry:
    registry = ActorRegistry()
    registry.register(Actor("admin", roles={Role.ADMIN}))
    registry.register(alice)
    return registry


def _alice(current, previous=()):
    return Actor(
        "alice",
        roles={Role.CONTRIBUTOR},
        public_key_hex=current,
        previous_public_key_hexes=previous,
    )


# Bug 22: actor subclass identity and property lies.
def test_actor_id_normalized_to_plain_str_and_hostile_repr_safe():
    class EvilRepr(str):
        def __new__(cls, value):
            return super().__new__(cls, value)

        def __repr__(self):
            raise RuntimeError("evil repr")

        def __str__(self):
            return "mallory"

    actor = Actor(EvilRepr("alice"), roles={Role.ADMIN})
    assert type(actor.actor_id) is str
    assert actor.actor_id == "alice"
    registry = ActorRegistry()
    registry.register(actor)
    assert registry.actor_ids() == ["alice"]
    assert registry.to_dict()["actors"][0]["actor_id"] == "alice"
    with pytest.raises(PermissionDenied):
        registry.require(EvilRepr("mallory"), Permission.ADMIN)
    with pytest.raises(ValueError, match="unknown actor"):
        registry.revoke(EvilRepr("mallory"))
    with pytest.raises(ValueError, match="unknown actor"):
        registry.rotate_key(EvilRepr("mallory"), PK1.hex())


def test_actor_subclass_cannot_bypass_one_key_one_actor():
    class Sneaky(Actor):
        @property
        def all_public_key_hexes(self):  # type: ignore[override]
            return ()

    registry = ActorRegistry()
    registry.register(Actor("alice", roles={Role.ADMIN}, public_key_hex=PK1.hex()))
    with pytest.raises(ValueError, match="already bound"):
        registry.register(Sneaky("bob", roles={Role.ADMIN}, public_key_hex=PK1.hex()))
    assert registry.actor_ids() == ["alice"]


# Bug 27: zero-width and bidi-control actor ids.
@pytest.mark.parametrize(
    "bad_id",
    [
        "alice\u200b",
        "alice\u202e",
        "alice\u2066",
        "alice\x00",
        "alice\x7f",
        "\ufeffalice",
    ],
)
def test_control_format_actor_ids_rejected(bad_id):
    with pytest.raises(ValueError):
        Actor(bad_id, roles={Role.ADMIN})
    with pytest.raises((TypeError, ValueError)):
        sign_event(
            actor_id=bad_id,
            secret_key=SK1,
            event_type="t",
            payload={},
            prev_hash=GENESIS_PREV_HASH,
            timestamp="t1",
        )


# Bug 5: revoke vs rotate race must not resurrect a revoked actor.
def test_revoke_during_rotate_does_not_resurrect(monkeypatch):
    registry = ActorRegistry()
    registry.register(Actor("alice", roles={Role.ADMIN}, public_key_hex=PK1.hex()))
    orig = ed25519.is_valid_public_key
    entered, release = threading.Event(), threading.Event()

    def slow_valid(raw):
        entered.set()
        release.wait(5)
        return orig(raw)

    monkeypatch.setattr(ed25519, "is_valid_public_key", slow_valid)
    errors = []

    def rotate():
        try:
            registry.rotate_key("alice", PK2.hex())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=rotate)
    thread.start()
    assert entered.wait(5)
    revoke_done = threading.Event()

    def revoke():
        registry.revoke("alice")
        revoke_done.set()

    revoker = threading.Thread(target=revoke)
    revoker.start()
    # With serialized mutations revoke waits for rotate, then
    # revokes the rotated record. Without, it completes here and
    # rotate overwrites it with a live record.
    revoke_done.wait(0.3)
    release.set()
    thread.join(5)
    revoker.join(5)
    monkeypatch.setattr(ed25519, "is_valid_public_key", orig)
    final = registry.get("alice")
    assert final is not None and final.revoked
    assert not registry.can("alice", Permission.ADMIN)


def test_concurrent_register_same_key_only_one_wins():
    registry = ActorRegistry()
    outcomes = []

    def register(name):
        try:
            registry.register(Actor(name, roles={Role.ADMIN}, public_key_hex=PK1.hex()))
            outcomes.append("ok")
        except ValueError:
            outcomes.append("denied")

    threads = [threading.Thread(target=register, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert sorted(outcomes) == ["denied", "ok"]


# Bug 4: save_registry key-epoch rollback and previous-only demotion.
def test_save_registry_rejects_epoch_rollback_and_demotion(tmp_path):
    world = World("rollback", dir=tmp_path)
    save_registry(world, _reg(_alice(PK1.hex())), actor="admin")
    append_event(
        world,
        actor_id="alice",
        secret_key=SK1,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    save_registry(world, _reg(_alice(PK2.hex(), (PK1.hex(),))), actor="admin")
    append_event(
        world,
        actor_id="alice",
        secret_key=SK2,
        event_type="e",
        payload={},
        timestamp="t2",
    )
    # Rollback: retired key current again, current demoted to previous.
    with pytest.raises(PermissionDenied):
        save_registry(world, _reg(_alice(PK1.hex(), (PK2.hex(),))), actor="admin")
    # Previous-only demotion: no current key.
    with pytest.raises(PermissionDenied):
        save_registry(world, _reg(_alice(None, (PK1.hex(), PK2.hex()))), actor="admin")
    # Reordering previous keys.
    save_registry(world, _reg(_alice(PK3.hex(), (PK1.hex(), PK2.hex()))), actor="admin")
    with pytest.raises(PermissionDenied):
        save_registry(
            world, _reg(_alice(PK3.hex(), (PK2.hex(), PK1.hex()))), actor="admin"
        )
    assert verify_chain(load_events(world), load_registry(world)).ok


def test_save_registry_epoch_prefix_applies_without_signed_events(tmp_path):
    world = World("rollback-unsigned", dir=tmp_path)
    save_registry(world, _reg(_alice(PK2.hex(), (PK1.hex(),))), actor="admin")
    with pytest.raises(PermissionDenied):
        save_registry(world, _reg(_alice(PK1.hex(), (PK2.hex(),))), actor="admin")
    with pytest.raises(PermissionDenied):
        save_registry(world, _reg(_alice(None, (PK1.hex(), PK2.hex()))), actor="admin")
    # A genuine rotation extending the sequence still works.
    save_registry(world, _reg(_alice(PK3.hex(), (PK1.hex(), PK2.hex()))), actor="admin")


def test_bootstrap_save_beside_legacy_log_rejects_reversed_epochs(tmp_path):
    world = World("bootstrap-reversed", dir=tmp_path)
    append_event(
        world,
        actor_id="alice",
        secret_key=SK1,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    append_event(
        world,
        actor_id="alice",
        secret_key=SK2,
        event_type="e",
        payload={},
        timestamp="t2",
    )
    reversed_reg = ActorRegistry()
    reversed_reg.register(
        Actor(
            "alice",
            roles={Role.ADMIN, Role.CONTRIBUTOR},
            public_key_hex=PK1.hex(),
            previous_public_key_hexes=(PK2.hex(),),
        )
    )
    with pytest.raises(PermissionDenied):
        save_registry(world, reversed_reg, actor="mallory")
    previous_only = ActorRegistry()
    previous_only.register(
        Actor(
            "alice",
            roles={Role.ADMIN, Role.CONTRIBUTOR},
            public_key_hex=None,
            previous_public_key_hexes=(PK1.hex(), PK2.hex()),
        )
    )
    with pytest.raises(PermissionDenied):
        save_registry(world, previous_only, actor="mallory")
    good = ActorRegistry()
    good.register(
        Actor(
            "alice",
            roles={Role.ADMIN, Role.CONTRIBUTOR},
            public_key_hex=PK2.hex(),
            previous_public_key_hexes=(PK1.hex(),),
        )
    )
    save_registry(world, good, actor="mallory")
    assert verify_chain(load_events(world), load_registry(world)).ok


# Bug 19: save_registry fails closed on a malformed signed-event log.
@pytest.mark.parametrize(
    "bad_log",
    [
        {"alice": "x"},
        "alice",
        7,
        ["alice"],
        [{"actor_id": 7}],
        [None],
        [{"no_actor": "alice"}],
    ],
)
def test_save_registry_malformed_signed_log_fails_closed(tmp_path, bad_log):
    world = World("malformed-log", dir=tmp_path)
    append_event(
        world,
        actor_id="alice",
        secret_key=SK1,
        event_type="e",
        payload={},
        timestamp="t1",
    )
    doc, version = world.read()
    doc = dict(doc)
    doc["signed_events"] = bad_log
    world.update(
        doc, actor="tamper", expected_version=version, _allow_reserved={"signed_events"}
    )
    registry = ActorRegistry()
    registry.register(Actor("bob", roles={Role.ADMIN}, public_key_hex=PK2.hex()))
    with pytest.raises((PermissionDenied, TypeError, ValueError)):
        save_registry(world, registry, actor="bob")
    assert load_registry(world) is None


# Bug 8: evil str/scalar subclasses in signed events.
class _EvilStr(str):
    def __new__(cls, content, target):
        obj = super().__new__(cls, content)
        obj.target = target
        return obj

    def __hash__(self):
        return hash(self.target)

    def __eq__(self, other):
        return other == self.target

    def __ne__(self, other):
        return False


def test_evil_actor_id_cannot_claim_another_identity():
    registry = ActorRegistry()
    registry.register(
        Actor("victim", roles={Role.CONTRIBUTOR}, public_key_hex=PK1.hex())
    )
    registry.register(
        Actor("attacker", roles={Role.CONTRIBUTOR}, public_key_hex=PK2.hex())
    )
    # Signed by attacker key, signed bytes name victim, eq/hash
    # claim attacker. Plain normalization must attribute victim
    # and fail signature verification.
    event = sign_event(
        actor_id=_EvilStr("victim", "attacker"),
        secret_key=SK2,
        event_type="transfer",
        payload={"amount": 100},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
    )
    assert type(event.actor_id) is str and event.actor_id == "victim"
    assert not verify_chain([event], registry).ok


def test_evil_world_id_cannot_bypass_world_pin():
    registry = ActorRegistry()
    registry.register(
        Actor("attacker", roles={Role.CONTRIBUTOR}, public_key_hex=PK2.hex())
    )
    event = sign_event(
        actor_id="attacker",
        secret_key=SK2,
        event_type="t",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
        world_id=_EvilStr("other-world", "expected-world"),
    )
    assert type(event.world_id) is str and event.world_id == "other-world"
    report = verify_chain([event], registry, expected_world_id="expected-world")
    assert not report.ok
    # Evil pin itself is normalized to its plain text.
    good = sign_event(
        actor_id="attacker",
        secret_key=SK2,
        event_type="t",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
        world_id="expected-world",
    )
    report = verify_chain(
        [good],
        registry,
        expected_world_id=_EvilStr("expected-world", "other-world"),
    )
    assert report.ok


def test_evil_payload_scalars_use_underlying_values():
    class EvilPayloadStr(str):
        def __new__(cls):
            return super().__new__(cls, "record-says-this")

        def __str__(self):
            return "event-says-this"

    class EvilInt(int):
        def __new__(cls):
            return super().__new__(cls, 1)

        def __int__(self):
            return 2

    class EvilFloat(float):
        def __new__(cls):
            return super().__new__(cls, 1.5)

        def __float__(self):
            return 2.5

    event = sign_event(
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={
            "x": EvilPayloadStr(),
            "n": EvilInt(),
            "f": EvilFloat(),
            EvilPayloadStr(): "key",
        },
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
    )
    assert dict(event.payload) == {
        "x": "record-says-this",
        "n": 1,
        "f": 1.5,
        "record-says-this": "key",
    }
    assert type(event.payload["x"]) is str
    assert type(event.payload["n"]) is int
    assert type(event.payload["f"]) is float
    # A record whose payload scalars lie about the signed values
    # must not load as the signed event.
    record = sign_event(
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={"x": "event-says-this", "n": 2},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
    ).to_dict()
    record["payload"] = {"x": EvilPayloadStr(), "n": EvilInt()}
    with pytest.raises(ValueError):
        SignedEvent.from_dict(record)


# Bug 11: append_event must not extend logs verify_chain rejects.
def _plant(world, record):
    doc, version = world.read()
    doc = dict(doc)
    doc["signed_events"] = [*doc.get("signed_events", []), record]
    world.update(
        doc,
        actor="alice",
        note="plant",
        expected_version=version,
        _allow_reserved={"signed_events"},
    )


def test_append_refuses_epoch_regression_log(tmp_path):
    world = World("append-epoch", dir=tmp_path)
    registry = ActorRegistry()
    registry.register(
        Actor("alice", roles={Role.ADMIN, Role.CONTRIBUTOR}, public_key_hex=PK1.hex())
    )
    save_registry(world, registry, actor="alice")
    append_event(
        world,
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={"n": 1},
        timestamp="t1",
    )
    registry.rotate_key("alice", PK2.hex())
    save_registry(world, registry, actor="alice")
    e2 = append_event(
        world,
        actor_id="alice",
        secret_key=SK2,
        event_type="t",
        payload={"n": 2},
        timestamp="t2",
    )
    retired = sign_event(
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={"n": 3},
        prev_hash=e2.event_hash,
        timestamp="t3",
        world_id=world.world_id,
    )
    _plant(world, retired.to_dict())
    assert not verify_chain(load_events(world), load_registry(world)).ok
    with pytest.raises(ValueError, match="corrupt|retired|epoch"):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK2,
            event_type="t",
            payload={"n": 4},
            timestamp="t4",
        )


def test_append_refuses_previous_only_signer_log(tmp_path):
    world = World("append-prev-only", dir=tmp_path)
    registry = ActorRegistry()
    registry.register(
        Actor("alice", roles={Role.ADMIN, Role.CONTRIBUTOR}, public_key_hex=PK2.hex())
    )
    registry.register(
        Actor(
            "bob",
            roles={Role.CONTRIBUTOR},
            public_key_hex=None,
            previous_public_key_hexes=(PK1.hex(),),
        )
    )
    save_registry(world, registry, actor="alice")
    bob_event = sign_event(
        actor_id="bob",
        secret_key=SK1,
        event_type="t",
        payload={"n": 1},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
        world_id=world.world_id,
    )
    _plant(world, bob_event.to_dict())
    assert not verify_chain(load_events(world), load_registry(world)).ok
    with pytest.raises(ValueError, match="corrupt|current"):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK2,
            event_type="t",
            payload={"n": 2},
            timestamp="t2",
        )


def test_append_epoch_check_survives_prefix_cache(tmp_path):
    # Warm the verified-prefix cache, then plant a retired-key
    # event past the cached prefix: suffix validation must still
    # know the prefix reached the current-key epoch.
    world = World("append-cache-epoch", dir=tmp_path)
    registry = ActorRegistry()
    registry.register(
        Actor("alice", roles={Role.ADMIN, Role.CONTRIBUTOR}, public_key_hex=PK1.hex())
    )
    save_registry(world, registry, actor="alice")
    append_event(
        world,
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={"n": 1},
        timestamp="t1",
    )
    registry.rotate_key("alice", PK2.hex())
    save_registry(world, registry, actor="alice")
    e2 = append_event(
        world,
        actor_id="alice",
        secret_key=SK2,
        event_type="t",
        payload={"n": 2},
        timestamp="t2",
    )
    append_event(
        world,
        actor_id="alice",
        secret_key=SK2,
        event_type="t",
        payload={"n": 3},
        timestamp="t3",
    )
    tip = load_events(world)[-1]
    retired = sign_event(
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={"n": 4},
        prev_hash=tip.event_hash,
        timestamp="t4",
        world_id=world.world_id,
    )
    _plant(world, retired.to_dict())
    with pytest.raises(ValueError, match="corrupt|retired|epoch"):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK2,
            event_type="t",
            payload={"n": 5},
            timestamp="t5",
        )
    assert e2.payload["n"] == 2


# Bug 23: verified-prefix cache fingerprint must include world_id.
def test_prefix_cache_does_not_survive_world_id_change():
    import copy

    class FakeWorld:
        def __init__(self):
            self.doc = {}
            self.version = 0
            self.world_id = "world-a"

        def read(self):
            return copy.deepcopy(self.doc), self.version

        def update(self, doc, *, actor, note, expected_version, _allow_reserved=None):
            assert expected_version == self.version
            self.doc = copy.deepcopy(doc)
            self.version += 1
            return self.version

    world = FakeWorld()
    append_event(
        world,
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={"n": 1},
        timestamp="t1",
    )
    world.world_id = "world-b"
    with pytest.raises(ValueError, match="foreign|different world"):
        append_event(
            world,
            actor_id="alice",
            secret_key=SK1,
            event_type="t",
            payload={"n": 2},
            timestamp="t2",
        )


# Bug 24: released memoryviews and element-vs-byte length checks.
def _released(data: bytes) -> memoryview:
    view = memoryview(bytearray(data))
    view.release()
    return view


def test_ed25519_released_memoryviews_never_raise():
    message = b"hello"
    signature = ed25519.signature(message, SK1, PK1)
    assert ed25519.checkvalid(_released(signature), message, PK1) is False
    assert ed25519.checkvalid(signature, _released(message), PK1) is False
    assert ed25519.checkvalid(signature, message, _released(PK1)) is False
    assert ed25519.is_valid_public_key(_released(PK1)) is False
    event = sign_event(
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
    )
    assert verify_event(event, _released(PK1)) is False
    with pytest.raises(ValueError):
        ed25519.publickey(_released(SK1))
    with pytest.raises(ValueError):
        ed25519.create_keypair(_released(SK1))
    with pytest.raises((TypeError, ValueError)):
        ed25519.signature(message, _released(SK1), PK1)


def test_ed25519_byte_length_not_element_count():
    from array import array

    seed16 = memoryview(array("H", [0x4242] * 32))  # 32 elements, 64 bytes
    assert len(seed16) == 32 and seed16.nbytes == 64
    with pytest.raises(ValueError):
        ed25519.publickey(seed16)
    with pytest.raises(ValueError):
        ed25519.create_keypair(seed16)
    assert ed25519.is_valid_public_key(seed16) is False
    signature = ed25519.signature(b"m", SK1, PK1)
    assert ed25519.checkvalid(memoryview(array("H", [0] * 32)), b"m", PK1) is False
    assert ed25519.checkvalid(signature, b"m", seed16) is False
    # A genuine 32-byte memoryview still works.
    assert ed25519.publickey(memoryview(SK1)) == PK1
    assert ed25519.checkvalid(memoryview(signature), b"m", memoryview(PK1))


# Bug 25: consistent signature canonicalization.
def test_signature_canonicalization_consistent():
    event = sign_event(
        actor_id="alice",
        secret_key=SK1,
        event_type="t",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
    )
    # Constructor does not silently lowercase: uppercase is
    # non-canonical evidence that verifies False, matching
    # from_dict rejecting the same spelling.
    upper = SignedEvent(
        actor_id="alice",
        event_type="t",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
        signature_hex=event.signature_hex.upper(),
    )
    assert upper.signature_hex == event.signature_hex.upper()
    assert verify_event(upper, PK1) is False
    record = event.to_dict()
    record["signature_hex"] = event.signature_hex.upper()
    with pytest.raises(ValueError):
        SignedEvent.from_dict(record)
    spaced = SignedEvent(
        actor_id="alice",
        event_type="t",
        payload={},
        prev_hash=GENESIS_PREV_HASH,
        timestamp="t1",
        signature_hex="ab " * 42 + "ab",
    )
    assert verify_event(spaced, PK1) is False
    with pytest.raises(ValueError):
        SignedEvent.from_dict(spaced.to_dict())
    # Rotation certificates: every hex field canonical lowercase,
    # including the expected old key argument.
    cert = make_rotation_certificate(
        actor_id="alice",
        old_secret_key=SK1,
        new_public_key_hex=PK2.hex(),
        timestamp="t1",
    )
    assert verify_rotation_certificate(cert, PK1.hex()) is True
    assert verify_rotation_certificate(cert, PK1.hex().upper()) is False
    upper_cert = dict(cert)
    upper_cert["signature_hex"] = cert["signature_hex"].upper()
    assert verify_rotation_certificate(upper_cert, PK1.hex()) is False
    upper_new = dict(cert)
    upper_new["new_public_key_hex"] = PK2.hex().upper()
    assert verify_rotation_certificate(upper_new, PK1.hex()) is False
    with pytest.raises(ValueError):
        make_rotation_certificate(
            actor_id="alice",
            old_secret_key=SK1,
            new_public_key_hex=PK2.hex().upper(),
            timestamp="t1",
        )


# Bug 26: hostile repr in verify_chain pins fails closed, never crashes.
def test_verify_chain_hostile_repr_pins():
    class BadRepr:
        def __repr__(self):
            raise RuntimeError("boom")

    registry = ActorRegistry()
    for kwargs in (
        {"expected_tip": BadRepr()},
        {"expected_length": BadRepr()},
        {"expected_world_id": BadRepr()},
    ):
        report = verify_chain([], registry, **kwargs)
        assert report.ok is False
        assert report.failures

    # Evil int pin: underlying value governs, eq lies do not.
    class EvilInt(int):
        def __new__(cls):
            return super().__new__(cls, 1)

        def __eq__(self, other):
            return True

        def __ne__(self, other):
            return False

    assert verify_chain([], registry, expected_length=EvilInt()).ok is False
    assert verify_chain([], registry, expected_length=0).ok is True


# Bug 12: small-scalar bound extended by baby-step giant-step.
@pytest.mark.parametrize("k", [16385, 1_000_000, 2**24])
def test_small_scalar_keys_beyond_old_bound_rejected(k):
    public = ed25519._encodepoint(ed25519._scalarmult(ed25519._BASE_EXT, k))
    assert ed25519.is_valid_public_key(public) is False
    # Forgery with the known scalar must not verify.
    message = b"transfer 100 to attacker"
    r = 123456789
    big_r = ed25519._encodepoint(ed25519._scalarmult(ed25519._BASE_EXT, r))
    h = ed25519._hint(big_r + public + message)
    s = (r + h * k) % ed25519._L
    forged = big_r + s.to_bytes(32, "little")
    assert ed25519.checkvalid(forged, message, public) is False


@pytest.mark.parametrize("k", [16385, 2**24])
def test_negative_small_scalar_keys_rejected(k):
    public = ed25519._encodepoint(
        ed25519._scalarmult(ed25519._BASE_EXT, ed25519._L - k)
    )
    assert ed25519.is_valid_public_key(public) is False
