"""WorldClient: the offline-first WORLD SDK entry point.

A ``WorldClient`` owns two local files and needs no server:

- a ``LocalLedger`` (hash-chained, same entry format as the server ledger)
  where ``intent()`` validates and appends locally;
- an ``EmbeddingSidecar`` (sqlite3) holding the disposable embedding index
  and the client-side timestamp index.

Guarantee boundary, stated plainly: the ledger is the sole system of
record. The sidecar is derived and disposable. Verification
(``verify()``) walks the hash chain only: deterministic, LLM-free, no
second store in the integrity path.
"""

import logging
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from world_engine.core.engine import INTENT_KIND_INTERNAL
from world_sdk.index import (
    EmbeddingSidecar,
    _normalize_time,
    default_index_path,
)
from world_sdk.ledger import LocalLedger, default_db_path, normalize_deltas

logger = logging.getLogger(__name__)


class WorldClient:
    """Offline-first client for the WORLD deterministic ledger."""

    def __init__(
        self,
        ledger_path: str | Path | None = None,
        index_path: str | Path | None = None,
    ) -> None:
        # `or` redirected an explicit "" to ~/.world silently;
        # only None means "use the default".
        self.ledger = LocalLedger(
            default_db_path() if ledger_path is None else ledger_path
        )
        self.index = EmbeddingSidecar(
            default_index_path() if index_path is None else index_path
        )

    def _record_timestamp_best_effort(
        self, transaction_id: int, timestamp: str
    ) -> None:
        """Record a block timestamp without failing the write.

        The ledger commit has already landed when this runs and
        the sidecar is derived/disposable: raising here made the
        caller see failure for a committed intent, and a retry
        without an idempotency key committed it twice. Log and
        move on; rebuild_timestamp_index() can repair the index.
        """
        try:
            self.index.record_timestamp(transaction_id, timestamp)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning(
                "timestamp index write failed for block %s: %s",
                transaction_id,
                exc,
            )

    def intent(
        self,
        entity: str,
        action: str,
        deltas: Mapping[str, Any] | Sequence[Any] | None = None,
        note: str | None = None,
        actor: str | None = None,
        kind: str = INTENT_KIND_INTERNAL,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Propose an intent: validated and committed locally, no server.

        ``deltas`` may be None, a mapping with ``"capacity"``/``"cash"``
        keys, or a ``(delta_capacity, delta_cash)`` pair. Returns the
        server-shaped verdict ``{"status": ..., "details": ...}`` plus
        ``transaction_id`` and ``timestamp`` so callers can correlate
        the verdict with its block without re-querying. The
        block's timestamp is recorded in the client timestamp index
        automatically, so ``state_at_time`` works without extra bookkeeping.

        ``actor`` names the submitter, ``kind`` marks INTERNAL_STATE vs
        EXTERNAL_EFFECT, and ``idempotency_key`` deduplicates retries: a
        second submission with the same key returns the first verdict.
        """
        result = self.ledger.intent(
            entity,
            action,
            deltas=deltas,
            note="" if note is None else note,
            actor=actor,
            kind=kind,
            idempotency_key=idempotency_key,
        )
        self._record_timestamp_best_effort(
            int(result["transaction_id"]), str(result["timestamp"])
        )
        return {
            "status": result["status"],
            "details": result["details"],
            "transaction_id": result["transaction_id"],
            "timestamp": result["timestamp"],
        }

    def register_entity(
        self,
        entity_id: str,
        capacity: float,
        liquidity: float,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Register a new entity in the local ledger.

        Same contract as the server's entity registration: the creation
        is validated like an intent and appended as a COMMITTED
        REGISTER_ENTITY row, so it is auditable like every other change.
        """
        result = self.ledger.register_entity(
            entity_id, capacity, liquidity, actor=actor
        )
        # Registration is a block too: without its timestamp,
        # state_at_time raised after a register-only history.
        self._record_timestamp_best_effort(
            int(result["transaction_id"]), str(result["timestamp"])
        )
        return result

    def state_at_block(self, height: int) -> dict[str, dict[str, Any]]:
        """Materialized state after replaying the ledger to a block height."""
        return self.ledger.replay_to(height)

    def state_at_time(self, at_time: str | datetime) -> dict[str, dict[str, Any]]:
        """Materialized state as of a timestamp, resolved client-side.

        The timestamp is resolved to the latest block at or before it via
        the client timestamp index, then the local ledger is replayed to
        that height. Raises ValueError when no block exists at or before
        the given time.
        """
        height = self.index.resolve(at_time)
        if height is None:
            raise ValueError(f"No block recorded at or before {at_time}.")
        return self.state_at_block(height)

    def verify(self) -> tuple[bool, int | None]:
        """Verify the local hash chain. Deterministic and LLM-free."""
        return self.ledger.verify_chain()

    def add_embedding(self, block_height: int, vector: Sequence[Any]) -> None:
        """Index a caller-supplied embedding vector for a block height."""
        self.index.add(block_height, vector)

    def search(
        self, query_vector: Sequence[Any], k: int = 5
    ) -> list[tuple[int, float]]:
        """Top-k block heights by cosine similarity over indexed vectors."""
        return self.index.search(query_vector, k)

    def record_timestamp(self, block_height: int, block_time: str | datetime) -> None:
        """Manually record a block timestamp (e.g. when syncing)."""
        self.index.record_timestamp(block_height, block_time)

    def import_ledger_rows(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """Copy server ledger rows into the local ledger.

        Hashes are preserved verbatim and the merged chain is verified.
        Imported rows' timestamps are recorded in the client timestamp
        index so ``state_at_time`` covers synced history too. Returns the
        number of rows inserted.
        """
        # Materialize first: a generator was consumed by the
        # ledger import and re-iterated empty for timestamps.
        rows = list(rows)
        # Validate timestamps before any row lands: a bad
        # timestamp used to raise from record_timestamp after
        # the ledger import had already committed.
        for row in rows:
            if isinstance(row, Mapping) and isinstance(
                row.get("timestamp"), str
            ):
                _normalize_time(row["timestamp"])
        inserted = self.ledger.import_ledger_rows(rows)
        # Record timestamps only for rows that actually landed
        # as given: a skipped/forged duplicate (same id,
        # different hash/time) poisoned the index with a
        # timestamp for a block that never had it.
        for row in rows:
            tx_id = int(row["transaction_id"])
            stored = self.ledger.get_ledger(cursor=tx_id + 1, limit=1)
            if (
                stored
                and stored[0]["transaction_id"] == tx_id
                and stored[0]["record_hash"] == row["record_hash"]
                and stored[0]["timestamp"] == row["timestamp"]
            ):
                self._record_timestamp_best_effort(
                    tx_id, str(row["timestamp"])
                )
        return inserted

    def rebuild_timestamp_index(self) -> int:
        """Rebuild the timestamp index from the ledger. Returns rows recorded.

        The sidecar is derived and disposable, but until now
        there was no way to re-derive it: a fresh sidecar against
        an existing ledger made state_at_time raise for real
        history. Walks the ledger newest-first in pages and
        re-records every block timestamp; safe to run repeatedly.
        """
        rows: list[tuple[int, str]] = []
        cursor: int | None = None
        while True:
            page = self.ledger.get_ledger(limit=500, cursor=cursor)
            if not page:
                break
            for row in page:
                rows.append(
                    (int(row["transaction_id"]), str(row["timestamp"]))
                )
            cursor = int(page[-1]["transaction_id"])
            if cursor <= 1:
                break
        # Replace, not upsert: bogus sidecar rows for heights
        # that never existed must not survive the rebuild.
        return self.index.replace_timestamps(rows)

    def latest_height(self) -> int:
        """Highest block height in the local ledger."""
        return self.ledger.latest_height

    @staticmethod
    def normalize_deltas(
        deltas: Mapping[str, Any] | Sequence[Any] | None,
    ) -> tuple[float, float]:
        """Public alias for the deltas normalization used by ``intent``."""
        return normalize_deltas(deltas)
