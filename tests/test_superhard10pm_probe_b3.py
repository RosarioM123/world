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
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
        "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL, "
        "x TEXT GENERATED ALWAYS AS "
        "(json_extract(receipt_json, idempotency_key)) VIRTUAL)",
        # Generated stored column amplifying every row.
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
        "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL, "
        "x TEXT GENERATED ALWAYS AS "
        "(printf('%.*c', 1000000, 'x')) STORED)",
        # A generated column standing in for a real one: the
        # visible shape matches, but writes cannot set it.
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY, "
        "receipt_json TEXT GENERATED ALWAYS AS ('{}') VIRTUAL, "
        "recorded_at REAL NOT NULL)",
    ],
)
def test_generated_columns_rejected_at_open(tmp_path, ddl):
    path = _plant_schema(tmp_path, ddl)
    with pytest.raises(ValueError, match="generated|hidden"):
        SqliteReceiptStore(path)
