"""Prompt 8 primitive type and range validation tests.

The public ``World`` methods are typed, but Python callers can still
pass values from decoded JSON or dynamic code with the wrong runtime
type. Those values must fail as clean ``TypeError``/``KeyError``
results, not be silently coerced by SQLite or leak a database
``OverflowError``.
"""

import pytest

from world import World

SQLITE_INT_MAX = 9_223_372_036_854_775_807


@pytest.fixture()
def world(tmp_path):
    w = World("types", dir=str(tmp_path))
    w.update({"field": 1}, actor="setup")
    return w


@pytest.mark.parametrize("bad_version", [True, 1.0, "1"])
def test_state_version_rejects_non_integer_types(world, bad_version):
    with pytest.raises(TypeError, match="version must be an integer"):
        world.state(version=bad_version)


def test_state_version_beyond_sqlite_range_is_unknown(world):
    with pytest.raises(KeyError, match="unknown version"):
        world.state(version=SQLITE_INT_MAX + 1)


@pytest.mark.parametrize("bad_seq", [True, 1.0, "1"])
def test_proposal_rejects_non_integer_types(world, bad_seq):
    with pytest.raises(TypeError, match="seq must be an integer"):
        world.proposal(bad_seq)


def test_proposal_beyond_sqlite_range_is_unknown(world):
    with pytest.raises(KeyError, match="unknown version"):
        world.proposal(SQLITE_INT_MAX + 1)


@pytest.mark.parametrize("bad_limit", [True, 1.5, "2"])
def test_history_limit_rejects_non_integer_types(world, bad_limit):
    with pytest.raises(TypeError, match="limit must be an integer"):
        world.history(limit=bad_limit)


def test_history_limit_beyond_sqlite_range_returns_all_rows(world):
    world.update({"field": 2}, actor="setup")
    assert len(world.history(limit=SQLITE_INT_MAX + 1)) == 2


@pytest.mark.parametrize("bad_actor", [3, True, b"agent"])
def test_update_actor_rejects_non_string_types(world, bad_actor):
    with pytest.raises(TypeError, match="actor must be a string or None"):
        world.update({"field": 2}, actor=bad_actor)
    assert world.version == 1


@pytest.mark.parametrize("bad_note", [3, None, b"note"])
def test_update_note_rejects_non_string_types(world, bad_note):
    with pytest.raises(TypeError, match="note must be a string"):
        world.update({"field": 2}, note=bad_note)
    assert world.version == 1


@pytest.mark.parametrize("bad_expected", [True, 1.0, "1"])
def test_update_expected_version_rejects_non_integer_types(world, bad_expected):
    with pytest.raises(TypeError, match="expected_version must be an integer"):
        world.update({"field": 2}, expected_version=bad_expected)
    assert world.version == 1


@pytest.mark.parametrize("bad_key", [3, True, b"retry-1"])
def test_update_idempotency_key_rejects_non_string_types(world, bad_key):
    with pytest.raises(TypeError, match="idempotency_key must be a string or None"):
        world.update({"field": 2}, idempotency_key=bad_key)
    assert world.version == 1


def test_update_many_rejects_bad_actor_before_appending(world):
    with pytest.raises(TypeError, match="actor must be a string or None"):
        world.update_many([{"field": 2}], actor=3)
    assert world.version == 1


def test_update_many_rejects_bad_expected_version_before_appending(world):
    with pytest.raises(TypeError, match="expected_version must be an integer"):
        world.update_many([{"field": 2}], expected_version="1")
    assert world.version == 1


@pytest.mark.parametrize("bad_key", [3, True, b"retry-1"])
def test_update_many_rejects_non_string_idempotency_keys(world, bad_key):
    with pytest.raises(TypeError, match="idempotency_key must be a string or None"):
        world.update_many([{"field": 2}], idempotency_keys=[bad_key])
    assert world.version == 1


def test_update_many_rejects_a_bare_string_as_idempotency_keys(world):
    with pytest.raises(TypeError, match="idempotency_keys must not be a string"):
        world.update_many([{"field": 2}, {"field": 3}], idempotency_keys="ab")
    assert world.version == 1


@pytest.mark.parametrize("bad_checkpoint", [3, True, b"cp"])
def test_state_checkpoint_rejects_non_string_types(world, bad_checkpoint):
    with pytest.raises(TypeError, match="checkpoint must be a string"):
        world.state(checkpoint=bad_checkpoint)


@pytest.mark.parametrize("bad_path", [3, None, b"field"])
def test_blame_path_rejects_non_string_types(world, bad_path):
    with pytest.raises(TypeError, match="path must be a string"):
        world.blame(bad_path)


@pytest.mark.parametrize("bad_version", [True, 1.0, "1"])
def test_blame_version_rejects_non_integer_types(world, bad_version):
    with pytest.raises(TypeError, match="version must be an integer"):
        world.blame("field", version=bad_version)


def test_blame_version_beyond_sqlite_range_is_not_committed(world):
    with pytest.raises(KeyError, match="no committed version"):
        world.blame("field", version=SQLITE_INT_MAX + 1)


@pytest.mark.parametrize("bad_seq", [True, 1.0, "1"])
def test_inclusion_proof_rejects_non_integer_types(world, bad_seq):
    with pytest.raises(TypeError, match="seq must be an integer"):
        world.inclusion_proof(bad_seq)


def test_inclusion_proof_beyond_sqlite_range_is_unknown(world):
    with pytest.raises(KeyError, match="no row with seq"):
        world.inclusion_proof(SQLITE_INT_MAX + 1)


@pytest.mark.parametrize("bad_key", [3, None, ["a"], [1, 2]])
def test_sign_tip_rejects_non_key_types(world, bad_key):
    with pytest.raises(TypeError, match="key must be bytes or str"):
        world.sign_tip(bad_key)


@pytest.mark.parametrize("bad_kid", [3, True, b"key-1"])
def test_sign_tip_rejects_non_string_kid(world, bad_kid):
    with pytest.raises(TypeError, match="kid must be a string or None"):
        world.sign_tip(b"secret-0123456789ab", kid=bad_kid)


def test_verify_tip_rejects_non_key_type(world):
    signed = world.sign_tip(b"secret-0123456789ab")
    with pytest.raises(TypeError, match="key must be bytes or str"):
        world.verify_tip(3, signed)


def test_verify_tip_rejects_non_string_expected_kid(world):
    signed = world.sign_tip(b"secret-0123456789ab")
    with pytest.raises(TypeError, match="expected_kid must be a string or None"):
        world.verify_tip(b"secret-0123456789ab", signed, expected_kid=3)


@pytest.mark.parametrize("bad_key", [32, "a" * 32, [1] * 32, None])
def test_sign_tip_ed25519_rejects_non_bytes_private_key(world, bad_key):
    with pytest.raises(TypeError, match="private_key must be bytes"):
        world.sign_tip_ed25519(bad_key)


def test_sign_tip_ed25519_rejects_non_string_kid(world):
    from world.ed25519 import create_keypair

    secret, _public = create_keypair(b"a" * 32)
    with pytest.raises(TypeError, match="kid must be a string or None"):
        world.sign_tip_ed25519(secret, kid=3)


def test_verify_tip_ed25519_rejects_non_bytes_public_key(world):
    from world.ed25519 import create_keypair

    secret, _public = create_keypair(b"a" * 32)
    signed = world.sign_tip_ed25519(secret)
    with pytest.raises(TypeError, match="public_key must be bytes"):
        world.verify_tip_ed25519(32, signed)


@pytest.mark.parametrize("bad_key", [32, "a" * 32, None])
def test_rotate_ed25519_rejects_non_bytes_keys(world, bad_key):
    from world.ed25519 import create_keypair

    secret, _public = create_keypair(b"a" * 32)
    with pytest.raises(TypeError, match="private_key must be bytes"):
        world.rotate_ed25519(bad_key, secret)
    with pytest.raises(TypeError, match="private_key must be bytes"):
        world.rotate_ed25519(secret, bad_key)


@pytest.mark.parametrize("bad_key", [32, "m" * 32, [1] * 32, None])
def test_encrypt_fields_rejects_non_bytes_master_key(world, bad_key):
    with pytest.raises(TypeError, match="master_key must be bytes"):
        world.encrypt_fields(bad_key, {"secret": "abc"}, ["secret"])


def test_encrypt_fields_rejects_a_bare_string_as_fields(world):
    with pytest.raises(TypeError, match="fields must not be a string"):
        world.encrypt_fields(b"m" * 16, {"secret": "abc"}, "secret")


@pytest.mark.parametrize("bad_field", [3, None, b"secret"])
def test_encrypt_fields_rejects_non_string_field_paths(world, bad_field):
    with pytest.raises(TypeError, match="field must be a string"):
        world.encrypt_fields(b"m" * 16, {"secret": "abc"}, [bad_field])


def test_encrypt_fields_rejects_non_dict_state(world):
    with pytest.raises(TypeError, match="state must be a dict"):
        world.encrypt_fields(b"m" * 16, ["secret"], ["secret"])


def _encrypted_world(tmp_path):
    w = World("encrypted", dir=str(tmp_path))
    master = b"m" * 32
    w.update_encrypted(master, {"secret": "abc"}, ["secret"])
    return w, master


@pytest.mark.parametrize("bad_key", [32, "m" * 32, [1] * 32, None])
def test_decrypt_fields_rejects_non_bytes_master_key(tmp_path, bad_key):
    w, _master = _encrypted_world(tmp_path)
    with pytest.raises(TypeError, match="master_key must be bytes"):
        w.decrypt_fields(bad_key, w.state())


def test_decrypt_fields_rejects_non_dict_state(tmp_path):
    w, master = _encrypted_world(tmp_path)
    with pytest.raises(TypeError, match="state must be a dict"):
        w.decrypt_fields(master, ["secret"])


@pytest.mark.parametrize("bad_key", [32, "m" * 32, None])
def test_redact_rejects_non_bytes_master_key(tmp_path, bad_key):
    w, _master = _encrypted_world(tmp_path)
    with pytest.raises(TypeError, match="master_key must be bytes"):
        w.redact(1, "secret", bad_key)


@pytest.mark.parametrize("bad_key", [32, "m" * 32, None])
def test_redact_field_rejects_non_bytes_master_key(tmp_path, bad_key):
    w, _master = _encrypted_world(tmp_path)
    with pytest.raises(TypeError, match="master_key must be bytes"):
        w.redact_field("secret", bad_key)


@pytest.mark.parametrize("bad_field", [3, None, b"secret"])
def test_redaction_paths_reject_non_string_fields(tmp_path, bad_field):
    w, master = _encrypted_world(tmp_path)
    with pytest.raises(TypeError, match="field must be a string"):
        w.redact(1, bad_field, master)
    with pytest.raises(TypeError, match="field must be a string"):
        w.redact_field(bad_field, master)
    with pytest.raises(TypeError, match="field must be a string"):
        w.redaction_status(1, bad_field)


def test_world_constructor_rejects_non_string_name(tmp_path):
    for bad in (3, None, b"world"):
        with pytest.raises(TypeError, match="name must be a string"):
            World(bad, dir=str(tmp_path))


def test_world_constructor_rejects_non_callable_invariants(tmp_path):
    from world.invariants import no_negative

    with pytest.raises(TypeError, match="invariant must be callable"):
        World("ok", dir=str(tmp_path), invariants=[no_negative("x"), 3])
    assert not (tmp_path / "ok.db").exists()


def test_world_constructor_rejects_bare_invariant_and_string(tmp_path):
    from world.invariants import no_negative

    with pytest.raises(TypeError, match="invariants must be a list or tuple"):
        World("ok", dir=str(tmp_path), invariants=no_negative("x"))
    with pytest.raises(TypeError, match="invariants must be a list or tuple"):
        World("ok", dir=str(tmp_path), invariants="no_negative")
