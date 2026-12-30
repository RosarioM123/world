"""Regression tests for the WORLD hardening pass.

Covers: non-finite intent rejection, unknown-entity audit logging,
rogue-attack behavior, and ledger hash linkage.

(The weather-derate rule tests moved with the demo to
``examples/synthetic-logistics-demo/tests/test_weather_ingest.py``.)

Run:  pytest
Isolation: every test points the engine at a throwaway SQLite file via
WORLD_DB_PATH, so the real world_state.db is never touched.
"""

import math

import pytest

from world_engine.core import engine
from world_engine.core.engine import (
    IntentTransaction,
    execute_deterministic_transition,
    rogue_agent_attack,
)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DB_PATH", str(tmp_path / "test.db"))
    engine.init_db()
    yield


def test_nan_capacity_delta_rejected_before_constraints():
    with pytest.raises(ValueError, match="must be finite"):
        execute_deterministic_transition(
            IntentTransaction("node_rotterdam_hub", "NAN_PROBE", float("nan"), 0.0)
        )
    # State untouched, nothing half-written.
    entity = engine.get_entity("node_rotterdam_hub")
    assert entity["capacity"] == 1000.0
    assert entity["available_liquidity"] == 50000.0


def test_inf_cash_delta_rejected():
    with pytest.raises(ValueError, match="must be finite"):
        execute_deterministic_transition(
            IntentTransaction("node_rotterdam_hub", "INF_PROBE", 0.0, float("inf"))
        )


def test_non_numeric_delta_rejected():
    with pytest.raises(ValueError, match="must be a number"):
        execute_deterministic_transition(
            IntentTransaction("node_rotterdam_hub", "TYPE_PROBE", "100", 0.0)
        )


def test_unknown_entity_rejected_and_logged():
    result = execute_deterministic_transition(
        IntentTransaction("node_does_not_exist", "SPOOF", 10.0, 10.0)
    )
    assert result["status"] == "REJECTED"
    assert "Unknown entity" in result["details"]["reason"]
    rows = engine.get_ledger("node_does_not_exist")
    assert len(rows) == 1
    assert rows[0]["status"] == "REJECTED"


def test_rogue_attack_all_rejected_no_exception():
    outcomes = rogue_agent_attack()
    assert len(outcomes) == 3
    assert all(o["verdict"]["status"] == "REJECTED" for o in outcomes)
    # The spoof attempt is on the ledger, not swallowed by an exception.
    spoof_rows = engine.get_ledger("node_does_not_exist")
    assert len(spoof_rows) == 1


def test_valid_intent_still_commits():
    result = execute_deterministic_transition(
        IntentTransaction("node_rotterdam_hub", "ALLOCATE", -200.0, 5000.0)
    )
    assert result["status"] == "COMMITTED"
    entity = engine.get_entity("node_rotterdam_hub")
    assert entity["capacity"] == 800.0
    assert entity["available_liquidity"] == 55000.0


def test_overspend_rejected_and_state_unchanged():
    result = execute_deterministic_transition(
        IntentTransaction("node_rotterdam_hub", "DRAIN", -5000.0, 0.0)
    )
    assert result["status"] == "REJECTED"
    entity = engine.get_entity("node_rotterdam_hub")
    assert entity["capacity"] == 1000.0


def test_ledger_hash_chain_links():
    execute_deterministic_transition(
        IntentTransaction("node_rotterdam_hub", "A", -10.0, 0.0)
    )
    execute_deterministic_transition(
        IntentTransaction("node_rotterdam_hub", "B", -10.0, 0.0)
    )
    rows = engine.get_ledger("node_rotterdam_hub", limit=2)
    newest, older = rows[0], rows[1]
    assert newest["previous_hash"] == older["record_hash"]
    assert older["previous_hash"] is None  # genesis row
    assert len(newest["record_hash"]) == 64


def test_rejected_attempts_do_not_mutate_state():
    before = engine.get_entity("node_rotterdam_hub")
    execute_deterministic_transition(
        IntentTransaction("node_rotterdam_hub", "DRAIN", -999999.0, -99999999.0)
    )
    after = engine.get_entity("node_rotterdam_hub")
    assert before == after
    assert math.isfinite(after["capacity"])
    assert math.isfinite(after["available_liquidity"])


def test_idempotent_replay_does_not_commit_shared_connection():
    # The conn seam promises participation in the caller's
    # transaction; the replay path committed it early, publishing
    # the caller's uncommitted rows.
    intent = IntentTransaction(
        "node_rotterdam_hub", "PROBE", -1.0, 0.0, idempotency_key="k-replay"
    )
    assert execute_deterministic_transition(intent)["status"] == "COMMITTED"
    conn = engine.connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO entities (entity_id, capacity, available_liquidity,"
            " status, last_updated) VALUES ('uncommitted', 1, 1, 'ACTIVE', 'now')"
        )
        replay = execute_deterministic_transition(intent, conn=conn)
        assert replay["status"] == "COMMITTED"
        assert conn.in_transaction
        other = engine.connect_db()
        try:
            assert (
                other.execute(
                    "SELECT 1 FROM entities WHERE entity_id = 'uncommitted'"
                ).fetchone()
                is None
            )
        finally:
            other.close()
        conn.rollback()
    finally:
        conn.close()
