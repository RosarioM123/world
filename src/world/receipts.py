"""Durable receipt store: the external system's side of idempotency.

WORLD's transaction lifecycle (see :mod:`world.transactions`) assumes
the external system honors an idempotency key and keeps a durable
receipt record that reconciliation can consult after a crash. This
module provides that record as a first-class component, for systems
WORLD itself operates and as a reference implementation of the
contract an external system must meet:

- The first receipt recorded for an idempotency key wins.
- Replaying an identical receipt returns the stored one (idempotent).
- A different receipt for the same key raises
  :class:`ReceiptConflictError` and the original is preserved.
  Conflicting evidence is never silently overwritten.
- Receipts are copied in and out; callers cannot alias stored state.

A receipt is evidence an external system reported an outcome. Storing
it durably makes the report checkable later; it does not make the
reported outcome true in the world.

Retention is the caller's explicit policy: pruning a receipt removes
the deduplication evidence for that key, so a later replay of the
action would no longer be recognized as a duplicate. Prune only keys
whose transactions are terminal and past the dispute window.
"""

from __future__ import annotations

import json
import math
import threading
import time
from typing import Any, Protocol, Self

from .core import _deepcopy_state


class ReceiptConflictError(Exception):
    """A different receipt already exists for this idempotency key."""


def _validate_receipt(receipt: Any) -> str:
    if not isinstance(receipt, dict):
        raise TypeError(f"receipt must be a dict, got {type(receipt).__name__}")
    key = receipt.get("idempotency_key")
    if not isinstance(key, str) or isinstance(key, bool):
        raise TypeError("receipt idempotency_key must be a string")
    if not key.strip() or key != key.strip():
        raise ValueError(
            "receipt idempotency_key must not be empty or padded with whitespace"
        )
    if set(receipt) <= {"idempotency_key"}:
        # An outcome-less receipt recorded first poisons the key:
        # the real receipt later conflicts with the empty one and
        # can never be stored. Transactions already refuse these;
        # the store must too, since it is also written directly.
        raise ValueError("receipt carries no outcome beyond its idempotency key")
    _require_strict_json(receipt)
    return key


def _require_strict_json(receipt: dict[str, Any]) -> None:
    """Both stores accept exactly the same receipts.

    The in-memory store used to accept int keys, NaN, and bytes
    that SQLite coerced ({1: "a"} stored as {"1": "a"}) or
    rejected, so a receipt could record in one store and conflict
    or vanish in the other. Strict JSON only, checked iteratively.
    """
    seen: set[int] = set()
    stack: list[Any] = [receipt]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                raise ValueError("receipt must not contain cycles or shared nodes")
            seen.add(id(node))
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str):
                    raise TypeError(
                        f"receipt keys must be strings, got {type(key).__name__}"
                    )
                if any(0xD800 <= ord(char) <= 0xDFFF for char in key):
                    raise ValueError("receipt key must not contain lone surrogates")
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, bool) or node is None:
            pass
        elif isinstance(node, int):
            if node.bit_length() > 4096:
                raise ValueError("receipt integer is too large to represent")
        elif isinstance(node, str):
            if any(0xD800 <= ord(char) <= 0xDFFF for char in node):
                raise ValueError("receipt string must not contain lone surrogates")
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError("receipt numbers must be finite")
        else:
            raise TypeError(
                f"receipt values must be JSON values, got {type(node).__name__}"
            )


def _canonical(receipt: dict[str, Any]) -> str:
    """Canonical JSON body; the identity a receipt conflict checks.

    Python equality conflates 1, True, and 1.0, so a replayed
    receipt with amt=True used to pass as identical to amt=1.
    Canonical JSON keeps those distinct, matching what SQLite
    actually stores.
    """
    parts: list[str] = []
    stack: list[tuple[str, Any]] = [("value", receipt)]
    while stack:
        kind, node = stack.pop()
        if kind == "text":
            parts.append(node)
        elif isinstance(node, dict):
            items = sorted(node.items())
            stack.append(("text", "}"))
            for index in range(len(items) - 1, -1, -1):
                key, item = items[index]
                if index < len(items) - 1:
                    stack.append(("text", ","))
                stack.append(("value", item))
                stack.append(("text", json.dumps(key) + ":"))
            stack.append(("text", "{"))
        elif isinstance(node, list):
            stack.append(("text", "]"))
            for index in range(len(node) - 1, -1, -1):
                if index < len(node) - 1:
                    stack.append(("text", ","))
                stack.append(("value", node[index]))
            stack.append(("text", "["))
        else:
            parts.append(json.dumps(node, allow_nan=False))
    return "".join(parts)


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"non-JSON constant {name} in stored receipt")


def _validate_prune_timestamp(timestamp: Any) -> float:
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        raise TypeError("prune timestamp must be a number")
    if not math.isfinite(timestamp):
        raise ValueError("prune timestamp must be finite")
    return float(timestamp)


def _validate_lookup_key(idempotency_key: Any) -> str:
    if not isinstance(idempotency_key, str):
        raise TypeError("idempotency_key must be a string")
    if not idempotency_key.strip() or idempotency_key != idempotency_key.strip():
        raise ValueError("idempotency_key must not be empty or padded with whitespace")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in idempotency_key):
        raise ValueError("idempotency_key must not contain lone surrogates")
    return idempotency_key


class ReceiptStore(Protocol):
    """The contract reconciliation relies on."""

    def record(self, receipt: dict[str, Any]) -> dict[str, Any]:
        """Store a receipt; return the stored copy for its key."""
        ...

    def get(self, idempotency_key: str) -> dict[str, Any] | None:
        """Return a copy of the receipt for a key, or None if absent."""
        ...

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        """Alias of get, shaped for transactions.reconcile."""
        ...


class InMemoryReceiptStore:
    """Process-local receipt store. Not durable across restarts."""

    def __init__(self) -> None:
        self._receipts: dict[str, tuple[dict[str, Any], float]] = {}
        self._lock = threading.Lock()

    def record(self, receipt: dict[str, Any]) -> dict[str, Any]:
        key = _validate_receipt(receipt)
        with self._lock:
            existing = self._receipts.get(key)
            if existing is not None:
                if _canonical(existing[0]) != _canonical(receipt):
                    raise ReceiptConflictError(
                        f"conflicting receipt for idempotency key {key!r}; "
                        "original preserved"
                    )
                return _deepcopy_state(existing[0])
            stored = _deepcopy_state(receipt)
            self._receipts[key] = (stored, time.time())
            return _deepcopy_state(stored)

    def get(self, idempotency_key: str) -> dict[str, Any] | None:
        _validate_lookup_key(idempotency_key)
        with self._lock:
            existing = self._receipts.get(idempotency_key)
            return _deepcopy_state(existing[0]) if existing else None

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        return self.get(idempotency_key)

    def prune_before(self, timestamp: float) -> int:
        """Delete receipts recorded before ``timestamp``; return count.

        Explicit retention policy only: see the module docstring for
        why pruning removes deduplication evidence.
        """
        timestamp = _validate_prune_timestamp(timestamp)
        with self._lock:
            stale = [k for k, (_, ts) in self._receipts.items() if ts < timestamp]
            for k in stale:
                del self._receipts[k]
            return len(stale)

    def __len__(self) -> int:
        with self._lock:
            return len(self._receipts)


class SqliteReceiptStore:
    """Receipt store durable on disk (SQLite, standard library only).

    One row per idempotency key, primary-key enforced, so concurrent
    writers racing the same key serialize in the database and exactly
    one receipt wins. The receipt body is stored as canonical JSON;
    a receipt that is not JSON-serializable is rejected before any
    write. Safe to share one instance across threads.
    """

    def __init__(self, path: Any) -> None:
        import sqlite3
        from pathlib import Path

        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # RLock: record() re-enters get() on the conflict path.
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS receipts ("
            "idempotency_key TEXT PRIMARY KEY, "
            "receipt_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL)"
        )
        self._conn.commit()
        # An incompatible pre-existing table makes CREATE a no-op
        # and every later operation fail late and confusingly.
        # Validate the schema now, at open.
        # Shape alone is not the schema: a COLLATE NOCASE key
        # merges distinct idempotency keys, nullable body columns
        # admit evidence-free rows, a trigger can rewrite receipts
        # on insert, and a view named receipts passes table_info
        # while rejecting every write. Validate all of it at open.
        problems: list[str] = []
        master = self._conn.execute(
            "SELECT type, sql FROM sqlite_master WHERE name = 'receipts'"
        ).fetchall()
        if len(master) != 1 or master[0][0] != "table":
            problems.append("receipts is not a table")
        table_sql = (master[0][1] or "") if master else ""
        if "collate" in table_sql.lower():
            problems.append("receipts table declares a collation")
        triggers = self._conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'trigger' AND tbl_name = 'receipts'"
        ).fetchall()
        if triggers:
            problems.append(f"receipts table has triggers {[t[0] for t in triggers]}")
        foreign_keys = self._conn.execute(
            "PRAGMA foreign_key_list(receipts)"
        ).fetchall()
        if foreign_keys:
            problems.append("receipts table declares foreign keys")
        columns = self._conn.execute("PRAGMA table_info(receipts)").fetchall()
        shape = [(row[1], row[2].upper(), row[5]) for row in columns]
        expected = [
            ("idempotency_key", "TEXT", 1),
            ("receipt_json", "TEXT", 0),
            ("recorded_at", "REAL", 0),
        ]
        if shape != expected:
            problems.append(f"column shape {shape!r} != {expected!r}")
        else:
            # receipt_json and recorded_at must be NOT NULL with no
            # default that could fabricate a row. The primary key
            # column reports notnull=0 in SQLite unless declared
            # explicitly, and the key constraint itself rejects
            # NULL keys in a rowid table, so it is not required.
            for row in columns[1:]:
                if row[3] != 1:
                    problems.append(f"column {row[1]} is nullable")
                if row[4] is not None:
                    problems.append(f"column {row[1]} declares a default")
        for index in self._conn.execute("PRAGMA index_list(receipts)").fetchall():
            # index_list: seq, name, unique, origin, partial.
            if index[3] != "pk":
                problems.append(f"receipts table has extra index {index[1]}")
                continue
            for xinfo in self._conn.execute(
                f"PRAGMA index_xinfo({index[1]!r})"
            ).fetchall():
                # index_xinfo: seqno, cid, name, desc, coll, key.
                if xinfo[5] and xinfo[4].upper() != "BINARY":
                    problems.append(
                        f"primary key collation is {xinfo[4]}, not BINARY"
                    )
        if problems:
            self._conn.close()
            self._closed = True
            raise ValueError(
                "incompatible receipts table schema: " + "; ".join(problems)
            )

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("receipt store is closed")

    def record(self, receipt: dict[str, Any]) -> dict[str, Any]:
        import sqlite3

        key = _validate_receipt(receipt)
        body = _canonical(receipt)
        with self._lock:
            # Checked inside the lock: close() takes the same lock,
            # so an operation queued behind a close sees the closed
            # flag instead of leaking sqlite3.ProgrammingError from
            # a closed connection.
            self._require_open()
            try:
                self._conn.execute(
                    "INSERT INTO receipts VALUES (?, ?, ?)",
                    (key, body, time.time()),
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                self._conn.rollback()
                try:
                    existing = self.get(key)
                except ValueError as exc:
                    raise ReceiptConflictError(
                        f"existing receipt row for idempotency key {key!r} "
                        "is corrupt; original preserved"
                    ) from exc
                if existing is None or _canonical(existing) != body:
                    raise ReceiptConflictError(
                        f"conflicting receipt for idempotency key {key!r}; "
                        "original preserved"
                    ) from None
                return existing
            return _deepcopy_state(receipt)

    def get(self, idempotency_key: str) -> dict[str, Any] | None:
        _validate_lookup_key(idempotency_key)
        with self._lock:
            self._require_open()
            row = self._conn.execute(
                "SELECT receipt_json FROM receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        raw = row[0]
        if not isinstance(raw, str):
            raise ValueError(  # noqa: TRY004 - corrupt stored value, not a caller type error
                f"corrupt receipt row for key {idempotency_key!r}: not text"
            )
        try:
            parsed = json.loads(
                raw,
                parse_constant=_reject_json_constant,
            )
        except (ValueError, RecursionError) as exc:
            raise ValueError(
                f"corrupt receipt row for key {idempotency_key!r}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValueError(  # noqa: TRY004 - corrupt stored value
                f"corrupt receipt row for key {idempotency_key!r}: "
                "receipt is not a mapping"
            )
        try:
            embedded_key = _validate_receipt(parsed)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"corrupt receipt row for key {idempotency_key!r}: {exc}"
            ) from exc
        if embedded_key != idempotency_key:
            raise ValueError(
                f"corrupt receipt row for key {idempotency_key!r}: "
                f"embedded idempotency_key is {embedded_key!r}"
            )
        return parsed

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        return self.get(idempotency_key)

    def prune_before(self, timestamp: float) -> int:
        """Delete receipts recorded before ``timestamp``; return count."""
        timestamp = _validate_prune_timestamp(timestamp)
        with self._lock:
            self._require_open()
            cur = self._conn.execute(
                "DELETE FROM receipts WHERE recorded_at < ?", (timestamp,)
            )
            self._conn.commit()
            return cur.rowcount

    def __len__(self) -> int:
        with self._lock:
            self._require_open()
            row = self._conn.execute("SELECT COUNT(*) FROM receipts").fetchone()
        return int(row[0])

    def close(self) -> None:
        """Close the store; harmless to call more than once.

        Operations after close raise RuntimeError with a clear
        message instead of leaking sqlite3.ProgrammingError.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
