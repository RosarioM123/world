"""Dec 31 session 2: memory import/CLI, kernel budget, hardening."""

from __future__ import annotations

import hashlib
import json

from world.memory import _GENESIS, MemoryStore


def _plant_ledger(store: MemoryStore, event: str, payload: dict) -> None:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    ts = 1.0
    digest = hashlib.sha256(
        f"{_GENESIS}|{ts}|{event}|{body}".encode()
    ).hexdigest()
    store._conn.execute(
        "INSERT INTO memory_ledger(ts, event, payload, prev_hash, hash)"
        " VALUES (?, ?, ?, ?, ?)",
        (ts, event, body, _GENESIS, digest),
    )
    store._conn.commit()


def test_verify_ledger_malformed_payloads_return_false_not_crash():
    # A hash-valid but shape-invalid payload is tampering/corruption;
    # verification must answer False, never raise KeyError.
    for event, payload in (
        ("retract", {"superseded_at": 1.0}),  # no fact_id
        ("retract", {"fact_id": "1", "superseded_at": 1.0}),
        ("retract", {"fact_id": True, "superseded_at": 1.0}),
        ("remember", {"fact_id": 1, "text_hash": "x"}),  # no subject...
    ):
        store = MemoryStore()
        _plant_ledger(store, event, payload)
        assert store.verify_ledger() is False, (event, payload)
