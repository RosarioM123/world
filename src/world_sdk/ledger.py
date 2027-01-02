"""Client-owned deterministic ledger for the WORLD SDK.

``LocalLedger`` mirrors ``world_engine.core.engine`` exactly where it
matters for interoperability:

- the ``state_ledger`` table has the same columns in the same order, so a
  row written by the client is byte-compatible with a row written by the
  server;
- the hash material (field order, separator, GENESIS sentinel, payload JSON
  with sorted keys) is identical, so ``verify_chain()`` accepts chains
  built by either side;
- the constraint policy is not copied, it is imported: ``check_constraints``
  comes straight from the engine, so client and server verdicts cannot drift
  apart;
- REJECTED-but-logged semantics are preserved: a failed intent is still
  appended to the chain, and only COMMITTED intents mutate materialized
  state.

What the client ledger deliberately does NOT do: serve HTTP, run an
embedding model, or resolve timestamps. Those live in the sidecar
(``world_sdk.index``) or in ``WorldClient``.
"""

import hashlib
import json
import math
import os
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from world_engine.core.engine import (
    INTENT_KIND_INTERNAL,
    INTENT_KINDS,
    RESERVED_ACTIONS,
    SEED_CAPACITY,
    SEED_ENTITY_ID,
    SEED_LIQUIDITY,
    check_constraints,
)

LEDGER_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS state_ledger (
        transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        action TEXT NOT NULL,
        payload TEXT NOT NULL,
        previous_hash TEXT,
        record_hash TEXT NOT NULL,
        status TEXT NOT NULL
    )
"""

ENTITIES_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS entities (
        entity_id TEXT PRIMARY KEY,
        capacity REAL NOT NULL,
        available_liquidity REAL NOT NULL,
        status TEXT NOT NULL,
        last_updated TEXT NOT NULL
    )
"""

IDEMPOTENCY_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        idempotency_key TEXT PRIMARY KEY,
        transaction_id INTEGER NOT NULL
    )
"""

# Keys every imported ledger row must carry. Same columns as the server's
# state_ledger table, which is what makes import a plain copy.
LEDGER_ROW_KEYS = frozenset(
    {
        "transaction_id",
        "timestamp",
        "entity_id",
        "action",
        "payload",
        "previous_hash",
        "record_hash",
        "status",
    }
)


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _hash_record(
    timestamp: str,
    entity_id: str,
    action: str,
    payload: str,
    previous_hash: str | None,
    status: str,
) -> str:
    """Hash material identical to the server engine's.

    Kept as a local copy (rather than importing the engine's private
    helper) so the SDK does not reach into server internals; parity is
    pinned by ``test_sdk_hash_matches_engine``.
    """
    material = "|".join(
        [
            timestamp,
            entity_id,
            action,
            payload,
            previous_hash or "GENESIS",
            status,
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _require_utf8(value: str, label: str) -> None:
    """Reject lone surrogates before they commit (see engine)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"Invalid intent: {label} must be valid UTF-8 text."
        ) from exc


def _as_float(value: Any, name: str) -> float:
    """Coerce a delta to float, rejecting bools and non-finite values.

    Mirrors the server's ``_validate_intent`` numeric checks: a bool is not
    a number here, and NaN/Infinity would corrupt stored state.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"Invalid intent: {name} must be a number."
        )
    if (isinstance(value, int) and abs(value) > 10**15) or not (
        math.isfinite(value)
    ):
        raise ValueError(f"Invalid intent: {name} must be finite.")
    return float(value)


def normalize_deltas(
    deltas: Mapping[str, Any] | Sequence[Any] | None,
) -> tuple[float, float]:
    """Normalize the ``deltas`` argument of ``WorldClient.intent``.

    Accepts None (no change), a mapping with optional ``"capacity"`` and
    ``"cash"`` keys, or a 2-tuple ``(delta_capacity, delta_cash)``. Missing
    entries default to 0.0. Returns ``(delta_capacity, delta_cash)``.
    """
    if deltas is None:
        return 0.0, 0.0
    if isinstance(deltas, Mapping):
        # A typo'd key ("capcity") used to be ignored, committing
        # a silent no-op intent instead of the requested change.
        unknown = set(deltas) - {"capacity", "cash"}
        if unknown:
            raise ValueError(
                "Invalid intent: unknown deltas keys "
                + ", ".join(sorted(map(repr, unknown)))
                + "; use 'capacity' and/or 'cash'."
            )
        raw_capacity = deltas.get("capacity", 0.0)
        raw_cash = deltas.get("cash", 0.0)
    elif isinstance(deltas, (tuple, list)) and len(deltas) == 2:
        raw_capacity, raw_cash = deltas
    else:
        raise ValueError(
            "Invalid intent: deltas must be None, a mapping with "
            "'capacity'/'cash' keys, or a (capacity, cash) pair."
        )
    return (
        _as_float(raw_capacity, "requested_delta_capacity"),
        _as_float(raw_cash, "requested_delta_cash"),
    )


def _validate_db_path(db_path: str | Path) -> str:
    """A real file path, or ValueError.

    LocalLedger(123) created a file named "123", "" crashed in
    sqlite, and ":memory:" bricked the store (every connect a
    fresh empty DB, so init tables vanished immediately).
    """
    if not isinstance(db_path, (str, Path)) or not str(db_path).strip():
        raise ValueError("db_path must be a non-empty path")
    if str(db_path).strip() == ":memory:":
        raise ValueError("db_path must be a file path, not :memory:")
    return str(db_path)


class LocalLedger:
    """A client-owned, hash-chained intent ledger.

    ``db_path`` is the client's own SQLite file. The ledger starts with
    the same seed entity as the server so offline validation runs against
    identical initial state.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = _validate_db_path(db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute(LEDGER_TABLE_DDL)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_sdk_ledger_entity "
                "ON state_ledger(entity_id)"
            )
            cursor.execute(IDEMPOTENCY_TABLE_DDL)
            cursor.execute(ENTITIES_TABLE_DDL)
            cursor.execute("SELECT COUNT(*) FROM entities")
            if cursor.fetchone()[0] == 0:
                cursor.execute(
                    "INSERT INTO entities "
                    "(entity_id, capacity, available_liquidity, status, last_updated)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        SEED_ENTITY_ID,
                        SEED_CAPACITY,
                        SEED_LIQUIDITY,
                        "ACTIVE",
                        _utcnow(),
                    ),
                )
            conn.commit()

    @property
    def latest_height(self) -> int:
        """Highest block height (transaction_id) in the ledger, 0 if empty."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MAX(transaction_id) FROM state_ledger"
            ).fetchone()
        return int(row[0]) if row[0] is not None else 0

    def intent(
        self,
        entity_id: str,
        action: str,
        deltas: Mapping[str, Any] | Sequence[Any] | None = None,
        note: str = "",
        actor: str | None = None,
        kind: str = INTENT_KIND_INTERNAL,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Validate an intent locally and append it to the client ledger.

        Same contract as the server's ``execute_deterministic_transition``:
        returns ``{"status": "COMMITTED" | "REJECTED", "details": {...}}``,
        raises ValueError only for malformed intents. The returned dict also
        carries ``transaction_id`` and ``timestamp`` for the appended row so
        callers (e.g. the timestamp sidecar) can index it.

        ``actor`` names the submitter, ``kind`` marks INTERNAL_STATE vs
        EXTERNAL_EFFECT, and ``idempotency_key`` deduplicates retries: a
        second submission with the same key returns the first submission's
        verdict without appending a new row.
        """
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise ValueError("Invalid intent: entity_id must be a non-empty string.")
        if not isinstance(action, str) or not action.strip():
            raise ValueError("Invalid intent: action must be a non-empty string.")
        if "|" in entity_id or "|" in action:
            # Hash material is "|".join(fields): "a|b"+"c" and
            # "a"+"b|c" hash identically, so a tampered row
            # still verified. Refuse the delimiter.
            raise ValueError(
                "Invalid intent: entity_id and action must not "
                "contain '|'."
            )
        if action.strip() in RESERVED_ACTIONS:
            raise ValueError(
                f"Invalid intent: action {action.strip()!r} is "
                "reserved for engine ledger events."
            )
        if not isinstance(note, str):
            raise ValueError(  # noqa: TRY004
                "Invalid intent: note must be a string."
            )
        if actor is not None and (not isinstance(actor, str) or not actor.strip()):
            raise ValueError("Invalid intent: actor must be a non-empty string.")
        if not isinstance(kind, str) or kind not in INTENT_KINDS:
            raise ValueError(
                "Invalid intent: kind must be 'INTERNAL_STATE' or 'EXTERNAL_EFFECT'."
            )
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str) or not idempotency_key
        ):
            raise ValueError(
                "Invalid intent: idempotency_key must be a non-empty string."
            )
        _require_utf8(entity_id, "entity_id")
        _require_utf8(action, "action")
        _require_utf8(note, "note")
        if actor is not None:
            _require_utf8(actor, "actor")
        if idempotency_key is not None:
            _require_utf8(idempotency_key, "idempotency_key")
        delta_capacity, delta_cash = normalize_deltas(deltas)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()

            if idempotency_key:
                cursor.execute(
                    "SELECT transaction_id FROM idempotency_keys "
                    "WHERE idempotency_key = ?",
                    (idempotency_key,),
                )
                seen = cursor.fetchone()
                if seen is not None:
                    replay = cursor.execute(
                        "SELECT transaction_id, timestamp, status, payload "
                        "FROM state_ledger WHERE transaction_id = ?",
                        (seen[0],),
                    ).fetchone()
                    if replay is not None:
                        conn.commit()
                        return {
                            "status": replay[2],
                            "details": json.loads(replay[3]),
                            "transaction_id": replay[0],
                            "timestamp": replay[1],
                        }

            cursor.execute(
                "SELECT capacity, available_liquidity, status FROM entities "
                "WHERE entity_id = ?",
                (entity_id,),
            )
            row = cursor.fetchone()
            timestamp = _utcnow()

            rejection_reason: str | None = None
            if row is None:
                rejection_reason = (
                    f"Unknown entity: {entity_id} is not in the state ledger."
                )
                current_capacity, current_cash, status = None, None, None
                target_capacity, target_cash = None, None
            else:
                current_capacity, current_cash, status = row
                rejection_reason = check_constraints(
                    current_capacity,
                    current_cash,
                    status,
                    delta_capacity,
                    delta_cash,
                )
                if isinstance(current_capacity, (int, float)) and not isinstance(
                    current_capacity, bool
                ) and isinstance(current_cash, (int, float)) and not isinstance(
                    current_cash, bool
                ) and math.isfinite(current_capacity) and math.isfinite(
                    current_cash
                ):
                    target_capacity = current_capacity + delta_capacity
                    target_cash = current_cash + delta_cash
                else:
                    # Corrupt stored state: REJECTED above, log it
                    # instead of crashing on the target math.
                    target_capacity, target_cash = None, None

            tx_status = "REJECTED" if rejection_reason else "COMMITTED"
            final_payload = {
                "intent": {
                    "entity_id": entity_id,
                    "action": action,
                    "requested_delta_capacity": delta_capacity,
                    "requested_delta_cash": delta_cash,
                    "note": note,
                    "actor": actor,
                    "kind": kind,
                    "idempotency_key": idempotency_key,
                },
                "previous_capacity": current_capacity,
                "previous_cash": current_cash,
                "target_capacity": target_capacity,
                "target_cash": target_cash,
                "reason": rejection_reason if rejection_reason else "Success",
            }
            payload_json = json.dumps(final_payload, sort_keys=True)

            cursor.execute(
                "SELECT record_hash FROM state_ledger "
                "ORDER BY transaction_id DESC LIMIT 1"
            )
            prev = cursor.fetchone()
            previous_hash = prev[0] if prev else None
            record_hash = _hash_record(
                timestamp, entity_id, action, payload_json, previous_hash, tx_status
            )

            cursor.execute(
                "INSERT INTO state_ledger "
                "(timestamp, entity_id, action, payload, previous_hash, "
                " record_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    timestamp,
                    entity_id,
                    action,
                    payload_json,
                    previous_hash,
                    record_hash,
                    tx_status,
                ),
            )
            transaction_id = cursor.lastrowid

            if idempotency_key:
                cursor.execute(
                    "INSERT OR REPLACE INTO idempotency_keys "
                    "(idempotency_key, transaction_id) VALUES (?, ?)",
                    (idempotency_key, transaction_id),
                )

            if tx_status == "COMMITTED":
                cursor.execute(
                    "UPDATE entities SET capacity = ?, available_liquidity = ?, "
                    "last_updated = ? WHERE entity_id = ?",
                    (target_capacity, target_cash, timestamp, entity_id),
                )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        return {
            "status": tx_status,
            "details": final_payload,
            "transaction_id": transaction_id,
            "timestamp": timestamp,
        }

    def verify_chain(self) -> tuple[bool, int | None]:
        """Verify the full hash chain. Same algorithm as the server.

        Returns (True, None) when every record's hash recomputes and every
        previous_hash links correctly, else (False, bad_transaction_id).
        """
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT transaction_id, timestamp, entity_id, action, payload,"
                " previous_hash, record_hash, status"
                " FROM state_ledger ORDER BY transaction_id ASC"
            ).fetchall()

        expected_previous: str | None = None
        expected_tx = 1
        for row in rows:
            tx_id = row["transaction_id"]
            if tx_id != expected_tx:
                # Heights start at 1 and are contiguous; a lone
                # tx-5 genesis replayed as if 1-4 never existed.
                return False, tx_id
            expected_tx += 1
            if any(
                "|" in row[field]
                for field in ("timestamp", "entity_id", "action")
                if isinstance(row[field], str)
            ):
                # Hash material is "|".join(fields): delimiter in
                # a field makes distinct rows hash identically.
                return False, tx_id
            # Mirror the engine: BLOBs in TEXT columns are a
            # broken row to report, not a TypeError to raise.
            if not all(
                isinstance(row[field], str)
                for field in (
                    "timestamp", "entity_id", "action", "payload",
                    "record_hash", "status",
                )
            ) or not (
                row["previous_hash"] is None
                or isinstance(row["previous_hash"], str)
            ):
                return False, tx_id
            if row["previous_hash"] != expected_previous:
                return False, tx_id
            recomputed = _hash_record(
                row["timestamp"],
                row["entity_id"],
                row["action"],
                row["payload"],
                row["previous_hash"],
                row["status"],
            )
            if recomputed != row["record_hash"]:
                return False, tx_id
            expected_previous = row["record_hash"]
        return True, None

    def get_ledger(
        self,
        entity_id: str | None = None,
        limit: int = 50,
        cursor: int | None = None,
    ) -> list[dict]:
        """Recent ledger rows, newest first. Same shape as the server's.

        ``cursor`` is an exclusive upper bound on transaction_id: only
        rows older than the cursor are returned.
        """
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 0 <= limit <= 2**63 - 1
        ):
            raise ValueError("limit must be an int >= 0")
        if cursor is not None and (
            isinstance(cursor, bool)
            or not isinstance(cursor, int)
            or not 0 <= cursor <= 2**63 - 1
        ):
            raise ValueError("cursor must be an int >= 0 or None")
        if entity_id is not None and (
            not isinstance(entity_id, str) or not entity_id
        ):
            raise ValueError("entity_id must be a non-empty string or None")
        query = "SELECT * FROM state_ledger"
        params: list = []
        clauses = []
        if entity_id:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if cursor is not None:
            clauses.append("transaction_id < ?")
            params.append(cursor)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY transaction_id DESC LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def get_entity(self, entity_id: str) -> dict | None:
        """Current materialized state for one entity, or None."""
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM entities WHERE entity_id = ?", (entity_id,)
            ).fetchone()
            return dict(row) if row else None

    def register_entity(
        self,
        entity_id: str,
        capacity: float,
        liquidity: float,
        actor: str | None = None,
    ) -> dict:
        """Register a new entity and log its creation on the ledger.

        Same contract as the server's ``register_entity``: inputs are
        validated the same way intents are, duplicates raise ValueError,
        and the creation is appended as a COMMITTED REGISTER_ENTITY row so
        it is auditable like every other state change.
        """
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise ValueError("Invalid entity: entity_id must be a non-empty string.")
        if len(entity_id) > 64:
            raise ValueError("Invalid entity: entity_id must be at most 64 characters.")
        if "/" in entity_id or "|" in entity_id or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F for ch in entity_id
        ):
            # Lock/unlock address entities by URL path segment: an id
            # with "/" registered fine but could never be locked via
            # the API; control chars break logs and headers.
            raise ValueError(
                "Invalid entity: entity_id must not contain '/' or "
                "control characters."
            )
        for name, value in (("capacity", capacity), ("liquidity", liquidity)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(  # noqa: TRY004
                    f"Invalid entity: {name} must be a number."
                )
            if (isinstance(value, int) and abs(value) > 10**15) or not (
                math.isfinite(value)
            ):
                raise ValueError(f"Invalid entity: {name} must be finite.")
            if value < 0:
                raise ValueError(f"Invalid entity: {name} must be non-negative.")
        if actor is not None and (not isinstance(actor, str) or not actor.strip()):
            raise ValueError("Invalid entity: actor must be a non-empty string.")
        _require_utf8(entity_id, "entity_id")
        if actor is not None:
            _require_utf8(actor, "actor")

        capacity = float(capacity)
        liquidity = float(liquidity)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM entities WHERE entity_id = ?", (entity_id,))
            if cursor.fetchone() is not None:
                raise ValueError(f"Entity already exists: {entity_id!r} is registered.")

            timestamp = _utcnow()
            cursor.execute(
                "INSERT INTO entities "
                "(entity_id, capacity, available_liquidity, status, "
                " last_updated) VALUES (?, ?, ?, ?, ?)",
                (entity_id, capacity, liquidity, "ACTIVE", timestamp),
            )

            payload = {
                "action": "REGISTER_ENTITY",
                "entity_id": entity_id,
                "initial_capacity": capacity,
                "initial_liquidity": liquidity,
                "actor": actor,
            }
            payload_json = json.dumps(payload, sort_keys=True)
            cursor.execute(
                "SELECT record_hash FROM state_ledger "
                "ORDER BY transaction_id DESC LIMIT 1"
            )
            prev = cursor.fetchone()
            previous_hash = prev[0] if prev else None
            record_hash = _hash_record(
                timestamp,
                entity_id,
                "REGISTER_ENTITY",
                payload_json,
                previous_hash,
                "COMMITTED",
            )
            cursor.execute(
                "INSERT INTO state_ledger "
                "(timestamp, entity_id, action, payload, previous_hash, "
                " record_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    timestamp,
                    entity_id,
                    "REGISTER_ENTITY",
                    payload_json,
                    previous_hash,
                    record_hash,
                    "COMMITTED",
                ),
            )
            transaction_id = cursor.lastrowid
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        return {
            "entity_id": entity_id,
            "capacity": capacity,
            "available_liquidity": liquidity,
            "status": "ACTIVE",
            "transaction_id": transaction_id,
            "timestamp": timestamp,
        }

    def replay_to(self, height: int) -> dict[str, dict[str, Any]]:
        """Rebuild materialized state by replaying COMMITTED rows.

        Starts from the seed state and applies every COMMITTED intent with
        ``transaction_id <= height`` in chain order. This is the primitive
        behind time-travel reads: ``state_at_block(N)`` and, via the
        timestamp sidecar, ``state_at_time(T)``.
        """
        # Exact int only: True replayed to height 1, 1.9 truncated
        # through the SQL comparison, NaN silently returned the
        # genesis state, and inf returned the latest.
        if type(height) is not int:
            raise ValueError(
                f"height must be an int, got {type(height).__name__}."
            )
        if height < 0:
            raise ValueError("height must be non-negative.")
        height = min(height, self.latest_height)

        state: dict[str, dict[str, Any]] = {
            SEED_ENTITY_ID: {
                "entity_id": SEED_ENTITY_ID,
                "capacity": SEED_CAPACITY,
                "available_liquidity": SEED_LIQUIDITY,
                "status": "ACTIVE",
            }
        }
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT entity_id, payload FROM state_ledger "
                "WHERE transaction_id <= ? AND status = 'COMMITTED' "
                "ORDER BY transaction_id ASC",
                (height,),
            ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            if payload.get("action") in ("LOCK_ENTITY", "UNLOCK_ENTITY"):
                # Locks are ledger events; dropping them synced a
                # locked server entity as ACTIVE locally.
                locked_id = payload.get("entity_id")
                entity = (
                    state.get(locked_id)
                    if isinstance(locked_id, str)
                    else None
                )
                if entity is None and isinstance(locked_id, str):
                    # Entity created outside the ledger (seed,
                    # transcript-knowledge): materialize from the
                    # lock row's recorded pre-image.
                    entity = state[locked_id] = {
                        "entity_id": locked_id,
                        "capacity": payload.get("previous_capacity", 0.0),
                        "available_liquidity": payload.get(
                            "previous_cash", 0.0
                        ),
                        "status": "ACTIVE",
                    }
                if entity is not None:
                    entity["status"] = (
                        "LOCKED"
                        if payload["action"] == "LOCK_ENTITY"
                        else "ACTIVE"
                    )
                continue
            if payload.get("action") == "REGISTER_ENTITY":
                new_id = payload.get("entity_id")
                if isinstance(new_id, str) and new_id:
                    state[new_id] = {
                        "entity_id": new_id,
                        "capacity": payload.get("initial_capacity", 0.0),
                        "available_liquidity": payload.get("initial_liquidity", 0.0),
                        "status": "ACTIVE",
                    }
                continue
            intent = payload.get("intent") or {}
            if not isinstance(intent, dict):
                raise ValueError(  # noqa: TRY004 - corrupt row
                    "corrupt ledger row: intent is not an object"
                )
            entity = state.get(intent.get("entity_id", ""))
            if entity is None:
                continue
            if payload.get("target_capacity") is not None:
                entity["capacity"] = payload["target_capacity"]
            if payload.get("target_cash") is not None:
                entity["available_liquidity"] = payload["target_cash"]
        return state

    def import_ledger_rows(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """Copy server ledger rows into this client ledger.

        Each row must carry the full ``state_ledger`` column set; hashes
        are preserved verbatim, so the imported prefix keeps verifying.
        Existing transaction_ids are skipped, materialized state is rebuilt
        from the merged chain, and the chain is verified before returning.
        Returns the number of rows actually inserted.
        """
        if rows is None or isinstance(rows, (str, bytes)):
            raise ValueError("rows must be a sequence of ledger row mappings")
        rows = list(rows)
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(  # noqa: TRY004 - payload shape
                    "each ledger row must be a mapping"
                )
            missing = LEDGER_ROW_KEYS - set(row.keys())
            if missing:
                raise ValueError(f"Ledger row is missing keys: {sorted(missing)}")
            # Validate shapes before insert: a bytes payload
            # crashed verify_chain with TypeError after the row
            # landed (rollback only ran on a False verdict), and
            # a bogus status imported cleanly.
            tx_id = row["transaction_id"]
            if type(tx_id) is not int or not 1 <= tx_id <= 2**63 - 1:
                # tx 0 breaks genesis: replay_to(0) must be the
                # seed state, and heights start at 1 everywhere.
                raise ValueError("transaction_id must be a positive int")
            for key in (
                "timestamp", "entity_id", "action", "payload",
                "record_hash",
            ):
                if not isinstance(row[key], str):
                    raise ValueError(f"{key} must be a string")  # noqa: TRY004
            if row["previous_hash"] is not None and not isinstance(
                row["previous_hash"], str
            ):
                raise ValueError("previous_hash must be a string or None")
            if any(
                "|" in row[key]
                for key in ("timestamp", "entity_id", "action")
            ):
                raise ValueError(
                    "timestamp/entity_id/action must not contain '|'"
                )
            if row["status"] not in ("COMMITTED", "REJECTED"):
                raise ValueError(
                    "status must be COMMITTED or REJECTED"
                )
            # Payload must be a JSON object before the row lands:
            # a correct-hash non-JSON payload imported cleanly,
            # then rebuild wiped entities to seed and replay_to
            # crashed on it permanently.
            try:
                parsed_payload = json.loads(row["payload"])
            except ValueError as exc:
                raise ValueError(
                    "payload must be a JSON object"
                ) from exc
            if not isinstance(parsed_payload, dict):
                raise ValueError(  # noqa: TRY004 - payload shape
                    "payload must be a JSON object"
                )
            # Identity consistency: SDK replay trusts the payload
            # entity_id/action, engine replay trusts the row's, so
            # a mismatch makes the same file diverge between
            # implementations. Reject before the row lands.
            payload_entity = parsed_payload.get("entity_id")
            if payload_entity is not None and payload_entity != row["entity_id"]:
                raise ValueError(
                    "payload entity_id must match row entity_id"
                )
            intent = parsed_payload.get("intent")
            if intent is not None and not isinstance(intent, dict):
                # A string intent landed, then crashed rebuild and
                # every later replay permanently.
                raise ValueError("payload intent must be an object")
            if isinstance(intent, dict):
                intent_entity = intent.get("entity_id")
                if (
                    intent_entity is not None
                    and intent_entity != row["entity_id"]
                ):
                    raise ValueError(
                        "payload intent entity_id must match row entity_id"
                    )
            payload_action = parsed_payload.get("action")
            if payload_action is not None and payload_action != row["action"]:
                raise ValueError("payload action must match row action")
            # Numeric state fields must be finite numbers or null:
            # a string target_capacity imported and crashed the
            # next intent; NaN/Infinity (which json.loads accepts)
            # poison materialized state the same way.
            for field in (
                "target_capacity", "target_cash",
                "previous_capacity", "previous_cash",
                "initial_capacity", "initial_liquidity",
            ):
                value = parsed_payload.get(field)
                if value is None:
                    continue
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or (isinstance(value, int) and abs(value) > 10**15)
                    or not math.isfinite(value)
                ):
                    raise ValueError(
                        f"payload field {field} must be a finite "
                        "number or null"
                    )

        inserted_ids: list[int] = []
        with closing(self._connect()) as conn:
            cursor = conn.cursor()
            for row in rows:
                cursor.execute(
                    "INSERT OR IGNORE INTO state_ledger "
                    "(transaction_id, timestamp, entity_id, action, payload, "
                    " previous_hash, record_hash, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["transaction_id"],
                        row["timestamp"],
                        row["entity_id"],
                        row["action"],
                        row["payload"],
                        row["previous_hash"],
                        row["record_hash"],
                        row["status"],
                    ),
                )
                if cursor.rowcount:
                    inserted_ids.append(int(row["transaction_id"]))
            conn.commit()

        ok, bad_id = self.verify_chain()
        if not ok:
            # Roll back the import so a failed sync leaves the ledger
            # exactly as it was before.
            if inserted_ids:
                placeholders = ",".join("?" for _ in inserted_ids)
                with closing(self._connect()) as conn:
                    # placeholders holds only literal "?" marks (one per
                    # id); the ids travel as bound parameters, so no
                    # value ever enters the SQL string (bandit B608 is
                    # a false positive here).
                    conn.execute(
                        "DELETE FROM state_ledger "
                        f"WHERE transaction_id IN ({placeholders})",  # nosec B608
                        inserted_ids,
                    )
                    conn.commit()
            raise ValueError(
                f"Imported rows break the hash chain at transaction {bad_id}."
            )

        self._rebuild_entities()
        self._rebuild_idempotency_keys()
        return len(inserted_ids)

    def _rebuild_idempotency_keys(self) -> None:
        """Rebuild the dedup table from the ledger payloads.

        Used after imports so a synced ledger keeps deduplicating retries:
        every row whose payload carries a non-empty ``idempotency_key``
        maps back to its transaction, first occurrence wins. Rows written
        before the schema seam (or with malformed payloads) carry no key
        and are skipped.
        """
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT transaction_id, payload FROM state_ledger "
                "ORDER BY transaction_id"
            ).fetchall()
        mappings: list[tuple[str, int]] = []
        for transaction_id, payload in rows:
            try:
                key = json.loads(payload).get("intent", {}).get("idempotency_key")
            except (json.JSONDecodeError, AttributeError):
                continue
            if isinstance(key, str) and key:
                mappings.append((key, int(transaction_id)))
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM idempotency_keys")
            conn.executemany(
                "INSERT OR IGNORE INTO idempotency_keys "
                "(idempotency_key, transaction_id) VALUES (?, ?)",
                mappings,
            )
            conn.commit()

    def _rebuild_entities(self) -> None:
        """Reset materialized state to the seed, then replay the chain.

        Used after imports so the entities table always reflects the
        ledger, never the other way around.

        Replay runs before any write, and the swap is one
        transaction: a replay crash (poisoned row) must leave the
        previous materialized state intact, not wiped to seed.
        """
        state = self.replay_to(self.latest_height)
        with closing(self._connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM entities")
                conn.executemany(
                    "INSERT INTO entities "
                    "(entity_id, capacity, available_liquidity, status, "
                    " last_updated) VALUES (?, ?, ?, ?, ?)",
                    [
                        (
                            entity_id,
                            entity["capacity"],
                            entity["available_liquidity"],
                            entity["status"],
                            _utcnow(),
                        )
                        for entity_id, entity in state.items()
                    ],
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise


def default_db_path() -> str:
    """Default client ledger location: ``~/.world/world_client.db``."""
    directory = Path(os.path.expanduser("~")) / ".world"
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory / "world_client.db")
