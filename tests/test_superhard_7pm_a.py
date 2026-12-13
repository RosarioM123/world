"""Super hard mode 19:00 session, area A probe fixes."""

import pytest

from world.core import InvariantViolation
from world.invariants import monotonic, type_stable


def test_scoped_type_stable_catches_nested_container_kind_change():
    # Pattern-scoped must be at least as strong as unscoped inside
    # the covered subtree: a.b dict -> list was invisible scoped
    # because only leaves (plus the named container) were targets.
    old = {"a": {"b": {"c": 1}}}
    new = {"a": {"b": [1]}}
    with pytest.raises(InvariantViolation, match=r"a\.b"):
        type_stable("a")(old, new)
    with pytest.raises(InvariantViolation):
        type_stable()(old, new)


def test_scoped_monotonic_catches_number_hidden_under_container():
    old = {"a": {"b": 10}}
    for new in ({"a": {"b": {"c": 0}}}, {"a": {"b": [0]}}):
        with pytest.raises(InvariantViolation, match=r"a\.b"):
            monotonic("a")(old, new)


def test_scoped_invariants_still_allow_growth_inside_subtree():
    type_stable("a")({"a": {"b": {}}}, {"a": {"b": {"c": 1}, "d": [1]}})
    monotonic("a")({"a": {"b": 10}}, {"a": {"b": 10, "c": {"d": 0}}})
    # Outside the covered subtree nothing is judged.
    type_stable("a")({"a": 1, "x": {"y": 1}}, {"a": 2, "x": [1]})
    monotonic("a")({"a": 1, "x": 10}, {"a": 2, "x": {"y": 0}})


def _client(tmp_path, **kw):
    from fastapi.testclient import TestClient

    from world.server import create_app

    kw.setdefault("allow_unauthenticated_writes", True)
    return TestClient(
        create_app("srv", dir=str(tmp_path), **kw), raise_server_exceptions=False
    )


def test_write_routes_require_json_content_type(tmp_path):
    # A cross-origin simple request can only send text/plain,
    # form-urlencoded, or multipart without a preflight; requiring
    # application/json stops blind writes to unauthenticated
    # local-dev mode from any web page.
    from world.core import World

    c = _client(tmp_path)
    for route, body in (
        ("/v1/update", b'{"state": {"a": 1}}'),
        ("/v1/checkpoint", b'{"name": "c1"}'),
        ("/v1/resume", b'{"name": "c1"}'),
    ):
        for ctype in (
            "text/plain",
            "application/x-www-form-urlencoded",
            "multipart/form-data; boundary=x",
        ):
            r = c.post(route, content=body, headers={"Content-Type": ctype})
            assert r.status_code == 415, (route, ctype, r.text)
            assert r.json()["error"] == "unsupported_media_type"
    assert World("srv", dir=str(tmp_path)).version == 0
    # JSON with parameters and case variations still works; GETs
    # are unaffected by the write content-type rule.
    r = c.post(
        "/v1/update",
        content=b'{"state": {"a": 1}}',
        headers={"Content-Type": "Application/JSON; charset=utf-8"},
    )
    assert r.status_code == 200
    assert c.get("/v1/state", headers={"Content-Type": "text/plain"}).status_code == 200
    assert c.get("/health").status_code == 200


MASTER = b"m" * 32


def test_redact_field_shreds_well_formed_despite_malformed_later_row(tmp_path):
    import copy

    from world.core import World

    w = World("w", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"s": "one"}, ["s"])
    bad = dict(copy.deepcopy(w.state()["s"]), extra=1)
    w.update({"s": bad})  # malformed envelope in a later row
    receipts = w.redact_field("s", MASTER)
    # The well-formed key is shredded; the malformed row is
    # reported in the result instead of blocking the sweep.
    assert w.field_keys() == []
    shredded = [r for r in receipts if "key_id" in r]
    malformed = [r for r in receipts if r.get("malformed_envelope")]
    assert len(shredded) == 1 and shredded[0]["seq"] == 1
    assert malformed == [{"seq": 2, "field": "s", "malformed_envelope": True}]
    assert w.redaction_status(1, "s") == "redacted"
    assert w.redaction_status(2, "s") == "malformed"


def test_redaction_status_active_not_hidden_by_malformed_sibling(tmp_path):
    import copy

    from world.core import World

    w = World("w", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"s": "x"}, ["s"])
    good = copy.deepcopy(w.state()["s"])
    bad = dict(good, extra=1)
    # Two envelopes answer to field "a.b": a malformed dotted-key
    # one and a well-formed nested one with escrowed key material.
    w.update({"a.b": bad, "a": {"b": good}})
    assert w.redaction_status(2, "a.b") == "active"


def test_update_encrypted_reserved_key_leaves_no_escrow(tmp_path):
    from world.core import ReservedKeyError, World

    w = World("w", dir=str(tmp_path))
    w.update({"n": 1})
    with pytest.raises(ReservedKeyError):
        w.update_encrypted(MASTER, {"n": 2, "s": "x", "actors": {}}, ["s"])
    # Deterministic refusal happens before escrowing: no orphan
    # field_keys rows for an update that never appended.
    assert w.field_keys() == []
    assert w.version == 1
    # Encrypting a reserved field itself is the same refusal.
    with pytest.raises(ReservedKeyError):
        w.update_encrypted(MASTER, {"actors": {"a": 1}}, ["actors"])
    assert w.field_keys() == []


def test_update_encrypted_refuses_unescrowed_preencrypted_envelope(tmp_path):
    from world.core import World

    w = World("w", dir=str(tmp_path))
    w.update({"n": 1})
    other = World("other", dir=str(tmp_path))
    state, _records = other.encrypt_fields(MASTER, {"s": "secret"}, ["s"])
    # Committing this would create a field nobody can decrypt:
    # encrypt_fields skips the full envelope and no key is escrowed.
    with pytest.raises(ValueError, match="no escrowed key"):
        w.update_encrypted(MASTER, state, ["s"])
    assert w.version == 1
    assert w.field_keys() == []
    # With the key escrowed first, the same envelope commits.
    own_state, own_records = w.encrypt_fields(MASTER, {"s": "secret"}, ["s"])
    w.store_field_keys(own_records)
    seq = w.update_encrypted(MASTER, own_state, ["s"])
    assert w.decrypt_fields(MASTER, w.state(version=seq)) == {"s": "secret"}
    # A malformed envelope anywhere in the state is refused too,
    # not just at a named field.
    bad = dict(own_state["s"], extra=1)
    with pytest.raises(ValueError, match="malformed envelope"):
        w.update_encrypted(MASTER, {"t": bad, "s": "y"}, ["s"])


def test_decrypt_fields_rejects_key_fp_mismatch(tmp_path):
    import copy

    from world import fieldcrypto
    from world.core import World

    w = World("w", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"s": "v"}, ["s"])
    state = copy.deepcopy(w.state())
    state["s"]["key_fp"] = "0" * 16
    with pytest.raises(fieldcrypto.DecryptionError, match="key_fp"):
        w.decrypt_fields(MASTER, state)


def test_new_envelope_transplant_to_same_name_other_world_id_fails(tmp_path):
    import copy

    from world import fieldcrypto
    from world.core import World

    a = World("same", dir=str(tmp_path / "a"))
    a.update_encrypted(MASTER, {"s": "v"}, ["s"])
    b = World("same", dir=str(tmp_path / "b"))
    assert a.world_id != b.world_id
    b.store_field_keys(a.field_keys())
    # AAD binds the world_id, not just the name: the transplanted
    # envelope must not authenticate in the other world even with
    # the escrowed key copied over.
    with pytest.raises(fieldcrypto.DecryptionError):
        b.decrypt_fields(MASTER, copy.deepcopy(a.state()))
    assert a.decrypt_fields(MASTER, a.state()) == {"s": "v"}


def test_legacy_name_bound_envelope_still_decrypts_in_original_world(tmp_path):
    import json as _json

    from world import fieldcrypto
    from world.core import World

    w = World("legacy", dir=str(tmp_path))
    data_key = b"d" * 32
    key_id = "legacykey1"
    aad = f"legacy:s:{key_id}".encode()  # pre-world_id AAD form
    env = fieldcrypto.encrypt(data_key, fieldcrypto.encode_value("old"), aad)
    env["key_id"] = key_id
    env["key_fp"] = fieldcrypto.key_fingerprint(data_key)
    wrapped = fieldcrypto.encrypt(MASTER, data_key, f"wrap:{key_id}".encode())
    w.store_field_keys(
        [
            {
                "key_id": key_id,
                "seq": None,
                "field": "s",
                "wrapped_key": _json.dumps(wrapped),
                "key_fp": fieldcrypto.key_fingerprint(data_key),
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        ]
    )
    assert w.decrypt_fields(MASTER, {"s": env}) == {"s": "old"}


def test_resume_checkpoint_pin_mismatch_error_shape(tmp_path):
    import sqlite3

    c = _client(tmp_path)
    c.post("/v1/update", json={"state": {"n": 1}})
    c.post("/v1/checkpoint", json={"name": "c1"})
    c.post("/v1/update", json={"state": {"n": 2}})
    cx = sqlite3.connect(tmp_path / "srv.db")
    cx.execute("UPDATE checkpoints SET seq = 2 WHERE name = 'c1'")
    cx.commit()
    cx.close()
    r = c.post("/v1/resume", json={"name": "c1"})
    # Same shape as GET /v1/state?checkpoint=, not a REJECTED
    # verdict with seq null (nothing was judged or appended).
    assert r.status_code == 422
    assert r.json()["error"] == "checkpoint_pin_mismatch"
    assert "status" not in r.json()
    from world.core import World

    assert World("srv", dir=str(tmp_path)).version == 2


def _cli(args):
    from world.cli import main as cli_main

    return cli_main(args)


def test_export_import_carries_checkpoints_repinned(tmp_path):
    import json as _json

    from world.core import World
    from world.invariants import no_negative

    src, dst = tmp_path / "src", tmp_path / "dst"
    w = World("w", dir=str(src), invariants=[no_negative()])
    w.update({"n": 1})
    w.checkpoint("c1")
    with pytest.raises(InvariantViolation):
        w.update({"n": -1})
    w.update({"n": 3})
    w.checkpoint("c3")
    dump = tmp_path / "dump.jsonl"
    assert _cli(["--dir", str(src), "export", "w", "--file", str(dump)]) == 0
    lines = [_json.loads(line) for line in dump.read_text().splitlines()]
    cps = [line for line in lines if line.get("type") == "checkpoint"]
    assert [(c["name"], c["seq"]) for c in cps] == [("c1", 1), ("c3", 3)]
    assert all(c["pinned_hash"] for c in cps)
    # Row hashes ride along so import can validate the source pin.
    rows = {line["seq"]: line for line in lines if "status" in line}
    assert cps[0]["pinned_hash"] == rows[1]["hash"]

    # Import into a world that already has a row: seqs remap
    # (rejected seq 2 skipped), checkpoints re-pin to remapped seqs.
    World("w", dir=str(dst)).update({"existing": True})
    assert _cli(["--dir", str(dst), "import", "w", "--file", str(dump)]) == 0
    imported = World("w", dir=str(dst))
    assert [(c["name"], c["seq"]) for c in imported.checkpoints()] == [
        ("c1", 2),
        ("c3", 3),
    ]
    assert imported.state(checkpoint="c1") == {"n": 1}
    assert imported.state(checkpoint="c3") == {"n": 3}
    assert imported.verify()


def test_import_refuses_checkpoint_pin_mismatch_and_bad_target(tmp_path):
    import json as _json

    from world.core import World

    src, dst = tmp_path / "src", tmp_path / "dst"
    w = World("w", dir=str(src))
    w.update({"n": 1})
    w.checkpoint("c1")
    dump = tmp_path / "dump.jsonl"
    assert _cli(["--dir", str(src), "export", "w", "--file", str(dump)]) == 0
    lines = [_json.loads(line) for line in dump.read_text().splitlines()]

    tampered = [
        dict(line, pinned_hash="0" * 64) if line.get("type") == "checkpoint" else line
        for line in lines
    ]
    bad = tmp_path / "bad.jsonl"
    bad.write_text("\n".join(_json.dumps(line) for line in tampered) + "\n")
    assert _cli(["--dir", str(dst), "import", "w", "--file", str(bad)]) != 0
    assert World("w", dir=str(dst)).version == 0  # refused before importing

    # Legacy export without checkpoint lines still imports.
    legacy = tmp_path / "legacy.jsonl"
    legacy.write_text(
        "\n".join(
            _json.dumps(line) for line in lines if line.get("type") != "checkpoint"
        )
        + "\n"
    )
    assert _cli(["--dir", str(dst), "import", "w", "--file", str(legacy)]) == 0
    assert World("w", dir=str(dst)).state() == {"n": 1}
    assert World("w", dir=str(dst)).checkpoints() == []
