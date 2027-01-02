"""Adversarial cases for the actor registry: malformed records must
fail loudly, never silently grant or drop permissions."""

import pytest

from world.actors import Actor, ActorRegistry, Permission, Role


def test_string_roles_are_rejected_not_coerced():
    with pytest.raises(TypeError):
        Actor("alice", roles={"admin"})  # type: ignore[arg-type]


def test_bad_public_key_hex_is_rejected():
    with pytest.raises(ValueError):
        Actor("alice", public_key_hex="not-hex")
    with pytest.raises(ValueError):
        Actor("alice", public_key_hex="ab" * 16)  # 16 bytes, not 32


def test_from_dict_missing_actor_id_is_value_error():
    with pytest.raises(ValueError):
        Actor.from_dict({"roles": ["admin"]})


def test_from_dict_unknown_role_is_rejected():
    with pytest.raises(ValueError):
        Actor.from_dict({"actor_id": "alice", "roles": ["superuser"]})


def test_registry_from_dict_rejects_duplicate_ids():
    data = {
        "actors": [
            {"actor_id": "alice", "roles": ["viewer"], "public_key_hex": None, "revoked": False, "previous_public_key_hexes": []},
            {"actor_id": "alice", "roles": ["admin"], "public_key_hex": None, "revoked": False, "previous_public_key_hexes": []},
        ]
    }
    with pytest.raises(ValueError, match="already registered"):
        ActorRegistry.from_dict(data)


def test_registry_from_dict_rejects_wrong_shape():
    with pytest.raises(TypeError):
        ActorRegistry.from_dict({"actors": "alice"})
    with pytest.raises(TypeError):
        ActorRegistry.from_dict([])  # type: ignore[arg-type]


def test_revoke_unknown_actor_raises():
    with pytest.raises(ValueError, match="unknown actor"):
        ActorRegistry().revoke("mallory")


def test_whitespace_only_actor_id_is_rejected():
    with pytest.raises(ValueError):
        Actor("   ", roles={Role.ADMIN})


def test_revoked_flag_in_record_strips_permissions():
    actor = Actor.from_dict({"actor_id": "root", "roles": ["admin"], "public_key_hex": None, "revoked": True, "previous_public_key_hexes": []})
    assert actor.permissions == frozenset()


def test_permissions_are_immutable_snapshot():
    actor = Actor("alice", roles={Role.CONTRIBUTOR})
    perms = actor.permissions
    assert Permission.APPROVE not in perms
    with pytest.raises(AttributeError):
        perms.add(Permission.APPROVE)  # type: ignore[attr-defined]
