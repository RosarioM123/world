"""Super hard mode 16:00 session, area B.

Saga readers must not trust malformed stored step or compensation
transaction records, redaction must not leave wrapped-key residue
in the WAL, and append_event must not re-verify the whole signed
log on every append.
"""

from __future__ import annotations

import pytest

from world import World, sagas
from world import transactions as tx


@pytest.fixture()
def world(tmp_path):
    return World("b-test", dir=tmp_path)


def _saga(world):
    steps = [
        {
            "tx_id": "a",
            "kind": "pay",
            "payload": {"amt": 100},
            "compensation": {"kind": "refund", "payload": {"amt": 100}},
        },
        {"tx_id": "b", "kind": "notify", "payload": {}, "compensation": None},
    ]
    sagas.create_saga(world, "s1", steps, actor="agent")


def _complete(world, tx_id):
    tx.authorize(world, tx_id, actor="agent")
    key = tx.begin_execution(world, tx_id, actor="agent")
    tx.record_observation(
        world, tx_id, {"idempotency_key": key, "ok": 1}, actor="agent"
    )
    tx.verify(world, tx_id, lambda r, p: True, actor="agent")
    tx.commit(world, tx_id, actor="agent")


def _tamper_tx(world, tx_id, mutate):
    doc, version = world.read()
    record = doc["transactions"][tx_id]
    record = mutate(dict(record)) if isinstance(record, dict) else mutate(record)
    doc["transactions"] = {**doc["transactions"], tx_id: record}
    world.update(doc, actor="tamper", expected_version=version)


def _set(world, record_id, **fields):
    _tamper_tx(world, record_id, lambda r: {**r, **fields})


# --- 1. Saga malformed-record trust ---------------------------------


def test_forged_committed_step_without_receipt_is_not_completed(world):
    _saga(world)
    _set(world, "a", status="committed", receipt=None)
    _set(world, "b", status="committed", receipt=None)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")
    with pytest.raises(sagas.SagaError):
        sagas.plan_compensation(world, "s1")
    with pytest.raises(sagas.SagaError):
        sagas.begin_compensation(world, "s1", actor="agent")


@pytest.mark.parametrize(
    "bad_status", [["committed"], {"s": "committed"}, "done", 7, None]
)
def test_malformed_step_status_fails_cleanly(world, bad_status):
    _saga(world)
    _set(world, "a", status=bad_status)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


@pytest.mark.parametrize("bad_record", ["nope", 7, ["committed"], None])
def test_non_mapping_step_record_fails_cleanly(world, bad_record):
    _saga(world)
    _tamper_tx(world, "a", lambda _r: bad_record)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_step_kind_and_payload_mismatch_is_not_completed(world):
    _saga(world)
    _complete(world, "a")
    _complete(world, "b")
    assert sagas.saga_status(world, "s1")["overall"] == "completed"
    _set(world, "a", kind="other")
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_step_payload_amount_tamper_is_not_completed(world):
    _saga(world)
    _complete(world, "a")
    _complete(world, "b")
    doc, _version = world.read()
    payload = {**doc["transactions"]["a"]["payload"], "amt": 1}
    _set(world, "a", payload=payload)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_step_marker_tamper_fails_cleanly(world):
    _saga(world)
    doc, _version = world.read()
    payload = {**doc["transactions"]["a"]["payload"], "step_index": 1}
    _set(world, "a", payload=payload)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_history_inconsistent_with_status_fails_cleanly(world):
    _saga(world)
    # Status claims committed; history still ends at proposed and
    # the transition counter never moved.
    key = tx.get_transaction(world, "a")["idempotency_key"]
    _set(
        world,
        "a",
        status="committed",
        receipt={"idempotency_key": key, "ok": 1},
    )
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_malformed_history_fails_cleanly(world):
    _saga(world)
    _complete(world, "a")
    tx.abort(world, "b", actor="agent")
    _set(world, "a", history=123)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_needs_review_with_malformed_receipt_is_not_executed(world):
    _saga(world)
    _set(world, "a", status="needs_review", receipt="yes")
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")
    with pytest.raises(sagas.SagaError):
        sagas.plan_compensation(world, "s1")


def test_aborted_step_carrying_receipt_is_not_silently_failed(world):
    # A receipt means the external action happened. An aborted
    # record carrying one must not let the saga report a plain
    # failure with no compensation owed.
    _saga(world)
    _complete(world, "a")
    key = tx.get_transaction(world, "a")["idempotency_key"]
    _set(world, "a", status="aborted", receipt={"idempotency_key": key, "ok": 1})
    tx.abort(world, "b", actor="agent")
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_forged_minimal_compensation_is_not_compensated(world):
    _saga(world)
    _complete(world, "a")
    tx.abort(world, "b", actor="agent")
    doc, version = world.read()
    doc["transactions"] = {
        **doc["transactions"],
        "fake": {
            "tx_id": "fake",
            "kind": "refund",
            "status": "committed",
            "payload": {"amt": 100, "saga_id": "s1", "compensates": "a"},
        },
    }
    world.update(doc, actor="tamper", expected_version=version)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")
    with pytest.raises(sagas.SagaError):
        sagas.plan_compensation(world, "s1")


def test_compensation_key_tx_id_mismatch_is_not_compensated(world):
    _saga(world)
    _complete(world, "a")
    tx.abort(world, "b", actor="agent")
    created = sagas.begin_compensation(world, "s1", actor="agent")
    _complete(world, created[0])
    assert sagas.saga_status(world, "s1")["overall"] == "compensated"
    _set(world, created[0], tx_id="someone-else")
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_compensation_committed_without_receipt_is_not_compensated(world):
    _saga(world)
    _complete(world, "a")
    tx.abort(world, "b", actor="agent")
    created = sagas.begin_compensation(world, "s1", actor="agent")
    _complete(world, created[0])
    _set(world, created[0], receipt=None)
    with pytest.raises(sagas.SagaError):
        sagas.saga_status(world, "s1")


def test_unhashable_tx_id_squat_does_not_crash_saga_reads(world):
    _saga(world)
    _complete(world, "a")
    tx.abort(world, "b", actor="agent")
    doc, version = world.read()
    doc["transactions"] = {
        **doc["transactions"],
        "squat": {
            "tx_id": ["a"],
            "kind": "refund",
            "status": ["committed"],
            "payload": {"amt": 1, "saga_id": "s1", "compensates": "a"},
        },
    }
    world.update(doc, actor="tamper", expected_version=version)
    # Wrong amount: a squat, named blocked, real compensation planned.
    plan = sagas.plan_compensation(world, "s1")
    assert [p["for_tx_id"] for p in plan["plan"]] == ["a"]
    assert plan["blocked"] == ["a"]
    assert sagas.saga_status(world, "s1")["overall"] == "needs_compensation"


# --- 2. Redaction WAL residue ---------------------------------------

import json
import sqlite3
import time
from pathlib import Path

MASTER = b"m" * 32
SECRET = "SECRET-PLAINTEXT-9f27c1-do-not-leak"


def _db_bytes(world):
    out = {}
    for path in sorted(Path(world.path.parent).glob(world.path.name + "*")):
        out[path.name] = path.read_bytes()
    return out


def _assert_no_residue(world, wrapped):
    ct = json.loads(wrapped)["ct"]
    for name, data in _db_bytes(world).items():
        assert SECRET.encode() not in data, name
        assert wrapped.encode() not in data, name
        assert ct.encode() not in data, name


def test_redaction_leaves_no_wrapped_key_residue_with_idle_connection(world):
    # An idle second connection stops the redaction connection's
    # close from checkpointing the WAL, so without an explicit
    # checkpoint the WAL keeps the frame that inserted the wrapped
    # key: decryptable residue after redact returns.
    idle = sqlite3.connect(world.path)
    try:
        # Pin the WAL while the wrapped key is inserted, then
        # release the read transaction but stay connected: the
        # insertion frame stays in the WAL file, and closing the
        # redaction connection does not checkpoint it away.
        idle.execute("BEGIN")
        idle.execute("SELECT count(*) FROM versions").fetchone()
        seq = world.update_encrypted(MASTER, {"note": SECRET}, ["note"], actor="a")
        wrapped = world.field_keys()[0]["wrapped_key"]
        idle.rollback()
        receipt = world.redact(seq, "note", MASTER)
        assert "wal_checkpoint" not in receipt
        _assert_no_residue(world, wrapped)
    finally:
        idle.close()


def test_redaction_checkpoint_deferred_while_reader_pins_wal(world):
    seq = world.update_encrypted(MASTER, {"note": SECRET}, ["note"], actor="a")
    wrapped = world.field_keys()[0]["wrapped_key"]
    reader = sqlite3.connect(world.path)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM versions").fetchone()
        started = time.perf_counter()
        receipt = world.redact(seq, "note", MASTER)
        # Deferred must be reported promptly, not after the
        # connection busy timeout.
        assert time.perf_counter() - started < 10
        # The key row is deleted and the field is logically
        # redacted, but the checkpoint cannot complete while the
        # reader pins the WAL, so the receipt must say residue
        # cleanup is deferred instead of implying byte erasure.
        assert receipt["wal_checkpoint"] == "deferred"
        assert world.redaction_status(seq, "note") == "redacted"
    finally:
        reader.rollback()
        reader.close()
    _assert_no_residue(world, wrapped)


def test_redact_field_leaves_no_wrapped_key_residue(world):
    idle = sqlite3.connect(world.path)
    try:
        idle.execute("BEGIN")
        idle.execute("SELECT count(*) FROM versions").fetchone()
        wrapped_values = []
        for i in range(5):
            world.update_encrypted(
                MASTER, {"note": SECRET, "i": i}, ["note"], actor="a"
            )
        wrapped_values = [k["wrapped_key"] for k in world.field_keys()]
        idle.rollback()
        receipts = world.redact_field("note", MASTER)
        assert len(receipts) == 5
        assert all("wal_checkpoint" not in r for r in receipts)
        for wrapped in wrapped_values:
            _assert_no_residue(world, wrapped)
    finally:
        idle.close()


def test_connections_enable_secure_delete(world):
    # Deleted key material must be zeroed, not left in freelist
    # pages. The SQLite default depends on compile options, so
    # the connection sets it explicitly.
    with world._connect() as cx:
        assert cx.execute("PRAGMA secure_delete").fetchone()[0] == 1
