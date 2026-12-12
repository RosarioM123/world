"""Verified probe findings, super hard kickoff session."""

import sqlite3

import pytest

from world import transactions as tx
from world.adapters import LettaMemoryAdapter
from world.core import World
from world.handoff import AgentState, Decision
from world.receipts import SqliteReceiptStore
from world.research import approve_decision


def test_sqlite_store_rejects_on_conflict_clause(tmp_path):
    path = tmp_path / "receipts.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE receipts (idempotency_key TEXT PRIMARY KEY "
        "ON CONFLICT REPLACE, receipt_json TEXT NOT NULL, "
        "recorded_at REAL NOT NULL)"
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="on conflict"):
        SqliteReceiptStore(path)


def test_reauthorize_without_approver_clears_stale_approver(tmp_path):
    world = World("approver-world", dir=tmp_path)
    tx.propose(world, "t1", "pay", {"amount": 1}, actor="alice")
    tx.authorize(world, "t1", actor="alice", approver="bob")
    tx.flag_for_review(world, "t1", actor="alice", reason="check")
    record = tx.authorize(world, "t1", actor="alice")
    assert "approver" not in record


def test_letta_nul_label_rejected_at_put(tmp_path):
    adapter = LettaMemoryAdapter(World("letta-world", dir=tmp_path))
    with pytest.raises(ValueError):
        adapter.put_block("a\x00b", "v")


def test_approve_decision_rejects_proposed_predecessor():
    state = AgentState(
        objective="o",
        decisions=[
            Decision("old", id="d1", status="proposed"),
            Decision("new", id="d2", status="proposed", supersedes="d1"),
        ],
    )
    with pytest.raises(ValueError):
        approve_decision(state, "d2")
