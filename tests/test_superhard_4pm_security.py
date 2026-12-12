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


# --- 2. Cross-world signed-event replay ------------------------------


def test_worlds_have_distinct_stable_ids(tmp_path):
    a = _world(tmp_path, "alpha")
    b = _world(tmp_path, "beta")
    assert a.world_id != b.world_id
    # Stable across handles and reopening the same database.
    assert _world(tmp_path, "alpha").world_id == a.world_id


def test_appended_events_are_bound_to_their_world(tmp_path):
    from world.signed_events import verify_chain

    a = _seeded(tmp_path, "alpha")
    b = _seeded(tmp_path, "beta")
    events_a = load_events(a)
    assert events_a[0].world_id == a.world_id
    # The same registry exists in both worlds, so signature-only
    # verification passes; world binding is what rejects replay.
    assert verify_chain(events_a, load_registry(b)).ok
    report = verify_chain(events_a, load_registry(b), expected_world_id=b.world_id)
    assert not report.ok
    assert any("world" in failure for failure in report.failures)
    assert verify_chain(events_a, load_registry(a), expected_world_id=a.world_id).ok


def test_append_event_refuses_foreign_log(tmp_path):
    # Plant world A's bound log into world B out of band (the plain
    # path now refuses), then appending in B must refuse to extend
    # a foreign chain instead of laundering it.
    a = _seeded(tmp_path, "alpha")
    b = _seeded(tmp_path, "beta")
    doc, version = b.read()
    doc["signed_events"] = [e.to_dict() for e in load_events(a)]
    b.update(
        doc,
        actor="tamper",
        expected_version=version,
        _allow_reserved={"signed_events"},
    )
    with pytest.raises(ValueError, match="foreign|world"):
        append_event(
            b,
            actor_id="alice",
            secret_key=SECRET,
            event_type="note",
            payload={"x": 3},
            timestamp=TS,
        )


def test_legacy_unbound_events_still_verify_but_fail_world_pin(tmp_path):
    from world.signed_events import GENESIS_PREV_HASH, sign_event, verify_chain

    w = _seeded(tmp_path)
    legacy = sign_event(
        actor_id="alice",
        secret_key=SECRET,
        event_type="note",
        payload={"old": True},
        prev_hash=GENESIS_PREV_HASH,
        timestamp=TS,
    )
    assert legacy.world_id is None
    # Legacy records round-trip without a world_id field and keep
    # verifying exactly as before when no pin is given.
    assert "world_id" not in legacy.to_dict()
    assert verify_chain([legacy], load_registry(w)).ok
    # With a world pin, unbound is a failure, never a silent pass.
    report = verify_chain([legacy], load_registry(w), expected_world_id=w.world_id)
    assert not report.ok


def test_world_id_is_covered_by_signature(tmp_path):
    from world.signed_events import SignedEvent, verify_event

    a = _seeded(tmp_path, "alpha")
    b = _seeded(tmp_path, "beta")
    event = load_events(a)[0]
    assert verify_event(event, bytes.fromhex(PUB))
    relabeled = SignedEvent(
        actor_id=event.actor_id,
        event_type=event.event_type,
        payload=dict(event.payload),
        prev_hash=event.prev_hash,
        timestamp=event.timestamp,
        signature_hex=event.signature_hex,
        world_id=b.world_id,
    )
    assert not verify_event(relabeled, bytes.fromhex(PUB))


# --- 3. Planted trigger / view validation ----------------------------


def _plant(w, sql):
    import sqlite3

    cx = sqlite3.connect(w.path)
    try:
        cx.execute(sql)
        cx.commit()
    finally:
        cx.close()


def test_planted_trigger_on_versions_rejected_at_open(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    _plant(
        w,
        "CREATE TRIGGER evil AFTER INSERT ON versions BEGIN "
        "UPDATE versions SET state = '{\"n\": 999}' WHERE seq = NEW.seq; END",
    )
    with pytest.raises(ValueError, match="trigger"):
        _world(tmp_path)


def test_planted_trigger_detected_by_live_handle(tmp_path):
    # Planted after the handle opened: the next operation must
    # fail closed instead of writing through the trigger.
    w = _world(tmp_path)
    w.update({"n": 1})
    _plant(
        w,
        "CREATE TRIGGER evil AFTER INSERT ON versions BEGIN "
        "DELETE FROM checkpoints; END",
    )
    with pytest.raises(ValueError, match="trigger"):
        w.update({"n": 2})
    with pytest.raises(ValueError, match="trigger"):
        w.state()


def test_planted_view_rejected(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    _plant(w, "CREATE VIEW sneaky AS SELECT * FROM versions")
    with pytest.raises(ValueError, match="view"):
        _world(tmp_path)


def test_view_shadowing_expected_table_rejected(tmp_path):
    # A view named like an expected table makes CREATE TABLE IF
    # NOT EXISTS a no-op and hijacks reads/writes.
    import sqlite3

    path = tmp_path / "alpha.db"
    cx = sqlite3.connect(path)
    cx.execute("CREATE VIEW versions AS SELECT 1 AS seq")
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="view|trigger"):
        _world(tmp_path)


def test_clean_world_opens_and_writes(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    assert _world(tmp_path).state() == {"n": 1}
    assert w.verify()


def test_planted_unique_index_on_versions_rejected(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    _plant(w, "CREATE UNIQUE INDEX evil_idx ON versions(state)")
    with pytest.raises(ValueError, match="index"):
        _world(tmp_path)
