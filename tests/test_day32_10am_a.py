"""Day 32 10am fix batch A: regression tests for probe-verified bugs."""

import array
import hashlib
import json
import os
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from world import cli
from world import fieldcrypto as fc
from world.core import World, _canonical, _row_hash
from world.ed25519 import create_keypair

MASTER = b"m" * 32


def _rebuild_table(path, table, ddl):
    cx = sqlite3.connect(path)
    cx.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
    cx.execute(ddl)
    cx.execute(f"INSERT INTO {table} SELECT * FROM {table}_old")
    cx.execute(f"DROP TABLE {table}_old")
    cx.commit()
    cx.close()


# Bug 1: planted schema spellings that substring checks missed.

@pytest.mark.parametrize(
    "table,ddl",
    [
        (
            "checkpoints",
            ("CREATE TABLE checkpoints (name TEXT PRIMARY KEY"
            " ON CONFLICT REPLACE, seq INTEGER NOT NULL"
            " REFERENCES versions(seq), timestamp TEXT NOT NULL,"
            " pinned_hash TEXT)"),
        ),
        (
            "checkpoints",
            ("CREATE TABLE checkpoints (name TEXT PRIMARY KEY"
            " ON/**/CONFLICT/**/IGNORE, seq INTEGER NOT NULL"
            " REFERENCES versions(seq), timestamp TEXT NOT NULL,"
            " pinned_hash TEXT)"),
        ),
        (
            "idempotency",
            ("CREATE TABLE idempotency (key TEXT PRIMARY KEY"
            " ON  CONFLICT\nREPLACE, seq INTEGER NOT NULL"
            " REFERENCES versions(seq))"),
        ),
        (
            "versions",
            ("CREATE TABLE versions (seq INTEGER PRIMARY KEY DESC,"
            " timestamp TEXT NOT NULL, actor TEXT,"
            " note TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'COMMITTED'"
            " CHECK (status IN ('COMMITTED','REJECTED')),"
            " prev_hash TEXT NOT NULL, hash TEXT NOT NULL)"),
        ),
        (
            "versions",
            ("CREATE TABLE versions (seq INTEGER, timestamp TEXT NOT NULL,"
            " actor TEXT, note TEXT NOT NULL DEFAULT '',"
            " state TEXT NOT NULL, status TEXT NOT NULL"
            " DEFAULT 'COMMITTED'"
            " CHECK (status IN ('COMMITTED','REJECTED')),"
            " prev_hash TEXT NOT NULL, hash TEXT NOT NULL,"
            " PRIMARY KEY (seq DESC))"),
        ),
    ],
)
def test_planted_schema_conflict_and_desc_rejected(tmp_path, table, ddl):
    w = World("w", dir=tmp_path)
    w.update({"x": 1})
    w.checkpoint("cp")
    _rebuild_table(w.path, table, ddl)
    with pytest.raises(ValueError, match="schema validation"):
        World("w", dir=tmp_path)


@pytest.mark.parametrize(
    "variant", ["WITHOUT  ROWID", "WITHOUT/**/ROWID", "WITHOUT\nROWID"]
)
def test_without_rowid_spelling_variants_rejected(tmp_path, variant):
    cx = sqlite3.connect(tmp_path / "w.db")
    cx.executescript(
        f"""
CREATE TABLE versions (seq INTEGER PRIMARY KEY, timestamp TEXT NOT NULL,
 actor TEXT, note TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'COMMITTED'
 CHECK (status IN ('COMMITTED','REJECTED')),
 prev_hash TEXT NOT NULL, hash TEXT NOT NULL) {variant};
CREATE TABLE checkpoints (name TEXT PRIMARY KEY,
 seq INTEGER NOT NULL REFERENCES versions(seq),
 timestamp TEXT NOT NULL, pinned_hash TEXT);
CREATE TABLE idempotency (key TEXT PRIMARY KEY,
 seq INTEGER NOT NULL REFERENCES versions(seq));
CREATE TABLE world_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE field_keys (key_id TEXT PRIMARY KEY, seq INTEGER,
 field TEXT NOT NULL, wrapped_key TEXT NOT NULL, key_fp TEXT NOT NULL,
 created_at TEXT NOT NULL);
"""
    )
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="schema validation"):
        World("w", dir=tmp_path)


# Bug 2: stored non-finite numbers must not leak out of _loads_state.

@pytest.mark.parametrize(
    "state_text", ['{"x":1e999}', '{"x":-1e999}', '{"x":[1e999]}']
)
def test_stored_nonfinite_state_rejected(tmp_path, state_text):
    w = World("w", dir=tmp_path)
    w.update({"x": 1})
    cx = sqlite3.connect(w.path)
    cx.row_factory = sqlite3.Row
    row = dict(cx.execute("SELECT * FROM versions WHERE seq=1").fetchone())
    digest = _row_hash(
        prev_hash=row["prev_hash"],
        seq=1,
        timestamp=row["timestamp"],
        actor=row["actor"],
        note=row["note"],
        status=row["status"],
        state_text=state_text,
    )
    cx.execute(
        "UPDATE versions SET state=?, hash=? WHERE seq=1", (state_text, digest)
    )
    cx.commit()
    cx.close()
    with pytest.raises(ValueError):
        w.state()
    with pytest.raises(ValueError):
        w.proposal(1)


# Bug 3: import validates linkage and idempotency before replay.

def _args(**kw):
    base = {"max_input_bytes": 1_048_576}
    base.update(kw)
    return SimpleNamespace(**base)


def test_import_tampered_field_key_field_lands_nothing(tmp_path):
    src_dir, dst_dir = tmp_path / "s", tmp_path / "t"
    src = World("src", dir=src_dir)
    src.update_encrypted(MASTER, {"secret": "s3cr3t", "x": 1}, ["secret"])
    exp = tmp_path / "exp.jsonl"
    cli.cmd_export(_args(name="src", dir=str(src_dir), file=str(exp)))
    lines = []
    for line in exp.read_text().splitlines():
        row = json.loads(line)
        if row.get("type") == "field_key":
            row["field"] = "other"
        lines.append(json.dumps(row))
    exp.write_text("\n".join(lines) + "\n")
    with pytest.raises(ValueError):
        cli.cmd_import(_args(name="dst", dir=str(dst_dir), file=str(exp)))
    dst = World("dst", dir=dst_dir)
    assert dst.version == 0
    assert dst.history() == []


def test_import_orphan_field_key_seq_lands_nothing(tmp_path):
    src = World("src", dir=tmp_path / "s")
    src.update_encrypted(MASTER, {"secret": "s"}, ["secret"])
    record = dict(src.field_keys()[0])
    dst = World("dst", dir=tmp_path / "t")
    dst.update({"plain": 1})
    rows = [
        {
            "seq": 1,
            "status": "COMMITTED",
            "state": {"y": 2},
            "actor": None,
            "note": "",
            "timestamp": "2026-01-01T00:00:00+00:00",
        },
        {"type": "field_key", **record, "seq": 1},
        {"type": "checkpoint", "name": "cp", "seq": 1, "pinned_hash": None},
    ]
    exp = tmp_path / "exp.jsonl"
    exp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    with pytest.raises(ValueError):
        cli.cmd_import(
            _args(name="dst", dir=str(tmp_path / "t"), file=str(exp))
        )
    assert dst.version == 1
    assert dst.checkpoints() == []


def test_import_orphan_idempotency_key_lands_nothing(tmp_path):
    dst = World("dst", dir=tmp_path)
    dst.update({"a": 0})
    rows = [
        {
            "seq": seq,
            "status": "COMMITTED",
            "state": {"y": seq},
            "actor": None,
            "note": "",
            "timestamp": "2026-01-01T00:00:00+00:00",
        }
        for seq in (1, 2)
    ]
    digest = hashlib.sha256(
        f"dst:2:{_canonical(rows[1]['state'])}".encode()
    ).hexdigest()
    cx = sqlite3.connect(dst.path)
    cx.execute(
        "INSERT INTO idempotency(key, seq) VALUES (?, ?)",
        (f"world-import:{digest}", 999),
    )
    cx.commit()
    cx.close()
    exp = tmp_path / "exp.jsonl"
    exp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    with pytest.raises(ValueError):
        cli.cmd_import(_args(name="dst", dir=str(tmp_path), file=str(exp)))
    assert dst.version == 1
    assert len(dst.history()) == 1


# Bug 4: envelope coverage rechecked inside the append transaction.

def test_update_encrypted_redact_during_judge_refused(tmp_path):
    w0 = World("w", dir=tmp_path)
    w0.update_encrypted(MASTER, {"secret": "s"}, ["secret"])
    env_state = w0.state()
    fired = []

    def inv(old, new):
        if not fired:
            fired.append(1)
            World("w", dir=tmp_path).redact_field("secret", MASTER)

    w = World("w", dir=tmp_path, invariants=[inv])
    with pytest.raises(ValueError):
        w.update_encrypted(MASTER, env_state, [])
    assert w.version == 1
    assert len(w.history()) == 1


# Bug 5: legacy checkpoint migration under concurrent open.

_LEGACY_SCHEMA = """
CREATE TABLE versions (seq INTEGER PRIMARY KEY, timestamp TEXT NOT NULL,
 actor TEXT, note TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'COMMITTED'
 CHECK (status IN ('COMMITTED','REJECTED')),
 prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE checkpoints (name TEXT PRIMARY KEY,
 seq INTEGER NOT NULL REFERENCES versions(seq), timestamp TEXT NOT NULL);
CREATE TABLE idempotency (key TEXT PRIMARY KEY,
 seq INTEGER NOT NULL REFERENCES versions(seq));
CREATE TABLE world_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE field_keys (key_id TEXT PRIMARY KEY, seq INTEGER,
 field TEXT NOT NULL, wrapped_key TEXT NOT NULL, key_fp TEXT NOT NULL,
 created_at TEXT NOT NULL);
"""


def test_legacy_migration_concurrent_open(tmp_path):
    for trial in range(10):
        base = tmp_path / f"t{trial}"
        base.mkdir()
        cx = sqlite3.connect(base / "w.db")
        cx.executescript(_LEGACY_SCHEMA)
        cx.commit()
        cx.close()
        errors = []
        barrier = threading.Barrier(8)

        def open_world(barrier=barrier, base=base, errors=errors):
            barrier.wait()
            try:
                World("w", dir=base)
            except BaseException as e:  # noqa: BLE001 - collected for assert
                errors.append(f"{type(e).__name__}: {e}")

        threads = [threading.Thread(target=open_world) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        w = World("w", dir=base)
        w.update({"x": 1})
        assert w.checkpoint("cp") == 1


# Bug 6: signed tips and rotation certs reject unknown keys and
# non-canonical hex.

def test_signed_tips_reject_unknown_keys_and_uppercase_hex(tmp_path):
    w = World("w", dir=tmp_path)
    w.update({"x": 1})
    key = b"k" * 32
    tip = w.sign_tip(key)
    assert w.verify_tip(key, tip) is True
    assert w.verify_tip(key, {**tip, "extra": {"x": 1}}) is False
    assert w.verify_tip(key, {**tip, "alg": "ed25519"}) is False
    assert w.verify_tip(key, {**tip, "hash": tip["hash"].upper()}) is False
    assert w.verify_tip(key, {**tip, "sig": tip["sig"].upper()}) is False
    kidless = {k: v for k, v in tip.items() if k != "kid"}
    assert w.verify_tip(key, kidless) is True

    sk, pk = create_keypair()
    etip = w.sign_tip_ed25519(sk)
    assert w.verify_tip_ed25519(pk, etip) is True
    assert w.verify_tip_ed25519(pk, {**etip, "extra": 1}) is False
    assert w.verify_tip_ed25519(pk, {**etip, "sig": etip["sig"].upper()}) is False
    assert (
        w.verify_tip_ed25519(pk, {**etip, "hash": etip["hash"].upper()})
        is False
    )

    sk2, _pk2 = create_keypair()
    cert = w.rotate_ed25519(sk, sk2)
    assert w.verify_rotation_ed25519(pk, cert) is True
    assert w.verify_rotation_ed25519(pk, {**cert, "extra": 1}) is False
    assert (
        w.verify_rotation_ed25519(pk, {**cert, "sig": cert["sig"].upper()})
        is False
    )
    assert (
        w.verify_rotation_ed25519(
            pk, {**cert, "new_pub": cert["new_pub"].upper()}
        )
        is False
    )
    assert (
        w.verify_rotation_ed25519(pk, {**cert, "hash": cert["hash"].upper()})
        is False
    )


# Bug 7: fieldcrypto memoryview handling uses raw bytes.

def test_fieldcrypto_non_byte_memoryview():
    key = b"k" * 32
    raw = array.array("I", [300, 65]).tobytes()
    env = fc.encrypt(key, memoryview(array.array("I", [300, 65])), b"aad")
    assert fc.decrypt(key, env, b"aad") == raw
    env2 = fc.encrypt(key, b"hi", memoryview(array.array("I", [65])))
    assert fc.decrypt(key, env2, array.array("I", [65]).tobytes()) == b"hi"
    master_mv = memoryview(array.array("I", [1] * 8))
    env3 = fc.encrypt(master_mv, b"hi", b"aad")
    assert fc.decrypt(array.array("I", [1] * 8).tobytes(), env3, b"aad") == b"hi"
    env4 = fc.encrypt(key, memoryview(b"abcd").cast("B", [2, 2]), b"aad")
    assert fc.decrypt(key, env4, b"aad") == b"abcd"


# Bug 8: world list skips non-UTF-8 .db filenames.

def test_cmd_list_skips_non_utf8_db_name(tmp_path, capsys):
    w = World("good", dir=tmp_path)
    w.update({"x": 1})
    bad = os.path.join(os.fsencode(tmp_path), b"bad\xff.db")
    with open(bad, "wb") as fh:
        fh.write(b"not sqlite")
    assert cli._is_world_db(cli.Path(os.fsdecode(bad))) is False
    assert cli.cmd_list(_args(dir=str(tmp_path))) == 0
    assert json.loads(capsys.readouterr().out) == ["good"]


# Bug 9: export refuses the db-journal sidecar.

def test_export_refuses_db_journal(tmp_path):
    w = World("w", dir=tmp_path)
    w.update({"x": 1})
    journal = tmp_path / "w.db-journal"
    journal.write_text("JOURNALDATA")
    with pytest.raises(ValueError):
        cli.cmd_export(
            _args(name="w", dir=str(tmp_path), file=str(journal))
        )
    assert journal.read_text() == "JOURNALDATA"


# Bug 10: redaction seq type validation matches proposal().

@pytest.mark.parametrize("bad_seq", [True, "1", 1.0, None])
def test_redaction_seq_type_validation(tmp_path, bad_seq):
    w = World("w", dir=tmp_path)
    w.update_encrypted(MASTER, {"secret": "s"}, ["secret"])
    with pytest.raises(TypeError):
        w.redaction_status(bad_seq, "secret")
    with pytest.raises(TypeError):
        w.redact(bad_seq, "secret", MASTER)
    assert w.redaction_status(999, "secret") == "not-encrypted"
    assert w.redaction_status(1, "secret") == "active"
