"""Day 32 probe A regressions: confirmed adversarial findings."""

import sqlite3

import pytest

from world.core import World
from world.ed25519 import create_keypair


def _tamper_state(world, seq, state_text):
    cx = sqlite3.connect(world.path)
    try:
        cx.execute("UPDATE versions SET state = ? WHERE seq = ?", (state_text, seq))
        cx.commit()
    finally:
        cx.close()


def test_tip_and_checkpoint_verify_row_content_not_stored_hash(tmp_path):
    w = World("w1", dir=str(tmp_path))
    w.update({"balance": 100}, actor="alice")
    w.checkpoint("cp")
    key = b"k" * 32
    tip = w.sign_tip(key)
    sk, pk = create_keypair()
    tip_ed = w.sign_tip_ed25519(sk)
    sk2, _pk2 = create_keypair()
    cert = w.rotate_ed25519(sk, sk2)
    assert w.verify_tip(key, tip)
    assert w.verify_tip_ed25519(pk, tip_ed)
    assert w.verify_rotation_ed25519(pk, cert)

    # Stored hash column untouched; only the state content changes.
    _tamper_state(w, 1, '{"balance":999999}')
    assert w.verify() is False
    assert w.verify_tip(key, tip) is False
    assert w.verify_tip_ed25519(pk, tip_ed) is False
    assert w.verify_rotation_ed25519(pk, cert) is False
    with pytest.raises(Exception):
        w.state(checkpoint="cp")
    with pytest.raises(Exception):
        w.resume("cp")
    assert w.version == 1
    assert len(w.history()) == 1


def test_tip_verify_catches_earlier_row_tamper(tmp_path):
    w = World("w2", dir=str(tmp_path))
    w.update({"n": 1})
    w.update({"n": 2})
    key = b"k" * 32
    tip = w.sign_tip(key)
    _tamper_state(w, 1, '{"n":999}')
    assert w.verify_tip(key, tip) is False


def _export(tmp_path, name="srcw"):
    import os

    from world import cli

    src = tmp_path / "src"
    w = World(name, dir=str(src))
    w.update({"balance": 100}, actor="alice")
    w.update({"balance": 200}, actor="alice")
    w.checkpoint("cp")
    exp = tmp_path / "exp.jsonl"
    assert cli.main(["--dir", str(src), "export", name, "--file", str(exp)]) == 0
    return exp


def test_import_refuses_tampered_export_state(tmp_path):
    import json

    from world import cli

    exp = _export(tmp_path)
    lines = [json.loads(line) for line in exp.read_text().splitlines()]
    for row in lines:
        if row.get("status") == "COMMITTED" and row.get("seq") == 1:
            row["state"] = {"balance": 999999}
    bad = tmp_path / "bad.jsonl"
    bad.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    dst = tmp_path / "dst"
    assert cli.main(["--dir", str(dst), "import", "dstw", "--file", str(bad)]) != 0
    assert World("dstw", dir=str(dst)).version == 0
    assert World("dstw", dir=str(dst)).history() == []


def test_import_refuses_tampered_export_actor_and_dropped_hash(tmp_path):
    import json

    from world import cli

    exp = _export(tmp_path)
    lines = [json.loads(line) for line in exp.read_text().splitlines()]
    for row in lines:
        if row.get("status") == "COMMITTED":
            row["actor"] = "mallory"
    bad = tmp_path / "bad2.jsonl"
    bad.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    dst = tmp_path / "dst2"
    assert cli.main(["--dir", str(dst), "import", "dstw", "--file", str(bad)]) != 0
    assert World("dstw", dir=str(dst)).history() == []

    lines = [json.loads(line) for line in exp.read_text().splitlines()]
    for row in lines:
        if row.get("status") == "COMMITTED":
            row.pop("hash", None)
            row["state"] = {"balance": 999999}
    bad3 = tmp_path / "bad3.jsonl"
    bad3.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    dst3 = tmp_path / "dst3"
    assert cli.main(["--dir", str(dst3), "import", "dstw", "--file", str(bad3)]) != 0
    assert World("dstw", dir=str(dst3)).history() == []


def test_reimport_same_export_does_not_duplicate_history(tmp_path):
    from world import cli

    import json

    exp = _export(tmp_path)
    # No checkpoint line: checkpoints already refuse a second import,
    # plain row exports duplicated history instead.
    plain = tmp_path / "plain.jsonl"
    plain.write_text(
        "\n".join(
            line
            for line in exp.read_text().splitlines()
            if json.loads(line).get("type") != "checkpoint"
        )
        + "\n"
    )
    exp = plain
    dst = tmp_path / "dst"
    assert cli.main(["--dir", str(dst), "import", "dstw", "--file", str(exp)]) == 0
    first = World("dstw", dir=str(dst)).history()
    # Idempotent: second import succeeds but appends nothing.
    rc = cli.main(["--dir", str(dst), "import", "dstw", "--file", str(exp)])
    assert rc == 0
    assert World("dstw", dir=str(dst)).history() == first


def test_idempotency_race_rejudges_against_moved_state(tmp_path):
    import threading

    from world.core import InvariantViolation
    from world.invariants import monotonic

    entered = threading.Event()
    release = threading.Event()
    armed = {"on": False}

    def gate(old, new):
        if armed["on"] and new.get("x") == 5:
            entered.set()
            release.wait(5)

    d = str(tmp_path)
    w = World("w", dir=d, invariants=[gate, monotonic("x")])
    assert w.update({"x": 5}, idempotency_key="K") == 1
    armed["on"] = True
    result = {}

    def retry():
        try:
            result["seq"] = World("w", dir=d, invariants=[gate, monotonic("x")]).update(
                {"x": 5}, idempotency_key="K"
            )
        except Exception as e:  # noqa: BLE001 - asserted below
            result["err"] = e

    t = threading.Thread(target=retry)
    t.start()
    assert entered.wait(5)
    armed["on"] = False
    assert World("w", dir=d, invariants=[monotonic("x")]).update({"x": 10}) == 2
    release.set()
    t.join(5)
    assert not t.is_alive()
    # Sequential equivalent rejects and records REJECTED evidence;
    # the racing retry must do the same, not dedupe past judgment.
    assert isinstance(result.get("err"), InvariantViolation)
    history = World("w", dir=d).history()
    assert [(h["seq"], h["status"]) for h in history] == [
        (1, "COMMITTED"),
        (2, "COMMITTED"),
        (3, "REJECTED"),
    ]
<<<<<<< HEAD


def test_idempotency_payload_includes_actor_and_note(tmp_path):
    from world.core import IdempotencyConflictError

    w = World("wi", dir=str(tmp_path))
    assert w.update({"x": 1}, actor="alice", note="first", idempotency_key="K") == 1
    # Identical replay still dedupes.
    assert w.update({"x": 1}, actor="alice", note="first", idempotency_key="K") == 1
    # Same state under a different actor or note is a different
    # payload: returning seq 1 silently drops the attribution.
    with pytest.raises(IdempotencyConflictError):
        w.update({"x": 1}, actor="mallory", note="first", idempotency_key="K")
    with pytest.raises(IdempotencyConflictError):
        w.update({"x": 1}, actor="alice", note="second", idempotency_key="K")
    with pytest.raises(IdempotencyConflictError):
        w.update({"x": 1}, actor=None, note="first", idempotency_key="K")
    assert len(w.history()) == 1


def test_scoped_invariants_not_bypassed_by_parent_restructure(tmp_path):
    from world.core import InvariantViolation
    from world.invariants import monotonic, no_negative, type_stable

    # monotonic(a.b): 10 -> {"a": [0]} -> 0 bridged a decrease because
    # the list parent made a.b unresolvable for one step.
    w = World("wm", dir=str(tmp_path), invariants=[monotonic("a.b")])
    assert w.update({"a": {"b": 10}}) == 1
    with pytest.raises(InvariantViolation):
        w.update({"a": [0]})
    with pytest.raises(InvariantViolation):
        w.update({"a": 0})
    with pytest.raises(InvariantViolation):
        w.update({"a": [{"b": 99}]})
    # Plain removal of the field stays ignored (documented), and a
    # genuine increase still passes.
    assert w.update({"a": {"b": 10}}) > 1
    assert w.update({"other": 1}) > 1

    # no_negative(a.b): a negative hidden one list level down.
    w2 = World("wn", dir=str(tmp_path), invariants=[no_negative("a.b")])
    w2.update({"a": {"b": 1}})
    with pytest.raises(InvariantViolation):
        w2.update({"a": [{"b": -100}]})
    with pytest.raises(InvariantViolation):
        w2.update({"a": [[{"b": -1}]]})
    # A different key under the list is not a.b and stays allowed.
    w2.update({"a": [{"c": -100}]})

    # type_stable(a.b): restructuring the parent hid a kind change.
    w3 = World("wt", dir=str(tmp_path), invariants=[type_stable("a.b")])
    w3.update({"a": {"b": 10}})
    with pytest.raises(InvariantViolation):
        w3.update({"a": [0]})
    with pytest.raises(InvariantViolation):
        w3.update({"a": [{"b": "x"}]})
    with pytest.raises(InvariantViolation):
        w3.update({"a": "x"})
    assert w3.update({"a": {"b": 11}}) > 1


def test_envelope_aad_binds_structural_path_not_dotted_string(tmp_path):
    from world import fieldcrypto

    master = b"m" * 32
    w = World("w", dir=str(tmp_path))
    w.update_encrypted(
        master,
        {"a": {"b": "secret"}, "items": [{"secret": "s2"}]},
        ["a.b", "items.0.secret"],
    )
    st = w.state()
    assert w.decrypt_fields(master, st) == {
        "a": {"b": "secret"},
        "items": [{"secret": "s2"}],
    }
    # Nested a.b transplanted under a literal "a.b" key: same dotted
    # string, different structural path. Must not decrypt.
    with pytest.raises(fieldcrypto.DecryptionError):
        w.decrypt_fields(master, {"a.b": st["a"]["b"]})
    # List index transplanted to a numeric dict key, and back.
    env2 = st["items"][0]["secret"]
    with pytest.raises(fieldcrypto.DecryptionError):
        w.decrypt_fields(master, {"items": {"0": {"secret": env2}}})
    w2 = World("w2", dir=str(tmp_path))
    w2.update_encrypted(master, {"items": {"0": {"secret": "s3"}}}, ["items.0.secret"])
    env3 = w2.state()["items"]["0"]["secret"]
    assert w2.decrypt_fields(master, w2.state())["items"]["0"]["secret"] == "s3"
    with pytest.raises(fieldcrypto.DecryptionError):
        w2.decrypt_fields(master, {"items": [{"secret": env3}]})


def test_planted_versions_table_without_pk_refused(tmp_path):
    import os

    from world.core import _canonical, _genesis_prev_hash, _row_hash

    # A versions table planted before first open, with no primary
    # key and no status CHECK: duplicate seq rows both verify
    # against the chain, so history() shows two seq-1 rows and
    # state() silently picks one. Schema validation must refuse
    # the table definition itself, fail closed.
    path = os.path.join(str(tmp_path), "w.db")
    cx = sqlite3.connect(path)
    cx.execute(
        "CREATE TABLE versions (seq INTEGER, timestamp TEXT, actor TEXT,"
        " note TEXT, state TEXT, status TEXT, prev_hash TEXT, hash TEXT)"
    )
    prev = _genesis_prev_hash("w")
    for state in ({"balance": 100}, {"balance": 999999}):
        text = _canonical(state)
        h = _row_hash(
            prev_hash=prev,
            seq=1,
            timestamp="2026-01-01T00:00:00+00:00",
            actor="alice",
            note="",
            status="COMMITTED",
            state_text=text,
        )
        cx.execute(
            "INSERT INTO versions VALUES"
            " (1,'2026-01-01T00:00:00+00:00','alice','',?,'COMMITTED',?,?)",
            (text, prev, h),
        )
        prev = h
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="schema"):
        World("w", dir=str(tmp_path))


def test_planted_core_table_variants_refused(tmp_path):
    # Same columns and PK, but the status CHECK is gone: a planted
    # status value would be neither COMMITTED nor REJECTED.
    d1 = tmp_path / "a"
    d1.mkdir()
    cx = sqlite3.connect(d1 / "w.db")
    cx.execute(
        "CREATE TABLE versions (seq INTEGER PRIMARY KEY, timestamp TEXT"
        " NOT NULL, actor TEXT, note TEXT NOT NULL DEFAULT '', state TEXT"
        " NOT NULL, status TEXT NOT NULL DEFAULT 'COMMITTED',"
        " prev_hash TEXT NOT NULL, hash TEXT NOT NULL)"
    )
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="schema"):
        World("w", dir=str(d1))

    # field_keys without its primary key: duplicate escrow rows for
    # one key_id, redaction deleting one copy leaves the other.
    d2 = tmp_path / "b"
    d2.mkdir()
    cx = sqlite3.connect(d2 / "w.db")
    cx.execute(
        "CREATE TABLE field_keys (key_id TEXT, seq INTEGER, field TEXT"
        " NOT NULL, wrapped_key TEXT NOT NULL, key_fp TEXT NOT NULL,"
        " created_at TEXT NOT NULL)"
    )
    cx.commit()
    cx.close()
    with pytest.raises(ValueError, match="schema"):
        World("w", dir=str(d2))


def test_redact_field_scan_and_delete_are_atomic(tmp_path):
    import threading

    master = b"m" * 32
    d = str(tmp_path)
    w = World("w", dir=d)
    w.update_encrypted(master, {"secret": "old"}, ["secret"])

    # A concurrent writer commits a fresh encrypted secret after
    # redact_field's scan and before its delete. Scan and delete
    # must be one write transaction: the writer either lands
    # before the sweep (and is swept) or blocks until the sweep
    # commits (a genuinely new write after redaction). Landing
    # between scan and delete left a decryptable envelope behind
    # a successful receipt.
    orig = World._redact_keys
    writer_done = threading.Event()
    writer_result = {}
    order = []

    def writer():
        try:
            writer_result["seq"] = World("w", dir=d).update_encrypted(
                master, {"secret": "new"}, ["secret"]
            )
            order.append("writer")
        except Exception as e:  # noqa: BLE001 - asserted below
            writer_result["err"] = e
        finally:
            writer_done.set()

    def interleaved(self, items, master_key, **kw):
        t = threading.Thread(target=writer)
        t.start()
        # With scan and delete atomic, the writer blocks on the
        # write lock here; without, it commits in this window.
        writer_done.wait(2)
        order.append("delete")
        return orig(self, items, master_key, **kw)

    World._redact_keys = interleaved
    try:
        receipts = w.redact_field("secret", master)
    finally:
        World._redact_keys = orig
    assert writer_done.wait(10)
    assert "err" not in writer_result
    assert [r["seq"] for r in receipts] == [1]
    assert w.redaction_status(1, "secret") == "redacted"
    # The writer serialized after the delete, never before it
    # while escaping the sweep.
    assert order == ["delete", "writer"]
    assert writer_result["seq"] == 2


def test_sign_tip_rejects_short_hmac_key(tmp_path):
    w = World("w", dir=str(tmp_path))
    w.update({"x": 1})
    # A 1-byte HMAC key is brute-forceable offline from one signed
    # tip; signing must refuse keys under 16 bytes, and
    # verification must not accept them either.
    for bad in (b"x", b"short-key", "a-string-key", b"k" * 15):
        with pytest.raises(ValueError, match="16"):
            w.sign_tip(bad)
    tip = w.sign_tip(b"k" * 16)
    assert w.verify_tip(b"k" * 16, tip) is True
    assert w.verify_tip(b"x", tip) is False
    # A forged tip MACed with a 1-byte key does not verify even
    # when the MAC itself is correct for that weak key.
    import hashlib
    import hmac as hmac_mod

    forged = dict(tip)
    forged["sig"] = hmac_mod.new(
        b"x", f"w:{tip['seq']}:{tip['hash']}".encode(), hashlib.sha256
    ).hexdigest()
    forged["kid"] = hashlib.sha256(b"x").hexdigest()[:16]
    assert w.verify_tip(b"x", forged) is False


def test_store_field_keys_explicit_seq_linkage_validated(tmp_path):
    master = b"m" * 32
    w = World("wk", dir=str(tmp_path))
    state, records = w.encrypt_fields(master, {"secret": "s"}, ["secret"])
    # Bogus linkage: seq that does not exist, field that does not
    # hold this envelope. Escrow must refuse, not store a record
    # claiming a version/field relationship that is false.
    bogus = [dict(records[0], field="other.field")]
    with pytest.raises(ValueError, match="seq|field|envelope"):
        w.store_field_keys(bogus, seq=999999)
    assert w.field_keys() == []
    seq = w.update(state)
    with pytest.raises(ValueError, match="seq|field|envelope"):
        w.store_field_keys(bogus, seq=seq)
    with pytest.raises(ValueError, match="seq|field|envelope"):
        w.store_field_keys(records, seq=999999)
    assert w.field_keys() == []
    # Correct linkage stores and decrypts.
    w.store_field_keys(records, seq=seq)
    assert w.decrypt_fields(master, w.state()) == {"secret": "s"}
    # Record-carried seq is provenance from the source world when
    # copying escrow: a seq that does not exist here is a foreign
    # tag, but one that exists here must actually link.
    other = World("other", dir=str(tmp_path))
    other.update({"n": 1})
    with pytest.raises(ValueError, match="seq|field|envelope"):
        other.store_field_keys(w.field_keys())
    empty = World("empty", dir=str(tmp_path))
    empty.store_field_keys(w.field_keys())
    assert len(empty.field_keys()) == 1


def test_storage_dir_and_db_are_private(tmp_path):
    import os
    import stat

    old_umask = os.umask(0o022)
    try:
        store = tmp_path / "store"
        w = World("w4", dir=str(store))
        w.update({"secret": "plain"})
        # The database holds plaintext state and wrapped key
        # material; a world-readable dir/db (755/644 under a
        # default umask) exposes both to every local user.
        assert stat.S_IMODE(os.stat(store).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(w.path).st_mode) == 0o600
        for suffix in ("-wal", "-shm"):
            sidecar = str(w.path) + suffix
            if os.path.exists(sidecar):
                assert stat.S_IMODE(os.stat(sidecar).st_mode) == 0o600
        # Reopening a pre-existing world-readable database
        # tightens it instead of leaving the exposure in place.
        os.chmod(w.path, 0o644)
        os.chmod(store, 0o755)
        World("w4", dir=str(store))
        assert stat.S_IMODE(os.stat(store).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(w.path).st_mode) == 0o600
    finally:
        os.umask(old_umask)


def test_update_many_judges_the_document_it_commits(tmp_path):
    # An invariant mutating a later batch item through a closure
    # alias: item 2 was judged as {"x": 999} while the committed
    # text, canonicalized before judging, said {"x": 1}. The
    # judged document must be the committed document.
    s2 = {"x": 1}
    seen = []

    def evil(old, new):
        if new.get("x") == 0:
            s2["x"] = 999

    def record(old, new):
        seen.append((dict(old), dict(new)))

    w = World("w", dir=str(tmp_path), invariants=[evil, record])
    assert w.update_many([{"x": 0}, s2]) == [1, 2]
    assert seen == [({}, {"x": 0}), ({"x": 0}, {"x": 1})]
    assert w.state(version=2) == {"x": 1}

    # Same aliasing through plain update: the caller's dict
    # mutated during judging must not change what was judged.
    s3 = {"x": 5}
    seen2 = []

    def evil2(old, new):
        s3["x"] = 777

    def record2(old, new):
        seen2.append(dict(new))

    w2 = World("w2", dir=str(tmp_path), invariants=[evil2, record2])
    assert w2.update(s3) == 1
    assert seen2 == [{"x": 5}]
    assert w2.state() == {"x": 5}
=======
>>>>>>> parent of 7a6c985 (test(core): idempotency payload must include actor and note)


def test_idempotent_retry_by_successor_actor_dedupes(tmp_path):
    # A successor agent retrying after a lost acknowledgement is
    # the core handoff case: same key and state must return the
    # original seq even though actor and note differ. Attribution
    # stays with the first writer in history, which is accurate.
    w = World("w", dir=tmp_path)
    seq = w.update({"x": 1}, actor="agent-a", note="first", idempotency_key="K")
    retry = w.update({"x": 1}, actor="agent-b", note="retry", idempotency_key="K")
    assert retry == seq
    assert [row["actor"] for row in w.history()] == ["agent-a"]
