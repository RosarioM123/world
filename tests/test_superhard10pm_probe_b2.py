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
        registry.register(
            Sneaky("bob", roles={Role.ADMIN}, public_key_hex=PK1.hex())
        )
    assert registry.actor_ids() == ["alice"]


# Bug 27: zero-width and bidi-control actor ids.
@pytest.mark.parametrize(
    "bad_id",
    ["alice\u200b", "alice\u202e", "alice\u2066", "alice\x00", "alice\x7f", "\ufeffalice"],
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
            registry.register(
                Actor(name, roles={Role.ADMIN}, public_key_hex=PK1.hex())
            )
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
    append_event(world, actor_id="alice", secret_key=SK1, event_type="e",
                 payload={}, timestamp="t1")
    save_registry(world, _reg(_alice(PK2.hex(), (PK1.hex(),))), actor="admin")
    append_event(world, actor_id="alice", secret_key=SK2, event_type="e",
                 payload={}, timestamp="t2")
    # Rollback: retired key current again, current demoted to previous.
    with pytest.raises(PermissionDenied):
        save_registry(world, _reg(_alice(PK1.hex(), (PK2.hex(),))), actor="admin")
    # Previous-only demotion: no current key.
    with pytest.raises(PermissionDenied):
        save_registry(
            world, _reg(_alice(None, (PK1.hex(), PK2.hex()))), actor="admin"
        )
    # Reordering previous keys.
    save_registry(world, _reg(_alice(PK3.hex(), (PK1.hex(), PK2.hex()))),
                  actor="admin")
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
        save_registry(world, _reg(_alice(None, (PK1.hex(), PK2.hex()))),
                      actor="admin")
    # A genuine rotation extending the sequence still works.
    save_registry(world, _reg(_alice(PK3.hex(), (PK1.hex(), PK2.hex()))),
                  actor="admin")


def test_bootstrap_save_beside_legacy_log_rejects_reversed_epochs(tmp_path):
    world = World("bootstrap-reversed", dir=tmp_path)
    append_event(world, actor_id="alice", secret_key=SK1, event_type="e",
                 payload={}, timestamp="t1")
    append_event(world, actor_id="alice", secret_key=SK2, event_type="e",
                 payload={}, timestamp="t2")
    reversed_reg = ActorRegistry()
    reversed_reg.register(
        Actor("alice", roles={Role.ADMIN, Role.CONTRIBUTOR},
              public_key_hex=PK1.hex(), previous_public_key_hexes=(PK2.hex(),))
    )
    with pytest.raises(PermissionDenied):
        save_registry(world, reversed_reg, actor="mallory")
    previous_only = ActorRegistry()
    previous_only.register(
        Actor("alice", roles={Role.ADMIN, Role.CONTRIBUTOR},
              public_key_hex=None,
              previous_public_key_hexes=(PK1.hex(), PK2.hex()))
    )
    with pytest.raises(PermissionDenied):
        save_registry(world, previous_only, actor="mallory")
    good = ActorRegistry()
    good.register(
        Actor("alice", roles={Role.ADMIN, Role.CONTRIBUTOR},
              public_key_hex=PK2.hex(), previous_public_key_hexes=(PK1.hex(),))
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
    append_event(world, actor_id="alice", secret_key=SK1, event_type="e",
                 payload={}, timestamp="t1")
    doc, version = world.read()
    doc = dict(doc)
    doc["signed_events"] = bad_log
    world.update(doc, actor="tamper", expected_version=version,
                 _allow_reserved={"signed_events"})
    registry = ActorRegistry()
    registry.register(Actor("bob", roles={Role.ADMIN}, public_key_hex=PK2.hex()))
    with pytest.raises((PermissionDenied, TypeError, ValueError)):
        save_registry(world, registry, actor="bob")
    assert load_registry(world) is None
