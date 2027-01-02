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
import os
import threading
import time
import unicodedata
from typing import Any, Protocol, Self

from .core import _BUSY_TIMEOUT_MS, _ddl_scan_forms, _deepcopy_state


class ReceiptConflictError(Exception):
    """A different receipt already exists for this idempotency key."""


def _require_canonical_key(plain: str) -> str:
    """Shared identity policy for idempotency keys.

    A control, format, or decomposed spelling displays as an
    existing key but compares unequal, minting a second
    deduplication identity for the same external action.
    """
    if not plain.strip() or plain != plain.strip():
        raise ValueError("idempotency_key must not be empty or padded with whitespace")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in plain):
        raise ValueError("idempotency_key must not contain lone surrogates")
    for char in plain:
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char in "\u2800\u3164\uffa0\u115f\u1160":
            raise ValueError(
                "idempotency_key must not contain control or format characters"
            )
    if plain != unicodedata.normalize("NFC", plain):
        raise ValueError("idempotency_key must be in NFC normalized form")
    return plain


def _validate_receipt(receipt: Any) -> str:
    if not isinstance(receipt, dict):
        raise TypeError(f"receipt must be a dict, got {type(receipt).__name__}")
    key = receipt.get("idempotency_key")
    if not isinstance(key, str) or isinstance(key, bool):
        raise TypeError("receipt idempotency_key must be a string")
    key = _require_canonical_key(str.__str__(key))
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


def _parse_receipt_json(raw: str) -> Any:
    """Parse stored receipt JSON iteratively, at any depth.

    json.loads recurses in C: a receipt nested deeper than the
    interpreter limit recorded fine (canonicalization here is
    iterative) and then read back as corrupt, so the store held
    evidence it could never return. Scalar tokens still go
    through the standard decoder, so string escapes and number
    grammar match json exactly; duplicate object keys, which
    json.loads silently collapses last-wins, are rejected as
    ambiguous evidence.
    """
    decoder = json.JSONDecoder(parse_constant=_reject_json_constant)
    length = len(raw)
    index = 0

    def skip_ws() -> None:
        nonlocal index
        while index < length and raw[index] in " \t\n\r":
            index += 1

    def parse_scalar() -> Any:
        nonlocal index
        if index >= length or raw[index] not in '"-0123456789tfnNI':
            raise ValueError(f"unexpected character at offset {index}")
        value, end = decoder.raw_decode(raw, index)
        index = end
        return value

    # Frames: [container, stage, pending_key]. Stages: "key"
    # (dict, key or closing brace when first), "value" (element or
    # member value), "after" (comma or closing bracket).
    stack: list[list[Any]] = []
    root: Any = None
    have_root = False

    def attach(value: Any) -> None:
        nonlocal root, have_root
        if not stack:
            root = value
            have_root = True
            return
        frame = stack[-1]
        if isinstance(frame[0], list):
            frame[0].append(value)
        else:
            if frame[2] in frame[0]:
                raise ValueError(f"duplicate key {frame[2]!r} in stored receipt")
            frame[0][frame[2]] = value
            frame[2] = None
        frame[1] = "after"

    def parse_value() -> None:
        nonlocal index
        skip_ws()
        if index < length and raw[index] == "{":
            index += 1
            stack.append([{}, "key_first", None])
        elif index < length and raw[index] == "[":
            index += 1
            stack.append([[], "value_first", None])
        else:
            attach(parse_scalar())

    skip_ws()
    if index >= length:
        raise ValueError("empty stored receipt")
    parse_value()
    while stack:
        frame = stack[-1]
        container, stage = frame[0], frame[1]
        skip_ws()
        if index >= length:
            raise ValueError("unterminated stored receipt")
        char = raw[index]
        if stage in ("key_first", "key"):
            if char == "}" and stage == "key_first":
                index += 1
                attach(stack.pop()[0])
                continue
            if char != '"':
                raise ValueError(f"expected object key at offset {index}")
            key, end = decoder.raw_decode(raw, index)
            index = end
            skip_ws()
            if index >= length or raw[index] != ":":
                raise ValueError(f"expected colon at offset {index}")
            index += 1
            frame[2] = key
            frame[1] = "value"
            parse_value()
        elif stage == "value_first":
            if char == "]":
                index += 1
                attach(stack.pop()[0])
                continue
            frame[1] = "value"
            parse_value()
        elif stage == "value":
            # Only list elements reach here unparsed; dict member
            # values are parsed from the key stage above.
            parse_value()
        elif stage == "after":
            closing = "}" if isinstance(container, dict) else "]"
            if char == ",":
                index += 1
                frame[1] = "key" if isinstance(container, dict) else "value"
            elif char == closing:
                index += 1
                attach(stack.pop()[0])
            else:
                raise ValueError(f"expected comma or {closing} at offset {index}")
        else:  # pragma: no cover - internal stage invariant
            raise ValueError(f"unknown parser stage {stage!r}")
    skip_ws()
    if not have_root or index != length:
        raise ValueError("trailing data after stored receipt")
    return root


def _plain_scalar(node: Any) -> Any:
    """Plain copy of a JSON scalar, bypassing subclass overrides.

    A str/int/float subclass can lie through __str__/__int__/
    __float__ (and through equality and hashing), so validation
    reading one value and canonicalization reading another could
    file a receipt under a key its body does not carry. The
    unbound base-class slots read the underlying value directly.
    Non-JSON values pass through untouched; strict validation on
    the snapshot rejects them before anything is stored.
    """
    if node is None or isinstance(node, bool):
        return node
    if isinstance(node, str):
        return node if type(node) is str else str.__str__(node)
    if isinstance(node, int):
        return node if type(node) is int else int.__int__(node)
    if isinstance(node, float):
        return node if type(node) is float else float.__float__(node)
    return node


def _snapshot_receipt(receipt: Any) -> dict[str, Any]:
    """One plain-copy snapshot of the caller's receipt, iteratively.

    Validation and canonicalization used to traverse the caller's
    object separately, so a dict subclass whose items() changes
    its story between calls, or str-subclass keys with identity
    hashing that let duplicate canonical keys coexist, produced a
    body that disagreed with the validated receipt. In SQLite the
    duplicate-key body was inserted and committed before the
    return path rejected it, leaving a permanently corrupt row
    that poisoned the key. Everything downstream now reads only
    this snapshot: containers are read through unbound dict/list
    operations (subclass items()/__iter__ overrides never run),
    scalars are plain copies, and duplicate canonical keys are
    detected during the copy, before any store write.
    """
    if not isinstance(receipt, dict):
        raise TypeError(f"receipt must be a dict, got {type(receipt).__name__}")
    root: dict[str, Any] = {}
    seen: set[int] = set()
    stack: list[tuple[Any, Any]] = [(receipt, root)]
    while stack:
        src, dst = stack.pop()
        if id(src) in seen:
            raise ValueError("receipt must not contain cycles or shared nodes")
        seen.add(id(src))
        if isinstance(src, dict):
            for key, value in dict.items(src):
                if not isinstance(key, str):
                    raise TypeError(
                        f"receipt keys must be strings, got {type(key).__name__}"
                    )
                plain_key = _plain_scalar(key)
                if plain_key in dst:
                    raise ValueError(f"duplicate key {plain_key!r} in receipt")
                if isinstance(value, (dict, list)):
                    child: Any = {} if isinstance(value, dict) else []
                    dst[plain_key] = child
                    stack.append((value, child))
                else:
                    dst[plain_key] = _plain_scalar(value)
        else:
            for index in range(list.__len__(src)):
                value = list.__getitem__(src, index)
                if isinstance(value, (dict, list)):
                    child = {} if isinstance(value, dict) else []
                    dst.append(child)
                    stack.append((value, child))
                else:
                    dst.append(_plain_scalar(value))
    return root


def _prepare_receipt(receipt: Any) -> tuple[str, str, dict[str, Any]]:
    """Snapshot, validate, canonicalize, and prove returnable.

    Returns (idempotency key, canonical body, parsed body). The
    body is parsed back and re-canonicalized before either store
    writes anything, so a receipt that cannot be read back is
    rejected up front instead of committed and then discovered
    corrupt on every later read.
    """
    snapshot = _snapshot_receipt(receipt)
    key = _validate_receipt(snapshot)
    body = _canonical(snapshot)
    parsed = _parse_receipt_json(body)
    if (
        not isinstance(parsed, dict)
        or _canonical(parsed) != body
        or _validate_receipt(parsed) != key
    ):
        raise ValueError("receipt body does not round-trip through canonical JSON")
    return key, body, parsed


def _validate_prune_timestamp(timestamp: Any) -> float:
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        raise TypeError("prune timestamp must be a number")
    # Plain copy before any comparison or conversion: a float
    # subclass with lying __lt__/__gt__, or an int subclass whose
    # __float__ returns 1e308, deleted every receipt when the
    # caller asked to prune before 0.
    timestamp = (
        float.__float__(timestamp)
        if isinstance(timestamp, float)
        else int.__int__(timestamp)
    )
    if isinstance(timestamp, float):
        if not math.isfinite(timestamp):
            raise ValueError("prune timestamp must be finite")
        return timestamp
    # A huge integer timestamp is finite but float() overflows on
    # it. Clamp to the float range: recorded_at values are real
    # epoch floats, so clamping preserves prune semantics.
    limit = 1.7976931348623157e308
    return (
        max(-limit, min(limit, float(timestamp)))
        if abs(timestamp) < 10**308
        else (limit if timestamp > 0 else -limit)
    )


def _validate_lookup_key(idempotency_key: Any) -> str:
    if not isinstance(idempotency_key, str):
        raise TypeError("idempotency_key must be a string")
    # Normalize to a plain string: a str subclass can lie through
    # __hash__/__eq__/__str__, which would make the in-memory and
    # SQLite lookups disagree about which receipt a key names.
    plain = _plain_scalar(idempotency_key)
    return _require_canonical_key(plain)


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
        self._receipts: dict[str, tuple[dict[str, Any], int | float]] = {}
        # key -> (id(receipt), recorded_at, validated parsed copy).
        # Re-preparing every entry on every operation made the
        # store quadratic; an entry whose object identity,
        # timestamp, and content still match its validated copy
        # needs no re-preparation. Replacement or mutation breaks
        # the match and falls through to full validation.
        self._validated: dict[
            str, tuple[int, int | float, dict[str, Any]]
        ] = {}
        self._lock = threading.Lock()

    def _validate_entries(self) -> dict[str, tuple[dict[str, Any], int | float]]:
        """Validated snapshot of every stored entry.

        Parity with the SQLite store, which validates rows at
        open and on read: a planted entry naming another key, or
        carrying a text or infinite timestamp, was returned as
        evidence, crashed pruning, or could never be pruned.
        Caller holds the lock.
        """
        if not isinstance(self._receipts, dict):
            raise ValueError(  # noqa: TRY004 - corrupt stored value
                "corrupt receipt store: receipts is not a mapping"
            )
        validated: dict[str, tuple[dict[str, Any], int | float]] = {}
        for raw_key, entry in dict.items(self._receipts):
            if not isinstance(raw_key, str):
                raise ValueError(  # noqa: TRY004 - corrupt stored value
                    "corrupt receipt entry: key is not a string"
                )
            key = str.__str__(raw_key)
            try:
                _validate_lookup_key(key)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"corrupt receipt entry for key {key!r}: {exc}"
                ) from exc
            if key in validated:
                raise ValueError(f"corrupt receipt entry: duplicate key {key!r}")
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise ValueError(
                    f"corrupt receipt entry for key {key!r}: not a receipt/timestamp pair"
                )
            receipt, recorded_at = entry[0], entry[1]
            cached = self._validated.get(key)
            if (
                cached is not None
                and type(receipt) is dict
                and cached[0] == id(receipt)
                and type(recorded_at) is type(cached[1])
                and recorded_at == cached[1]
                and receipt == cached[2]
            ):
                embedded_key, parsed = key, cached[2]
            else:
                try:
                    embedded_key, _body, parsed = _prepare_receipt(
                        receipt
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"corrupt receipt entry for key {key!r}: {exc}"
                    ) from exc
            if embedded_key != key:
                raise ValueError(
                    f"corrupt receipt entry for key {key!r}: "
                    f"embedded idempotency_key is {embedded_key!r}"
                )
            if (
                isinstance(recorded_at, bool)
                or not isinstance(recorded_at, (int, float))
                or (
                    isinstance(recorded_at, float)
                    and not math.isfinite(float.__float__(recorded_at))
                )
                or recorded_at < 0
            ):
                raise ValueError(
                    f"corrupt receipt entry for key {key!r}: "
                    "recorded_at is not a finite number"
                )
            plain_ts = (
                float.__float__(recorded_at)
                if isinstance(recorded_at, float)
                else int.__int__(recorded_at)
            )
            # Keep ints unconverted: float(10**400) overflowed
            # and wedged every operation, though the module
            # treats huge ints as finite elsewhere. Prune
            # comparisons work in mixed int/float space.
            validated[key] = (parsed, plain_ts)
            self._validated[key] = (id(receipt), plain_ts, parsed)
        return validated

    def record(self, receipt: dict[str, Any]) -> dict[str, Any]:
        # One plain-copy snapshot, proven returnable before the
        # store is touched; see _prepare_receipt.
        key, body, stored = _prepare_receipt(receipt)
        with self._lock:
            entries = self._validate_entries()
            existing = entries.get(key)
            if existing is not None:
                if _canonical(existing[0]) != body:
                    raise ReceiptConflictError(
                        f"conflicting receipt for idempotency key {key!r}; "
                        "original preserved"
                    )
                return _deepcopy_state(existing[0])
            recorded_at = time.time()
            self._receipts[key] = (stored, recorded_at)
            self._validated[key] = (
                id(stored), recorded_at, _deepcopy_state(stored)
            )
            return _deepcopy_state(stored)

    def get(self, idempotency_key: str) -> dict[str, Any] | None:
        idempotency_key = _validate_lookup_key(idempotency_key)
        with self._lock:
            existing = self._validate_entries().get(idempotency_key)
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
            entries = self._validate_entries()
            stale = {k for k, (_, ts) in entries.items() if ts < timestamp}
            # Rebuild in one assignment from the validated plain
            # keys: deleting by plain key from a dict holding a
            # str-subclass key with identity hashing raised
            # KeyError after earlier entries were already deleted,
            # a partial prune with the count lost.
            self._receipts = {
                k: entry for k, entry in entries.items() if k not in stale
            }
            self._validated = {}
            return len(stale)

    def __len__(self) -> int:
        with self._lock:
            return len(self._validate_entries())


# Stored-row reads go through typeof() and CAST(... AS BLOB) so a
# row holding invalid UTF-8 text, a BLOB, or a NULL surfaces as
# bytes this module can reject cleanly, instead of sqlite3 raising
# a raw OperationalError while decoding the column. The CASE keeps
# a TEXT/BLOB recorded_at from being decoded at all; only numeric
# timestamps come back as numbers.
_ROW_SELECT = (
    "SELECT typeof(idempotency_key), CAST(idempotency_key AS BLOB), "
    "typeof(receipt_json), CAST(receipt_json AS BLOB), "
    "typeof(recorded_at), "
    "CASE WHEN typeof(recorded_at) IN ('real', 'integer') "
    "THEN recorded_at END FROM receipts"
)
_ROW_METADATA_SELECT = (
    "SELECT typeof(idempotency_key), CAST(idempotency_key AS BLOB), "
    "typeof(recorded_at), "
    "CASE WHEN typeof(recorded_at) IN ('real', 'integer') "
    "THEN recorded_at END FROM receipts"
)


def _decode_stored_text(raw: Any, type_name: Any, label: str) -> str:
    if type_name != "text" or not isinstance(raw, (bytes, bytearray)):
        raise ValueError(f"corrupt receipt row: {label} is {type_name}, not text")
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"corrupt receipt row: {label} is not valid UTF-8") from exc


def _validate_stored_key(key_type: Any, key_raw: Any) -> str:
    key = _decode_stored_text(key_raw, key_type, "idempotency_key")
    try:
        return _validate_lookup_key(key)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"corrupt receipt row for key {key!r}: {exc}") from exc


def _validate_stored_recorded_at(
    key: str, recorded_type: Any, recorded_at: Any
) -> None:
    # A TEXT recorded_at compares greater than every number in
    # SQLite and Inf greater than every prune timestamp, so either
    # is prune-immune evidence that can never be retired. Only a
    # finite number is a timestamp this store could have written.
    if recorded_type not in ("real", "integer") or not isinstance(
        recorded_at, (int, float)
    ):
        raise ValueError(
            f"corrupt receipt row for key {key!r}: "
            f"recorded_at is {recorded_type}, not a number"
        )
    if isinstance(recorded_at, float) and not math.isfinite(recorded_at):
        raise ValueError(
            f"corrupt receipt row for key {key!r}: recorded_at is not finite"
        )
    if recorded_at < 0:
        # No store-written receipt is pre-epoch; a planted negative
        # timestamp is evidence prune_before(0) silently deletes.
        raise ValueError(
            f"corrupt receipt row for key {key!r}: recorded_at is negative"
        )


def _validate_stored_row(row: tuple[Any, ...]) -> tuple[str, dict[str, Any]]:
    """Validate one stored row tuple from _ROW_SELECT.

    A NULL or BLOB primary key is counted by COUNT(*) but can
    never be found by a text-key lookup, so the receipt it carries
    is invisible evidence and a later record for its embedded key
    duplicates instead of conflicting. Every column is checked the
    same way on open and on read, so corrupt rows fail closed with
    a clean ValueError instead of being miscounted, missed, or
    left prune-immune.
    """
    key_type, key_raw, json_type, json_raw, recorded_type, recorded_at = row
    key = _validate_stored_key(key_type, key_raw)
    _validate_stored_recorded_at(key, recorded_type, recorded_at)
    if json_type != "text" or not isinstance(json_raw, (bytes, bytearray)):
        raise ValueError(
            f"corrupt receipt row for key {key!r}: "
            f"receipt_json is {json_type}, not text"
        )
    try:
        raw = bytes(json_raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"corrupt receipt row for key {key!r}: receipt_json is not valid UTF-8"
        ) from exc
    try:
        parsed = _parse_receipt_json(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"corrupt receipt row for key {key!r}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(  # noqa: TRY004 - corrupt stored value
            f"corrupt receipt row for key {key!r}: receipt is not a mapping"
        )
    try:
        embedded_key = _validate_receipt(parsed)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"corrupt receipt row for key {key!r}: {exc}") from exc
    if embedded_key != key:
        raise ValueError(
            f"corrupt receipt row for key {key!r}: "
            f"embedded idempotency_key is {embedded_key!r}"
        )
    return key, parsed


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

        if isinstance(path, (str, os.PathLike)):
            raw = os.fspath(path)
            if isinstance(raw, bytes):
                raw = os.fsdecode(raw)
            if not raw.strip():
                raise ValueError("receipt store path must not be blank")
            if raw.strip() == ":memory:":
                # Pre-creating a literal ":memory:" file and then
                # opening a private in-memory DB silently lost
                # every receipt on reopen.
                raise ValueError(
                    "receipt store path must be a file path, "
                    "not :memory:"
                )
            path = Path(raw).expanduser()
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Receipt bodies are external-outcome evidence; the world
        # DB is 0o600 and the store must not be group-readable
        # beside it. Pre-create private, tighten existing.
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(self._path, 0o600)
        except OSError:
            pass
        # RLock: record() re-enters get() on the conflict path.
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        try:
            # Mirror World._connect: set the busy timeout before
            # anything that can block on a write lock, and retry
            # the WAL switch, which SQLite can refuse at once with
            # "database is locked" (without honouring the busy
            # timeout) when several handles first-open the same new
            # file at the same time. Once in WAL mode the pragma is
            # a no-op, so the retry converges.
            self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            encoding = self._conn.execute("PRAGMA encoding").fetchone()
            if encoding and str(encoding[0]).lower() not in ("utf-8", "utf8"):
                # A pre-created UTF-16 database opens and writes,
                # then every readback is corrupt: the key is
                # poisoned by evidence the store itself wrote.
                raise ValueError(
                    f"incompatible receipts database encoding "
                    f"{encoding[0]!r}: expected UTF-8"
                )
            for attempt in range(50):
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc) or attempt == 49:
                        raise
                    time.sleep(0.1)
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS receipts ("
                # NOT NULL explicitly: a bare TEXT PRIMARY KEY in a
                # rowid table still admits NULL keys, and each NULL row
                # is invisible evidence no lookup can ever find.
                "idempotency_key TEXT PRIMARY KEY NOT NULL, "
                "receipt_json TEXT NOT NULL, "
                "recorded_at REAL NOT NULL)"
            )
            self._conn.commit()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.chmod(str(self._path) + suffix, 0o600)
                except OSError:
                    pass
        except BaseException:
            self._conn.close()
            self._closed = True
            raise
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
        # Normalized scan: ON\nCONFLICT, ON/**/CONFLICT, and
        # WITHOUT/**/ROWID spellings slipped past raw substring
        # checks while SQLite honored the clause, silently
        # overwriting or dropping the first receipt for a key.
        scan = _ddl_scan_forms(table_sql)[1].lower()
        if "collate" in scan:
            problems.append("receipts table declares a collation")
        if "on conflict" in scan:
            # ON CONFLICT REPLACE silently overwrites the first
            # receipt for a key; IGNORE returns a receipt that was
            # never stored. Either breaks one-receipt-per-key.
            problems.append("receipts table declares an on conflict clause")
        if "without rowid" in scan:
            problems.append("receipts table is without rowid")
        if "check" in scan:
            # A CHECK constraint can reject legitimate receipts
            # at insert, where the IntegrityError was misreported
            # as a receipt conflict against a nonexistent original.
            problems.append("receipts table declares a check constraint")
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
        # table_xinfo, not table_info: the latter hides generated
        # and hidden columns entirely, so an extra generated column
        # passed validation while its expression could reject
        # legitimate receipts at insert (bad JSON path, ESCAPE
        # length) or amplify every stored row, exactly like the
        # CHECK constraints rejected above. xinfo row[6] is the
        # hidden flag: 0 normal, 1 hidden, 2 generated virtual,
        # 3 generated stored.
        columns = self._conn.execute("PRAGMA table_xinfo(receipts)").fetchall()
        for row in columns:
            if len(row) > 6 and row[6] != 0:
                problems.append(f"column {row[1]} is hidden or generated")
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
            # column is not required to declare NOT NULL: tables
            # created before it was declared report notnull=0, and
            # rejecting them would strand valid receipts. NULL keys
            # in such a table are caught by row validation below
            # and on every later operation instead.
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
                    problems.append(f"primary key collation is {xinfo[4]}, not BINARY")
        if problems:
            self._conn.close()
            self._closed = True
            raise ValueError(
                "incompatible receipts table schema: " + "; ".join(problems)
            )
        # Schema shape does not make the rows evidence: a planted
        # NULL/BLOB key, TEXT or Inf recorded_at, or invalid UTF-8
        # body would otherwise be counted but invisible, or
        # prune-immune, or explode as a raw decoding error on
        # read. Validate every row at open, the same validation
        # reads apply, and refuse to operate on corrupt evidence.
        try:
            self._validate_all_rows()
        except BaseException:
            self._conn.close()
            self._closed = True
            raise

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("receipt store is closed")

    def _validate_all_rows(self) -> int:
        """Validate every stored row; return the row count.

        Caller holds the lock (or is __init__, before the store is
        shared). Used at open, and by len/prune, which would
        otherwise count or delete around corrupt evidence.
        """
        rows = self._conn.execute(_ROW_SELECT).fetchall()
        for row in rows:
            _validate_stored_row(row)
        return len(rows)

    def _check_row_metadata(self) -> None:
        """Reject corrupt key/recorded_at metadata in any row.

        Caller holds the lock. get/record check metadata for all
        rows (keys and timestamps only, no body parsing) so a row
        planted under a live handle with a NULL/BLOB key or a
        TEXT/Inf recorded_at fails closed instead of staying
        invisible while a duplicate receipt is recorded beside it.
        The targeted row's body is validated in full by get, and
        every body is validated at open and by len/prune.
        """
        for key_type, key_raw, recorded_type, recorded_at in self._conn.execute(
            _ROW_METADATA_SELECT
        ).fetchall():
            key = _validate_stored_key(key_type, key_raw)
            _validate_stored_recorded_at(key, recorded_type, recorded_at)

    def record(self, receipt: dict[str, Any]) -> dict[str, Any]:
        import sqlite3

        # Snapshot, validate, and prove the body returnable before
        # INSERT: a body discovered corrupt only on the return path
        # would already be committed and poison the key.
        key, body, parsed = _prepare_receipt(receipt)
        with self._lock:
            # Checked inside the lock: close() takes the same lock,
            # so an operation queued behind a close sees the closed
            # flag instead of leaking sqlite3.ProgrammingError from
            # a closed connection.
            self._require_open()
            self._check_row_metadata()
            triggers = self._conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'receipts'"
            ).fetchall()
            if triggers:
                # Open-time validation cannot see a trigger planted
                # under a live handle; it deleted/rewrote inserted
                # receipts while record() returned success.
                raise ValueError(
                    "receipts table has triggers "
                    f"{[t[0] for t in triggers]}; refusing to record"
                )
            try:
                self._conn.execute(
                    "INSERT INTO receipts VALUES (?, ?, ?)",
                    (key, body, time.time()),
                )
                stored = self._conn.execute(
                    "SELECT receipt_json FROM receipts "
                    "WHERE idempotency_key = ?",
                    (key,),
                ).fetchone()
                if stored is None or stored[0] != body:
                    self._conn.rollback()
                    raise ValueError(
                        "stored receipt does not match the recorded "
                        "receipt; refusing to report success"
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
            except sqlite3.Error:
                # A lock timeout mid-INSERT leaves the connection
                # inside a transaction; roll back so the failure
                # cannot be flushed by a later commit and the next
                # operation starts clean.
                self._conn.rollback()
                raise
            return parsed

    def get(self, idempotency_key: str) -> dict[str, Any] | None:
        idempotency_key = _validate_lookup_key(idempotency_key)
        with self._lock:
            self._require_open()
            self._check_row_metadata()
            row = self._conn.execute(
                _ROW_SELECT + " WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        # Full validation of the targeted row, including UTF-8
        # decoding this module controls, so a corrupt body is a
        # clean corrupt-row ValueError, never a raw sqlite3
        # decoding OperationalError.
        _, parsed = _validate_stored_row(row)
        return parsed

    def lookup(self, idempotency_key: str) -> dict[str, Any] | None:
        return self.get(idempotency_key)

    def prune_before(self, timestamp: float) -> int:
        """Delete receipts recorded before ``timestamp``; return count."""
        import sqlite3

        timestamp = _validate_prune_timestamp(timestamp)
        with self._lock:
            self._require_open()
            # Validate before deleting anything: a corrupt row is
            # prune-immune or would be silently destroyed, and
            # either way pruning around it hides corrupt evidence.
            self._validate_all_rows()
            try:
                cur = self._conn.execute(
                    "DELETE FROM receipts WHERE recorded_at < ?", (timestamp,)
                )
                self._conn.commit()
            except sqlite3.Error:
                # Same rollback discipline as record: a lock
                # timeout must not leave an open transaction.
                self._conn.rollback()
                raise
            return cur.rowcount

    def __len__(self) -> int:
        with self._lock:
            self._require_open()
            # COUNT(*) alone counts corrupt rows that no lookup
            # can find; validate so the count is of real receipts.
            return self._validate_all_rows()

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
