"""Day 32 probe B regressions: reserved keys, subclass lies, identity."""

from __future__ import annotations

import pytest

from world import World
from world import transactions as tx
from world.core import RESERVED_TRUST_KEYS, ReservedKeyError


@pytest.fixture()
def world(tmp_path):
    return World("day32-b", dir=tmp_path)


# --- 1: plain update must not forge or erase transactions/sagas ---


def test_transactions_and_sagas_are_reserved_keys():
    assert {"transactions", "sagas"} <= RESERVED_TRUST_KEYS


def test_plain_update_cannot_forge_transaction_status(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    doc, version = world.read()
    doc["transactions"]["t1"]["status"] = "committed"
    doc["transactions"]["t1"]["receipt"] = {
        "idempotency_key": doc["transactions"]["t1"]["idempotency_key"],
        "ok": True,
    }
    with pytest.raises(ReservedKeyError):
        world.update(doc, actor="mallory", note="plain", expected_version=version)
    assert tx.get_transaction(world, "t1")["status"] == "proposed"


def test_plain_update_cannot_erase_transactions_or_sagas(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    doc, version = world.read()
    doc["sagas"] = {"s1": {"saga_id": "s1", "steps": []}}
    world.update(
        doc,
        actor="setup",
        note="plant saga",
        expected_version=version,
        _allow_reserved={"sagas"},
    )
    doc, version = world.read()
    del doc["sagas"]
    del doc["transactions"]
    with pytest.raises(ReservedKeyError):
        world.update(doc, actor="mallory", note="plain", expected_version=version)
    assert set(world.state()) == {"transactions", "sagas"}


def test_plain_update_cannot_introduce_transactions(world):
    with pytest.raises(ReservedKeyError):
        world.update({"transactions": {}}, actor="mallory", note="plain")
    with pytest.raises(ReservedKeyError):
        world.update_many([{"sagas": {}}], actor="mallory", note="plain")


def test_plain_update_carries_transactions_through_unchanged(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    doc, version = world.read()
    doc["unrelated"] = 1
    world.update(doc, actor="alice", note="plain", expected_version=version)
    assert world.state()["unrelated"] == 1
    assert tx.get_transaction(world, "t1")["status"] == "proposed"


def test_transaction_lifecycle_still_writes_through_reserved_key(world):
    tx.propose(world, "t1", "pay", {"amt": 10}, actor="alice")
    tx.authorize(world, "t1", actor="bob")
    key = tx.begin_execution(world, "t1", actor="bob")
    tx.record_observation(
        world, "t1", {"idempotency_key": key, "ok": True}, actor="bob"
    )
    tx.verify(world, "t1", lambda receipt, payload: True, actor="vera")
    assert tx.commit(world, "t1", actor="bob")["status"] == "committed"
