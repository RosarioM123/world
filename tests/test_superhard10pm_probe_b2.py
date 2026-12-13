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
