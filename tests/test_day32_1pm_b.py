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
