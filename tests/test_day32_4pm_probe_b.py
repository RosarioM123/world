"""Day 32 16:00 probe B regressions: receipt poisoning on rejected
observation/reconcile, stale saga compensation plan, receipt
store file permissions."""

import os
import stat

import pytest

from world import sagas
from world import transactions as tx
from world.core import World
from world.receipts import InMemoryReceiptStore, SqliteReceiptStore


def _executing(w):
    tx.propose(w, "t1", "pay", {"amt": 100}, actor="a")
    tx.authorize(w, "t1", actor="a")
    return tx.begin_execution(w, "t1", actor="a")


def test_rejected_observation_does_not_plant_receipt(tmp_path):
    w = World("w", dir=str(tmp_path))
    key = _executing(w)
    store = InMemoryReceiptStore()

    class RacingStore:
        def get(self, k):
            # Concurrent writer during the store conflict check:
            # attempt 1 reconciled absent, attempt 2 begins.
            tx.reconcile(w, "t1", lambda kk: None, actor="b")
            tx.begin_execution(w, "t1", actor="b")
            return store.get(k)

        def record(self, r):
            return store.record(r)

    with pytest.raises(tx.TransactionError):
        tx.record_observation(
            w,
            "t1",
            {"idempotency_key": key, "amt": 999, "status": "fake"},
            actor="a",
            receipt_store=RacingStore(),
        )
    assert store.get(key) is None


def test_rejected_reconcile_does_not_plant_receipt(tmp_path):
    w = World("w", dir=str(tmp_path))
    key = _executing(w)
    store = InMemoryReceiptStore()

    def racing_lookup(k):
        tx.reconcile(w, "t1", lambda kk: None, actor="b")
        tx.begin_execution(w, "t1", actor="b")
        return {"idempotency_key": key, "amt": 999}

    with pytest.raises(tx.TransactionError):
        tx.reconcile(w, "t1", racing_lookup, actor="a", receipt_store=store)
    assert store.get(key) is None


def test_begin_compensation_revalidates_after_concurrent_recovery(
    tmp_path, monkeypatch
):
    w = World("w", dir=str(tmp_path))
    sagas.create_saga(
        w,
        "sg",
        [
            {
                "tx_id": "s1",
                "kind": "charge",
                "payload": {"amt": 100},
                "compensation": {"kind": "refund", "payload": {"amt": 100}},
            },
            {
                "tx_id": "s2",
                "kind": "ship",
                "payload": {},
                "compensation": {"kind": "unship", "payload": {}},
            },
        ],
        actor="a",
    )
    tx.authorize(w, "s1", actor="a")
    k1 = tx.begin_execution(w, "s1", actor="a")
    tx.record_observation(w, "s1", {"idempotency_key": k1, "ok": True}, actor="a")
    tx.verify(w, "s1", lambda r, p: True, actor="a")
    tx.commit(w, "s1", actor="a")
    tx.authorize(w, "s2", actor="a")
    tx.flag_for_review(w, "s2", actor="a", reason="down")

    real_propose = tx.propose

    def racing_propose(world, tx_id, kind, payload, *, actor, registry=None):
        if tx_id == "s1:compensate":
            tx.authorize(w, "s2", actor="b")
            k2 = tx.begin_execution(w, "s2", actor="b")
            tx.record_observation(
                w, "s2", {"idempotency_key": k2, "ok": True}, actor="b"
            )
            tx.verify(w, "s2", lambda r, p: True, actor="b")
            tx.commit(w, "s2", actor="b")
        return real_propose(
            world, tx_id, kind, payload, actor=actor, registry=registry
        )

    monkeypatch.setattr(sagas.tx, "propose", racing_propose)
    with pytest.raises(sagas.SagaError):
        sagas.begin_compensation(w, "sg", actor="a")
    # The stale compensation must not sit proposed against a
    # completed saga.
    comp = tx.get_transaction(w, "s1:compensate")
    assert comp["status"] == tx.ABORTED


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_sqlite_receipt_store_files_are_private(tmp_path):
    store = SqliteReceiptStore(tmp_path / "receipts.db")
    store.record({"idempotency_key": "k1", "amt": 5})
    for suffix in ("", "-wal", "-shm"):
        path = tmp_path / f"receipts.db{suffix}"
        if path.exists():
            mode = stat.S_IMODE(path.stat().st_mode)
            assert mode == 0o600, f"{path.name} mode {oct(mode)}"
    store.close()
