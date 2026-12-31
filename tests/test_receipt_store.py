"""Tests for world.receipts: the durable receipt store (Bet 1, O1).

The store models the external system's side of the idempotency
contract: first receipt for a key wins, an identical replay returns
the stored receipt, and a conflicting receipt for the same key is
rejected loudly instead of overwriting evidence.
"""

from __future__ import annotations

import pytest

from world import transactions as tx
from world.receipts import InMemoryReceiptStore, ReceiptConflictError


def _receipt(key="txkey-t1", amount=10):
    return {"idempotency_key": key, "status": "done", "amount": amount}


def test_record_and_get_roundtrip():
    store = InMemoryReceiptStore()
    stored = store.record(_receipt())
    assert stored == _receipt()
    assert store.get("txkey-t1") == _receipt()
    assert store.get("txkey-missing") is None
    assert len(store) == 1


def test_identical_replay_is_idempotent():
    store = InMemoryReceiptStore()
    store.record(_receipt())
    again = store.record(_receipt())
    assert again == _receipt()
    assert len(store) == 1


def test_conflicting_receipt_for_same_key_rejected_original_kept():
    store = InMemoryReceiptStore()
    store.record(_receipt(amount=10))
    with pytest.raises(ReceiptConflictError):
        store.record(_receipt(amount=999))
    assert store.get("txkey-t1")["amount"] == 10


def test_recorded_receipt_is_copied_not_aliased():
    store = InMemoryReceiptStore()
    receipt = _receipt()
    store.record(receipt)
    receipt["amount"] = 999
    assert store.get("txkey-t1")["amount"] == 10
    fetched = store.get("txkey-t1")
    fetched["amount"] = 555
    assert store.get("txkey-t1")["amount"] == 10


@pytest.mark.parametrize(
    "bad",
    [None, "receipt", [], {}, {"idempotency_key": ""}, {"idempotency_key": 7}],
)
def test_malformed_receipt_rejected(bad):
    store = InMemoryReceiptStore()
    with pytest.raises((TypeError, ValueError)):
        store.record(bad)
    assert len(store) == 0


def test_store_lookup_drives_reconcile(tmp_path):
    # End to end: executor crashes after the external action; the
    # receipt store is the lookup a successor reconciles against.
    from world import World

    world = World("receipt-e2e", dir=tmp_path)
    tx.propose(world, "t1", "pay", {"amount": 10}, actor="agent-a")
    tx.authorize(world, "t1", actor="agent-a")
    key = tx.begin_execution(world, "t1", actor="agent-a")
    store = InMemoryReceiptStore()
    store.record(_receipt(key))
    assert tx.reconcile(world, "t1", store.lookup, actor="agent-b") == "observed"
    assert tx.get_transaction(world, "t1")["receipt"]["amount"] == 10


# --- durable (SQLite) store -------------------------------------------------


def test_sqlite_store_survives_reopen(tmp_path):
    from world.receipts import SqliteReceiptStore

    path = tmp_path / "receipts.db"
    with SqliteReceiptStore(path) as store:
        store.record(_receipt())
    with SqliteReceiptStore(path) as store:
        assert store.get("txkey-t1") == _receipt()
        assert len(store) == 1


def test_sqlite_store_conflict_and_replay(tmp_path):
    from world.receipts import SqliteReceiptStore

    with SqliteReceiptStore(tmp_path / "r.db") as store:
        store.record(_receipt(amount=10))
        assert store.record(_receipt(amount=10))["amount"] == 10
        with pytest.raises(ReceiptConflictError):
            store.record(_receipt(amount=999))
        assert store.get("txkey-t1")["amount"] == 10


def test_sqlite_store_concurrent_same_key_one_winner(tmp_path):
    import threading

    from world.receipts import SqliteReceiptStore

    store = SqliteReceiptStore(tmp_path / "r.db")
    outcomes = []

    def worker(amount):
        try:
            store.record(_receipt(amount=amount))
            outcomes.append(("ok", amount))
        except ReceiptConflictError:
            outcomes.append(("conflict", amount))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for kind, _ in outcomes if kind == "ok") == 1
    assert len(store) == 1
    store.close()


def test_prune_before_removes_only_old_receipts():
    import time

    store = InMemoryReceiptStore()
    store.record(_receipt("txkey-old"))
    assert store.prune_before(time.time() - 3600) == 0
    assert store.prune_before(time.time() + 3600) == 1
    assert store.get("txkey-old") is None


def test_sqlite_store_prune_and_non_json_receipt(tmp_path):
    import time

    from world.receipts import SqliteReceiptStore

    with SqliteReceiptStore(tmp_path / "r.db") as store:
        store.record(_receipt())
        with pytest.raises(TypeError):
            store.record({"idempotency_key": "k2", "blob": object()})
        assert store.prune_before(time.time() - 3600) == 0
        assert store.prune_before(time.time() + 3600) == 1
        assert len(store) == 0


def test_inmemory_huge_int_recorded_at_does_not_wedge_store():
    store = InMemoryReceiptStore()
    store.record(_receipt())
    store._receipts["txkey-t1"] = (store._receipts["txkey-t1"][0], 10**400)
    assert len(store) == 1
    assert store.get("txkey-t1") == _receipt()
    # Far-future timestamp is not stale for any real prune bound.
    assert store.prune_before(0) == 0
    assert len(store) == 1


def test_inmemory_prune_with_subclass_key_is_not_partial():
    class EvilStr(str):
        __hash__ = object.__hash__  # type: ignore[assignment]

        def __eq__(self, other):
            return self is other

    store = InMemoryReceiptStore()
    store.record(_receipt("a"))
    store._receipts["a"] = (store._receipts["a"][0], 0.0)
    store._receipts[EvilStr("k")] = (_receipt("k"), 0.0)
    assert store.prune_before(1) == 2
    assert len(store) == 0


def test_negative_recorded_at_is_corrupt_in_both_stores(tmp_path):
    import sqlite3

    from world.receipts import SqliteReceiptStore

    mem = InMemoryReceiptStore()
    mem.record(_receipt("k1"))
    mem._receipts["k1"] = (mem._receipts["k1"][0], -100)
    with pytest.raises(ValueError, match="recorded_at"):
        mem.get("k1")

    path = tmp_path / "receipts.db"
    store = SqliteReceiptStore(path)
    store.record(_receipt("k1"))
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE receipts SET recorded_at=-100")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="recorded_at"):
        SqliteReceiptStore(path)
