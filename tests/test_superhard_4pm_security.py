"""Super hard mode 16:00 session, area A: security/core.

Three verified claims, each reproduced before its fix:

1. Reserved trust-root keys (the actor registry and the signed
   event log) were writable through the plain ``World.update``
   path, bypassing the gated ``save_registry`` / ``append_event``
   APIs: a plain writer could erase a revocation, grant itself
   ADMIN, or delete the signed log.
2. Signed events carried no world identity, so a log exported
   from one world verified (and could be planted) in another.
3. Opening a world database did not detect planted SQLite
   triggers or views, which can tamper with writes out of band.
"""

from __future__ import annotations

import pytest

from world import World, ed25519
from world.actors import Actor, ActorRegistry, Role, load_registry, save_registry
from world.signed_events import append_event, load_events

SECRET = bytes(range(32))
PUB = ed25519.publickey(SECRET).hex()
TS = "2026-12-12T00:00:00Z"


def _world(tmp_path, name="alpha"):
    return World(name, dir=tmp_path)


def _seeded(tmp_path, name="alpha"):
    """World with an admin, a revoked viewer, and one signed event."""
    w = _world(tmp_path, name)
    reg = ActorRegistry()
    reg.register(Actor("alice", roles={Role.ADMIN}, public_key_hex=PUB))
    reg.register(Actor("mallory", roles={Role.VIEWER}, revoked=True))
    save_registry(w, reg, actor="alice")
    append_event(
        w,
        actor_id="alice",
        secret_key=SECRET,
        event_type="note",
        payload={"x": 1},
        timestamp=TS,
    )
    return w


# --- 1. Reserved trust-root keys on the plain path -------------------


def test_plain_update_cannot_replace_registry_or_erase_revocation(tmp_path):
    w = _seeded(tmp_path)
    doc, version = w.read()
    evil = ActorRegistry()
    evil.register(Actor("mallory", roles={Role.ADMIN}, public_key_hex=PUB))
    doc["actors"] = evil.to_dict()
    with pytest.raises(ValueError, match="reserved"):
        w.update(doc, actor="mallory", expected_version=version)
    mallory = load_registry(w).get("mallory")
    assert mallory is not None and mallory.revoked
    assert w.version == version


def test_plain_update_cannot_delete_or_rewrite_signed_events(tmp_path):
    w = _seeded(tmp_path)
    doc, version = w.read()
    doc["signed_events"] = []
    with pytest.raises(ValueError, match="reserved"):
        w.update(doc, actor="mallory", expected_version=version)
    assert len(load_events(w)) == 1

    doc, version = w.read()
    del doc["signed_events"]
    with pytest.raises(ValueError, match="reserved"):
        w.update(doc, actor="mallory", expected_version=version)
    assert len(load_events(w)) == 1


def test_plain_update_cannot_introduce_reserved_keys(tmp_path):
    w = _world(tmp_path)
    with pytest.raises(ValueError, match="reserved"):
        w.update({"actors": {"actors": []}}, actor="mallory")
    with pytest.raises(ValueError, match="reserved"):
        w.update({"signed_events": []}, actor="mallory")
    assert w.version == 0


def test_plain_update_preserving_reserved_keys_still_works(tmp_path):
    # The read-modify-write pattern every other module uses: carry
    # the reserved sections through unchanged, change the rest.
    w = _seeded(tmp_path)
    doc, version = w.read()
    doc["task"] = "ship it"
    seq = w.update(doc, actor="alice", expected_version=version)
    assert seq == version + 1
    assert w.state()["task"] == "ship it"
    assert len(load_events(w)) == 1


def test_update_many_cannot_change_reserved_keys(tmp_path):
    w = _seeded(tmp_path)
    doc, _ = w.read()
    doc["task"] = "ok"
    evil = dict(doc)
    evil["signed_events"] = []
    with pytest.raises(ValueError, match="reserved"):
        w.update_many([doc, evil], actor="mallory")
    # Sequential semantics: the first, lawful item stays committed.
    assert w.state()["task"] == "ok"
    assert len(load_events(w)) == 1


def test_resume_cannot_roll_back_registry(tmp_path):
    # A checkpoint taken before revocation must not un-revoke via
    # the plain resume path.
    w = _world(tmp_path)
    reg = ActorRegistry()
    reg.register(Actor("alice", roles={Role.ADMIN}, public_key_hex=PUB))
    reg.register(Actor("mallory", roles={Role.VIEWER}))
    save_registry(w, reg, actor="alice")
    w.checkpoint("before-revoke")
    reg2 = ActorRegistry()
    reg2.register(Actor("alice", roles={Role.ADMIN}, public_key_hex=PUB))
    reg2.register(Actor("mallory", roles={Role.VIEWER}, revoked=True))
    save_registry(w, reg2, actor="alice")
    with pytest.raises(ValueError, match="reserved"):
        w.resume("before-revoke", actor="mallory")
    mallory = load_registry(w).get("mallory")
    assert mallory is not None and mallory.revoked


def test_gated_apis_still_work(tmp_path):
    w = _seeded(tmp_path)
    event = append_event(
        w,
        actor_id="alice",
        secret_key=SECRET,
        event_type="note",
        payload={"x": 2},
        timestamp=TS,
    )
    assert event.payload == {"x": 2}
    assert len(load_events(w)) == 2
