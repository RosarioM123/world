"""Per-field encryption and cryptographic redaction.

Encrypted fields are opaque in the database (unreadable without the
master key); redaction crypto-shreds the field's data key so even the
master key cannot recover it, while the hash chain (over ciphertext)
stays verifiable throughout.
"""

import json
import sqlite3

import pytest

from world import ConflictError, RedactedError, World, fieldcrypto
from world.core import _deepcopy_state


def _run_without_raw_recursion(fn):
    """Run fn(); return (result, None), or (None, "recursed").

    Test-design note, as in test_world_invariants.py: pytest's
    recursionindex() compares every traceback frame's f_locals, and
    each frame here holds a 1200-deep document, so formatting a deep
    traceback spins for minutes. Deep tests catch RecursionError,
    record a flag, and fail with a short message outside the except
    block.
    """
    try:
        return fn(), None
    except RecursionError:
        return None, "recursed"


def _deep_equal(a, b):
    """Iterative deep equality for JSON-shaped data.

    Day 28 19:00: ``==`` on dicts recurses per level, so comparing
    two 1200-deep states trips the Python recursion limit on 3.11
    (``RecursionError: maximum recursion depth exceeded in
    comparison``) even though the code under test never recursed.
    This helper compares with an explicit stack instead. A visited
    set of id-pairs keeps cyclic structures terminating.
    """
    stack = [(a, b)]
    seen = set()
    while stack:
        x, y = stack.pop()
        if isinstance(x, dict) and isinstance(y, dict):
            if set(x) != set(y):
                return False
            pair = (id(x), id(y))
            if pair in seen:
                continue
            seen.add(pair)
            stack.extend((x[k], y[k]) for k in x)
        elif isinstance(x, list) and isinstance(y, list):
            if len(x) != len(y):
                return False
            pair = (id(x), id(y))
            if pair in seen:
                continue
            seen.add(pair)
            stack.extend(zip(x, y))
        elif type(x) is not type(y) or x != y:
            return False
    return True


def _deep_state_with_secret(depth):
    """A state nested ``depth`` levels deep with an encrypted field
    at the bottom; returns (state, dot-path of the secret field)."""
    doc: dict = {"secret": "s3cr3t"}
    for _ in range(depth):
        doc = {"a": doc}
    return doc, ".".join(["a"] * depth + ["secret"])


MASTER = b"master-key-32-bytes-for-tests-0000"
WRONG = b"wrong-master-key-32-bytes-0000000"


def _sql(w, stmt, params=()):
    cx = sqlite3.connect(w.path)
    try:
        return cx.execute(stmt, params).fetchall()
    finally:
        cx.close()


def test_encrypt_decrypt_roundtrip(tmp_path):
    w = World("vault", dir=str(tmp_path))
    state = {"user": "ada", "payment": {"card": "4111-1111", "cvv": "123"}}
    seq = w.update_encrypted(MASTER, state, ["payment.card", "payment.cvv"])
    assert seq == 1
    stored, _ = w.read()
    # Ciphertext in the DB, plaintext nowhere.
    assert fieldcrypto.is_envelope(stored["payment"]["card"])
    assert stored["user"] == "ada"
    raw = _sql(w, "SELECT state FROM versions")[0][0]
    # The plaintext check must use the quoted JSON string form: the
    # unquoted substring "123" also occurs by chance in the random
    # hex key fingerprints and base64 ciphertext (measured 3 hits in
    # 300 roundtrips, 2026-12-05), which made this test flake about
    # 1% of runs. A quoted '"123"' can only appear if the plaintext
    # string itself was stored, because neither hex nor base64
    # contains a quote character.
    assert '"4111-1111"' not in raw and '"123"' not in json.dumps(stored["payment"])
    assert w.verify()
    # Decrypt restores the exact original values and types.
    back = w.decrypt_fields(MASTER, stored)
    assert back == state


def test_unreadable_without_key(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"secret": "s3cr3t"}, ["secret"])
    stored, _ = w.read()
    env = stored["secret"]
    # New envelopes are v3 (normalized master); v2/v1 stay decryptable.
    assert env["__enc"] == "world-enc-v3"
    # No key: the envelope is opaque base64; the secret is not recoverable
    # from the database bytes.
    blob = bytes.fromhex(_sql(w, "SELECT hex(state) FROM versions")[0][0]).decode(
        "utf-8", "replace"
    )
    assert "s3cr3t" not in blob


def test_wrong_key_fails_authentication(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"secret": "s3cr3t"}, ["secret"])
    stored, _ = w.read()
    with pytest.raises(fieldcrypto.DecryptionError):
        w.decrypt_fields(WRONG, stored)


def test_tampered_envelope_rejected(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"secret": "s3cr3t"}, ["secret"])
    stored, _ = w.read()
    env = stored["secret"]
    ct = bytearray(fieldcrypto._unb64(env["ct"]))
    ct[0] ^= 0xFF
    env["ct"] = fieldcrypto._b64(bytes(ct))
    with pytest.raises(fieldcrypto.DecryptionError):
        w.decrypt_fields(MASTER, stored)
    # verify() still sees the *stored* chain as intact (we only mutated
    # our in-memory copy).
    assert w.verify()


def test_envelope_transplant_rejected(tmp_path):
    other = World("other", dir=str(tmp_path / "o"))
    state, records = other.encrypt_fields(MASTER, {"secret": "s3cr3t"}, ["secret"])
    other.store_field_keys(records)
    w = World("vault", dir=str(tmp_path / "v"))
    # Copy the escrow row so only the AAD binding is under test.
    w.store_field_keys(records)
    # The AAD binds the world name: another world's envelope fails here.
    with pytest.raises(fieldcrypto.DecryptionError):
        w.decrypt_fields(MASTER, state)
    # And in the world it was made for, it decrypts fine.
    assert other.decrypt_fields(MASTER, state)["secret"] == "s3cr3t"


def test_verify_survives_encryption_and_redaction(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"a": 1, "ssn": "000-00-0000"}, ["ssn"])
    w.update({"a": 2})
    assert w.verify()
    receipt = w.redact(1, "ssn", MASTER)
    assert receipt["field"] == "ssn" and receipt["seq"] == 1
    # The chain is over ciphertext: redaction needs no rewrite.
    assert w.verify()
    assert w.version == 2


def test_redaction_makes_field_unrecoverable(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"ssn": "000-00-0000"}, ["ssn"])
    assert w.redaction_status(1, "ssn") == "active"
    receipt = w.redact(1, "ssn", MASTER)
    assert w.redaction_status(1, "ssn") == "redacted"
    stored, _ = w.read()
    with pytest.raises(RedactedError) as ei:
        w.decrypt_fields(MASTER, stored)
    assert ei.value.key_id == receipt["key_id"]
    assert ei.value.field == "ssn"
    # Receipt is verifiable: the envelope's key fingerprint matches, and
    # no key row remains.
    assert receipt["key_fp"] == stored["ssn"]["key_fp"]
    rows = _sql(
        w, "SELECT key_id FROM field_keys WHERE key_id = ?", (receipt["key_id"],)
    )
    assert rows == []


def test_redact_requires_master_key(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"ssn": "000-00-0000"}, ["ssn"])
    with pytest.raises(fieldcrypto.DecryptionError):
        w.redact(1, "ssn", WRONG)
    # Nothing was deleted: the field still decrypts.
    assert w.redaction_status(1, "ssn") == "active"
    stored, _ = w.read()
    assert w.decrypt_fields(MASTER, stored)["ssn"] == "000-00-0000"


def test_redact_errors(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"ssn": "000-00-0000"}, ["ssn"])
    with pytest.raises(ValueError, match="not encrypted"):
        w.redact(1, "missing", MASTER)
    with pytest.raises(ValueError, match="no committed version"):
        w.redact(99, "ssn", MASTER)
    w.redact(1, "ssn", MASTER)
    with pytest.raises(RedactedError, match="already redacted"):
        w.redact(1, "ssn", MASTER)
    assert w.redaction_status(1, "nope") == "not-encrypted"


def test_redact_field_all_versions(tmp_path):
    w = World("vault", dir=str(tmp_path))
    for i in range(3):
        w.update_encrypted(MASTER, {"n": i, "ssn": f"000-00-000{i}"}, ["ssn"])
    receipts = w.redact_field("ssn", MASTER)
    assert len(receipts) == 3
    assert {r["seq"] for r in receipts} == {1, 2, 3}
    for seq in (1, 2, 3):
        assert w.redaction_status(seq, "ssn") == "redacted"
    assert w.verify()


def test_redact_field_scans_in_one_connection(tmp_path, monkeypatch):
    # Perf regression (Prompt 8): the sweep used to open a fresh
    # connection and re-read the row for every seq (via proposal()),
    # so a no-hit sweep over N rows cost N connections (measured
    # 0.55 s over 2000 rows on 2026-12-05). The scan must stream the
    # states in one connection; only actual hits may pay for the
    # per-seq authorized redact() path.
    w = World("vault", dir=str(tmp_path))
    for i in range(30):
        w.update({"n": i, "ssn": f"plain-{i}"})
    w.update_encrypted(MASTER, {"n": 99, "ssn": "real"}, ["ssn"])
    calls = 0
    orig_connect = World._connect

    def counting(self):
        nonlocal calls
        calls += 1
        return orig_connect(self)

    monkeypatch.setattr(World, "_connect", counting)
    receipts = w.redact_field("ssn", MASTER)
    assert len(receipts) == 1
    # 1 scan connection + redact()'s own connections for the one hit
    # (envelope lookup + key read + delete) and nothing per miss.
    assert calls <= 5
    calls = 0
    assert w.redact_field("never-encrypted", MASTER) == []
    assert calls == 1


def test_redact_field_covers_rejected_rows(tmp_path):
    # C-2: redact_field used to stop at the latest COMMITTED version,
    # so a REJECTED row appended after it kept a decryptable envelope
    # while the receipt implied the field was shredded everywhere.
    from world import InvariantViolation
    from world.invariants import monotonic

    w = World("vault", dir=str(tmp_path), invariants=[monotonic("n")])
    w.update_encrypted(MASTER, {"n": 1, "ssn": "aaa"}, ["ssn"])
    with pytest.raises(InvariantViolation):
        w.update_encrypted(MASTER, {"n": 0, "ssn": "bbb"}, ["ssn"])
    receipts = w.redact_field("ssn", MASTER)
    assert {r["seq"] for r in receipts} == {1, 2}
    assert w.redaction_status(1, "ssn") == "redacted"
    assert w.redaction_status(2, "ssn") == "redacted"
    # The rejected attempt no longer decrypts; the chain still verifies.
    with pytest.raises(RedactedError):
        w.decrypt_fields(MASTER, w.proposal(2)["state"])
    assert w.verify()


def test_rejected_proposal_envelopes_stay_decryptable(tmp_path):
    from world import InvariantViolation
    from world.invariants import monotonic

    w = World("vault", dir=str(tmp_path), invariants=[monotonic("n")])
    w.update_encrypted(MASTER, {"n": 1, "ssn": "aaa"}, ["ssn"])
    with pytest.raises(InvariantViolation):
        w.update_encrypted(MASTER, {"n": 0, "ssn": "bbb"}, ["ssn"])
    # The REJECTED row's envelope decrypts: keys were escrowed first.
    # (Committed-only time travel excludes it; proposal() is the audit
    # path for rejected attempts.)
    rejected_state = w.proposal(2)["state"]
    assert w.decrypt_fields(MASTER, rejected_state)["ssn"] == "bbb"
    assert w.verify()


def test_conflicted_update_encrypted_keys_stay_decryptable(tmp_path, monkeypatch):
    """C-13: keys escrowed before a conflicting update stay decryptable.

    update_encrypted escrows the wrapped keys, then update raises
    ConflictError, so the seq-tagging step never runs. The key rows
    keep seq NULL (audit linkage only), but the envelopes in the
    attempted state still decrypt: lookup is by key_id, not seq.
    The failed update appends nothing.
    """
    w = World("vault", dir=str(tmp_path))
    w.update({"n": 0}, actor="seed")

    captured: dict[str, object] = {}

    def failing_update(self, state, **kw):
        captured["state"] = state
        raise ConflictError("simulated concurrent writer conflict")

    monkeypatch.setattr(World, "update", failing_update)
    with pytest.raises(ConflictError):
        w.update_encrypted(MASTER, {"n": 1, "ssn": "000-00-0000"}, ["ssn"])

    assert w.version == 1
    keys = w.field_keys()
    assert len(keys) == 1
    assert keys[0]["field"] == "ssn"
    assert keys[0]["seq"] is None
    attempted = captured["state"]
    assert isinstance(attempted, dict)
    assert w.decrypt_fields(MASTER, attempted)["ssn"] == "000-00-0000"
    assert w.verify()


def test_update_encrypted_refuses_idempotency_key(tmp_path):
    w = World("vault", dir=str(tmp_path))
    with pytest.raises(ValueError, match="idempotency_key"):
        w.update_encrypted(MASTER, {"a": 1}, [], idempotency_key="k")


def test_absent_and_already_encrypted_fields_skipped(tmp_path):
    w = World("vault", dir=str(tmp_path))
    state, records = w.encrypt_fields(MASTER, {"a": 1}, ["missing", "a.b"])
    assert state == {"a": 1} and records == []
    state2, records2 = w.encrypt_fields(MASTER, {"s": "x"}, ["s"])
    # Encrypting an envelope is a no-op (no double wrap).
    state3, records3 = w.encrypt_fields(MASTER, state2, ["s"])
    assert state3 == state2 and records3 == []
    assert len(records2) == 1


def test_list_nested_field_roundtrip(tmp_path):
    # C-8: fields nested in lists used to be silently skipped.
    w = World("vault", dir=str(tmp_path))
    state = {"items": [{"secret": "one"}, {"secret": "two"}], "plain": "x"}
    w.update_encrypted(MASTER, state, ["items.0.secret", "items.1.secret"])
    stored = w.state()
    assert stored["plain"] == "x"
    assert fieldcrypto.is_envelope(stored["items"][0]["secret"])
    assert fieldcrypto.is_envelope(stored["items"][1]["secret"])
    assert w.decrypt_fields(MASTER, stored) == state
    assert w.verify()


def test_list_nested_absent_index_skipped(tmp_path):
    w = World("vault", dir=str(tmp_path))
    state, records = w.encrypt_fields(
        MASTER,
        {"items": [{"secret": "x"}]},
        ["items.5.secret", "items.x.secret", "items.-1.secret"],
    )
    assert state == {"items": [{"secret": "x"}]} and records == []


def test_list_nested_decrypt_error_names_dot_path(tmp_path):
    # C-15: the field in the error must match the dot notation used by
    # encrypt_fields and redact_field, not the old "a[0].secret" form.
    # Tamper the envelope ciphertext (not the key) so the failure
    # surfaces at the envelope-decrypt step that names the field.
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"items": [{"secret": "x"}]}, ["items.0.secret"])
    stored, _ = w.read()
    env = stored["items"][0]["secret"]
    ct = bytearray(fieldcrypto._unb64(env["ct"]))
    ct[0] ^= 0xFF
    env["ct"] = fieldcrypto._b64(bytes(ct))
    with pytest.raises(fieldcrypto.DecryptionError, match=r"items\.0\.secret"):
        w.decrypt_fields(MASTER, stored)


def test_list_nested_redact_field(tmp_path):
    w = World("vault", dir=str(tmp_path))
    w.update_encrypted(MASTER, {"items": [{"secret": "x"}]}, ["items.0.secret"])
    receipts = w.redact_field("items.0.secret", MASTER)
    assert len(receipts) == 1 and receipts[0]["field"] == "items.0.secret"
    assert w.redaction_status(1, "items.0.secret") == "redacted"
    with pytest.raises(RedactedError) as exc:
        w.decrypt_fields(MASTER, w.state())
    assert exc.value.field == "items.0.secret"


# --- Day 11 (T-5): encryption negative paths --------------------------------


def test_encrypt_fields_short_master_key_rejected(tmp_path):
    # T-5: a master key under 16 bytes is refused up front, not used.
    w = World("vault", dir=str(tmp_path))
    with pytest.raises(ValueError, match="at least 16 bytes"):
        w.encrypt_fields(b"too-short", {"a": 1}, ["a"])


def test_store_field_keys_empty_is_noop(tmp_path):
    # T-5: storing no key records is a no-op, not an error.
    w = World("vault", dir=str(tmp_path))
    w.update({"a": 1})
    assert w.store_field_keys([]) is None
    assert w.field_keys() == []


def test_redact_field_skips_unencrypted_and_already_redacted(tmp_path):
    # T-5: redact_field walks every seq: a version with no envelope for
    # the field is skipped (ValueError path), and a second redaction
    # finds the key already shredded (RedactedError path) and returns
    # no receipts instead of raising.
    w = World("vault", dir=str(tmp_path))
    w.update({"n": 0})  # seq 1: no envelope for "ssn"
    w.update_encrypted(MASTER, {"n": 1, "ssn": "000-00-0001"}, ["ssn"])
    assert len(w.redact_field("ssn", MASTER)) == 1
    assert w.redact_field("ssn", MASTER) == []
    assert w.redact_field("never-encrypted", MASTER) == []
    assert w.verify()


@pytest.mark.parametrize(
    ("doc", "path", "exc"),
    [
        ({"a": {}}, "a.b.c", ValueError),  # intermediate part missing
        ({"a": [1]}, "a.x.c", ValueError),  # non-numeric part on a list
        ({"a": {"b": 1}}, "a.b.c.d", TypeError),  # traversal through a scalar
        ({"a": 1}, "a.b", TypeError),  # last part traverses a scalar
        ({"a": {}}, "a.b", ValueError),  # last part missing
        ({"a": [1]}, "a.5", ValueError),  # last index out of range
    ],
)
def test_set_path_rejects_bad_paths(doc, path, exc):
    # T-5: the _set_path error branches (missing parts, non-container
    # traversal, bad list indices) raise instead of corrupting state.
    from world.core import _set_path

    with pytest.raises(exc):
        _set_path(doc, path, 2)


def test_set_path_sets_dict_and_list_values():
    # T-5: the _set_path success branches (dict key, list index).
    from world.core import _set_path

    doc = {"a": {"b": 1}, "items": [1, 2]}
    _set_path(doc, "a.b", 9)
    _set_path(doc, "items.1", 8)
    assert doc == {"a": {"b": 9}, "items": [1, 8]}


def test_pinned_hash_column_migrated_on_open(tmp_path):
    # T-5: a database created before Prompt 3 F3a (no pinned_hash column
    # on checkpoints) gains the column when opened, and its checkpoints
    # keep serving (unpinned, as pre-F3a checkpoints do).
    w = World("vault", dir=str(tmp_path))
    w.update({"n": 1})
    w.checkpoint("cp1")
    cx = sqlite3.connect(w.path)
    try:
        cx.execute("ALTER TABLE checkpoints DROP COLUMN pinned_hash")
        cx.commit()
        cols = {r[1] for r in cx.execute("PRAGMA table_info(checkpoints)")}
    finally:
        cx.close()
    assert "pinned_hash" not in cols
    w2 = World("vault", dir=str(tmp_path))
    cols = {r[1] for r in _sql(w2, "PRAGMA table_info(checkpoints)")}
    assert "pinned_hash" in cols
    assert w2.state(checkpoint="cp1") == {"n": 1}
    assert [c["name"] for c in w2.checkpoints()] == ["cp1"]


def test_encrypt_decrypt_deep_state_no_recursion(tmp_path):
    # Day 28 13:00: a 1200-deep state commits through World.update,
    # so encrypt_fields and decrypt_fields must not recurse per
    # document level (copy.deepcopy and the decrypt walk both did).
    w = World("vault", dir=str(tmp_path))
    state, field = _deep_state_with_secret(1200)
    enc, problem = _run_without_raw_recursion(
        lambda: w.encrypt_fields(MASTER, state, [field])
    )
    assert problem is None, "encrypt_fields raised a raw RecursionError"
    assert enc is not None
    w.store_field_keys(enc[1])
    back, problem = _run_without_raw_recursion(lambda: w.decrypt_fields(MASTER, enc[0]))
    assert problem is None, "decrypt_fields raised a raw RecursionError"
    # Day 28 19:00: == would recurse per level and trip on 3.11;
    # compare the deep roundtrip iteratively instead.
    assert _deep_equal(back, state)


def test_decrypt_fields_deep_state_no_recursion(tmp_path):
    # Isolates the decrypt walk from encrypt_fields: the envelope is
    # built shallow at its own path (an envelope is AAD-bound to the
    # path it was encrypted at, so it cannot be transplanted deep),
    # while a sibling subtree nests 1200 levels with no envelopes.
    # The walk must descend that subtree without recursing.
    w = World("vault", dir=str(tmp_path))
    enc, recs = w.encrypt_fields(MASTER, {"secret": "s3cr3t"}, ["secret"])
    w.store_field_keys(recs)
    deep: dict = {"leaf": 1}
    for _ in range(1200):
        deep = {"a": deep}
    state = {"secret": enc["secret"], "deep": deep}
    back, problem = _run_without_raw_recursion(lambda: w.decrypt_fields(MASTER, state))
    assert problem is None, "decrypt_fields raised a raw RecursionError"
    assert back["secret"] == "s3cr3t"
    assert _deep_equal(back["deep"], deep)


def test_decrypt_fields_error_order_preserved(tmp_path):
    # The iterative walk must surface errors in the same traversal
    # order as the recursive walk did: depth-first, dict insertion
    # order, so the first bad field in that order is named. Each
    # envelope is transplanted to a different path than it was
    # encrypted at, so its AAD check fails and the error names the
    # path where the walk found it.
    w = World("vault", dir=str(tmp_path))
    enc_b, recs_b = w.encrypt_fields(MASTER, {"x": "1"}, ["x"])
    enc_a, recs_a = w.encrypt_fields(MASTER, {"y": "2"}, ["y"])
    w.store_field_keys(recs_b)
    w.store_field_keys(recs_a)
    state = {"b": enc_b["x"], "a": enc_a["y"]}
    with pytest.raises(fieldcrypto.DecryptionError) as excinfo:
        w.decrypt_fields(MASTER, state)
    assert "'b'" in str(excinfo.value)
    nested = {"z": {"y": enc_a["y"]}, "a": enc_b["x"]}
    with pytest.raises(fieldcrypto.DecryptionError) as excinfo:
        w.decrypt_fields(MASTER, nested)
    assert "'z.y'" in str(excinfo.value)


def test_decrypt_fields_restores_bare_list_element(tmp_path):
    # The old recursive walk checked envelopes only on dict values,
    # so an envelope sitting directly in a list was silently left
    # encrypted (verified by replaying the old walk). The iterative
    # walk decrypts it, so encrypt/decrypt roundtrips at any path.
    w = World("vault", dir=str(tmp_path))
    state = {"items": ["s3cr3t", "plain"]}
    enc, recs = w.encrypt_fields(MASTER, state, ["items.0"])
    w.store_field_keys(recs)
    assert w.decrypt_fields(MASTER, enc) == state


def test_deepcopy_state_deep_no_recursion():
    doc: dict = {"leaf": 1}
    for _ in range(1200):
        doc = {"a": doc}
    result, problem = _run_without_raw_recursion(lambda: _deepcopy_state(doc))
    assert problem is None, "_deepcopy_state raised a raw RecursionError"
    assert _deep_equal(result, doc)
    assert result is not doc


def test_deep_equal_iterative():
    # Day 28 19:00: the helper must agree with == on shallow data,
    # catch differences at the top and at the bottom of a 1200-deep
    # structure, and survive a 20000-deep comparison, where == itself
    # raises RecursionError even on this interpreter (probed).
    assert _deep_equal({"a": [1, {"b": 2}]}, {"a": [1, {"b": 2}]})
    assert not _deep_equal({"a": 1}, {"a": 2})
    assert not _deep_equal({"a": 1}, {"a": 1, "b": 2})
    assert not _deep_equal([1, 2], [1, 3])
    assert not _deep_equal({"a": 1}, [("a", 1)])
    assert not _deep_equal(1, True)
    doc: dict = {"leaf": 1}
    for _ in range(1200):
        doc = {"a": doc}
    assert _deep_equal(doc, _deepcopy_state(doc))
    bottom = _deepcopy_state(doc)
    node = bottom
    for _ in range(1200):
        node = node["a"]
    node["leaf"] = 2
    assert not _deep_equal(doc, bottom)
    top = _deepcopy_state(doc)
    top["a"] = {"leaf": 9}
    assert not _deep_equal(doc, top)
    very_deep: dict = {"leaf": 1}
    for _ in range(20000):
        very_deep = {"a": very_deep}
    assert _deep_equal(very_deep, _deepcopy_state(very_deep))


def test_deep_equal_handles_cycles():
    a: dict = {}
    a["self"] = a
    b: dict = {}
    b["self"] = b
    assert _deep_equal(a, b)
    c: dict = {"self": {}}
    assert not _deep_equal(a, c)


def test_deepcopy_state_preserves_shared_identity():
    shared = {"x": 1}
    doc = {"a": shared, "b": shared, "c": [shared]}
    out = _deepcopy_state(doc)
    assert out["a"] is out["b"] is out["c"][0]
    assert out["a"] == {"x": 1} and out["a"] is not shared
    out["a"]["x"] = 2
    assert doc["a"]["x"] == 1


def test_deepcopy_state_handles_cycle():
    doc: dict = {}
    doc["self"] = doc
    out = _deepcopy_state(doc)
    assert out["self"] is out


def test_update_encrypted_deep_state_no_recursion(tmp_path):
    # End to end: encrypt and commit a deep state. Version-tolerant
    # like the Day 28 update test: on 3.11 _canonical trips first
    # with a clean ValueError; a raw RecursionError must never
    # escape on any version.
    w = World("vault", dir=str(tmp_path))
    state, field = _deep_state_with_secret(1200)

    def _run():
        try:
            return ("ok", w.update_encrypted(MASTER, state, [field]), None)
        except RecursionError:
            return ("recursed", None, None)
        except ValueError as e:
            return ("value-error", None, str(e))

    outcome, seq, detail = _run()
    assert outcome != "recursed", "raw RecursionError escaped update_encrypted"
    if outcome == "value-error":
        assert "too deeply" in detail
        return
    assert seq == 1
    stored, _ = w.read()
    back, problem = _run_without_raw_recursion(lambda: w.decrypt_fields(MASTER, stored))
    assert problem is None, "decrypt_fields raised a raw RecursionError"
    assert _deep_equal(back, state)


def test_encrypt_overlap_check_scales_and_still_rejects(tmp_path, monkeypatch):
    """Overlap rejection must not be quadratic in the field count.

    8000 absent fields took 9.5 s in the pairwise check (measured
    2026-12-13); the sorted-adjacency check is milliseconds. The
    bound is generous (100x headroom) so it pins the complexity
    class, not the machine.
    """
    import time

    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    w = World("overlap-scale")
    fields = [f"absent{i}.x" for i in range(8000)]
    start = time.perf_counter()
    w.encrypt_fields(MASTER, {}, fields)
    assert time.perf_counter() - start < 2.0
    # Overlap anywhere in a large list is still caught, in any
    # order: ancestor after descendant, and exact duplicates.
    with pytest.raises(ValueError, match="overlap"):
        w.encrypt_fields(MASTER, {}, fields + ["absent7"])
    with pytest.raises(ValueError, match="overlap"):
        w.encrypt_fields(MASTER, {}, ["a.b.c", *fields, "a.b"])
    with pytest.raises(ValueError, match="overlap"):
        w.encrypt_fields(MASTER, {}, [*fields, "absent7.x"])
