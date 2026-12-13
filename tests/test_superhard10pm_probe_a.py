"""Day 31 22:00 adversarial probe, area A fixes.

Each test pins a bug confirmed by a runnable repro before the fix:
core/cli/server/invariants/fieldcrypto.
"""

import sqlite3

import pytest

from world import RedactedError, World

MASTER = b"m" * 32


@pytest.fixture()
def world(tmp_path):
    return World("probe-a", dir=tmp_path)


def test_redact_field_shreds_despite_malformed_json_row(world):
    world.update_encrypted(MASTER, {"s": "secret"}, ["s"])
    world.update({"x": 1})
    cx = sqlite3.connect(world.path)
    cx.execute("UPDATE versions SET state='not json' WHERE seq=2")
    cx.commit()
    cx.close()
    result = world.redact_field("s", MASTER)
    # The well-formed envelope is shredded; the corrupt row is
    # reported, not allowed to block the privacy operation.
    assert any("key_id" in entry for entry in result)
    assert {"seq": 2, "field": "s", "malformed_state": True} in result
    assert world.field_keys() == []
    with pytest.raises(RedactedError):
        world.decrypt_fields(MASTER, world.proposal(1)["state"])


def test_import_invalid_checkpoint_name_refused_before_anything_lands(tmp_path):
    import json

    from world.cli import main

    export = tmp_path / "exp.jsonl"
    lines = [
        {"type": "world", "name": "src"},
        {
            "seq": 1,
            "status": "COMMITTED",
            "state": {"a": 1},
            "actor": None,
            "note": "",
            "timestamp": "t",
            "hash": "0" * 64,
        },
        {
            "type": "checkpoint",
            "name": "bad name",
            "seq": 1,
            "pinned_hash": "0" * 64,
        },
    ]
    export.write_text("\n".join(json.dumps(line) for line in lines))
    assert main(["--dir", str(tmp_path), "import", "dst", "--file", str(export)]) == 1
    imported = World("dst", dir=tmp_path)
    assert imported.version == 0
    assert imported.history() == []
    # A retry of the refused import must not duplicate history.
    assert main(["--dir", str(tmp_path), "import", "dst", "--file", str(export)]) == 1
    assert World("dst", dir=tmp_path).version == 0


def test_export_is_a_snapshot_under_concurrent_writer(tmp_path):
    import contextlib
    import io
    import json
    import threading

    from world.cli import main

    world = World("w", dir=tmp_path)
    world.update({"n": 0})
    world.checkpoint("start")
    stop = threading.Event()

    def writer():
        i = 1
        while not stop.is_set():
            world.update({"n": i})
            i += 1

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        for _ in range(150):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert main(["--dir", str(tmp_path), "export", "w"]) == 0
            lines = [json.loads(line) for line in out.getvalue().splitlines()]
            seqs = {line["seq"] for line in lines if "seq" in line and "state" in line}
            for line in lines:
                if line.get("type") == "checkpoint":
                    assert line["seq"] in seqs
                if "state" in line:
                    assert len(line["hash"]) == 64
    finally:
        stop.set()
        thread.join()


def test_update_many_invariant_crash_keeps_earlier_items(tmp_path):
    def inv(old, new):
        if new.get("boom"):
            raise RuntimeError("invariant crash")

    world = World("w", dir=tmp_path, invariants=[inv])
    with pytest.raises(RuntimeError, match="invariant crash"):
        world.update_many([{"a": 1}, {"boom": True}, {"a": 3}])
    # Sequential update() calls would leave {"a": 1} committed.
    assert world.version == 1
    assert world.state() == {"a": 1}


def test_server_checkpoint_read_ignores_corrupt_sibling(tmp_path):
    from fastapi.testclient import TestClient

    from world.server import create_app

    world = World("srv", dir=tmp_path)
    world.update({"a": 1})
    world.checkpoint("good")
    cx = sqlite3.connect(world.path)
    cx.execute(
        "INSERT INTO checkpoints(name,seq,timestamp,pinned_hash)"
        " VALUES('bad',1,x'00ff',NULL)"
    )
    cx.commit()
    cx.close()
    client = TestClient(
        create_app("srv", dir=tmp_path, allow_unauthenticated_writes=True),
        raise_server_exceptions=False,
    )
    response = client.get("/v1/state", params={"checkpoint": "good"})
    assert response.status_code == 200
    assert response.json() == {"version": 1, "state": {"a": 1}}


def test_redact_receipt_attests_verified_key_fingerprint(world):
    world.update_encrypted(MASTER, {"s": "x"}, ["s"])
    envelope_fp = world.state()["s"]["key_fp"]
    cx = sqlite3.connect(world.path)
    cx.execute("UPDATE field_keys SET key_fp='0000000000000000'")
    cx.commit()
    cx.close()
    receipt = world.redact(1, "s", MASTER)
    # The receipt must attest the fingerprint of the key actually
    # unwrapped and shredded, not the tampered escrow value.
    assert receipt["key_fp"] == envelope_fp
    assert world.field_keys() == []


def test_root_envelope_is_not_silently_plaintext(world):
    from world import fieldcrypto

    encrypted, _records = world.encrypt_fields(MASTER, {"s": "secret"}, ["s"])
    root_envelope = encrypted["s"]
    with pytest.raises(fieldcrypto.DecryptionError):
        world.decrypt_fields(MASTER, root_envelope)
    with pytest.raises(ValueError, match="pre-encrypted envelope"):
        world.update_encrypted(MASTER, root_envelope, [])
    assert world.version == 0


def test_fieldcrypto_rejects_noncanonical_encodings(world):
    import base64
    import json

    from world import fieldcrypto as fc

    key = b"k" * 32
    envelope = fc.encrypt(key, b"A", b"aad")
    # Flip unused trailing bits in the ct base64: same bytes,
    # non-canonical text. Must not authenticate.
    alpha = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    ct = envelope["ct"]
    malleable = next(
        ct[:-3] + repl + ct[-2:]
        for repl in alpha
        if repl != ct[-3]
        and base64.b64decode(ct[:-3] + repl + ct[-2:]) == base64.b64decode(ct)
    )
    with pytest.raises(fc.DecryptionError):
        fc.decrypt(key, dict(envelope, ct=malleable), b"aad")
    assert not fc.is_full_envelope(dict(envelope, ct=malleable))
    # Unauthenticated extra keys are refused. key_id remains an
    # allowed annotation, but key_fp is bound to the decryption
    # key since Day 32 13:00: a bogus fingerprint annotation
    # must not authenticate.
    with pytest.raises(fc.DecryptionError):
        fc.decrypt(key, dict(envelope, extra="unauthenticated"), b"aad")
    assert fc.decrypt(key, dict(envelope, key_id="k1"), b"aad") == b"A"
    with pytest.raises(fc.DecryptionError):
        fc.decrypt(key, dict(envelope, key_fp="0" * 16), b"aad")
    # Escrow wrapped_key text with duplicate JSON keys is refused.
    _encrypted, records = world.encrypt_fields(MASTER, {"s": "x"}, ["s"])
    record = dict(records[0])
    wrapped = json.loads(record["wrapped_key"])
    record["wrapped_key"] = '{"__enc":"bogus",' + json.dumps(wrapped)[1:]
    with pytest.raises(ValueError, match="wrapped_key"):
        world.store_field_keys([record], seq=1)


def test_canon_equal_deep_values_do_not_leak_recursion_error():
    from world.invariants import InvariantViolation, immutable_fields

    def deep(n, value):
        node = value
        for _ in range(n):
            node = {"a": node}
        return {"root": node}

    # Equal deep values pass; a changed leaf is a clean violation,
    # never a raw RecursionError from the equality fallback.
    immutable_fields("root")(deep(12000, 1), deep(12000, 1))
    with pytest.raises(InvariantViolation):
        immutable_fields("root")(deep(12000, 1), deep(12000, 2))
    # Type distinctions the canonical form exists for still hold.
    with pytest.raises(InvariantViolation):
        immutable_fields("root")({"root": 1}, {"root": True})
    with pytest.raises(InvariantViolation):
        immutable_fields("root")({"root": 1}, {"root": 1.0})
