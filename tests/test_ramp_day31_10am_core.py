"""Day 31 10:00 ramp, fixer A: regression tests for probe A findings."""

from __future__ import annotations

import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from world import fieldcrypto
from world.adapters import LangGraphCheckpointer
from world.cli import main as cli_main
from world.core import (
    ConflictError,
    InvariantViolation,
    World,
    _row_hash,
    _row_hash_legacy,
)
from world.ed25519 import create_keypair
from world.invariants import all_of, monotonic, respect_locks, type_stable
from world.server import create_app

MASTER = b"m" * 32
OTHER_MASTER = b"o" * 32


def _world(tmp_path, name="w", **kw):
    return World(name, dir=str(tmp_path), **kw)


def _tamper(tmp_path, sql, params=(), name="w"):
    cx = sqlite3.connect(tmp_path / f"{name}.db")
    cx.execute(sql, params)
    cx.commit()
    cx.close()


def _rewrite_row_hash(tmp_path, seq, *, legacy, actor=None, note=None):
    cx = sqlite3.connect(tmp_path / "w.db")
    cx.row_factory = sqlite3.Row
    row = dict(cx.execute("SELECT * FROM versions WHERE seq=?", (seq,)).fetchone())
    if actor is not None:
        row["actor"] = actor
    if note is not None:
        row["note"] = note
    fn = _row_hash_legacy if legacy else _row_hash
    digest = fn(
        prev_hash=row["prev_hash"],
        seq=row["seq"],
        timestamp=row["timestamp"],
        actor=row["actor"],
        note=row["note"],
        status=row["status"],
        state_text=row["state"],
    )
    cx.execute(
        "UPDATE versions SET actor=?, note=?, hash=? WHERE seq=?",
        (row["actor"], row["note"], digest, seq),
    )
    cx.commit()
    cx.close()
    return digest


# 1. Legacy hash downgrade -------------------------------------------------


def test_all_legacy_chain_still_verifies(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1}, actor="a", note="x")
    w.update({"n": 2}, actor="b", note="y")
    # Rewrite both rows as a pre-v2 chain would have written them.
    first = _rewrite_row_hash(tmp_path, 1, legacy=True)
    _tamper(tmp_path, "UPDATE versions SET prev_hash=? WHERE seq=2", (first,))
    _rewrite_row_hash(tmp_path, 2, legacy=True)
    assert w.verify() is True


def test_legacy_hash_after_v2_row_is_downgrade_and_fails(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    w.update({"n": 2}, actor="alice", note="hello")
    # Attacker shifts the actor/note boundary and rehashes row 2 with
    # the ambiguous v1 scheme. Row 1 is v2-only, so v1 must not verify.
    _rewrite_row_hash(tmp_path, 2, legacy=True, actor="alice\nhello", note="")
    assert w.verify() is False
    assert w.verify_report()["seq"] == 2


def test_v2_row_after_legacy_prefix_still_verifies(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1}, actor="a", note="x")
    w.update({"n": 2}, actor="b", note="y")
    first = _rewrite_row_hash(tmp_path, 1, legacy=True)
    _tamper(tmp_path, "UPDATE versions SET prev_hash=? WHERE seq=2", (first,))
    _rewrite_row_hash(tmp_path, 2, legacy=False)
    assert w.verify() is True


# 2 and 13. Redaction: second envelope, partial shred ----------------------


def _two_envelopes_same_field(tmp_path):
    w = _world(tmp_path)
    state, records = w.encrypt_fields(MASTER, {"a": {"b": "nested-secret"}}, ["a.b"])
    flat, flat_records = w.encrypt_fields(MASTER, {"a": {"b": "flat-secret"}}, ["a.b"])
    state["a.b"] = flat["a"]["b"]
    w.store_field_keys(records + flat_records)
    seq = w.update(state)
    return w, seq, records + flat_records


def test_redact_shreds_second_envelope_at_same_field(tmp_path):
    w, seq, _records = _two_envelopes_same_field(tmp_path)
    w.redact(seq, "a.b", MASTER)
    assert w.redaction_status(seq, "a.b") == "redacted"
    assert w.field_keys() == []
    with pytest.raises(Exception, match="no decryption key"):
        w.decrypt_fields(MASTER, w.state())


def test_redact_field_partial_shred_refused(tmp_path):
    w = _world(tmp_path)
    seq1 = w.update_encrypted(MASTER, {"s": "one"}, ["s"])
    seq2 = w.update_encrypted(OTHER_MASTER, {"s": "two"}, ["s"])
    assert seq2 > seq1
    # Second key is wrapped under a different master: authorizing the
    # sweep with MASTER must fail before deleting the first key.
    with pytest.raises(fieldcrypto.DecryptionError):
        w.redact_field("s", MASTER)
    assert len(w.field_keys()) == 2
    assert w.redaction_status(seq1, "s") == "active"


# 3, 4, 5, 17. Invariants ---------------------------------------------------


@pytest.mark.parametrize("bridge", ["text", None, {}, [], 1.5])
def test_monotonic_non_bool_bridge_rejected(bridge):
    # 1.5 is numeric and above 10? No: it is below, so it also rejects.
    with pytest.raises(InvariantViolation):
        monotonic("a")({"a": 10}, {"a": bridge})
    with pytest.raises(InvariantViolation):
        monotonic("a")({"a": bridge}, {"a": 0})


def test_monotonic_string_bridge_sequence_rejected():
    inv = monotonic("a")
    with pytest.raises(InvariantViolation):
        inv({"a": 10}, {"a": "x"})


def test_no_path_monotonic_container_blindness():
    with pytest.raises(InvariantViolation):
        monotonic()({"a": 10}, {"a": {"b": 0}})
    with pytest.raises(InvariantViolation):
        monotonic()({"a": {"b": 10}}, {"a": 0})
    with pytest.raises(InvariantViolation):
        monotonic()({"a": [10]}, {"a": 0})
    with pytest.raises(InvariantViolation):
        monotonic()({"a": 10}, {"a": [0]})


def test_no_path_type_stable_container_blindness():
    with pytest.raises(InvariantViolation):
        type_stable()({"a": {"b": 1}}, {"a": [1]})
    with pytest.raises(InvariantViolation):
        type_stable()({"a": 1}, {"a": {"b": 1}})
    with pytest.raises(InvariantViolation):
        type_stable()({"a": {"b": 1}}, {"a": 1})
    with pytest.raises(InvariantViolation):
        type_stable()({"a": [1]}, {"a": {"0": 1}})


@pytest.mark.parametrize(
    "locks", ["budget", 7, {"budget": True}, [7], [None], [""], [["budget"]]]
)
def test_respect_locks_malformed_lock_list_rejected(locks):
    with pytest.raises(InvariantViolation):
        respect_locks()({"_locks": locks, "budget": 100}, {"budget": 1})


def test_all_of_copy_isolation():
    seen = []

    def mutator(old, new):
        old["a"] = 999
        new["a"] = 999
        new["injected"] = True

    def observer(old, new):
        seen.append((dict(old), dict(new)))

    old, new = {"a": 1}, {"a": 2}
    all_of(mutator, observer)(old, new)
    assert seen == [({"a": 1}, {"a": 2})]
    assert old == {"a": 1} and new == {"a": 2}


def test_all_of_non_string_reason():
    def bad(old, new):
        raise InvariantViolation(123)  # type: ignore[arg-type]

    def bad2(old, new):
        raise InvariantViolation(None)  # type: ignore[arg-type]

    with pytest.raises(InvariantViolation) as exc:
        all_of(bad, bad2)({}, {})
    assert "123" in exc.value.reason


# 6 and 7. CLI import partial, export targets -------------------------------


def _export_line(**over):
    row = {
        "seq": 1,
        "timestamp": "2026-01-01T00:00:00+00:00",
        "actor": "a",
        "note": "",
        "state": {"n": 1},
        "status": "COMMITTED",
    }
    row.update(over)
    return json.dumps(row)


def test_cli_import_malformed_later_row_imports_nothing(tmp_path, capsys):
    src = tmp_path / "in.jsonl"
    # Second row carries a lone surrogate actor, which only fails at
    # update time today, after row 1 has already landed.
    bad = _export_line(seq=2, actor="\ud800", state={"n": 2})
    src.write_text(_export_line() + "\n" + bad + "\n")
    rc = cli_main(["--dir", str(tmp_path), "import", "w", "--file", str(src)])
    assert rc != 0
    assert _world(tmp_path).history() == []


def test_cli_import_nan_state_imports_nothing(tmp_path):
    src = tmp_path / "in.jsonl"
    src.write_text(
        _export_line()
        + "\n"
        + '{"seq": 2, "actor": "a", "note": "", "state": {"n": NaN},'
        + ' "status": "COMMITTED"}\n'
    )
    rc = cli_main(["--dir", str(tmp_path), "import", "w", "--file", str(src)])
    assert rc != 0
    assert _world(tmp_path).history() == []


def test_cli_export_refuses_uppercase_db_in_storage(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    target = tmp_path / "other.DB"
    target.write_bytes(b"precious")
    rc = cli_main(["--dir", str(tmp_path), "export", "w", "--file", str(target)])
    assert rc != 0
    assert target.read_bytes() == b"precious"


def test_cli_export_refuses_hardlink_to_foreign_world_db(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    foreign_dir = tmp_path / "elsewhere"
    foreign_dir.mkdir()
    foreign = World("foreign", dir=str(foreign_dir))
    foreign.update({"secret": True})
    link = tmp_path / "innocent.json"
    os.link(foreign.path, link)
    before = foreign.path.read_bytes()
    rc = cli_main(["--dir", str(tmp_path), "export", "w", "--file", str(link)])
    assert rc != 0
    assert foreign.path.read_bytes() == before


def test_cli_export_refuses_world_db_under_innocent_name(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    foreign_dir = tmp_path / "elsewhere"
    foreign_dir.mkdir()
    foreign = World("foreign", dir=str(foreign_dir))
    foreign.update({"secret": True})
    rc = cli_main(["--dir", str(tmp_path), "export", "w", "--file", str(foreign.path)])
    assert rc != 0
    assert foreign.state() == {"secret": True}


# 8. Idempotency key reuse ---------------------------------------------------


def test_idempotency_key_reuse_different_payload_conflicts(tmp_path):
    w = _world(tmp_path)
    seq = w.update({"n": 1}, idempotency_key="k")
    assert w.update({"n": 1}, idempotency_key="k") == seq
    with pytest.raises(ConflictError):
        w.update({"n": 2}, idempotency_key="k")
    assert w.state() == {"n": 1}
    assert len(w.history()) == 1


def test_idempotency_key_reuse_different_payload_in_batch(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1}, idempotency_key="k")
    with pytest.raises(ConflictError):
        w.update_many([{"n": 2}], idempotency_keys=["k"])
    assert w.state() == {"n": 1}


# 9 and 10. Server BLOBs and duplicate JSON keys -----------------------------


def _client(tmp_path):
    app = create_app(
        "w",
        dir=str(tmp_path),
        allow_unauthenticated_writes=True,
        write_limit_per_min=0,
        read_limit_per_min=0,
    )
    return TestClient(app, raise_server_exceptions=False)


def test_server_blob_columns_are_not_500(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1}, actor="alice", note="hi")
    w.checkpoint("cp")
    _tamper(
        tmp_path,
        "UPDATE versions SET actor=?, note=?, timestamp=? WHERE seq=1",
        (b"\xff\xfe", b"\xff", b"\xff"),
    )
    client = _client(tmp_path)
    for path in ("/v1/history", "/v1/proposals/1"):
        resp = client.get(path)
        assert resp.status_code != 500, (path, resp.text)


def test_server_blob_state_and_checkpoint_are_not_500(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    w.checkpoint("cp")
    _tamper(tmp_path, "UPDATE versions SET state=? WHERE seq=1", (b"\xff\xfe",))
    _tamper(tmp_path, "UPDATE checkpoints SET name=?", (b"\xff",))
    client = _client(tmp_path)
    for path in ("/v1/state", "/v1/checkpoints", "/v1/proposals/1"):
        resp = client.get(path)
        assert resp.status_code != 500, (path, resp.text)


def test_server_duplicate_json_keys_rejected(tmp_path):
    _world(tmp_path)
    client = _client(tmp_path)
    resp = client.post(
        "/v1/update",
        content=b'{"state": {"n": 1, "n": 2}}',
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 400
    assert _world(tmp_path).history() == []


def test_cli_duplicate_json_keys_rejected(tmp_path):
    src = tmp_path / "state.json"
    src.write_text('{"n": 1, "n": 2}')
    rc = cli_main(["--dir", str(tmp_path), "update", "w", "--file", str(src)])
    assert rc != 0
    assert _world(tmp_path).history() == []


# 11. LangGraph parent cycle -------------------------------------------------


def test_langgraph_parent_cycle_rejected(tmp_path):
    cp = LangGraphCheckpointer(_world(tmp_path))
    cfg = {"configurable": {"thread_id": "t"}}
    cp.put(cfg, {"id": "a"})
    cp.put(
        {"configurable": {"thread_id": "t", "checkpoint_id": "a"}},
        {"id": "b"},
    )
    with pytest.raises(ValueError):
        cp.put(
            {"configurable": {"thread_id": "t", "checkpoint_id": "b"}},
            {"id": "a"},
        )
    got = cp.get_tuple({"configurable": {"thread_id": "t", "checkpoint_id": "a"}})
    assert got["parent_config"] is None


# 12, 15, 16. Tips, rotation, inclusion --------------------------------------


def test_tip_surrogate_fields_return_false_not_crash(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    tip = w.sign_tip(b"key-0123456789abcdef")
    for field in ("name", "hash", "sig", "kid"):
        bad = dict(tip, **{field: "\ud800"})
        assert w.verify_tip(b"key-0123456789abcdef", bad) is False
    _priv, pub = create_keypair()
    etip = w.sign_tip_ed25519(_priv)
    for field in ("name", "hash", "sig", "kid"):
        bad = dict(etip, **{field: "\ud800"})
        assert w.verify_tip_ed25519(pub, bad) is False


def test_sign_tip_rejects_empty_and_surrogate_kid(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    with pytest.raises((ValueError, TypeError)):
        w.sign_tip(b"key-0123456789abcdef", kid="")
    with pytest.raises((ValueError, TypeError)):
        w.sign_tip(b"key-0123456789abcdef", kid="\ud800")
    priv, _pub = create_keypair()
    with pytest.raises((ValueError, TypeError)):
        w.sign_tip_ed25519(priv, kid="")


def test_rotation_kid_boundary_not_ambiguous(tmp_path):
    old_priv, old_pub = create_keypair()
    new_priv, _new_pub = create_keypair()
    w = _world(tmp_path)
    w.update({"n": 1})
    cert = w.rotate_ed25519(old_priv, new_priv, old_kid="a:b", new_kid="c")
    assert w.verify_rotation_ed25519(old_pub, cert) is True
    relabeled = dict(cert, old_kid="a", new_kid="b:c")
    assert w.verify_rotation_ed25519(old_pub, relabeled) is False


def test_rotation_malformed_cert_returns_false_not_crash(tmp_path):
    old_priv, old_pub = create_keypair()
    new_priv, _new_pub = create_keypair()
    w = _world(tmp_path)
    w.update({"n": 1})
    cert = w.rotate_ed25519(old_priv, new_priv)
    for field in ("name", "hash", "old_kid", "new_kid", "new_pub", "sig"):
        bad = dict(cert, **{field: "\ud800"})
        assert w.verify_rotation_ed25519(old_pub, bad) is False
    with pytest.raises((ValueError, TypeError)):
        w.rotate_ed25519(old_priv, new_priv, old_kid="")
    with pytest.raises((ValueError, TypeError)):
        w.rotate_ed25519(old_priv, new_priv, new_kid="\ud800")


def test_rotation_to_small_order_key_rejected(tmp_path):
    old_priv, old_pub = create_keypair()
    new_priv, _new_pub = create_keypair()
    w = _world(tmp_path)
    w.update({"n": 1})
    cert = w.rotate_ed25519(old_priv, new_priv)
    # Identity point as the successor key, re-signed by the old key
    # through a hand-built cert: verification must refuse it even
    # though the old key signed it, because anyone can forge tips
    # under a small-order key.
    from world import ed25519

    identity = b"\x01" + b"\x00" * 31
    forged = dict(cert, new_pub=identity.hex())
    # Re-sign whatever message the implementation uses by asking it
    # to rotate to a real key then swapping is not enough; instead
    # sign both plausible messages and require both to fail.
    for msg in (
        f"rotate:{forged['name']}:{forged['seq']}:{forged['hash']}:"
        f"{forged['old_kid']}:{forged['new_kid']}:{identity.hex()}".encode(),
    ):
        sig = ed25519.signature(msg, old_priv, old_pub)
        assert w.verify_rotation_ed25519(old_pub, dict(forged, sig=sig.hex())) is False


def test_verify_inclusion_seq_below_one_rejected(tmp_path):
    w = _world(tmp_path)
    w.update({"n": 1})
    proof = w.inclusion_proof(1)
    for bad_seq in (0, -1):
        # Recompute a self-consistent leaf for the bad seq so only
        # the seq range check can reject it.
        from world.core import _leaf_bytes

        leaf = _leaf_bytes(proof["hash"], bad_seq).hex()
        bad = dict(proof, seq=bad_seq, leaf=leaf, root=leaf, siblings=[])
        assert World.verify_inclusion(bad) is False


# 14. Escrow validation --------------------------------------------------------


def _escrow_record(**over):
    rec = {
        "key_id": "k1",
        "seq": 1,
        "field": "s",
        "wrapped_key": json.dumps(fieldcrypto.encrypt(MASTER, b"d" * 32, b"wrap:k1")),
        "key_fp": fieldcrypto.key_fingerprint(b"d" * 32),
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    rec.update(over)
    return rec


@pytest.mark.parametrize(
    "over",
    [
        {"field": ""},
        {"key_fp": ""},
        {"key_fp": "not-a-fingerprint"},
        {"created_at": ""},
        {"wrapped_key": "{}"},
        {"wrapped_key": "not json"},
        {"wrapped_key": json.dumps({"__enc": "world-enc-v2"})},
        {"seq": 0},
        {"seq": -1},
        {"seq": 2**63},
        {"surprise": 1},
    ],
)
def test_escrow_record_validation(tmp_path, over):
    w = _world(tmp_path)
    with pytest.raises((ValueError, TypeError)):
        w.store_field_keys([_escrow_record(**over)])
    assert w.field_keys() == []


def test_escrow_malformed_stored_wrapped_key_clean_error(tmp_path):
    w = _world(tmp_path)
    seq = w.update_encrypted(MASTER, {"s": "secret"}, ["s"])
    _tamper(tmp_path, "UPDATE field_keys SET wrapped_key='not json'")
    with pytest.raises(fieldcrypto.DecryptionError):
        w.decrypt_fields(MASTER, w.state(version=seq))
    with pytest.raises(fieldcrypto.DecryptionError):
        w.redact(seq, "s", MASTER)


# 18. fieldcrypto str subclass and surrogates ----------------------------------


class _StrSubclass(str):
    pass


def test_fieldcrypto_encode_rejects_str_subclass_and_surrogates():
    with pytest.raises((ValueError, TypeError)):
        fieldcrypto.encode_value({_StrSubclass("a"): 1})
    with pytest.raises((ValueError, TypeError)):
        fieldcrypto.encode_value({_StrSubclass("a\ud800"): 1})
    with pytest.raises((ValueError, TypeError)):
        fieldcrypto.encode_value({"a\ud800": 1})
    with pytest.raises((ValueError, TypeError)):
        fieldcrypto.encode_value({"a": "x\ud800"})
    with pytest.raises((ValueError, TypeError)):
        fieldcrypto.decode_value(b'{"a\\ud800": 1}')
    with pytest.raises((ValueError, TypeError)):
        fieldcrypto.decode_value(b'{"a": "x\\ud800"}')
