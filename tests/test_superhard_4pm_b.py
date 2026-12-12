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
