"""Ramp 22:00 core/server/cli/invariants/fieldcrypto hardening regressions."""

import hashlib
import json
import sqlite3

import pytest

from world import World, fieldcrypto
from world.core import ConflictError, InvariantViolation
from world.invariants import (
    finite_numbers,
    immutable_fields,
    monotonic,
    respect_locks,
    type_stable,
)

MASTER = b"m" * 32


def _world(tmp_path, **kw):
    return World("vault", dir=str(tmp_path), **kw)


def _tamper(tmp_path, sql, params=()):
    cx = sqlite3.connect(tmp_path / "vault.db")
    cx.execute(sql, params)
    cx.commit()
    cx.close()


# 1 server
def test_server_empty_api_key_rejected(tmp_path):
    pytest.importorskip("fastapi")
    from world.server import create_app

    with pytest.raises(ValueError, match="api_key"):
        create_app("srv", dir=str(tmp_path), api_key="")


def test_server_non_ascii_key_and_note_null_and_auth_rate_limit(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world.server import create_app

    c = TestClient(
        create_app(
            "srv", dir=str(tmp_path), api_key="cle-secrete-ü", write_limit_per_min=3
        ),
        raise_server_exceptions=False,
    )
    # Wrong non-ASCII header value: clean 401, not 500.
    r = c.post(
        "/v1/update",
        json={"state": {"a": 1}},
        headers={"x-api-key": "mauvais-ü".encode()},
    )
    assert r.status_code == 401
    # note:null is 400 (auth via latin-1 transported utf-8 bytes may not
    # match, so use a second ascii-key app for the note check).
    c2 = TestClient(
        create_app("srv2", dir=str(tmp_path), api_key="k", write_limit_per_min=10),
        raise_server_exceptions=False,
    )
    r = c2.post(
        "/v1/update", json={"state": {"a": 1}, "note": None}, headers={"x-api-key": "k"}
    )
    assert r.status_code == 400
    # Failed auth counts toward the write limit: limit 3, one 401 spent.
    codes = [
        c.post("/v1/update", json={"state": {"a": 1}}).status_code for _ in range(3)
    ]
    assert codes == [401, 401, 429]


def test_server_content_length_precheck(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from world.server import create_app

    c = TestClient(
        create_app(
            "srv",
            dir=str(tmp_path),
            allow_unauthenticated_writes=True,
            max_body_bytes=10,
        ),
        raise_server_exceptions=False,
    )
    r = c.post(
        "/v1/update",
        content=b'{"state":{"a":123456789}}',
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 413


# 2 row hash
def test_row_hash_actor_note_boundary(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1}, actor=None, note="x\ny")
    assert w.verify()
    # Boundary shift: actor '' + note 'x\ny' vs actor None variant and
    # actor 'x' note 'y' must not verify against the stored hash.
    _tamper(tmp_path, "UPDATE versions SET actor='x', note='y' WHERE seq=1")
    assert w.verify_report()["ok"] is False
    _tamper(tmp_path, "UPDATE versions SET actor='', note='x\ny' WHERE seq=1")
    assert w.verify_report()["ok"] is False


def test_verify_legacy_row_still_accepted(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1}, actor="ann", note="hi")
    cx = sqlite3.connect(tmp_path / "vault.db")
    row = cx.execute(
        "SELECT prev_hash, seq, timestamp, actor, note, status, state FROM versions"
    ).fetchone()
    legacy = hashlib.sha256(
        "\n".join(
            [row[0], str(row[1]), row[2], row[3] or "", row[4] or "", row[5], row[6]]
        ).encode()
    ).hexdigest()
    cx.execute("UPDATE versions SET hash=? WHERE seq=1", (legacy,))
    cx.commit()
    cx.close()
    assert w.verify()


def test_verify_blob_actor_clean_report(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    _tamper(tmp_path, "UPDATE versions SET actor=X'00FF' WHERE seq=1")
    report = w.verify_report()
    assert report["ok"] is False and report["seq"] == 1


def test_merkle_non_hex_clean(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    _tamper(tmp_path, "UPDATE versions SET hash='zz' WHERE seq=1")
    with pytest.raises(ValueError, match="hash"):
        w.merkle_root()
    with pytest.raises(ValueError, match="hash"):
        w.inclusion_proof(1)


# 3 store_field_keys
def _wrapped():
    # Pin updated Day 31 10am: escrow validation now requires a
    # complete envelope and a real fingerprint, not "{}" and "fp".
    import json as _json

    from world import fieldcrypto as _fc

    if not hasattr(_wrapped, "_cached"):
        _wrapped._cached = _json.dumps(_fc.encrypt(b"m" * 32, b"d" * 32, b"wrap:k1"))
    return _wrapped._cached


def _record(**over):
    rec = {
        "key_id": "k1",
        "seq": 1,
        "field": "s",
        "wrapped_key": _wrapped(),
        "key_fp": "0123456789abcdef",
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    rec.update(over)
    return rec


def test_store_field_keys_no_overwrite_and_validation(tmp_path):
    w = _world(tmp_path)
    w.store_field_keys([_record()])
    w.store_field_keys([_record()])  # identical: idempotent
    with pytest.raises(ValueError, match="already exists|overwrite|conflict"):
        other = json.dumps(fieldcrypto.encrypt(b"m" * 32, b"e" * 32, b"wrap:k1"))
        w.store_field_keys([_record(wrapped_key=other)])
    assert w.field_keys()[0]["wrapped_key"] == _wrapped()
    for bad in (
        _record(key_id="k2", seq="1"),
        _record(key_id="k3", wrapped_key={"a": 1}),
        _record(key_id=7),
        {"key_id": "k4"},
        "not-a-dict",
    ):
        with pytest.raises((ValueError, TypeError)):
            w.store_field_keys([bad])


# 4 invariants
def test_invariants_dotted_literal_keys():
    with pytest.raises(InvariantViolation):
        monotonic()({"a.b": 5}, {"a.b": 1})
    with pytest.raises(InvariantViolation):
        type_stable()({"a.b": 5}, {"a.b": "x"})
    # dict(path) collision: {'a.b':1} vs {'a':{'b':2}} both dotted a.b
    with pytest.raises(InvariantViolation):
        immutable_fields("a.b", "*")(
            {"a.b": 1, "a": {"b": 1}}, {"a.b": 9, "a": {"b": 1}}
        )
    with pytest.raises(InvariantViolation):
        respect_locks()(
            {"_locks": ["*"], "a.b": 1, "a": {"b": 1}},
            {"_locks": ["*"], "a.b": 9, "a": {"b": 1}},
        )


def test_invariants_type_change_visible():
    for old, new in ((1, True), (1, 1.0), (0, False)):
        with pytest.raises(InvariantViolation):
            immutable_fields("x")({"x": old}, {"x": new})
        with pytest.raises(InvariantViolation):
            respect_locks()({"_locks": ["x"], "x": old}, {"_locks": ["x"], "x": new})


def test_blame_and_diff_type_change(tmp_path):
    from world.cli import _diff_values

    w = _world(tmp_path)
    w.update({"x": 1})
    w.update({"x": True})
    hit = w.blame("x")
    assert hit is not None and hit["seq"] == 2 and hit["new"] is True
    out = []
    _diff_values({"x": 1}, {"x": 1.0}, "", out)
    assert len(out) == 1 and out[0]["change"] == "modified"


def test_finite_numbers_huge_int(tmp_path):
    finite_numbers()({}, {"x": 10**400})  # int is finite, no crash
    w = _world(tmp_path, invariants=[finite_numbers()])
    assert w.update({"x": 10**400}) == 1
    with pytest.raises(InvariantViolation):
        finite_numbers()({}, {"x": float("inf")})


def test_unicode_digit_paths(tmp_path):
    # Superscript two and Arabic digits are dict keys, not list indices.
    monotonic("items.²")({"items": {"²": 5}}, {"items": {"²": 5}})
    with pytest.raises(InvariantViolation):
        monotonic("items.²")({"items": {"²": 5}}, {"items": {"²": 1}})
    w = _world(tmp_path)
    w.update({"items": [{"secret": "x"}], "²": 1})
    assert w.blame("items.²") is None
    assert w.blame("items." + "9" * 5000) is None
    with pytest.raises(ValueError, match="index"):
        w.encrypt_fields(MASTER, {"items": [{"secret": "x"}]}, ["items.².secret"])


# 5 surrogates
def test_surrogates_rejected(tmp_path):
    w = _world(tmp_path)
    for state in ({"a": "\ud800"}, {"\ud800": 1}, {"a": ["x\udfff"]}):
        with pytest.raises(ValueError, match="surrogate"):
            w.update(state)
    with pytest.raises(ValueError, match="surrogate"):
        w.update({"a": 1}, actor="bad\ud800")
    with pytest.raises(ValueError, match="surrogate"):
        w.update({"a": 1}, note="bad\ud800")
    with pytest.raises(ValueError, match="surrogate"):
        w.update_many([{"a": "\ud800"}])
    assert w.version == 0
    assert w.update({"a": "ok"}) == 1


# 6 encryption round trips
def test_encrypt_overlapping_fields_rejected(tmp_path):
    w = _world(tmp_path)
    with pytest.raises(ValueError, match="overlap"):
        w.encrypt_fields(MASTER, {"a": {"b": "s"}}, ["a.b", "a"])
    with pytest.raises(ValueError, match="overlap"):
        w.encrypt_fields(MASTER, {"a": {"b": "s"}}, ["a", "a.b"])
    with pytest.raises(ValueError, match="overlap"):
        w.encrypt_fields(MASTER, {"a": "s"}, ["a", "a"])


def test_encrypt_aliasing_not_shared(tmp_path):
    w = _world(tmp_path)
    shared = {"secret": "s"}
    state = {"x": shared, "y": shared}
    new_state, records = w.encrypt_fields(MASTER, state, ["x.secret"])
    assert fieldcrypto.is_envelope(new_state["x"]["secret"])
    assert new_state["y"] == {"secret": "s"}
    w.store_field_keys(records)
    assert w.decrypt_fields(MASTER, new_state) == {
        "x": {"secret": "s"},
        "y": {"secret": "s"},
    }
    # Note: an envelope aliased to a different path correctly fails
    # AAD authentication there; that is transplant protection.


def test_encrypt_noncanonical_index_rejected(tmp_path):
    w = _world(tmp_path)
    state = {"items": [{"secret": "a"}, {"secret": "b"}]}
    for field in ("items.01.secret", "items.١.secret", "items.00.secret"):
        with pytest.raises(ValueError, match="index|canonical|path"):
            w.encrypt_fields(MASTER, state, [field])


def test_encrypt_marker_only_dict_encrypted(tmp_path):
    w = _world(tmp_path)
    plain = {"s": {"__enc": "world-enc-v1", "note": "not an envelope"}}
    new_state, records = w.encrypt_fields(MASTER, plain, ["s"])
    assert len(records) == 1
    assert new_state["s"] != plain["s"]
    w.store_field_keys(records)
    assert w.decrypt_fields(MASTER, new_state) == plain


def test_encrypt_literal_dotted_key_raises(tmp_path):
    w = _world(tmp_path)
    with pytest.raises(ValueError, match="literal|dotted|path"):
        w.encrypt_fields(MASTER, {"a.b": "secret"}, ["a.b"])
    # Truly absent stays skipped (pinned semantics).
    state, records = w.encrypt_fields(MASTER, {"a": 1}, ["missing", "a.b"])
    assert state == {"a": 1} and records == []


# 7 fieldcrypto
def test_fieldcrypto_key_type_and_b64_and_mac():
    with pytest.raises(TypeError):
        fieldcrypto.encrypt(32, b"x", b"aad")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        fieldcrypto.decrypt(32, {}, b"aad")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        fieldcrypto.key_fingerprint(32)  # type: ignore[arg-type]
    env = fieldcrypto.encrypt(MASTER, b"hello world", b"aad")
    assert fieldcrypto.decrypt(MASTER, env, b"aad") == b"hello world"
    junk = dict(env, ct=env["ct"] + "!!!junk")
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, junk, b"aad")
    # Truncated ct must not authenticate under an extended AAD.
    raw = fieldcrypto._unb64(env["ct"])
    trunc = dict(env, ct=fieldcrypto._b64(raw[:-3]))
    with pytest.raises(fieldcrypto.DecryptionError):
        fieldcrypto.decrypt(MASTER, trunc, b"aad" + raw[-3:])


def test_fieldcrypto_legacy_envelope_decrypts():
    import base64
    import hashlib as hl
    import hmac as hm

    nonce = b"\x01" * 16
    k_enc = hm.new(MASTER, b"world-enc-v1", hl.sha256).digest()
    k_mac = hm.new(MASTER, b"world-mac-v1", hl.sha256).digest()
    plain = b"legacy"
    stream = hm.new(k_enc, nonce + (0).to_bytes(8, "big"), hl.sha256).digest()
    ct = bytes(a ^ b for a, b in zip(plain, stream))
    tag = hm.new(k_mac, nonce + ct + b"aad", hl.sha256).digest()
    env = {
        "__enc": "world-enc-v1",
        "nonce": base64.b64encode(nonce).decode(),
        "ct": base64.b64encode(ct).decode(),
        "tag": base64.b64encode(tag).decode(),
    }
    assert fieldcrypto.decrypt(MASTER, env, b"aad") == plain


# 8 core misc
def test_verify_inclusion_rejects_empty_and_nonhex():
    assert World.verify_inclusion({"leaf": "", "siblings": [], "root": ""}) is False
    assert World.verify_inclusion({"leaf": "zz", "siblings": [], "root": "zz"}) is False
    leaf = "ab" * 32
    assert World.verify_inclusion({"leaf": leaf, "siblings": [], "root": leaf})


def test_verify_tip_strict_seq_and_empty_key(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    signed = w.sign_tip(b"k" * 32)
    for bad_seq in (1.9, True, "1", 1.0):
        assert w.verify_tip(b"k" * 32, dict(signed, seq=bad_seq)) is False
    assert w.verify_tip(b"k" * 32, signed)
    with pytest.raises(ValueError, match="key"):
        w.sign_tip(b"")
    with pytest.raises(ValueError, match="key"):
        w.sign_tip("")


def test_update_many_empty_expected_version(tmp_path):
    w = _world(tmp_path)
    w.update({"a": 1})
    with pytest.raises(ConflictError):
        w.update_many([], expected_version=999)
    assert w.update_many([], expected_version=1) == []


def test_tuple_and_set_state_rejected(tmp_path):
    w = _world(tmp_path)
    for state in ({"a": (1, 2)}, {"a": {1, 2}}, {"a": b"x"}):
        with pytest.raises((ValueError, TypeError)):
            w.update(state)
    assert w.version == 0


def test_invariant_mutation_does_not_change_stored_or_caller(tmp_path):
    def mutating(old, new):
        new["injected"] = True
        new["a"] = 999

    w = _world(tmp_path, invariants=[mutating])
    caller = {"a": 1}
    w.update(caller)
    assert caller == {"a": 1}
    assert w.state() == {"a": 1}


def test_update_encrypted_no_orphan_on_prevalidatable_failure(tmp_path):
    w = _world(tmp_path)
    with pytest.raises((ValueError, TypeError)):
        w.update_encrypted(MASTER, {"s": "x"}, ["s"], actor=123)  # type: ignore[arg-type]
    assert w.field_keys() == []
    with pytest.raises((ValueError, TypeError)):
        w.update_encrypted(MASTER, {"s": "x", "n": float("nan")}, ["s"])
    assert w.field_keys() == []


# 9 cli
def test_cli_import_missing_state_and_nonstring_note(tmp_path, capsys):
    from world.cli import main

    f = tmp_path / "in.jsonl"
    f.write_text(json.dumps({"status": "COMMITTED", "seq": 1}) + "\n")
    assert main(["--dir", str(tmp_path), "import", "vault", "--file", str(f)]) == 1
    assert "state" in capsys.readouterr().err
    f.write_text(
        json.dumps({"status": "COMMITTED", "seq": 1, "state": {"a": 1}, "note": 42})
        + "\n"
    )
    assert main(["--dir", str(tmp_path), "import", "vault2", "--file", str(f)]) == 1


def test_cli_list_question_mark_dir(tmp_path):
    from world.cli import main

    weird = tmp_path / "what?dir"
    weird.mkdir()
    World("vault", dir=str(weird)).update({"a": 1})
    assert main(["--dir", str(weird), "list"]) == 0


def test_cli_export_refuses_overwrite_own_db(tmp_path, capsys):
    from world.cli import main

    w = _world(tmp_path)
    w.update({"a": 1})
    rc = main(
        [
            "--dir",
            str(tmp_path),
            "export",
            "vault",
            "--file",
            str(tmp_path / "vault.db"),
        ]
    )
    assert rc == 1
    assert w.verify() and w.state() == {"a": 1}


def test_cli_numeric_parsers_strict():
    from world.cli import build_parser

    for argv in (
        ["serve", "w", "--port", "8_0"],
        ["serve", "w", "--port", " 80"],
        ["--max-input-bytes", "1_0", "list"],
        ["update", "w", "--file", "x", "--expected-version", "1_0"],
        ["history", "w", "--limit", " 5"],
        ["proposal", "w", "1_0"],
    ):
        with pytest.raises(SystemExit):
            build_parser().parse_args(argv)
    assert build_parser().parse_args(["serve", "w", "--port", "8000"]).port == 8000
    assert build_parser().parse_args(["history", "w", "--limit", "-5"]).limit == -5
