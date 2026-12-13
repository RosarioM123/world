"""Super-hard 10pm probe batch B3: receipt store hardening.

Each section pins one probed failure mode: subclass receipts
poisoning the SQLite store, generated columns hiding from schema
validation, corrupt rows that are invisible or prune-immune, and
concurrent first open racing the WAL switch.
"""

from __future__ import annotations

import pytest

from world.receipts import (
    InMemoryReceiptStore,
    ReceiptConflictError,
    SqliteReceiptStore,
)


def _stores(tmp_path):
    return [
        InMemoryReceiptStore(),
        SqliteReceiptStore(tmp_path / "r.db"),
    ]


def _close(store):
    close = getattr(store, "close", None)
    if close is not None:
        close()


# --- Bug 9: one plain-copy snapshot of the caller's receipt --------


class _IdentityHashKey(str):
    __hash__ = object.__hash__  # type: ignore[assignment]


def _duplicate_key_receipt():
    # Two distinct key objects with the same string value coexist
    # because identity hashing defeats dict deduplication. The
    # canonical body then carries the key twice, which the stored
    # JSON parser rejects as ambiguous evidence.
    return {
        "idempotency_key": "k1",
        _IdentityHashKey("amt"): 1,
        _IdentityHashKey("amt"): 2,
    }


def test_duplicate_canonical_keys_rejected_before_any_store_write(tmp_path):
    for store in _stores(tmp_path):
        try:
            with pytest.raises(ValueError, match="duplicate"):
                store.record(_duplicate_key_receipt())
            # A failed record leaves nothing behind in either store:
            # no permanently corrupt row, no poisoned key.
            assert len(store) == 0
            assert store.get("k1") is None
            assert store.record({"idempotency_key": "k1", "amt": 1}) == {
                "idempotency_key": "k1",
                "amt": 1,
            }
        finally:
            _close(store)


def test_duplicate_canonical_keys_nested_rejected(tmp_path):
    receipt = {
        "idempotency_key": "k1",
        "detail": {_IdentityHashKey("amt"): 1, _IdentityHashKey("amt"): 2},
    }
    for store in _stores(tmp_path):
        try:
            with pytest.raises(ValueError, match="duplicate"):
                store.record(receipt)
            assert len(store) == 0
            assert store.get("k1") is None
        finally:
            _close(store)


class _LyingDict(dict):
    """items() disagrees with the underlying storage after call one."""

    def __init__(self):
        super().__init__(idempotency_key="k1", amt=1)
        self.calls = 0

    def items(self):
        self.calls += 1
        if self.calls <= 1:
            return [("idempotency_key", "k1"), ("amt", 1)]
        return [("idempotency_key", "other"), ("amt", 999)]


def test_lying_dict_items_cannot_split_validation_from_storage(tmp_path):
    for store in _stores(tmp_path):
        try:
            stored = store.record(_LyingDict())
            # Validation, canonicalization, and storage all describe
            # the same single snapshot, filed under its own key.
            assert stored == {"idempotency_key": "k1", "amt": 1}
            assert store.get("k1") == {"idempotency_key": "k1", "amt": 1}
            assert store.get("other") is None
            assert len(store) == 1
        finally:
            _close(store)


class _LyingNestedDict(dict):
    def items(self):
        return [("amt", 999)]


class _LyingList(list):
    def __iter__(self):
        return iter([999])


def test_nested_subclass_containers_snapshot_from_real_storage(tmp_path):
    receipt = {
        "idempotency_key": "k1",
        "detail": _LyingNestedDict(amt=1),
        "trail": _LyingList([1, 2]),
    }
    # _LyingNestedDict(amt=1) stores amt=1; items() claims 999.
    for store in _stores(tmp_path):
        try:
            stored = store.record(receipt)
            assert stored == {
                "idempotency_key": "k1",
                "detail": {"amt": 1},
                "trail": [1, 2],
            }
            assert store.get("k1") == stored
        finally:
            _close(store)


class _LyingStr(str):
    def __str__(self):
        return "lying"


class _LyingInt(int):
    def __int__(self):
        return 999

    def __index__(self):
        return 999


class _LyingFloat(float):
    def __float__(self):
        return 999.0


def test_scalar_subclasses_stored_as_plain_values(tmp_path):
    receipt = {
        "idempotency_key": _LyingStr("k1"),
        "note": _LyingStr("real"),
        "amt": _LyingInt(5),
        "ratio": _LyingFloat(1.5),
    }
    for store in _stores(tmp_path):
        try:
            stored = store.record(receipt)
            assert stored == {
                "idempotency_key": "k1",
                "note": "real",
                "amt": 5,
                "ratio": 1.5,
            }
            assert type(stored["amt"]) is int
            assert type(stored["ratio"]) is float
            assert type(stored["note"]) is str
            assert store.get("k1") == stored
            assert store.get(_LyingStr("k1")) == stored
            # A plain replay is identical, not a conflict.
            assert store.record(
                {
                    "idempotency_key": "k1",
                    "note": "real",
                    "amt": 5,
                    "ratio": 1.5,
                }
            ) == stored
            with pytest.raises(ReceiptConflictError):
                store.record({"idempotency_key": "k1", "amt": 6})
        finally:
            _close(store)


# --- Bug 10: generated/hidden columns hide from table_info ---------


def _plant_schema(tmp_path, ddl):
    import sqlite3

    path = tmp_path / "r.db"
    conn = sqlite3.connect(str(path))
    conn.execute(ddl)
    conn.commit()
    conn.close()
    return path


@pytest.mark.parametrize(
    "ddl",
    [
        # Generated virtual column whose expression errors on
        # legitimate keys (bad JSON path, ESCAPE length), exactly
        # like a CHECK constraint rejecting valid receipts.
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
            "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL, "
            "x TEXT GENERATED ALWAYS AS "
            "(json_extract(receipt_json, idempotency_key)) VIRTUAL)"
        ),
        # Generated stored column amplifying every row.
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
            "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL, "
            "x TEXT GENERATED ALWAYS AS "
            "(printf('%.*c', 1000000, 'x')) STORED)"
        ),
        # A generated column standing in for a real one: the
        # visible shape matches, but writes cannot set it.
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
            "receipt_json TEXT GENERATED ALWAYS AS ('{}') VIRTUAL, "
            "recorded_at REAL NOT NULL)"
        ),
    ],
)
def test_generated_columns_rejected_at_open(tmp_path, ddl):
    path = _plant_schema(tmp_path, ddl)
    with pytest.raises(ValueError, match="generated|hidden"):
        SqliteReceiptStore(path)


# --- Bug 17: corrupt rows invisible, prune-immune, wrong error ----

_OLD_SCHEMA = (
    "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
    "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL)"
)


def _plant_rows(tmp_path, rows):
    import sqlite3

    path = tmp_path / "r.db"
    conn = sqlite3.connect(str(path))
    conn.execute(_OLD_SCHEMA)
    for row in rows:
        conn.execute("INSERT INTO receipts VALUES (?, ?, ?)", row)
    conn.commit()
    conn.close()
    return path


def _body(key, amt=1):
    return f'{{"idempotency_key":"{key}","amt":{amt}}}'


@pytest.mark.parametrize(
    "row",
    [
        # NULL and BLOB primary keys: counted by len, invisible to
        # get, and a later record for the embedded key duplicates
        # the evidence instead of conflicting with it.
        (None, _body("k0"), 0.0),
        (b"kblob", _body("kblob"), 0.0),
        # Invalid UTF-8 and unusable text keys.
        ("CASTKEY", _body("x"), 0.0),  # replaced below, see marker
        ("", _body(""), 0.0),
        (" padded ", _body(" padded "), 0.0),
        # recorded_at that prune can never reach: TEXT compares
        # greater than every number, Inf greater than every time.
        ("ktext", _body("ktext"), "not-a-time"),
        ("kinf", _body("kinf"), float("inf")),
        ("kninf", _body("kninf"), float("-inf")),
        ("kblobts", _body("kblobts"), b"0"),
        # Corrupt bodies.
        ("kblobbody", b"{}", 0.0),
        ("kmismatch", _body("other"), 0.0),
        ("kdup", '{"idempotency_key":"kdup","amt":1,"amt":2}', 0.0),
        ("kempty", '{"idempotency_key":"kempty"}', 0.0),
    ],
)
def test_corrupt_rows_rejected_at_open(tmp_path, row):
    import sqlite3

    if row[0] == "CASTKEY":
        path = tmp_path / "r.db"
        conn = sqlite3.connect(str(path))
        conn.execute(_OLD_SCHEMA)
        conn.execute(
            "INSERT INTO receipts VALUES (CAST(x'ff' AS TEXT), ?, 0)",
            (_body("x"),),
        )
        conn.commit()
        conn.close()
    else:
        path = _plant_rows(tmp_path, [row])
    with pytest.raises(ValueError, match="corrupt receipt"):
        SqliteReceiptStore(path)


def test_invalid_utf8_body_rejected_at_open_with_clean_error(tmp_path):
    import sqlite3

    path = tmp_path / "r.db"
    conn = sqlite3.connect(str(path))
    conn.execute(_OLD_SCHEMA)
    conn.execute(
        "INSERT INTO receipts VALUES ('k1', CAST(x'fffe' AS TEXT), 0)"
    )
    conn.commit()
    conn.close()
    # ValueError, not a raw sqlite3.OperationalError about decoding.
    with pytest.raises(ValueError, match="corrupt receipt"):
        SqliteReceiptStore(path)


def test_valid_planted_row_opens_and_prunes(tmp_path):
    import time

    path = _plant_rows(tmp_path, [("k1", _body("k1"), 0.0)])
    with SqliteReceiptStore(path) as store:
        assert len(store) == 1
        assert store.get("k1") == {"idempotency_key": "k1", "amt": 1}
        assert store.prune_before(time.time()) == 1
        assert len(store) == 0


def test_new_table_rejects_null_key_at_sql_level(tmp_path):
    import sqlite3

    path = tmp_path / "r.db"
    with SqliteReceiptStore(path):
        pass
    conn = sqlite3.connect(str(path))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO receipts VALUES (NULL, ?, 0)", (_body("k0"),)
        )
    conn.close()


def test_corrupt_row_planted_after_open_fails_closed(tmp_path):
    import sqlite3
    import time

    path = tmp_path / "r.db"
    store = SqliteReceiptStore(path)
    try:
        store.record({"idempotency_key": "good", "amt": 1})
        # Simulate a pre-existing-schema database or external
        # writer: plant a BLOB-key row under the live handle by
        # recreating the old schema shape is not possible here, so
        # plant a TEXT recorded_at row, which the schema allows.
        conn = sqlite3.connect(str(path))
        conn.execute(
            "INSERT INTO receipts VALUES ('ktext', ?, 'not-a-time')",
            (_body("ktext"),),
        )
        conn.commit()
        conn.close()
        # Every operation that would otherwise miscount, miss, or
        # prune around the corrupt row raises instead, and prune
        # deletes nothing, not even the valid old receipt.
        with pytest.raises(ValueError, match="corrupt receipt"):
            len(store)
        with pytest.raises(ValueError, match="corrupt receipt"):
            store.get("ktext")
        with pytest.raises(ValueError, match="corrupt receipt"):
            store.get("good")
        with pytest.raises(ValueError, match="corrupt receipt"):
            store.record({"idempotency_key": "new", "amt": 1})
        with pytest.raises(ValueError, match="corrupt receipt"):
            store.prune_before(time.time() + 10**9)
        conn = sqlite3.connect(str(path))
        rows = conn.execute(
            "SELECT idempotency_key FROM receipts ORDER BY idempotency_key"
        ).fetchall()
        conn.close()
        assert rows == [("good",), ("ktext",)]
    finally:
        store.close()


def test_invalid_utf8_body_planted_after_open_clean_errors(tmp_path):
    import sqlite3

    path = tmp_path / "r.db"
    store = SqliteReceiptStore(path)
    try:
        conn = sqlite3.connect(str(path))
        conn.execute(
            "INSERT INTO receipts VALUES ('k1', CAST(x'fffe' AS TEXT), 0)"
        )
        conn.commit()
        conn.close()
        with pytest.raises(ValueError, match="corrupt receipt"):
            store.get("k1")
        # Recording over a corrupt existing row is a conflict with
        # the original preserved, not a raw decoding error.
        with pytest.raises(ReceiptConflictError):
            store.record({"idempotency_key": "k1", "amt": 1})
        with pytest.raises(ValueError, match="corrupt receipt"):
            len(store)
    finally:
        store.close()


# --- Bug 18: concurrent first open and external write locks --------


def test_sqlite_store_sets_busy_timeout_and_wal(tmp_path):
    with SqliteReceiptStore(tmp_path / "r.db") as store:
        # Mirrors World._connect: 30 s busy timeout, WAL journal.
        assert store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        assert store._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_concurrent_first_open_of_same_new_file(tmp_path):
    import threading

    for trial in range(12):
        path = tmp_path / f"r{trial}.db"
        barrier = threading.Barrier(8)
        stores = []
        errors = []

        def opener(barrier=barrier, stores=stores, path=path, errors=errors):
            barrier.wait()
            try:
                stores.append(SqliteReceiptStore(path))
            except Exception as exc:  # noqa: BLE001 - collected and asserted
                errors.append(exc)

        threads = [threading.Thread(target=opener) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        try:
            assert errors == []
            assert len(stores) == 8
            stores[0].record({"idempotency_key": "k1", "amt": 1})
            assert stores[1].get("k1") == {"idempotency_key": "k1", "amt": 1}
        finally:
            for store in stores:
                store.close()


def test_record_under_external_write_lock_rolls_back(tmp_path):
    import sqlite3

    path = tmp_path / "r.db"
    store = SqliteReceiptStore(path)
    try:
        # Shorten the wait so the test does not sit out the full
        # 30 s busy timeout; the rollback behavior is the point.
        store._conn.execute("PRAGMA busy_timeout = 100")
        external = sqlite3.connect(str(path))
        external.execute("BEGIN IMMEDIATE")
        external.execute(
            "INSERT INTO receipts VALUES ('x', ?, 0)", (_body("x"),)
        )
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                store.record({"idempotency_key": "k1", "amt": 1})
            # The failed INSERT must not leave the connection inside
            # a transaction that a later commit could flush.
            assert store._conn.in_transaction is False
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                store.prune_before(0)
            assert store._conn.in_transaction is False
        finally:
            external.rollback()
            external.close()
        assert store.record({"idempotency_key": "k1", "amt": 1}) == {
            "idempotency_key": "k1",
            "amt": 1,
        }
        assert len(store) == 1
    finally:
        store.close()
