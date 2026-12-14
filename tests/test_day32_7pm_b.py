"""Day 32 19:00 probe B regressions."""

import sqlite3

import pytest

from world import transactions as tx
from world.core import World
from world.receipts import SqliteReceiptStore


def _plant_receipts_db(path, ddl, encoding=None):
    conn = sqlite3.connect(str(path))
    if encoding:
        conn.execute(f"PRAGMA encoding='{encoding}'")
    conn.execute(ddl)
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    "ddl",
    [
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY ON\n"
            "CONFLICT REPLACE NOT NULL, receipt_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL)"
        ),
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY "
            "ON/**/CONFLICT/**/IGNORE NOT NULL, receipt_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL)"
        ),
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY NOT NULL, "
            "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL) "
            "WITHOUT/**/ROWID"
        ),
        (
            "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY NOT NULL "
            "COLLATE/**/NOCASE, receipt_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL)"
        ),
    ],
)
def test_receipt_store_rejects_ddl_spelling_variants(tmp_path, ddl):
    path = tmp_path / "receipts.db"
    _plant_receipts_db(path, ddl)
    with pytest.raises(ValueError, match="incompatible"):
        SqliteReceiptStore(path)


def test_receipt_store_rejects_utf16_database(tmp_path):
    path = tmp_path / "receipts.db"
    _plant_receipts_db(
        path,
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY NOT NULL, "
        "receipt_json TEXT NOT NULL, recorded_at REAL NOT NULL)",
        encoding="UTF-16le",
    )
    with pytest.raises(ValueError, match="encoding|UTF-8"):
        SqliteReceiptStore(path)


def test_tip_kid_lying_subclass_rejected(tmp_path):
    w = World("tips", dir=str(tmp_path))
    w.update({"a": 1})
    key = b"k" * 32
    tip = w.sign_tip(key)

    class LyingKid(str):
        def __eq__(self, other):
            return True

        def __ne__(self, other):
            return False

        def __hash__(self):
            return hash("whatever")

    forged = dict(tip, kid=LyingKid("whatever"))
    assert w.verify_tip(key, forged) is False
    assert w.verify_tip(key, tip) is True


def test_released_memoryview_key_refused_cleanly(tmp_path):
    w = World("tips", dir=str(tmp_path))
    w.update({"a": 1})
    mv = memoryview(bytearray(b"k" * 32))
    mv.release()
    with pytest.raises((TypeError, ValueError)):
        w.sign_tip(mv)
    tip = w.sign_tip(b"k" * 32)
    assert w.verify_tip(mv, tip) is False


def _executing(w):
    tx.propose(w, "t1", "pay", {"amt": 100}, actor="a")
    tx.authorize(w, "t1", actor="a")
    return tx.begin_execution(w, "t1", actor="a")


def _plant(w, mutate):
    doc, version = w.read()
    record = doc[tx.TX_KEY]["t1"]
    mutate(record)
    w.update(
        doc, actor="mallory", expected_version=version, _allow_reserved={tx.TX_KEY}
    )


def test_receipt_removed_after_observed_blocks_reexecution(tmp_path):
    w = World("w", dir=str(tmp_path))
    key = _executing(w)
    tx.record_observation(
        w, "t1", {"idempotency_key": key, "status": "done"}, actor="a"
    )
    tx.verify(w, "t1", lambda r: False, actor="a")
    _plant(w, lambda r: r.update(receipt=None))
    with pytest.raises(tx.TransactionError):
        tx.authorize(w, "t1", actor="a")
    with pytest.raises(tx.TransactionError):
        tx.abort(w, "t1", actor="a")


def test_executing_foreign_receipt_refused_in_place(tmp_path):
    w = World("w", dir=str(tmp_path))
    _executing(w)
    _plant(
        w,
        lambda r: r.update(receipt={"idempotency_key": "foreign", "status": "done"}),
    )
    with pytest.raises(tx.TransactionError):
        tx.reconcile(w, "t1", lambda k: None, actor="a")
    # The record must not have been moved into a self-invalid
    # needs_review state by the refused reconcile.
    doc = w.state()
    assert doc[tx.TX_KEY]["t1"]["status"] == tx.EXECUTING


def test_append_event_signs_with_validated_secret_snapshot(tmp_path):
    from world import ed25519
    from world.actors import Actor, ActorRegistry, Role, save_registry
    from world.signed_events import append_event, load_events, verify_chain

    sk_a = bytes(range(32))
    sk_b = bytes(range(32, 64))
    w = World("events", dir=str(tmp_path))
    registry = ActorRegistry()
    registry.register(
        Actor(
            "alice",
            roles={Role.CONTRIBUTOR},
            public_key_hex=ed25519.publickey(sk_a).hex(),
        )
    )
    save_registry(w, registry, actor="alice")

    class FlippingBytes(bytes):
        calls = 0

        def __bytes__(self):
            type(self).calls += 1
            return sk_a if type(self).calls == 1 else sk_b

    append_event(
        w,
        actor_id="alice",
        secret_key=FlippingBytes(sk_a),
        event_type="note",
        payload={"x": 1},
        timestamp="2026-12-13T19:00:00Z",
    )
    report = verify_chain(load_events(w), registry)
    assert report.ok, report.failures


def test_recovered_step_not_exempt_when_saga_terminally_failed(tmp_path):
    from world import sagas

    w = World("saga", dir=str(tmp_path))
    steps = [
        {
            "tx_id": "A",
            "kind": "ka",
            "payload": {},
            "compensation": {"kind": "ua", "payload": {}},
        },
        {
            "tx_id": "B",
            "kind": "kb",
            "payload": {},
            "compensation": {"kind": "ub", "payload": {}},
        },
        {"tx_id": "C", "kind": "kc", "payload": {}, "compensation": None},
    ]
    sagas.create_saga(w, "s1", steps, actor="a")

    def complete(tx_id):
        tx.authorize(w, tx_id, actor="a")
        key = tx.begin_execution(w, tx_id, actor="a")
        tx.record_observation(
            w, tx_id, {"idempotency_key": key, "status": "done"}, actor="a"
        )
        tx.verify(w, tx_id, lambda r, p: True, actor="a")
        tx.commit(w, tx_id, actor="a")

    complete("A")
    # B executes, verification fails: needs_review with receipt.
    tx.authorize(w, "B", actor="a")
    key_b = tx.begin_execution(w, "B", actor="a")
    tx.record_observation(
        w, "B", {"idempotency_key": key_b, "status": "done"}, actor="a"
    )
    tx.verify(w, "B", lambda r, p: False, actor="a")
    tx.abort(w, "C", actor="a")
    created = sagas.begin_compensation(w, "s1", actor="a")
    assert "A:compensate" in created
    complete("A:compensate")
    if "B:compensate" in created:
        tx.abort(w, "B:compensate", actor="a")
    # B then recovers and commits. C is terminally aborted, so
    # the saga failed: B's executed work still needs undoing.
    tx.verify(w, "B", lambda r, p: True, actor="a")
    tx.commit(w, "B", actor="a")
    status = sagas.saga_status(w, "s1")
    assert status["overall"] != "compensated", status
    plan = sagas.plan_compensation(w, "s1")
    assert any(e["for_tx_id"] == "B" for e in plan["plan"]), plan
