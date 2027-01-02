"""The WORLD primitive: versioned, tamper-evident work-state documents.

A :class:`World` is a named, durable unit of work. State is an opaque JSON
document; every proposed change is judged by optional invariants, and every
verdict, COMMITTED or REJECTED, is appended to a hash-chained log, so even
rejected attempts are evidence.

Handles are stateless: every read hits the database, so two processes
sharing a world name always see the same state. There is no caching to go
stale and no refresh API.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import itertools
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import ed25519 as _ed25519
from . import fieldcrypto as _fieldcrypto


class RedactedError(ValueError):
    """The field's encryption key was destroyed via :meth:`World.redact`.

    The ciphertext is still in the chain, but it is cryptographically
    unrecoverable. Carries ``key_id`` and ``field``.
    """

    def __init__(self, message: str, *, key_id: str, field: str) -> None:
        super().__init__(message)
        self.key_id = key_id
        self.field = field


__all__ = [
    "RESERVED_TRUST_KEYS",
    "ConflictError",
    "Invariant",
    "InvariantViolation",
    "ReservedKeyError",
    "World",
]

#: Document keys that trust decisions rely on: the actor registry
#: (roles, public keys, revocations), the signed-event log, the
#: transaction records (status, receipts, history), and the saga
#: records. They may only change through their gated APIs
#: (``world.actors.save_registry``, ``world.signed_events.append_event``,
#: ``world.transactions``, ``world.sagas``, and the operator CLI
#: import). A plain update that could rewrite a transaction to
#: committed, or delete the saga log, would forge exactly the
#: evidence those modules exist to make trustworthy. The plain write path
#: (:meth:`World.update`, :meth:`World.update_many`, and therefore
#: the HTTP ``/v1/update`` endpoint and checkpoint resume) refuses
#: any proposal that introduces, deletes, or changes them, while
#: still allowing read-modify-write proposals that carry them
#: through unchanged. This guards the plain/API path; it is not a
#: boundary against local code or database-file access, which can
#: always rewrite the file out of band (and is what ``verify``
#: and the signed chain exist to detect).
RESERVED_TRUST_KEYS = frozenset({"actors", "signed_events", "transactions", "sagas"})


class ReservedKeyError(ValueError):
    """A plain update tried to change a reserved trust-root key."""


def _validate_allow_reserved(
    allow_reserved: Iterable[str] | None,
) -> frozenset[str]:
    if allow_reserved is None:
        return frozenset()
    if isinstance(allow_reserved, (str, bytes)):
        raise TypeError("_allow_reserved must be an iterable of key names")
    allowed = frozenset(allow_reserved)
    unknown = allowed - RESERVED_TRUST_KEYS
    if unknown:
        raise ValueError(
            "_allow_reserved names non-reserved keys "
            f"{sorted(unknown, key=repr)}"
        )
    return allowed


def _check_reserved_unchanged(
    old: dict[str, Any],
    state: dict[str, Any],
    allowed: frozenset[str],
) -> None:
    """Refuse plain-path changes to reserved trust-root keys.

    Comparison is by canonical JSON, so ``1`` and ``True`` (equal
    in Python, different documents) count as a change. Introducing
    or deleting a reserved key is a change.
    """
    for key in sorted(RESERVED_TRUST_KEYS - allowed):
        in_old = key in old
        in_new = key in state
        if in_old != in_new or (
            in_old and _canonical(old[key]) != _canonical(state[key])
        ):
            raise ReservedKeyError(
                f"document key {key!r} is reserved: it may only change "
                "through its gated API (save_registry / append_event / "
                "transactions / sagas), "
                "not through a plain update"
            )


#: An invariant judges a proposed transition: ``(old_state, new_state)``.
#: Raise :class:`InvariantViolation` to reject it.
Invariant = Callable[[dict[str, Any], dict[str, Any]], None]

_DEFAULT_DIRNAME = ".world"
_DIR_ENV_VAR = "WORLD_DIR"
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
# Windows device names: "CON.db" still names the console device
# there, so a world with one of these names is unopenable on
# Windows and breaks cross-platform sync of the storage dir.
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
# How long a connection waits for a held SQLite write lock before
# raising OperationalError ("database is locked"). The Python default
# is 5 s, which a slow concurrent writer can exceed; 30 s lets a
# legitimate writer finish while a pathological hold still fails
# loudly instead of blocking forever. Applies to every connection
# through _connect, so update, update_many, and checkpoint all wait
# the same way. (Mission Day 10, audit finding C-12.)
_BUSY_TIMEOUT_MS = 30_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    seq        INTEGER PRIMARY KEY,
    timestamp  TEXT NOT NULL,
    actor      TEXT,
    note       TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'COMMITTED'
               CHECK (status IN ('COMMITTED', 'REJECTED')),
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    name        TEXT PRIMARY KEY,
    seq         INTEGER NOT NULL REFERENCES versions(seq),
    timestamp   TEXT NOT NULL,
    pinned_hash TEXT  -- hash of the pinned row at creation (Prompt 3
                      -- F3a); NULL on rows created before F3a, which
                      -- are served but treated as unverified
);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    seq INTEGER NOT NULL REFERENCES versions(seq)
);
CREATE TABLE IF NOT EXISTS world_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS field_keys (
    -- Escrow for per-field encryption keys (see encrypt_fields). This
    -- table is key material, not ledger data: it is NOT hash-chained
    -- (like idempotency, and like signing keys held out-of-band).
    -- Deleting a row crypto-shreds the field: the ciphertext stays in
    -- the chain (verify() unaffected) but becomes unrecoverable.
    key_id      TEXT PRIMARY KEY,
    seq         INTEGER,  -- version whose envelope references it (NULL
                          -- when the proposal was rejected)
    field       TEXT NOT NULL,  -- dot-separated path in the state
    wrapped_key TEXT NOT NULL,  -- data key wrapped with the master key
    key_fp      TEXT NOT NULL,  -- SHA-256 fingerprint of the data key
    created_at  TEXT NOT NULL
);
"""


# Expected core table definitions, validated on every connect:
# (column, declared type, notnull, pk position, default) in order.
# notnull None accepts either spelling for a primary-key column:
# SQLite reports 0 for TEXT PRIMARY KEY without explicit NOT NULL,
# which is how every database created so far spells it. A planted
# table that merely shares the name (no primary key, no status
# CHECK, extra unique constraint, collation, generated column)
# used to pass CREATE TABLE IF NOT EXISTS and then serve duplicate
# seq rows that both verified; the definition itself is now the
# gate. checkpoints.pinned_hash is optional: databases from before
# Prompt 3 F3a lack it and gain it by migration at open.
_CORE_TABLE_COLUMNS: dict[
    str, tuple[tuple[str, str, int | None, int, str | None], ...]
] = {
    "versions": (
        ("seq", "INTEGER", None, 1, None),
        ("timestamp", "TEXT", 1, 0, None),
        ("actor", "TEXT", 0, 0, None),
        ("note", "TEXT", 1, 0, "''"),
        ("state", "TEXT", 1, 0, None),
        ("status", "TEXT", 1, 0, "'COMMITTED'"),
        ("prev_hash", "TEXT", 1, 0, None),
        ("hash", "TEXT", 1, 0, None),
    ),
    "checkpoints": (
        ("name", "TEXT", None, 1, None),
        ("seq", "INTEGER", 1, 0, None),
        ("timestamp", "TEXT", 1, 0, None),
        ("pinned_hash", "TEXT", 0, 0, None),
    ),
    "idempotency": (
        ("key", "TEXT", None, 1, None),
        ("seq", "INTEGER", 1, 0, None),
    ),
    "world_meta": (
        ("key", "TEXT", None, 1, None),
        ("value", "TEXT", 1, 0, None),
    ),
    "field_keys": (
        ("key_id", "TEXT", None, 1, None),
        ("seq", "INTEGER", 0, 0, None),
        ("field", "TEXT", 1, 0, None),
        ("wrapped_key", "TEXT", 1, 0, None),
        ("key_fp", "TEXT", 1, 0, None),
        ("created_at", "TEXT", 1, 0, None),
    ),
}
_CORE_TABLE_FKS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "versions": (),
    "checkpoints": (("versions", "seq", "seq"),),
    "idempotency": (("versions", "seq", "seq"),),
    "world_meta": (),
    "field_keys": (),
}


class ConflictError(Exception):
    """Raised when ``expected_version`` does not match the current version."""


class IdempotencyConflictError(ConflictError):
    """An idempotency key was already used for a different payload.

    Distinct from a version conflict: retrying the same write under
    the same key can never succeed, so internal writers with
    deterministic keys catch this and retry under a fresh key,
    while a version conflict retries the same key.
    """


class InvariantViolation(Exception):
    """Raised when an invariant rejects a proposed state.

    The rejected attempt is still appended to the log as a REJECTED row;
    :attr:`seq` is that row's sequence number.
    """

    def __init__(self, reason: str, seq: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.seq = seq


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _reject_surrogates(value: str, label: str) -> None:
    """Reject lone surrogates, which cannot be encoded as UTF-8.

    A state string with a lone surrogate used to commit (canonical
    JSON escapes it) and then crash every read that encodes UTF-8;
    an actor with one crashed the row hash. Reject at write time.
    """
    try:
        # Unbound: a str subclass with a lying encode() bypassed
        # this check and crashed (or corrupted the row hash)
        # downstream. The stored bytes decide.
        str.encode(value, "utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{label} must not contain lone surrogates") from None


def _sanitize_reason(reason: Any) -> str:
    """Invariant rejection reason safe to store and hash.

    A reason carrying a lone surrogate used to crash the row hash
    with a raw UnicodeEncodeError and no REJECTED row was appended:
    the rejection evidence was lost to a formatting bug in the
    invariant. Non-string reasons are stringified; surrogates are
    replaced, so the verdict always lands.
    """
    text = reason if isinstance(reason, str) else str(reason)
    return text.encode("utf-8", "replace").decode("utf-8")


def _require_string_keys(state: dict[str, Any]) -> None:
    """Reject non-string dict keys and non-JSON values in ``state``.

    ``json.dumps`` silently stringifies int, bool, None, and float
    keys, so ``update({1: "a"})`` used to commit ``{"1": "a"}``
    with no error: the stored document was not the document the
    caller wrote, and a later ``{"1": ...}`` update overwrote the
    coerced entry as if it were the same field. Worse, dot paths
    do not resolve against non-string keys, so ``encrypt_fields``
    skipped an int-keyed secret as absent and returned plaintext.
    JSON object keys are strings by definition and the state type
    is ``dict[str, Any]``, so coercion was never a contract;
    callers stringify keys where the meaning is known.

    Iterative with a visited set, like the Day 28 deep copy: a
    deep-but-storable state must not trip this walk, and shared
    or cyclic structures terminate (a cycle still fails in
    ``json.dumps`` as before). Raises :class:`ValueError` naming
    the offending key type (Day 30).
    """
    seen: set[int] = set()
    stack: list[Any] = [state]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                continue
            seen.add(id(node))
        if isinstance(node, dict):
            for key, value in node.items():
                if type(key) is not str and not isinstance(key, str):
                    # ValueError, not TypeError: it is the established
                    # client-error type for an unserializable state
                    # (non-finite floats raise it too), and the HTTP
                    # layer maps it to a clean 400.
                    raise ValueError(
                        "state keys must be strings, got "
                        f"{type(key).__name__} key {key!r:.80}"
                    )
                _reject_surrogates(key, "state key")
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str):
            _reject_surrogates(node, "state string")
        elif node is None or isinstance(node, (bool, int, float)):
            pass
        else:
            # Tuples, sets, bytes, and other non-JSON types were
            # silently coerced by json.dumps (tuple to list) or
            # crashed it; the stored document must be the document
            # the caller wrote.
            raise ValueError(
                "state is not JSON-serializable: values must be JSON "
                "types (object, array, string, number, bool, null), "
                f"got {type(node).__name__}"
            )


# Expanded-node budget for one state document. A shared DAG
# ({"a": x, "b": x} nested) has few distinct objects but expands
# exponentially in JSON; without a budget 25 dicts became an
# unbounded CPU/memory/DB blowup. 1M nodes is far above the
# server's 1 MiB body cap and any hand-written state.
_MAX_EXPANDED_NODES = 1_000_000


def _check_expanded_budget(state: dict[str, Any]) -> None:
    """Reject states whose JSON expansion exceeds the node budget.

    Counts expanded occurrences with per-object memoization, so a
    shared subtree is measured once but charged at every use.
    Cycles raise the same clean ValueError json.dumps would.
    """
    memo: dict[int, int] = {}
    # (node, expanded?) post-order stack; in_path detects cycles.
    stack: list[tuple[Any, bool]] = [(state, False)]
    in_path: set[int] = set()
    while stack:
        node, expanded = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        node_id = id(node)
        if node_id in memo:
            continue
        if not expanded:
            if node_id in in_path:
                raise ValueError(
                    "state is not JSON-serializable: circular reference"
                )
            in_path.add(node_id)
            stack.append((node, True))
            children = (
                node.values() if isinstance(node, dict) else node
            )
            for child in children:
                if isinstance(child, (dict, list)):
                    stack.append((child, False))
            continue
        in_path.discard(node_id)
        total = 1
        children = node.values() if isinstance(node, dict) else node
        for child in children:
            total += (
                memo[id(child)]
                if isinstance(child, (dict, list))
                else 1
            )
            if total > _MAX_EXPANDED_NODES:
                raise ValueError(
                    "state expanded size exceeds budget of "
                    f"{_MAX_EXPANDED_NODES} JSON nodes "
                    "(shared substructures count at every use)"
                )
        memo[node_id] = total


def _canonical(state: dict[str, Any]) -> str:
    """Canonical JSON text for a state: sorted keys, no whitespace.

    Raises :class:`ValueError` when the state cannot be serialized,
    including when it is nested too deeply for this interpreter's
    encoder (the limit differs per interpreter: 3.11 trips below
    1500 levels, 3.12 near 10000). Callers map that to a clean
    client error; it must never escape as a raw RecursionError.
    Non-string keys are rejected first (see
    :func:`_require_string_keys`); they are never coerced.
    """
    _require_string_keys(state)
    _check_expanded_budget(state)
    try:
        return json.dumps(
            state,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except RecursionError as e:
        # A state too deep for this interpreter's encoder is a clean
        # input error, not a crash: CI (3.11) failed on the raw
        # RecursionError escaping World.update (Day 27 13:00).
        raise ValueError("state nested too deeply to serialize") from e


def _loads_state(text: str) -> dict[str, Any]:
    """Parse a stored state: a too-deep row is a clean ValueError.

    A world file whose state was committed on another interpreter
    version can hold a document this interpreter cannot parse (the
    C parser trips between 5000 and 10000 levels on 3.12, below
    1500 on 3.11). That is a clean error naming the cause, never a
    raw RecursionError escaping a read path (Day 27 19:00). Every
    stored-state parse in this module goes through here.
    """
    if not isinstance(text, str):
        # A BLOB or numeric state column is stored-data corruption;
        # json.loads would accept bytes and crash on numbers.
        raise ValueError(  # noqa: TRY004
            f"stored state is not text, got {type(text).__name__}"
        )

    def reject_duplicates(pairs):
        out = {}
        for key, item in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r} in stored state")
            out[key] = item
        return out

    def reject_constant(name: str):
        raise ValueError(f"non-JSON constant {name} in stored state")

    def reject_nonfinite(raw: str) -> float:
        # 1e999 is valid JSON text but overflows to inf, which then
        # leaked through state() and re-serialized as the non-JSON
        # token Infinity in exports and HTTP responses. Reject at
        # parse time, matching fieldcrypto.decode_value.
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError(f"non-finite number {raw} in stored state")
        return value

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=reject_duplicates,
            parse_constant=reject_constant,
            parse_float=reject_nonfinite,
        )
    except RecursionError as e:
        raise ValueError(
            "stored state nested too deeply to parse on this interpreter"
        ) from e
    # A row written before surrogate rejection (or tampered) can hold
    # lone surrogates; serving it crashes UTF-8 encoding downstream,
    # so report it cleanly here. Iterative, like the write-side walk.
    if not isinstance(parsed, dict):
        # ValueError, not TypeError: stored-data corruption is the
        # clean client-error type read paths already map to 400.
        raise ValueError(  # noqa: TRY004
            f"stored state is not a JSON object, got {type(parsed).__name__}"
        )
    stack: list[Any] = [parsed]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                _reject_surrogates(key, "stored state key")
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str):
            _reject_surrogates(node, "stored state string")
    return parsed


def _require_stored_text(value: Any, label: str, *, nullable: bool = False) -> Any:
    """Validate a text column read back from storage.

    A tampered row can hold BLOBs in text columns; serving them
    crashed JSON serialization in the HTTP layer with a 500
    instead of a clean stored-data error.
    """
    if value is None and nullable:
        return value
    if not isinstance(value, str):
        raise ValueError(  # noqa: TRY004
            f"stored {label} is not text, got {type(value).__name__}"
        )
    _reject_surrogates(value, f"stored {label}")
    return value


def _deepcopy_state(value: Any) -> Any:
    """Iterative deep copy for JSON-shaped data (dict/list/scalars).

    ``copy.deepcopy`` recurses one frame per level, so it raises a raw
    RecursionError on a deep-but-storable state (1200 levels commit
    through :meth:`World.update`, Day 28 07:00). This keeps the same
    copy semantics for dicts and lists without recursion: an id-keyed
    memo preserves shared-reference identity and handles cycles, as
    ``deepcopy`` does. Any other value is copied with
    ``copy.deepcopy``, as today; only dict/list structure, which the
    field walk descends into, is copied iteratively. (Day 28 13:00.)
    """
    if not isinstance(value, (dict, list)):
        return copy.deepcopy(value)
    memo: dict[int, Any] = {}
    root: dict[str, Any] | list[Any] = {} if isinstance(value, dict) else []
    memo[id(value)] = root
    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            for key, item in src.items():
                dst[key] = _deepcopy_child(item, memo, stack)
        else:
            for item in src:
                dst.append(_deepcopy_child(item, memo, stack))
    return root


def _deepcopy_unshared(value: Any) -> Any:
    """Deep copy without preserving shared-reference identity.

    Encryption and decryption mutate the copy in place at a field
    path; with aliasing preserved, encrypting ``x.secret`` also
    encrypted an aliased ``y`` pointing at the same dict. Each
    occurrence gets its own copy here. Iterative like
    :func:`_deepcopy_state`; cycles are rejected cleanly first (a
    cyclic state is not JSON), and a heavily shared DAG expands to
    its tree size, which is the price of unaliasing.
    """
    if not isinstance(value, (dict, list)):
        return copy.deepcopy(value)
    # Cycle check with enter/exit markers.
    ancestors: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, exiting = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        if exiting:
            ancestors.discard(id(node))
            continue
        if id(node) in ancestors:
            raise ValueError("state must not contain cycles")
        ancestors.add(id(node))
        stack.append((node, True))
        children = node.values() if isinstance(node, dict) else node
        stack.extend((child, False) for child in children)
    root: dict[str, Any] | list[Any] = {} if isinstance(value, dict) else []
    work: list[tuple[Any, Any]] = [(value, root)]
    while work:
        src, dst = work.pop()
        items = src.items() if isinstance(src, dict) else enumerate(src)
        for key, item in items:
            if isinstance(item, (dict, list)):
                child: dict[str, Any] | list[Any] = {} if isinstance(item, dict) else []
                if isinstance(dst, dict):
                    dst[key] = child
                else:
                    dst.append(child)
                work.append((item, child))
            elif isinstance(dst, dict):
                dst[key] = copy.deepcopy(item)
            else:
                dst.append(copy.deepcopy(item))
    return root


def _deepcopy_child(
    item: Any, memo: dict[int, Any], stack: list[tuple[Any, Any]]
) -> Any:
    """Copy one child node for :func:`_deepcopy_state`."""
    if isinstance(item, (dict, list)):
        if id(item) in memo:
            return memo[id(item)]
        child: dict[str, Any] | list[Any] = {} if isinstance(item, dict) else []
        memo[id(item)] = child
        stack.append((item, child))
        return child
    return copy.deepcopy(item)


_MISSING: Any = object()  # sentinel: path absent (distinct from JSON null)


def _is_index_part(part: str) -> bool:
    """Only ASCII digits index a list.

    ``str.isdigit`` also accepts Unicode digits (superscript two,
    Arabic-Indic digits) that ``int()`` then rejects or misparses,
    crashing path resolution; those parts are dict keys. The length
    cap keeps a thousands-of-digits part from tripping int
    conversion limits; no in-memory list is that long.
    """
    return part.isascii() and part.isdigit() and len(part) <= 18


def _json_equal(a: Any, b: Any) -> bool:
    """Canonical-JSON equality: 1, True, and 1.0 are distinct."""
    if a is b:
        return True
    try:
        return _canonical_value(a) == _canonical_value(b)
    except (TypeError, ValueError, RecursionError):
        return type(a) is type(b) and a == b


def _canonical_value(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _get_path(doc: Any, path: str) -> Any:
    """Resolve a dot-separated path; ``_MISSING`` when absent.

    Numeric parts index into lists (``"items.0.secret"``), so one
    notation covers dicts and lists everywhere a field path is used
    (encrypt, decrypt, redact, blame). A dict is always tried first,
    so a dict with a numeric string key keeps its existing meaning.
    Negative indices are not supported and resolve to missing.
    """
    cur = doc
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        elif isinstance(cur, list):
            if not _is_index_part(part):
                return _MISSING
            idx = int(part)
            if idx >= len(cur):
                return _MISSING
            cur = cur[idx]
        else:
            return _MISSING
    return cur


def _set_path(doc: Any, path: str, value: Any) -> None:
    """Set the value at a dot-separated path (lists by numeric index).

    The path must already exist (use :func:`_get_path` to check first);
    raises ``ValueError`` if any part does not resolve and
    ``TypeError`` if a part traverses a non-container value.
    """
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if isinstance(cur, dict):
            if part not in cur:
                raise ValueError(f"path {path!r} does not exist")
            cur = cur[part]
        elif isinstance(cur, list):
            if not _is_index_part(part) or int(part) >= len(cur):
                raise ValueError(f"path {path!r} does not exist")
            cur = cur[int(part)]
        else:
            raise TypeError(f"path {path!r} traverses a non-container value")
    last = parts[-1]
    if isinstance(cur, dict):
        if last not in cur:
            raise ValueError(f"path {path!r} does not exist")
        cur[last] = value
    elif isinstance(cur, list):
        if not _is_index_part(last) or int(last) >= len(cur):
            raise ValueError(f"path {path!r} does not exist")
        cur[int(last)] = value
    else:
        raise TypeError(f"path {path!r} traverses a non-container value")


def _resolve_encrypt_field(doc: Any, field: str) -> Any:
    """Resolve an encrypt field path, or _MISSING when truly absent.

    Raises ValueError for two silent-plaintext traps: a non-canonical
    list index ("items.01.secret", Arabic digits), whose AAD path
    would not match the canonical path decryption constructs, and a
    literal dotted key ({"a.b": secret} for field "a.b"), which dot
    resolution misses while the secret sits in plain sight. Truly
    absent fields still return _MISSING (pinned skip semantics).
    """
    parts = field.split(".")
    cur = doc
    for i, part in enumerate(parts):
        if isinstance(cur, dict):
            # Any literal dotted key covering more than one remaining
            # part is a plaintext trap: {"a.b": {"c": secret}} for
            # field "a.b.c" resolved as absent and returned the
            # secret untouched, and a dotted key sitting beside the
            # nested path left its value in plain sight. Both raise.
            for j in range(i + 2, len(parts) + 1):
                if ".".join(parts[i:j]) in cur:
                    raise ValueError(
                        f"field {field!r} matches a literal dotted key, "
                        "not a nested path; rename the key to encrypt it"
                    )
            if part not in cur:
                return _MISSING
            cur = cur[part]
        elif isinstance(cur, list):
            if part.isdigit() and not (_is_index_part(part) and str(int(part)) == part):
                raise ValueError(
                    f"field {field!r} has a non-canonical list index "
                    f"{part!r}; use the canonical decimal index"
                )
            if not _is_index_part(part) or int(part) >= len(cur):
                return _MISSING
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


_ENVELOPE_KEYS = {"__enc", "nonce", "ct", "tag", "key_id", "key_fp"}


def _envelope_shape_error(value: Any) -> str | None:
    """Why a crypto-complete envelope dict is malformed, or None.

    A full envelope (valid nonce/ct/tag) with extra keys used to be
    skipped by encrypt_fields and then decrypted by replacing the
    whole dict, silently dropping the extra keys; one without
    key_id was skipped and later reported as redacted. Strict
    shape: exactly the envelope keys, nonempty string key_id and
    key_fp. Marker-only dicts are not full envelopes and stay
    plaintext, as pinned.
    """
    if not _fieldcrypto.is_envelope(value) or not {
        "nonce",
        "ct",
        "tag",
    } <= set(value):
        return None
    if not _fieldcrypto.is_full_envelope(value):
        # Crypto-complete but not well-formed: extra keys or
        # non-canonical base64. Treating it as plaintext would
        # double-encrypt a damaged envelope instead of refusing.
        return "malformed envelope: not a well-formed envelope"
    keys = set(value)
    if keys != _ENVELOPE_KEYS:
        return (
            "malformed envelope: keys must be exactly "
            f"{sorted(_ENVELOPE_KEYS)}, got {sorted(keys)}"
        )
    for name in ("key_id", "key_fp"):
        if not isinstance(value[name], str) or not value[name]:
            return f"malformed envelope: {name} must be a nonempty string"
    return None


def _envelopes_at_field(state: Any, field: str) -> list[dict[str, Any]]:
    """Envelopes whose dotted path equals ``field``.

    Walks literal keys, so an envelope stored under a dotted key
    ({"a.b": envelope}) is found for field "a.b" where plain dot
    resolution misses it; redaction used to report such a field
    shredded while it still decrypted.
    """
    found: list[dict[str, Any]] = []
    # None marks the root: using "" as the root path collapsed a
    # leading empty-string key, so an envelope at {"": {"a": env}}
    # was found for field "a" instead of ".a" and redact_field
    # (".a") shredded nothing while reporting success.
    stack: list[tuple[Any, str | None]] = [(state, None)]
    while stack:
        node, path = stack.pop()
        if path is not None and path == field and _fieldcrypto.is_envelope(node):
            found.append(node)
        if isinstance(node, dict):
            for key, value in reversed(list(node.items())):
                child = str(key) if path is None else f"{path}.{key}"
                stack.append((value, child))
        elif isinstance(node, list):
            for i in reversed(range(len(node))):
                child = str(i) if path is None else f"{path}.{i}"
                stack.append((node[i], child))
    return found


def _envelopes_in_state(state: Any) -> list[tuple[str, dict[str, Any]]]:
    """Every envelope in ``state`` as ``(dotted_path, envelope)``.

    Iterative, and never descends into an envelope (its members are
    ciphertext metadata, not nested fields). A root-level envelope
    is reported at path "": it is not a field, but the escrow guard
    must still see it instead of committing an undecryptable
    whole-document envelope.
    """
    if isinstance(state, dict) and _fieldcrypto.is_envelope(state):
        return [("", state)]
    found: list[tuple[str, dict[str, Any]]] = []
    stack: list[tuple[Any, str]] = (
        [(v, str(k)) for k, v in reversed(list(state.items()))]
        if isinstance(state, dict)
        else []
    )
    while stack:
        node, path = stack.pop()
        if _fieldcrypto.is_envelope(node):
            found.append((path, node))
        elif isinstance(node, dict):
            for k, v in reversed(list(node.items())):
                stack.append((v, f"{path}.{k}"))
        elif isinstance(node, list):
            for i in reversed(range(len(node))):
                stack.append((node[i], f"{path}.{i}"))
    return found


_KEY_FP_RE = re.compile(r"[0-9a-f]{16}")
_FIELD_KEY_FIELDS = {"key_id", "seq", "field", "wrapped_key", "key_fp", "created_at"}


def _validate_field_key_record(
    record: Any, seq_override: int | None = None
) -> tuple[Any, ...]:
    """Validate one escrow record; return its storage row tuple.

    Escrow used to accept empty fields, a non-fingerprint key_fp,
    a wrapped_key that was not an envelope at all, and out-of-range
    seq values: the record stored fine and only failed (or crashed
    with a raw JSON error) when someone tried to decrypt or redact.
    """
    if not isinstance(record, dict):
        raise TypeError(f"key record must be a dict, got {type(record).__name__}")
    # Plain copy: a dict subclass whose get() lies stored a
    # different seq than the record actually carried.
    record = dict(record)
    unknown = set(record) - _FIELD_KEY_FIELDS
    if unknown:
        raise ValueError(f"key record has unknown fields {sorted(unknown)}")
    for name in ("key_id", "field", "wrapped_key", "key_fp", "created_at"):
        if name not in record:
            raise ValueError(f"key record is missing {name!r}")
        _require_str(record[name], name)
        _reject_surrogates(record[name], name)
        if not record[name]:
            raise ValueError(f"{name} must not be empty")
    if _KEY_FP_RE.fullmatch(record["key_fp"]) is None:
        raise ValueError("key_fp must be a 16-char hex fingerprint")
    try:
        datetime.fromisoformat(record["created_at"])
    except ValueError:
        raise ValueError("created_at must be an ISO timestamp") from None

    def reject_duplicates(pairs):
        out = {}
        for key, item in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r} in wrapped_key")
            out[key] = item
        return out

    try:
        wrapped = json.loads(record["wrapped_key"], object_pairs_hook=reject_duplicates)
    except ValueError:
        raise ValueError("wrapped_key must be a JSON envelope") from None
    if (
        not isinstance(wrapped, dict)
        or set(wrapped) != {"__enc", "nonce", "ct", "tag"}
        or not _fieldcrypto.is_full_envelope(wrapped)
    ):
        raise ValueError("wrapped_key must be a complete encryption envelope")
    rec_seq = seq_override if seq_override is not None else record.get("seq")
    if rec_seq is not None:
        _require_int(rec_seq, "seq")
        if rec_seq < 1 or rec_seq > _SQLITE_INT_MAX:
            raise ValueError(f"seq must be between 1 and {_SQLITE_INT_MAX}")
    return (
        record["key_id"],
        rec_seq,
        record["field"],
        record["wrapped_key"],
        record["key_fp"],
        record["created_at"],
    )


def _unwrap_wrapped_key(master: bytes, wrapped_text: Any, key_id: str) -> bytes:
    """Unwrap an escrowed data key; clean DecryptionError on damage.

    A malformed stored wrapped_key used to leak a raw
    json.JSONDecodeError (or TypeError on a BLOB) from decrypt and
    redact paths instead of the documented DecryptionError.
    """

    def reject_duplicates(pairs):
        out = {}
        for key, item in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r} in wrapped_key")
            out[key] = item
        return out

    try:
        wrapped = (
            json.loads(wrapped_text, object_pairs_hook=reject_duplicates)
            if isinstance(wrapped_text, str)
            else None
        )
    except ValueError:
        wrapped = None
    if not isinstance(wrapped, dict):
        raise _fieldcrypto.DecryptionError(
            f"cannot unwrap field key {key_id}: malformed wrapped key"
        )
    try:
        return _fieldcrypto.decrypt(master, wrapped, f"wrap:{key_id}".encode())
    except _fieldcrypto.DecryptionError as e:
        raise _fieldcrypto.DecryptionError(
            f"cannot unwrap field key {key_id}: {e}"
        ) from e


def _genesis_prev_hash(name: str) -> str:
    return hashlib.sha256(f"world-genesis:{name}".encode()).hexdigest()


def _row_hash(
    *,
    prev_hash: str,
    seq: int,
    timestamp: str,
    actor: str | None,
    note: str,
    status: str,
    state_text: str,
) -> str:
    """Hash one row (v2): length-prefixed fields, actor None distinct.

    The v1 scheme joined fields with newlines and mapped actor None
    to "", so shifting text across the actor/note boundary (actor
    None + note "x\\ny" versus actor "x" + note "y") produced the
    same hash and a tampered row verified. Length prefixes make
    every boundary unambiguous. Verification also accepts the v1
    hash (see verify_report) so chains written before v2 still
    verify, but only as a legacy prefix: once a row verifies under
    v2 alone, a later row that verifies only under v1 is a
    downgrade (an attacker rehashing a tampered modern row with
    the ambiguous scheme) and fails. A pre-v2 row retains its v1
    ambiguity until rewritten, which is inherent to not rewriting
    history.
    """
    out = bytearray(b"world-row-v2")
    for field in (prev_hash, str(seq), timestamp, actor, note, status, state_text):
        if field is None:
            out += b"N"
        else:
            raw = str.encode(field, "utf-8")
            out += b"S" + len(raw).to_bytes(8, "big") + raw
    return hashlib.sha256(bytes(out)).hexdigest()


def _row_hash_legacy(
    *,
    prev_hash: str,
    seq: int,
    timestamp: str,
    actor: str | None,
    note: str,
    status: str,
    state_text: str,
) -> str:
    """The pre-v2 newline-joined hash; verification only, never written."""
    payload = "\n".join(
        [prev_hash, str(seq), timestamp, actor or "", note or "", status, state_text]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1


def _require_int(value: Any, label: str) -> int:
    """Return ``value`` when it is a real integer, else raise TypeError.

    ``bool`` is rejected even though it subclasses ``int``: passing
    ``True`` as a version or limit is a caller bug, and SQLite would
    otherwise silently coerce it (and floats or numeric strings) to 1.
    """
    if type(value) is not int:
        raise TypeError(f"{label} must be an integer, got {type(value).__name__}")
    return value


def _require_lookup_seq(value: Any, label: str) -> int:
    """Validate a sequence number used to look up one stored row.

    A value outside SQLite's signed 64-bit range cannot name a row,
    so it gets the same KeyError as any other unknown sequence instead
    of leaking sqlite3's OverflowError when the value is bound.
    """
    seq = _require_int(value, label)
    if seq < _SQLITE_INT_MIN or seq > _SQLITE_INT_MAX:
        raise KeyError(f"unknown version: {seq}")
    return seq


def _require_optional_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    return _require_int(value, label)


def _require_optional_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string or None, got {type(value).__name__}")
    # Plain copy: subclass dunders (encode, eq, len) must not
    # decide validation, hashing, or storage downstream.
    return str.__str__(value)


def _validate_kid(value: Any, label: str) -> str | None:
    """A kid label at issuance: nonempty, surrogate-free string.

    An empty kid produced tips and rotation certs that their own
    verification rejected, and a surrogate kid crashed message
    encoding or JSON serialization downstream.
    """
    value = _require_optional_str(value, label)
    if value is not None:
        if not value:
            raise ValueError(f"{label} must not be empty")
        _reject_surrogates(value, label)
    return value


def _has_surrogate(value: str) -> bool:
    try:
        str.encode(value, "utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string, got {type(value).__name__}")
    return str.__str__(value)


def _validate_write_metadata(
    *,
    actor: Any,
    note: Any,
    expected_version: Any,
    idempotency_key: Any,
) -> tuple[str | None, str, str | None]:
    """Validate write arguments; return plain copies for storage.

    The returned actor/note/idempotency_key are plain strings:
    an encode-lying subclass committed a row whose hash covered
    fake bytes, so the chain failed verify() immediately after a
    normal write. Callers must store the returned values.
    """
    actor = _require_optional_str(actor, "actor")
    note = _require_str(note, "note")
    _require_optional_int(expected_version, "expected_version")
    idempotency_key = _require_optional_str(idempotency_key, "idempotency_key")
    if actor is not None:
        if not actor:
            raise ValueError("actor must not be empty")
        if len(actor) > 200:
            raise ValueError("actor is too long (max 200)")
        _reject_surrogates(actor, "actor")
    _reject_surrogates(note, "note")
    if len(note) > 10_000:
        raise ValueError("note is too long (max 10000)")
    if idempotency_key is not None:
        _reject_surrogates(idempotency_key, "idempotency_key")
        if not idempotency_key:
            raise ValueError("idempotency_key must not be empty")
        if len(idempotency_key) > 200:
            raise ValueError("idempotency_key is too long (max 200)")
    return actor, note, idempotency_key


def _coerce_key_bytes(value: Any, label: str = "key") -> bytes:
    """Return a signing key as bytes, rejecting silent coercions.

    ``bytes(3)`` is three zero bytes and ``bytes([1, 2])`` is a
    two-byte key, so the bare ``bytes(value)`` conversion would turn
    common caller mistakes into real, weak keys. Only the documented
    key types are accepted: ``str`` (UTF-8 encoded) and bytes-like
    objects.
    """
    if isinstance(value, str):
        try:
            return str.encode(value, "utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"{label} must not contain lone surrogates") from None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        # Raw bytes, not element-wise truncation: bytes() on a
        # memoryview over array('I') mangles non-byte formats.
        try:
            return value.tobytes()
        except ValueError:
            raise ValueError(f"{label} is a released memoryview") from None
    raise TypeError(f"{label} must be bytes or str, got {type(value).__name__}")


def _require_bytes_like(value: Any, label: str) -> bytes:
    """Return ``value`` as bytes when it is bytes-like, else TypeError.

    Used for fixed-format keys (Ed25519, master keys), where a string
    is not an accepted encoding and an integer would otherwise be
    silently converted by ``bytes(value)`` into zero bytes.
    """
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        try:
            return value.tobytes()
        except ValueError:
            raise ValueError(f"{label} is a released memoryview") from None
    raise TypeError(f"{label} must be bytes, got {type(value).__name__}")


def _require_master_key(value: Any) -> bytes:
    """Master key bytes, at least 16 bytes, as encrypt_fields demands.

    Decrypt and redact paths used to accept a short key and only
    fail (or, with a forged envelope, succeed) at unwrap time;
    validate up front so every entry point states the same rule.
    """
    master = _require_bytes_like(value, "master_key")
    if len(master) < 16:
        raise ValueError("master key must be at least 16 bytes")
    return master


_HEX_HASH_RE = re.compile(r"[0-9a-fA-F]{64}")


def _is_hex_hash(value: Any) -> bool:
    return isinstance(value, str) and _HEX_HASH_RE.fullmatch(value) is not None


def _is_canonical_hex_hash(value: Any) -> bool:
    return _is_hex_hash(value) and value == value.lower()


def _leaf_bytes(value: Any, seq: int) -> bytes:
    """Merkle leaf for one row: a digest binding seq to the row hash.

    The leaf used to be the raw row hash, so a proof's ``seq`` field
    was unauthenticated decoration: relabeling a proof with another
    seq still verified. The domain-separated digest makes the seq
    part of what the root commits to. Roots computed by older
    versions differ; that is inherent to binding the seq.
    A tampered non-hex hash is a clean error naming the row.
    """
    if not _is_hex_hash(value):
        raise ValueError(f"row hash at seq {seq} is not valid hex: {value!r:.80}")
    return hashlib.sha256(f"world-leaf-v2:{seq}:{value.lower()}".encode()).digest()


def _parse_tip_fields(
    tip: dict[str, Any],
    *,
    sig_hex_len: int,
    allow_alg: bool,
) -> tuple[str, int, str, str, str | None] | None:
    """Strictly parse a signed tip: no int()/str() coercion.

    ``seq`` 1.9, True, and "1" used to coerce to 1 and verify; a
    signed tip is machine-produced JSON, so mistyped fields are
    forged or corrupt, not alternate spellings. Unknown keys are
    unauthenticated claims riding on an authenticated tip and are
    rejected, matching verify_inclusion; hash and sig must be
    canonical lowercase hex of the issued length, since accepting
    uppercase spellings gives one tip many byte representations.
    """
    # Plain copy: a dict subclass whose get() lies verified a
    # tip whose real seq and hash were never signed.
    tip = dict(tip)
    allowed = {"name", "seq", "hash", "sig", "kid"}
    if allow_alg:
        allowed.add("alg")
    if set(tip) - allowed:
        return None
    name, seq, tip_hash, sig = (
        tip.get("name"),
        tip.get("seq"),
        tip.get("hash"),
        tip.get("sig"),
    )
    kid = tip.get("kid")
    if not isinstance(name, str) or not isinstance(tip_hash, str):
        return None
    if not isinstance(sig, str) or type(seq) is not int:
        return None
    if kid is not None and (not isinstance(kid, str) or not kid):
        return None
    if seq < 1 or seq > _SQLITE_INT_MAX:
        return None
    if not _is_canonical_hex_hash(tip_hash):
        return None
    if re.fullmatch(rf"[0-9a-f]{{{sig_hex_len}}}", sig) is None:
        return None
    # Surrogate fields crashed the message encoding in verify
    # instead of returning False for a malformed tip.
    if any(_has_surrogate(v) for v in (name, tip_hash, sig) if v is not None):
        return None
    if kid is not None and _has_surrogate(kid):
        return None
    # Plain copies: kid is not covered by the signature, so a
    # lying str subclass kid compared equal to the expected
    # fingerprint and verified a tip it should not.
    return (
        str.__str__(name),
        seq,
        str.__str__(tip_hash),
        str.__str__(sig),
        str.__str__(kid) if kid is not None else None,
    )


def _require_tip_hash(value: Any) -> str:
    """Stored tip hash, or a clean error naming the corruption.

    str() on a BLOB hash signed (or pinned) the repr of the bytes,
    so sign_tip attested to garbage and a checkpoint pin matched
    the same garbage on read and served the row as verified.
    Canonical lowercase only: issued hashes are lowercase, and an
    uppercase stored hash already fails chain verification, so
    signing, pinning, appending over, or exporting it only
    attests to a broken tip.
    """
    if not _is_canonical_hex_hash(value):
        raise ValueError(f"stored tip hash is not a hex hash: {value!r:.80}")
    return value


def _ddl_scan_forms(sql: str) -> tuple[str, str]:
    """Normalized DDL for schema checks: (with literals, without).

    Comments are removed and whitespace collapsed, so spelling
    variants such as ``WITHOUT/**/ROWID``, ``WITHOUT  ROWID``, and
    ``ON/**/CONFLICT/**/REPLACE`` cannot slip past keyword scans
    that a plain substring search on the raw ``sqlite_master`` text
    missed. The second form also blanks string literals and quoted
    identifiers, so a keyword inside a default value or a quoted
    column name is not mistaken for DDL syntax. The first form
    keeps literals for the status CHECK pattern, which names them.
    """
    with_literals: list[str] = []
    without_literals: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end == -1 else end
            with_literals.append(" ")
            without_literals.append(" ")
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            with_literals.append(" ")
            without_literals.append(" ")
        elif ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            with_literals.append(sql[i:j])
            without_literals.append("''")
            i = j
        elif ch in ('"', "`"):
            end = sql.find(ch, i + 1)
            j = n if end == -1 else end + 1
            with_literals.append(sql[i:j])
            without_literals.append("x")
            i = j
        elif ch == "[":
            end = sql.find("]", i + 1)
            j = n if end == -1 else end + 1
            with_literals.append(sql[i:j])
            without_literals.append("x")
            i = j
        else:
            with_literals.append(ch)
            without_literals.append(ch)
            i += 1
    return (
        " ".join("".join(with_literals).lower().split()),
        " ".join("".join(without_literals).lower().split()),
    )


def _tighten_mode(path: Path, mode: int) -> None:
    """Restrict ``path`` to ``mode`` when we own it; best effort.

    The database holds plaintext state and wrapped key material,
    so the storage dir is 0o700 and the db (plus WAL/SHM
    sidecars) 0o600 regardless of umask. Only files owned by the
    current user are chmodded, and filesystems without POSIX
    modes are left alone rather than failing the open.
    """
    try:
        info = os.stat(path)
    except OSError:
        return
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return
    if stat.S_IMODE(info.st_mode) & 0o777 == mode:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _check_db_file(path: Path) -> None:
    """Refuse a symlinked or non-regular database/sidecar path.

    A planted symlink at <name>.db made open chmod the target
    0o600 and hand it to sqlite; a directory there was chmodded
    0o600 and surfaced as a raw OperationalError. The storage
    dir itself may be a symlink (common for tmp dirs); the
    database file and its WAL/SHM/journal sidecars may not.
    This is a check at open/connect time, not a race-proof
    boundary against a local attacker swapping files mid-open.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"refusing to open world database through symlink {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"world database path is not a regular file: {path}")


class World:
    """A named, durable unit of work-state.

    ``World("my-project")`` opens (or creates) the log at
    ``$WORLD_DIR/my-project.db`` (default ``~/.world/``). One name is one
    project: different names never intermingle.
    """

    def __init__(
        self,
        name: str,
        *,
        dir: str | Path | None = None,
        invariants: list[Invariant] | tuple[Invariant, ...] | None = None,
    ) -> None:
        name = _require_str(name, "name")
        if len(name) > 200:
            # The name becomes a filename; past the filesystem limit
            # this used to surface as a raw OSError from sqlite.
            raise ValueError("invalid world name: name is too long (max 200)")
        if not _NAME_RE.fullmatch(name):
            raise ValueError(
                f"invalid world name {name!r}: use letters, digits, '-' and '_'"
            )
        if name.upper() in _WINDOWS_RESERVED_NAMES:
            raise ValueError(
                f"invalid world name {name!r}: reserved device "
                "name on Windows"
            )
        if invariants is not None:
            if not isinstance(invariants, (list, tuple)):
                raise TypeError(
                    "invariants must be a list or tuple of callables, "
                    f"got {type(invariants).__name__}"
                )
            # Copy through unbound slots: a list/tuple subclass
            # with a lying __iter__ silently dropped every
            # invariant, so the handle judged nothing.
            invariants = tuple(
                list.__iter__(invariants)
                if isinstance(invariants, list)
                else tuple.__iter__(invariants)
            )
            for inv in invariants:
                if not callable(inv):
                    raise TypeError(
                        f"invariant must be callable, got {type(inv).__name__}"
                    )
        self._name = name
        if dir is None:
            dir = os.environ.get(_DIR_ENV_VAR, str(Path.home() / _DEFAULT_DIRNAME))
        if isinstance(dir, (bytes, bytearray)) or not isinstance(
            dir, (str, os.PathLike)
        ):
            raise TypeError(f"dir must be a string or path, got {type(dir).__name__}")
        raw_dir = os.fspath(dir)
        if not isinstance(raw_dir, str):
            raise TypeError("dir must be a string or path returning a string")
        if not raw_dir:
            # Path("") is ".", so an empty dir (or WORLD_DIR="")
            # silently created the world in the process cwd and
            # tightened the cwd mode to 0o700. Empty means unset
            # configuration, never the current directory.
            raise ValueError("dir must not be empty")
        _reject_surrogates(raw_dir, "dir")
        base = Path(raw_dir).expanduser()
        try:
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as e:
            # Prompt 7: a storage dir that cannot be created (for
            # example $WORLD_DIR naming a file) is a config error
            # naming the dir, not a raw OSError for the caller to
            # decode.
            raise ValueError(
                f"cannot use storage dir {base}: {e} (check $WORLD_DIR or --dir)"
            ) from e
        # Private storage: tighten a pre-existing world-readable
        # dir too, not only one we just created.
        _tighten_mode(base, 0o700)
        self._path = base / f"{name}.db"
        _check_db_file(self._path)
        if not self._path.exists():
            try:
                # Create the db file 0o600 before sqlite opens it,
                # so it never exists world-readable under a lax
                # umask. A zero-byte file is an empty database.
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            except FileExistsError:
                pass
            except OSError:
                pass  # sqlite will surface a real storage error
        _tighten_mode(self._path, 0o600)
        self._invariants = invariants or ()
        with closing(self._connect(_require_tables=False)) as cx:
            cx.executescript(_SCHEMA)
            # Migration for databases created before Prompt 3 F3a: the
            # checkpoints table gains a pinned_hash column. Additive
            # only; existing rows keep NULL (unverified) pins. The
            # recheck and ALTER run under BEGIN IMMEDIATE: concurrent
            # first opens of a legacy database both saw the column
            # missing and one died with a raw duplicate-column
            # OperationalError.
            cx.execute("BEGIN IMMEDIATE")
            try:
                cols = {r["name"] for r in cx.execute("PRAGMA table_info(checkpoints)")}
                if "pinned_hash" not in cols:
                    cx.execute("ALTER TABLE checkpoints ADD COLUMN pinned_hash TEXT")
            except sqlite3.OperationalError as e:
                cx.rollback()
                cols = {r["name"] for r in cx.execute("PRAGMA table_info(checkpoints)")}
                if "duplicate column" not in str(e) or "pinned_hash" not in cols:
                    raise
            else:
                cx.commit()
            self._validate_schema_objects(cx)
            self._world_id = self._init_world_id(cx)

    @staticmethod
    def _init_world_id(cx: sqlite3.Connection) -> str:
        """Read the persistent world id, generating it once.

        The id names this database, not the world name: two worlds
        with the same name in different directories are different
        worlds, and signed events bind to this id so a log cannot
        be replayed into another world. Legacy databases get an id
        on first open after upgrade; their existing signed events
        stay unbound (legacy) and fail an explicit world pin.
        Copying the database file copies the id: a file copy is a
        clone of the same world, not a new one.
        """
        cx.execute("BEGIN IMMEDIATE")
        try:
            row = cx.execute(
                "SELECT value FROM world_meta WHERE key = 'world_id'"
            ).fetchone()
            if row is None:
                world_id = secrets.token_hex(16)
                cx.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('world_id', ?)",
                    (world_id,),
                )
            else:
                world_id = row["value"]
                if (
                    not isinstance(world_id, str)
                    or len(world_id) != 32
                    or any(c not in "0123456789abcdef" for c in world_id)
                ):
                    raise ValueError("stored world_id is malformed")
            cx.commit()
        except BaseException:
            cx.rollback()
            raise
        return world_id

    @property
    def world_id(self) -> str:
        """Persistent identity of this database (see _init_world_id)."""
        return self._world_id

    def _adopt_world_id(self, world_id: str) -> None:
        """Adopt an exported world's id into an empty database.

        Operator import only: replaying an export into a fresh
        world restores the source identity so its bound signed
        events remain appendable. Refused once any version exists,
        so identity can never be swapped under a live ledger.
        """
        if (
            not isinstance(world_id, str)
            or len(world_id) != 32
            or any(c not in "0123456789abcdef" for c in world_id)
        ):
            raise ValueError("world_id is malformed")
        with closing(self._connect()) as cx:
            cx.execute("BEGIN IMMEDIATE")
            try:
                count = cx.execute("SELECT COUNT(*) AS n FROM versions").fetchone()
                if count["n"]:
                    raise ValueError("cannot adopt a world_id into a non-empty world")
                cx.execute(
                    "INSERT INTO world_meta (key, value) VALUES ('world_id', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (world_id,),
                )
                cx.commit()
            except BaseException:
                cx.rollback()
                raise
        self._world_id = world_id

    @property
    def name(self) -> str:
        return self._name

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self, *, _require_tables: bool = True) -> sqlite3.Connection:
        for suffix in ("", "-wal", "-shm", "-journal"):
            _check_db_file(Path(f"{self._path}{suffix}"))
        cx = sqlite3.connect(self._path)
        # Set the busy timeout before anything that can block on a
        # write lock (journal_mode included): the Python default is
        # 5 s, see _BUSY_TIMEOUT_MS.
        cx.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        # Zero deleted content instead of leaving it in freelist
        # pages: redaction deletes wrapped key material, and the
        # secure_delete default depends on SQLite compile options,
        # so set it explicitly on every connection.
        cx.execute("PRAGMA secure_delete = ON")
        # Switching a fresh database to WAL needs a moment of
        # exclusive access, and SQLite can report "database is
        # locked" for it at once, without honouring the busy timeout,
        # when several handles open a new world at the same time
        # (Prompt 2 adversarial test, 2026-11-26). Retry briefly:
        # once the database is in WAL mode the pragma is a no-op.
        for attempt in range(50):
            try:
                cx.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 49:
                    raise
                time.sleep(0.1)
        cx.row_factory = sqlite3.Row
        # WAL/SHM sidecars appear after journal_mode and carry the
        # same key material as the db; keep them private too.
        for suffix in ("", "-wal", "-shm"):
            _tighten_mode(Path(f"{self._path}{suffix}"), 0o600)
        try:
            self._validate_schema_objects(cx, require_tables=_require_tables)
        except BaseException:
            cx.close()
            raise
        return cx

    @staticmethod
    def _validate_schema_objects(
        cx: sqlite3.Connection, *, require_tables: bool = True
    ) -> None:
        """Reject planted schema objects and table definitions.

        Core table definitions must match _CORE_TABLE_COLUMNS
        exactly (columns, types, primary keys, defaults, foreign
        keys, the versions status CHECK, no collations, generated
        columns, extra unique constraints, or WITHOUT ROWID): a
        planted versions table without its primary key let two
        seq-1 rows both verify, and CREATE TABLE IF NOT EXISTS
        never repaired it. Missing core tables are only allowed
        before schema creation at first open (require_tables
        False); afterwards a dropped core table is tampering, not
        a raw sqlite error waiting at the next query.

        Also reject planted triggers, views, and indexes, fail closed.

        A trigger on ``versions`` (or checkpoints, idempotency,
        field_keys, world_meta) can rewrite or delete rows inside
        an otherwise legitimate write, and a view shadowing an
        expected table makes ``CREATE TABLE IF NOT EXISTS`` a
        no-op and hijacks the name. The legitimate schema has no
        triggers, no views, and no explicit indexes, so any of
        them is out-of-band tampering or a foreign database.
        Checked on every connect, not only at open, so an object
        planted under a live handle is caught by the next
        operation instead of being written through. Extra tables
        are allowed (sidecars); triggers and views are not,
        wherever they sit. This detects tampering, it does not
        undo writes a trigger already made: ``verify`` and the
        signed chain remain the evidence for those.
        """
        rows = cx.execute(
            "SELECT type, name, tbl_name FROM sqlite_master "
            "WHERE type IN ('trigger', 'view') "
            "OR (type = 'index' AND name NOT LIKE 'sqlite_autoindex%' "
            "AND tbl_name IN ('versions', 'checkpoints', 'idempotency', "
            "'field_keys', 'world_meta'))"
        ).fetchall()
        problems = [
            f"unexpected {row['type']} {row['name']!r} on {row['tbl_name']!r}"
            for row in rows
        ]
        problems.extend(World._core_table_problems(cx, require_tables))
        if problems:
            raise ValueError(
                "world database schema validation failed: "
                + "; ".join(sorted(problems))
                + " (planted schema objects are refused; inspect "
                "sqlite_master and remove them out of band)"
            )

    @staticmethod
    def _core_table_problems(cx: sqlite3.Connection, require_tables: bool) -> list[str]:
        problems: list[str] = []
        present = {
            row["name"]: row["sql"]
            for row in cx.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table, expected in _CORE_TABLE_COLUMNS.items():
            if table not in present:
                if require_tables:
                    problems.append(f"core table {table!r} is missing")
                continue
            sql = present[table] or ""
            lowered, scan = _ddl_scan_forms(sql)
            for marker, pattern in (
                ("collate", r"\bcollate\b"),
                ("without rowid", r"\bwithout\s+rowid\b"),
                ("autoincrement", r"\bautoincrement\b"),
                # ON CONFLICT REPLACE silently repoints a checkpoint
                # (or swaps an idempotency/escrow row) on a duplicate
                # key instead of raising; IGNORE silently drops the
                # write. Neither spelling is in the real schema, in
                # any whitespace or comment disguise.
                (
                    "on conflict replace/ignore",
                    r"\bon\s+conflict\s+(?:replace|ignore)\b",
                ),
                # A DESC primary key is not a rowid alias: versions
                # then admits NULL and text seq rows that crash
                # verify and merkle paths with raw TypeErrors.
                ("desc", r"\bdesc\b"),
            ):
                if re.search(pattern, scan):
                    problems.append(f"table {table!r} uses {marker}")
            checks = len(re.findall(r"check\s*\(", scan))
            if table == "versions":
                if not re.search(
                    r"check\s*\(\s*status\s+in\s*"
                    r"\(\s*'committed'\s*,\s*'rejected'\s*\)\s*\)",
                    lowered,
                ):
                    problems.append(
                        "table 'versions' lacks the status CHECK constraint"
                    )
                elif checks != 1:
                    problems.append("table 'versions' has extra CHECK constraints")
            elif checks:
                problems.append(f"table {table!r} has unexpected CHECK constraints")
            actual = [
                (
                    row["name"],
                    (row["type"] or "").upper(),
                    row["notnull"],
                    row["pk"],
                    row["dflt_value"],
                    row["hidden"],
                )
                for row in cx.execute(f"PRAGMA table_xinfo({table})")
            ]
            want = list(expected)
            if table == "checkpoints" and len(actual) == len(want) - 1:
                want = want[:-1]  # pre-F3a: pinned_hash not yet migrated
            if len(actual) != len(want):
                problems.append(
                    f"table {table!r} has columns "
                    f"{[c[0] for c in actual]}, expected {[c[0] for c in want]}"
                )
            else:
                for got, exp in zip(actual, want, strict=True):
                    name, typ, notnull, pk, dflt, hidden = got
                    e_name, e_typ, e_notnull, e_pk, e_dflt = exp
                    if (
                        name != e_name
                        or typ != e_typ
                        or pk != e_pk
                        or dflt != e_dflt
                        or hidden != 0
                        or (e_notnull is not None and notnull != e_notnull)
                    ):
                        problems.append(
                            f"table {table!r} column {name!r} is "
                            f"({typ}, notnull={notnull}, pk={pk}, "
                            f"default={dflt!r}, hidden={hidden}), expected "
                            f"({e_typ}, notnull={e_notnull}, pk={e_pk}, "
                            f"default={e_dflt!r})"
                        )
            fks = tuple(
                (row["table"], row["from"], row["to"])
                for row in cx.execute(f"PRAGMA foreign_key_list({table})")
            )
            fk_actions = {
                (row["on_update"], row["on_delete"])
                for row in cx.execute(f"PRAGMA foreign_key_list({table})")
            }
            if fks != _CORE_TABLE_FKS[table] or (
                fk_actions and fk_actions != {("NO ACTION", "NO ACTION")}
            ):
                problems.append(
                    f"table {table!r} foreign keys {fks} {sorted(fk_actions)}, "
                    f"expected {_CORE_TABLE_FKS[table]}"
                )
            for row in cx.execute(f"PRAGMA index_list({table})"):
                if row["origin"] != "pk" or not row["unique"]:
                    problems.append(
                        f"table {table!r} has unexpected index "
                        f"{row['name']!r} (origin {row['origin']!r})"
                    )
        return problems

    def _latest_committed(self, cx: sqlite3.Connection) -> sqlite3.Row | None:
        return cx.execute(
            "SELECT seq, state FROM versions "
            "WHERE status = 'COMMITTED' ORDER BY seq DESC LIMIT 1"
        ).fetchone()

    @property
    def version(self) -> int:
        """Sequence number of the latest COMMITTED version (0 when empty)."""
        with closing(self._connect()) as cx:
            row = self._latest_committed(cx)
            return int(row["seq"]) if row is not None else 0

    def state(
        self, *, version: int | None = None, checkpoint: str | None = None
    ) -> dict[str, Any]:
        """Return the document: current, at a committed version, or at a checkpoint.

        Time travel is committed-only. Rejected proposals were never part
        of the timeline, so ``state(version=N)`` for a REJECTED seq raises
        ``KeyError``; audit rejected attempts with :meth:`proposal`.

        Checkpoint reads verify the pin recorded at creation (Prompt 3
        F3a): if the checkpoint was repointed or the pinned row changed,
        :class:`InvariantViolation` is raised instead of serving the
        wrong snapshot. Checkpoints created before F3a have no pin and
        are served unverified.
        """
        if version is not None and checkpoint is not None:
            raise ValueError("pass version or checkpoint, not both")
        if version is not None:
            version = _require_lookup_seq(version, "version")
        if checkpoint is not None:
            return self._checkpoint_state(checkpoint)[0]
        if version == 0:
            # Genesis: read() reports version 0 for an empty
            # world, so state(version=0) must answer the empty
            # document instead of KeyError.
            return {}
        with closing(self._connect()) as cx:
            if version is None:
                row = self._latest_committed(cx)
            else:
                row = cx.execute(
                    "SELECT state FROM versions WHERE seq = ? AND status = 'COMMITTED'",
                    (version,),
                ).fetchone()
                if row is None:
                    rejected = cx.execute(
                        "SELECT 1 FROM versions WHERE seq = ? AND status = 'REJECTED'",
                        (version,),
                    ).fetchone()
                    if rejected is not None:
                        raise KeyError(
                            f"version {version} was REJECTED and is not part of"
                            " version history; use proposal() to audit it"
                        )
                    raise KeyError(f"unknown version: {version}")
            return _loads_state(row["state"]) if row is not None else {}

    def _checkpoint_state(self, checkpoint: str) -> tuple[dict[str, Any], int]:
        """Checkpoint document and its seq from one connection.

        The HTTP layer used to call state(checkpoint=...) and
        then resolve the seq separately; a repoint between the
        two reads returned one checkpoint's state labeled with
        another seq. Pin verification is state()'s, unchanged.
        """
        checkpoint = _require_str(checkpoint, "checkpoint")
        # Binding a surrogate name in sqlite raised a raw
        # UnicodeEncodeError instead of the clean ValueError
        # every other name check raises.
        _reject_surrogates(checkpoint, "checkpoint")
        with closing(self._connect()) as cx:
            hit = cx.execute(
                "SELECT seq, pinned_hash FROM checkpoints WHERE name = ?",
                (checkpoint,),
            ).fetchone()
            if hit is None:
                raise KeyError(f"unknown checkpoint: {checkpoint!r}")
            if type(hit["seq"]) is not int:
                raise ValueError("stored checkpoint seq is not an integer")
            if hit["pinned_hash"] is not None and not isinstance(
                hit["pinned_hash"], str
            ):
                raise ValueError("stored pinned hash is not text")
            version = int(hit["seq"])
            self._verify_checkpoint_pin(cx, checkpoint, version, hit["pinned_hash"])
            row = cx.execute(
                "SELECT state FROM versions WHERE seq = ? AND status = 'COMMITTED'",
                (version,),
            ).fetchone()
            if row is None:
                rejected = cx.execute(
                    "SELECT 1 FROM versions WHERE seq = ? AND status = 'REJECTED'",
                    (version,),
                ).fetchone()
                if rejected is not None:
                    raise KeyError(
                        f"version {version} was REJECTED and is not part of"
                        " version history; use proposal() to audit it"
                    )
                raise KeyError(f"unknown version: {version}")
            return _loads_state(row["state"]), version

    def read(self) -> tuple[dict[str, Any], int]:
        """Return ``(document, version)`` atomically.

        One connection, one SELECT of the latest COMMITTED row, so the
        version always describes the returned document. This is the read
        half of the optimistic-concurrency loop: pass the version as
        ``expected_version`` to :meth:`update`; if another writer commits
        in between, the update aborts with :class:`ConflictError` instead
        of silently overwriting. On an empty world returns ``({}, 0)``.
        """
        with closing(self._connect()) as cx:
            row = self._latest_committed(cx)
            if row is None:
                return {}, 0
            return _loads_state(row["state"]), int(row["seq"])

    def _judge(self, old: dict[str, Any], state: dict[str, Any]) -> str | None:
        """Run invariants; return the sanitized rejection reason or None."""
        for inv in self._invariants:
            try:
                # Judge copies: an invariant that mutates its
                # arguments must not mutate the caller's dict or
                # the document other invariants judge.
                result = inv(
                    _deepcopy_state(old), _deepcopy_state(state)
                )
                # Predicate-style invariants returning False (or a
                # reason string) were silently ignored: the guard
                # did nothing. Fail closed on any return that is
                # not None/True.
                if result is False:
                    return "invariant returned False"
                if isinstance(result, str) and result:
                    return _sanitize_reason(result)
                if result is not None and result is not True:
                    return (
                        "invariant returned "
                        f"{type(result).__name__}, expected None"
                    )
            except InvariantViolation as e:
                return _sanitize_reason(e.reason)
        return None

    def update(
        self,
        state: dict[str, Any],
        *,
        actor: str | None = None,
        note: str = "",
        expected_version: int | None = None,
        idempotency_key: str | None = None,
        _allow_reserved: Iterable[str] | None = None,
        _pre_append_guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> int:
        """Replace the document with ``state``; return the new version seq.

        The proposal is judged by this handle's invariants. A rejection is
        appended as a REJECTED row (the attempt is evidence) and raised as
        :class:`InvariantViolation`. A stale ``expected_version`` raises
        :class:`ConflictError` before any judgment. A repeated
        ``idempotency_key`` for a committed update returns the original seq
        without appending when the payload is identical; reusing the
        key with a different payload raises :class:`ConflictError`
        instead of silently returning the original seq as if the new
        payload had committed. Every proposal is judged first, so a rejected
        attempt is always recorded even when its key was seen before; a
        repeated key can never mask a rejection from the audit trail.

        The ``expected_version`` check is re-validated inside the write
        transaction, so concurrent writers racing on the same expected
        version serialize: exactly one commits and the rest raise
        :class:`ConflictError`. Without ``expected_version`` the write is
        last-writer-wins.

        Reserved trust-root keys (:data:`RESERVED_TRUST_KEYS`) may be
        carried through unchanged but not introduced, deleted, or
        changed here; that raises :class:`ValueError` and appends
        nothing. ``_allow_reserved`` is the internal escape hatch the
        gated APIs use after their own authorization checks; it is
        not reachable from the HTTP API.
        """
        allowed_reserved = _validate_allow_reserved(_allow_reserved)
        if not isinstance(state, dict):
            raise TypeError(f"state must be a dict, got {type(state).__name__}")
        actor, note, idempotency_key = _validate_write_metadata(
            actor=actor,
            note=note,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
        )
        try:
            state_text = _canonical(state)
        except TypeError as e:
            raise ValueError(f"state is not JSON-serializable: {e}") from e
        # Judge a detached copy of the document that will commit.
        # Judging the caller's dict let an invariant mutate it
        # through a closure alias mid-judgment, so later invariants
        # judged a different document than the canonical text
        # being appended.
        # Judge the document parsed back from the canonical text,
        # not a copy of the caller's objects: str/int subclasses
        # with lying __hash__/__bool__/__gt__ survived deepcopy,
        # bypassed the reserved-key gate and invariants, and then
        # committed their real values (a duplicate key variant
        # bricked the ledger with duplicate JSON keys). The parsed
        # document is plain JSON types only, and duplicate keys in
        # the canonical text are rejected here.
        judged_state = _loads_state(state_text)
        while True:
            with closing(self._connect()) as cx:
                cur = self._latest_committed(cx)
                cur_seq = int(cur["seq"]) if cur is not None else 0
                old: dict[str, Any] = (
                    _loads_state(cur["state"]) if cur is not None else {}
                )
                if expected_version is not None and expected_version != cur_seq:
                    raise ConflictError(
                        f"expected version {expected_version}, current is {cur_seq}"
                    )
                # Checked against the state this attempt is judged
                # on, every retry: a gated registry change landing
                # between attempts must not let a stale plain
                # proposal roll it back.
                _check_reserved_unchanged(old, judged_state, allowed_reserved)
                # Judgment stays lock-free (the deterministic simulator
                # yields there, outside the atomic section), but a
                # verdict is only appended if the committed state it
                # was judged against is still current inside the write
                # transaction. If another writer committed meanwhile,
                # the proposal is re-judged against the new state
                # instead of landing a verdict about a stale snapshot:
                # two concurrent writers used to both pass a monotonic
                # check against the same old value and commit a
                # decrease. With expected_version the move is a
                # ConflictError, as before.
                reason = self._judge(old, judged_state)
                status = "REJECTED" if reason is not None else "COMMITTED"
                if reason is not None:
                    final_note = (
                        f"{note} | REJECTED: {reason}"
                        if note
                        else f"REJECTED: {reason}"
                    )
                else:
                    final_note = note
                cx.execute("BEGIN IMMEDIATE")
                rolled_back = False
                try:
                    latest = self._latest_committed(cx)
                    latest_seq = int(latest["seq"]) if latest is not None else 0
                    # No dedupe exemption from re-judgment: a retry
                    # judged against a stale snapshot, then deduped
                    # past a concurrent commit, returned success
                    # with no REJECTED row where the sequential
                    # retry rejects. Re-judge against the moved
                    # state; a still-valid retry dedupes in
                    # _append_guarded as before.
                    if latest_seq != cur_seq:
                        cx.rollback()
                        rolled_back = True
                        if expected_version is not None:
                            raise ConflictError(
                                f"expected version {expected_version}, "
                                f"current is {latest_seq}"
                            )
                        continue
                    if _pre_append_guard is not None:
                        # Internal guard rechecked under the write
                        # lock, after judgment: update_encrypted uses
                        # it to refuse landing an envelope whose
                        # escrowed key was redacted while invariants
                        # judged. Raising here rolls back, so nothing
                        # appends.
                        _pre_append_guard(cx)
                    seq, _ = self._append_guarded(
                        cx,
                        state_text=state_text,
                        actor=actor,
                        note=final_note,
                        status=status,
                        idempotency_key=idempotency_key,
                        recheck_version=expected_version,
                    )
                except BaseException:
                    if not rolled_back:
                        cx.rollback()
                    raise
                else:
                    cx.commit()
            break
        if reason is not None:
            raise InvariantViolation(reason, seq=seq)
        return seq

    def update_many(
        self,
        states: Iterable[dict[str, Any]],
        *,
        actor: str | None = None,
        note: str = "",
        expected_version: int | None = None,
        idempotency_keys: Iterable[str | None] | None = None,
        _allow_reserved: Iterable[str] | None = None,
    ) -> list[int]:
        """Apply many whole-document updates in a single transaction.

        ``states`` are judged in order against the evolving document and each
        verdict is appended, exactly as if :meth:`update` had been called
        once per state with the same ``actor``/``note``: the observable log
        is identical, only the per-update connection and transaction
        overhead is amortized away. Returns the seq of each appended row.

        ``expected_version`` guards the whole batch against the version at
        batch start (one optimistic-concurrency check); a stale version
        raises :class:`ConflictError` with nothing appended.
        ``idempotency_keys`` is an optional parallel sequence; duplicates
        (including keys committed earlier in the same batch) return the
        original seq without appending when the payload is identical,
        and raise :class:`ConflictError` when it differs.

        Reserved trust-root keys follow the same rule as
        :meth:`update`: carried through unchanged or the item raises
        :class:`ValueError`, with earlier items staying committed.

        All states are validated before the transaction opens, so a
        malformed item aborts the batch with nothing appended. A rejected
        item mid-batch appends its REJECTED row and raises
        :class:`InvariantViolation` (with ``.seq`` set); earlier items in
        the batch stay committed, matching sequential :meth:`update` calls.
        """
        allowed_reserved = _validate_allow_reserved(_allow_reserved)
        actor, note, _ = _validate_write_metadata(
            actor=actor,
            note=note,
            expected_version=expected_version,
            idempotency_key=None,
        )
        if isinstance(idempotency_keys, (str, bytes)):
            raise TypeError("idempotency_keys must not be a string or bytes")
        if isinstance(states, (str, bytes, dict)):
            # Iterating a dict yields its keys, so a single state
            # passed by mistake failed as "state must be a dict,
            # got str", naming the key type instead of the misuse.
            raise TypeError(
                "states must not be a string, bytes, or dict; "
                "pass an iterable of state dicts"
            )
        items = list(states)
        keys = (
            list(idempotency_keys)
            if idempotency_keys is not None
            else [None] * len(items)
        )
        if len(keys) != len(items):
            raise ValueError(
                f"idempotency_keys length {len(keys)} != states length {len(items)}"
            )
        plain_keys: list[str | None] = []
        for key in keys:
            key = _require_optional_str(key, "idempotency_key")
            if key is not None:
                _reject_surrogates(key, "idempotency_key")
                if not key:
                    raise ValueError("idempotency_key must not be empty")
                if len(key) > 200:
                    # Same cap as update(): a batch-committed key
                    # must stay replayable through the single path.
                    raise ValueError(
                        "idempotency_key is too long (max 200)"
                    )
            plain_keys.append(key)
        keys = plain_keys
        validated: list[tuple[dict[str, Any], str]] = []
        for state in items:
            if not isinstance(state, dict):
                raise TypeError(f"state must be a dict, got {type(state).__name__}")
            try:
                state_text = _canonical(state)
            except TypeError as e:
                raise ValueError(f"state is not JSON-serializable: {e}") from e
            # Detached copy per item: the batch canonicalizes every
            # item up front, so judging the caller's dicts let an
            # invariant mutate a later item through a closure alias
            # and have it judged as a different document than the
            # text committed for it.
            # Parsed back from canonical text, as in update():
            # lying subclass keys/values must not be judged.
            validated.append((_loads_state(state_text), state_text))
        if not validated:
            if expected_version is not None:
                current = self.version
                if expected_version != current:
                    raise ConflictError(
                        f"expected version {expected_version}, current is {current}"
                    )
            return []
        seqs: list[int] = []
        with closing(self._connect()) as cx:
            # One transaction for the whole batch: this is the entire
            # performance win. Judgment happens inside it (the batch holds
            # the write lock throughout), which is why the deterministic
            # simulator's "judgment is lock-free" assumption applies to
            # update(), not to this path.
            cx.execute("BEGIN IMMEDIATE")
            rejected: tuple[str, int] | None = None
            try:
                cur = self._latest_committed(cx)
                old: dict[str, Any] = (
                    _loads_state(cur["state"]) if cur is not None else {}
                )
                for (state, state_text), key in zip(validated, keys):
                    _check_reserved_unchanged(old, state, allowed_reserved)
                    reason = self._judge(old, state)
                    status = "REJECTED" if reason is not None else "COMMITTED"
                    if reason is not None:
                        final_note = (
                            f"{note} | REJECTED: {reason}"
                            if note
                            else f"REJECTED: {reason}"
                        )
                    else:
                        final_note = note
                    seq, committed_new = self._append_guarded(
                        cx,
                        state_text=state_text,
                        actor=actor,
                        note=final_note,
                        status=status,
                        idempotency_key=key,
                        recheck_version=expected_version if not seqs else None,
                    )
                    seqs.append(seq)
                    if reason is not None:
                        rejected = (reason, seq)
                        break
                    # A dedup hit appends nothing, so the next judgment
                    # uses the unchanged doc, exactly as a re-read would.
                    if committed_new:
                        old = state
            except (ConflictError, ReservedKeyError):
                # Sequential update() calls would keep earlier items
                # committed; rolling the whole batch back would
                # rewrite that history. Commit what landed, then
                # surface the conflict.
                cx.commit()
                raise
            except Exception:
                # Same sequential-equivalence rule for a crashing
                # invariant or judge: sequential calls keep earlier
                # items and append nothing for the crashing one.
                # Rolling back erased history the contract promised
                # would stay. Commit what landed, then re-raise.
                cx.commit()
                raise
            except BaseException:
                cx.rollback()
                raise
            else:
                cx.commit()
        if rejected is not None:
            # The REJECTED row is evidence: it was committed with the
            # batch above; now report it.
            raise InvariantViolation(rejected[0], seq=rejected[1])
        return seqs

    def _append_guarded(
        self,
        cx: sqlite3.Connection,
        *,
        state_text: str,
        actor: str | None,
        note: str,
        status: str,
        idempotency_key: str | None,
        recheck_version: int | None,
    ) -> tuple[int, bool]:
        """Re-check version, dedupe, and append one row in the caller's txn.

        The caller must hold ``BEGIN IMMEDIATE``. Returns ``(seq,
        committed_new)``: ``committed_new`` is False on an idempotent
        dedup hit (no row appended). Raises :class:`ConflictError` on a
        stale ``recheck_version``.
        """
        if recheck_version is not None:
            cur = self._latest_committed(cx)
            cur_seq = int(cur["seq"]) if cur is not None else 0
            if recheck_version != cur_seq:
                raise ConflictError(
                    f"expected version {recheck_version}, current is {cur_seq}"
                )
        if status == "COMMITTED" and idempotency_key is not None:
            hit = cx.execute(
                "SELECT i.seq AS seq, v.state AS state, v.status AS status"
                " FROM idempotency i"
                " LEFT JOIN versions v ON v.seq = i.seq WHERE i.key = ?",
                (idempotency_key,),
            ).fetchone()
            if hit is not None:
                if hit["status"] is not None and hit["status"] != "COMMITTED":
                    # Keys are only recorded for committed rows; a
                    # planted key pointing at a REJECTED row deduped
                    # a later identical payload to that seq and
                    # reported success for a document that never
                    # committed.
                    raise ConflictError(
                        f"idempotency_key {idempotency_key!r} points at "
                        f"seq {hit['seq']}, which is {hit['status']}, "
                        "not a committed version"
                    )
                if hit["state"] is None:
                    # The key points at a version row that no
                    # longer exists (deleted or never landed).
                    # Reporting a payload conflict was false: the
                    # payload may be identical, and retrying under
                    # a fresh key is the only way forward.
                    raise ConflictError(
                        f"idempotency_key {idempotency_key!r} points at "
                        f"missing seq {hit['seq']}; the recorded "
                        "version row is gone"
                    )
                if hit["state"] != state_text:
                    raise IdempotencyConflictError(
                        f"idempotency_key {idempotency_key!r} was already "
                        f"used for a different payload at seq {hit['seq']}"
                    )
                return int(hit["seq"]), False
        seq = self._append(
            cx,
            timestamp=_utcnow(),
            actor=actor,
            note=note,
            state_text=state_text,
            status=status,
        )
        if idempotency_key is not None and status == "COMMITTED":
            cx.execute(
                "INSERT INTO idempotency(key, seq) VALUES (?, ?)",
                (idempotency_key, seq),
            )
        return seq, True

    def _append(
        self,
        cx: sqlite3.Connection,
        *,
        timestamp: str,
        actor: str | None,
        note: str,
        state_text: str,
        status: str,
    ) -> int:
        """Append one hash-chained row. Caller must hold BEGIN IMMEDIATE."""
        latest = cx.execute(
            "SELECT seq, hash FROM versions ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if latest is not None:
            first = cx.execute(
                "SELECT prev_hash FROM versions ORDER BY seq ASC LIMIT 1"
            ).fetchone()
            if first is not None and first["prev_hash"] != _genesis_prev_hash(
                self._name
            ):
                # Genesis binds the world name: a renamed or
                # hardlinked DB opened under a new name fails
                # verify there, and appending deepens a fork
                # nobody can audit under that name. Reads and
                # verify stay available for inspection; rename
                # via export/import instead.
                raise ValueError(
                    f"world {self._name!r} chain genesis does not "
                    "match this name (renamed or hardlinked "
                    "database?); refusing to append -- use "
                    "export/import to rename a world"
                )
        # A tampered tip hash (BLOB, non-hex) crashed the row hash
        # with a raw AttributeError; refuse cleanly instead of
        # extending a chain whose tip cannot even be named. A tip
        # at the SQLite integer ceiling likewise leaked a raw
        # OverflowError on the seq binding.
        prev_hash = (
            _require_tip_hash(latest["hash"])
            if latest is not None
            else _genesis_prev_hash(self._name)
        )
        seq = int(latest["seq"]) + 1 if latest is not None else 1
        if seq > _SQLITE_INT_MAX:
            raise ValueError("sequence space exhausted: tip seq is at the maximum")
        row_hash = _row_hash(
            prev_hash=prev_hash,
            seq=seq,
            timestamp=timestamp,
            actor=actor,
            note=note,
            status=status,
            state_text=state_text,
        )
        cx.execute(
            "INSERT INTO versions(seq, timestamp, actor, note, state, status,"
            " prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (seq, timestamp, actor, note, state_text, status, prev_hash, row_hash),
        )
        return seq

    def _verify_checkpoint_pin(
        self,
        cx: sqlite3.Connection,
        name: str,
        seq: int,
        pinned_hash: str | None,
    ) -> None:
        """Check a checkpoint's pinned row hash against the live chain.

        Prompt 3 F3a: a checkpoint records the hash of the row it pins.
        If the checkpoints row was repointed to another seq, or the
        pinned row's content changed, the hashes disagree and serving
        the checkpoint is refused with :class:`InvariantViolation`.
        Rows created before F3a carry a NULL pin: they are served but
        unverified (the pre-F3a behavior), as documented in
        :meth:`state`.
        """
        if pinned_hash is None:
            return
        # Recompute the segment from genesis: comparing only the
        # stored hash column served state edited in place under an
        # untouched hash, and resume then re-committed the tamper.
        if not self._chain_segment_ok(cx, seq, pinned_hash):
            raise InvariantViolation(
                f"checkpoint {name!r} does not match the chain at seq "
                f"{seq}: pinned hash was changed or the checkpoint was "
                "repointed"
            )

    def checkpoint(self, name: str) -> int:
        """Pin the current version under ``name``. Names are immutable.

        The row's hash at pin time is stored with the checkpoint, so
        :meth:`state` and :meth:`resume` can later prove the pin still
        points at the same chain content (Prompt 3 F3a).
        """
        if not isinstance(name, str):
            # Prompt 8: a None name used to reach the regex as a
            # TypeError, which the server surfaced as a 500.
            raise TypeError(
                f"checkpoint name must be a string, got {type(name).__name__}"
            )
        if len(name) > 200:
            # Same cap as world names: an unbounded name bloats
            # every checkpoint listing/export and breaks CLI tables.
            raise ValueError(
                "invalid checkpoint name: name is too long (max 200)"
            )
        if not _NAME_RE.fullmatch(name):
            raise ValueError(
                f"invalid checkpoint name {name!r}: use letters, digits, '-' and '_'"
            )
        with closing(self._connect()) as cx:
            # Read the tip inside the write transaction: reading it
            # before BEGIN IMMEDIATE pinned a stale seq when a
            # concurrent commit landed in between, so the checkpoint
            # named an older state than the one current at pin time.
            cx.execute("BEGIN IMMEDIATE")
            try:
                cur = self._latest_committed(cx)
                if cur is None:
                    raise ValueError("cannot checkpoint an empty world")
                seq = int(cur["seq"])
                tip = cx.execute(
                    "SELECT hash FROM versions WHERE seq = ?", (seq,)
                ).fetchone()
                pinned_hash = _require_tip_hash(tip["hash"])
                if not self._chain_segment_ok(cx, seq, pinned_hash):
                    raise ValueError(
                        "refusing to checkpoint: chain content does not "
                        f"verify up to seq {seq}"
                    )
                cx.execute(
                    "INSERT INTO checkpoints(name, seq, timestamp, pinned_hash)"
                    " VALUES (?, ?, ?, ?)",
                    (name, seq, _utcnow(), pinned_hash),
                )
            except sqlite3.IntegrityError:
                cx.rollback()
                raise ValueError(f"checkpoint {name!r} already exists") from None
            except BaseException:
                cx.rollback()
                raise
            else:
                cx.commit()
            return seq

    def checkpoints(self) -> list[dict[str, Any]]:
        """List checkpoints in creation order."""
        with closing(self._connect()) as cx:
            rows = cx.execute(
                "SELECT name, seq, timestamp FROM checkpoints ORDER BY rowid"
            ).fetchall()
            out = [dict(r) for r in rows]
        for row in out:
            _require_stored_text(row["name"], "checkpoint name")
            _require_stored_text(row["timestamp"], "timestamp")
            if type(row["seq"]) is not int:
                raise ValueError(
                    f"stored checkpoint seq is not an integer, "
                    f"got {type(row['seq']).__name__}"
                )
        return out

    def _checkpoint_seq(self, name: str) -> int | None:
        """Seq pinned by one checkpoint, validating only that row.

        Listing every checkpoint to resolve one name made a corrupt
        sibling row break reads of a healthy checkpoint.
        """
        with closing(self._connect()) as cx:
            row = cx.execute(
                "SELECT seq FROM checkpoints WHERE name = ?", (name,)
            ).fetchone()
        if row is None:
            return None
        if type(row["seq"]) is not int:
            raise ValueError("stored checkpoint seq is not an integer")
        return int(row["seq"])

    def _checkpoint_records(self) -> list[dict[str, Any]]:
        """Checkpoints with their pinned hashes, for export.

        :meth:`checkpoints` keeps its public shape (name, seq,
        timestamp); the pin is export/import plumbing.
        """
        with closing(self._connect()) as cx:
            rows = cx.execute(
                "SELECT name, seq, timestamp, pinned_hash"
                " FROM checkpoints ORDER BY rowid"
            ).fetchall()
        out = []
        for row in rows:
            _require_stored_text(row["name"], "checkpoint name")
            _require_stored_text(row["timestamp"], "timestamp")
            if type(row["seq"]) is not int:
                raise ValueError("stored checkpoint seq is not an integer")
            if row["pinned_hash"] is not None and not isinstance(
                row["pinned_hash"], str
            ):
                raise ValueError("stored pinned hash is not text")
            out.append(dict(row))
        return out

    def _row_hashes(self) -> dict[int, str]:
        """Row hash by seq, for export pin validation."""
        with closing(self._connect()) as cx:
            return {
                int(r["seq"]): _require_tip_hash(r["hash"])
                for r in cx.execute("SELECT seq, hash FROM versions")
            }

    def _export_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Rows, checkpoints, and field keys from one read snapshot.

        Export used to read hashes, history, proposals, checkpoints,
        and field keys on separate connections: a concurrent writer
        could commit between reads, producing a KeyError traceback
        or an export whose checkpoint pinned a seq absent from the
        exported rows. One deferred read transaction in WAL mode
        pins a single snapshot for all three tables.
        """
        with closing(self._connect()) as cx:
            cx.execute("BEGIN")
            try:
                version_rows = cx.execute(
                    "SELECT seq, timestamp, actor, note, status, state, hash"
                    " FROM versions ORDER BY seq ASC"
                ).fetchall()
                checkpoint_rows = cx.execute(
                    "SELECT name, seq, timestamp, pinned_hash"
                    " FROM checkpoints ORDER BY rowid"
                ).fetchall()
                key_rows = cx.execute(
                    "SELECT key_id, seq, field, wrapped_key, key_fp,"
                    " created_at FROM field_keys ORDER BY rowid"
                ).fetchall()
            finally:
                cx.execute("ROLLBACK")
        rows = []
        for row in version_rows:
            out = dict(row)
            _require_stored_text(out["timestamp"], "timestamp")
            _require_stored_text(out["actor"], "actor", nullable=True)
            _require_stored_text(out["note"], "note")
            _require_stored_text(out["status"], "status")
            out["hash"] = _require_tip_hash(out["hash"])
            out["state"] = _loads_state(out["state"])
            rows.append(out)
        checkpoints = []
        for row in checkpoint_rows:
            _require_stored_text(row["name"], "checkpoint name")
            _require_stored_text(row["timestamp"], "timestamp")
            if type(row["seq"]) is not int:
                raise ValueError("stored checkpoint seq is not an integer")
            # Validate what import will demand: an uppercase pin
            # or an invalid name exported cleanly into a file
            # import then refused, with no hint the source row
            # was the corrupt one.
            if not _NAME_RE.fullmatch(row["name"]):
                raise ValueError(f"stored checkpoint name {row['name']!r} is invalid")
            if row["pinned_hash"] is not None and not _is_canonical_hex_hash(
                row["pinned_hash"]
            ):
                raise ValueError("stored pinned hash is not a canonical hex hash")
            checkpoints.append(dict(row))
        field_keys = []
        for row in key_rows:
            out = dict(row)
            for name in ("key_id", "field", "wrapped_key", "key_fp", "created_at"):
                _require_stored_text(out[name], name)
            if out["seq"] is not None and type(out["seq"]) is not int:
                raise ValueError("stored field key seq is not an integer")
            # Same import-side record validation (key_fp shape,
            # wrapped envelope, timestamp) at export time.
            _validate_field_key_record(out)
            field_keys.append(out)
        return {"rows": rows, "checkpoints": checkpoints, "field_keys": field_keys}

    def _restore_checkpoint(self, name: str, seq: int) -> bool:
        """Pin ``name`` to the committed row at ``seq`` (import path).

        The pin is recomputed from the imported row's hash, never
        carried from the source chain, whose hashes the replay does
        not reproduce. Returns True when created; an existing
        checkpoint already pinning this row is idempotent (False),
        and one pinning a different seq is refused.
        """
        if not _NAME_RE.fullmatch(name):
            raise ValueError(f"invalid checkpoint name {name!r}")
        with closing(self._connect()) as cx:
            cx.execute("BEGIN IMMEDIATE")
            try:
                row = cx.execute(
                    "SELECT hash FROM versions WHERE seq = ? AND status = 'COMMITTED'",
                    (seq,),
                ).fetchone()
                if row is None:
                    raise ValueError(
                        f"cannot restore checkpoint {name!r}:"
                        f" no committed row at seq {seq}"
                    )
                pinned_hash = _require_tip_hash(row["hash"])
                existing = cx.execute(
                    "SELECT seq, pinned_hash FROM checkpoints WHERE name = ?",
                    (name,),
                ).fetchone()
                if existing is not None:
                    if type(existing["seq"]) is int and int(existing["seq"]) == seq:
                        if existing["pinned_hash"] == pinned_hash:
                            cx.rollback()
                            return False
                        if existing["pinned_hash"] is None:
                            # Pre-pin checkpoint on the same row:
                            # upgrade it to a pinned one.
                            cx.execute(
                                "UPDATE checkpoints SET pinned_hash = ? WHERE name = ?",
                                (pinned_hash, name),
                            )
                            cx.commit()
                            return True
                    raise ValueError(
                        f"checkpoint {name!r} already exists in this"
                        " world pinning a different row; refusing to import"
                    )
                cx.execute(
                    "INSERT INTO checkpoints(name, seq, timestamp, pinned_hash)"
                    " VALUES (?, ?, ?, ?)",
                    (name, seq, _utcnow(), pinned_hash),
                )
            except BaseException:
                cx.rollback()
                raise
            else:
                cx.commit()
            return True

    def resume(
        self,
        name: str,
        *,
        actor: str | None = None,
        note: str | None = None,
        expected_version: int | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        """Restore a checkpoint's document as a new version.

        History is append-only: resume never rewrites the past, it appends.
        The restore is judged by the current invariants like any transition.
        The checkpoint's pinned hash is verified first (see
        :meth:`state`), so resuming a repointed checkpoint raises
        :class:`InvariantViolation` and appends nothing.
        """
        if not isinstance(name, str):
            # Prompt 8: a None name used to mean "no checkpoint" in
            # state(), so resume silently re-committed the current tip
            # as a phantom version instead of failing.
            raise TypeError(
                f"checkpoint name must be a string, got {type(name).__name__}"
            )
        target = self.state(checkpoint=name)  # KeyError on unknown name
        return self.update(
            target,
            actor=actor,
            note=note if note is not None else f"resumed from checkpoint {name!r}",
            expected_version=expected_version,
            idempotency_key=idempotency_key,
        )

    def proposal(self, seq: int) -> dict[str, Any]:
        """Return one proposal row by seq, whatever its status.

        This is the audit path for REJECTED proposals: the verdict log
        records every attempt, and this returns the attempt's document,
        actor, note, and status. Unlike :meth:`state`, it does not filter
        by status, so it must never be used as time travel.
        """
        seq = _require_lookup_seq(seq, "seq")
        with closing(self._connect()) as cx:
            row = cx.execute(
                "SELECT seq, timestamp, actor, note, status, state FROM versions"
                " WHERE seq = ?",
                (seq,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown version: {seq}")
            out = dict(row)
            _require_stored_text(out["timestamp"], "timestamp")
            _require_stored_text(out["actor"], "actor", nullable=True)
            _require_stored_text(out["note"], "note")
            _require_stored_text(out["status"], "status")
            out["state"] = _loads_state(out["state"])
            return out

    def history(
        self,
        limit: int | None = None,
        *,
        since_seq: int | None = None,
        tail: bool = False,
    ) -> list[dict[str, Any]]:
        """The verdict log, oldest first (REJECTED attempts included).

        ``since_seq`` pages forward (rows with ``seq > since_seq``);
        ``tail=True`` with a limit returns the most recent rows
        instead of the oldest, still oldest-first within the page.
        """
        if limit is not None:
            limit = _require_int(limit, "limit")
            if limit < 0:
                # Prompt 8: SQLite treats a negative LIMIT as unlimited,
                # so a negative limit used to return the full log by
                # accident (the server route already rejects it with
                # 400; the primitive refuses it here for every caller).
                raise ValueError(f"history limit must not be negative, got {limit}")
            if limit > _SQLITE_INT_MAX:
                # A limit beyond SQLite's integer range can only mean
                # "all rows"; binding it would leak an OverflowError.
                limit = None
        if since_seq is not None:
            since_seq = _require_int(since_seq, "since_seq")
            if since_seq < 0:
                raise ValueError(
                    f"history since_seq must not be negative, got {since_seq}"
                )
            if since_seq > _SQLITE_INT_MAX:
                return []
        if not isinstance(tail, bool):
            raise TypeError("history tail must be a bool")
        query = "SELECT seq, timestamp, actor, note, status, hash FROM versions"
        params_list: list[Any] = []
        if since_seq is not None:
            query += " WHERE seq > ?"
            params_list.append(since_seq)
        # Tail without a limit is just the whole log; ordering by
        # seq DESC only to fetch the newest page, reversed below.
        query += " ORDER BY seq DESC" if tail and limit is not None else " ORDER BY seq ASC"
        if limit is not None:
            query += " LIMIT ?"
            params_list.append(limit)
        params: tuple[Any, ...] = tuple(params_list)
        with closing(self._connect()) as cx:
            rows = [dict(r) for r in cx.execute(query, params).fetchall()]
        for row in rows:
            _require_stored_text(row["timestamp"], "timestamp")
            _require_stored_text(row["actor"], "actor", nullable=True)
            _require_stored_text(row["note"], "note")
            _require_stored_text(row["status"], "status")
            _require_stored_text(row["hash"], "hash")
        if tail and limit is not None:
            rows.reverse()
        return rows

    def blame(self, path: str, *, version: int | None = None) -> dict[str, Any] | None:
        """Who last changed the value at ``path`` (dot-separated;
        numeric parts index into lists, e.g. ``"items.0.secret"``).

        Walks committed versions back from ``version`` (default: latest),
        comparing the value at ``path`` between consecutive versions, and
        returns the row that changed it: ``seq``, ``timestamp``,
        ``actor``, ``note``, ``change`` (``added``/``modified``/
        ``removed``), ``old`` and ``new`` values. Returns None when the
        path was never set. Rejected proposals never changed committed
        state, so they are ignored; like :meth:`state`, ``version`` must
        be a committed seq (``KeyError`` otherwise).
        """
        path = _require_str(path, "path")
        if version is not None:
            version = _require_int(version, "version")
            if version < _SQLITE_INT_MIN or version > _SQLITE_INT_MAX:
                raise KeyError(f"no committed version {version}")
        with closing(self._connect()) as cx:
            if version is None:
                latest = self._latest_committed(cx)
                if latest is None:
                    return None
                version = int(latest["seq"])
            else:
                hit = cx.execute(
                    "SELECT status FROM versions WHERE seq = ?", (version,)
                ).fetchone()
                if hit is None or hit["status"] != "COMMITTED":
                    raise KeyError(f"no committed version {version}")
            rows = cx.execute(
                "SELECT seq, timestamp, actor, note, state FROM versions"
                " WHERE status = 'COMMITTED' AND seq <= ?"
                " ORDER BY seq DESC",
                (version,),
            )
            # Walk newest to oldest, streaming (Prompt 3 F5): the first
            # version whose value differs from its predecessor is the
            # one that last changed the path. Rows are parsed lazily
            # and the walk stops at the change, so older snapshots are
            # never loaded. A predecessor before the oldest version
            # counts as absent, so a removal by the latest version is
            # reported, not hidden.
            newer: sqlite3.Row | None = None
            newer_val: Any = None
            for r in rows:
                val = _get_path(_loads_state(r["state"]), path)
                if newer is not None and not _json_equal(newer_val, val):
                    return self._blame_hit(path, newer, val, newer_val)
                newer, newer_val = r, val
            if newer is not None and newer_val is not _MISSING:
                return self._blame_hit(path, newer, _MISSING, newer_val)
            return None

    @staticmethod
    def _blame_hit(
        path: str, row: sqlite3.Row, older_val: Any, newer_val: Any
    ) -> dict[str, Any]:
        # Same stored-text rule as history/proposal: a BLOB actor
        # or note used to be returned as bytes, crashing JSON
        # serialization in the CLI instead of naming the damage.
        _require_stored_text(row["timestamp"], "timestamp")
        _require_stored_text(row["actor"], "actor", nullable=True)
        _require_stored_text(row["note"], "note")
        return {
            "path": path,
            "seq": int(row["seq"]),
            "timestamp": row["timestamp"],
            "actor": row["actor"],
            "note": row["note"],
            "change": (
                "added"
                if older_val is _MISSING
                else "removed"
                if newer_val is _MISSING
                else "modified"
            ),
            "old": None if older_val is _MISSING else older_val,
            "new": None if newer_val is _MISSING else newer_val,
        }

    @staticmethod
    def _row_match_kind(row: Any, prev_hash: str, seen_v2_only: bool) -> str | None:
        """Which hash scheme row content matches: "v2", "legacy", None.

        The stored hash column alone proves nothing: an attacker who
        edits state in place leaves the column untouched, so every
        consumer of a row hash (tip verify, checkpoint pin, rotation
        cert) must recompute it from content. Legacy v1 hashes match
        only in the prefix before the first v2-only row, exactly as
        verify_report has always ruled.
        """
        if type(row["seq"]) is not int or row["prev_hash"] != prev_hash:
            return None
        fields_ok = (
            isinstance(row["timestamp"], str)
            and (row["actor"] is None or isinstance(row["actor"], str))
            and isinstance(row["note"], str)
            and isinstance(row["status"], str)
            and isinstance(row["state"], str)
            and isinstance(row["hash"], str)
        )
        if not fields_ok:
            return None
        kwargs = {
            "prev_hash": prev_hash,
            "seq": row["seq"],
            "timestamp": row["timestamp"],
            "actor": row["actor"],
            "note": row["note"],
            "status": row["status"],
            "state_text": row["state"],
        }
        try:
            if row["hash"] == _row_hash(**kwargs):
                return "v2"
            if not seen_v2_only and row["hash"] == _row_hash_legacy(**kwargs):
                return "legacy"
        except (UnicodeEncodeError, ValueError):
            return None
        return None

    def _chain_segment_ok(
        self, cx: sqlite3.Connection, upto_seq: int, expected_hash: str
    ) -> bool:
        """True iff rows up to upto_seq form an intact chain segment
        from genesis whose final recomputed hash is expected_hash."""
        prev_hash = _genesis_prev_hash(self._name)
        seen_v2_only = False
        last_seq: int | None = None
        rows = cx.execute(
            "SELECT seq, timestamp, actor, note, status, state, prev_hash, hash"
            " FROM versions WHERE seq <= ? ORDER BY seq ASC",
            (upto_seq,),
        )
        for row in rows:
            kind = self._row_match_kind(row, prev_hash, seen_v2_only)
            if kind is None:
                return False
            if kind == "v2":
                seen_v2_only = True
            prev_hash = row["hash"]
            last_seq = row["seq"]
        return last_seq == upto_seq and prev_hash == expected_hash

    def verify(self) -> bool:
        """Walk the hash chain; True iff every row is intact and linked.

        Rows are streamed from the cursor, never materialized as a
        list (Prompt 3 F5): the pre-F5 implementation fetched every
        row into memory, which measured about 659 MB RSS on a
        1.06M-row chain. Use :meth:`verify_report` when the answer
        needs the first broken row, not just the verdict.
        """
        return bool(self.verify_report()["ok"])

    def verify_report(self) -> dict[str, Any]:
        """Diagnostic form of :meth:`verify`.

        Returns ``{"ok": True}`` for an intact chain. For a broken
        chain returns ``{"ok": False, "seq": N, "reason": ...}``
        naming the first row that fails: ``"prev_hash mismatch"``
        when the row's recorded link does not match the chain (the
        row was repointed, or an earlier row was deleted), and
        ``"hash mismatch"`` when the row's content no longer hashes
        to its recorded hash (the row was edited in place). The walk
        streams rows exactly like :meth:`verify` and stops at the
        first failure.
        """
        prev_hash = _genesis_prev_hash(self._name)
        seen_v2_only = False
        with closing(self._connect()) as cx:
            rows = cx.execute(
                "SELECT seq, timestamp, actor, note, status, state, prev_hash, hash"
                " FROM versions ORDER BY seq ASC"
            )
            for r in rows:
                if r["prev_hash"] != prev_hash:
                    return {
                        "ok": False,
                        "seq": int(r["seq"]),
                        "reason": "prev_hash mismatch",
                    }
                # Recompute from content (see _row_match_kind): a
                # tampered row can hold BLOBs or other non-text in
                # text columns; report a mismatch instead of crashing
                # the hash computation on raw bytes.
                kind = self._row_match_kind(r, prev_hash, seen_v2_only)
                if kind == "v2":
                    seen_v2_only = True
                if kind is None:
                    return {
                        "ok": False,
                        "seq": int(r["seq"]),
                        "reason": "hash mismatch",
                    }
                prev_hash = r["hash"]
        return {"ok": True}

    @staticmethod
    def _tip_mac(key: bytes, name: str, seq: int, tip_hash: str) -> str:
        return hmac.new(
            key, f"{name}:{seq}:{tip_hash}".encode(), hashlib.sha256
        ).hexdigest()

    @staticmethod
    def _key_fingerprint(key: bytes) -> str:
        """Short public identifier for a signing key (not secret).

        For Ed25519 this fingerprints the public key; for HMAC the secret
        (only its holder can compute it). Used as the ``kid`` in signed
        tips so verifiers holding several keys can tell which one signed.
        """
        return hashlib.sha256(bytes(key)).hexdigest()[:16]

    def sign_tip(self, key: bytes | str, kid: str | None = None) -> dict[str, Any]:
        """Sign the chain tip with an HMAC key held outside the database.

        Returns ``{"name", "seq", "hash", "sig", "kid"}``. Store it
        out-of-band (a file, a log, another system): anyone holding it can
        later prove the chain was rolled back or rewritten, which
        ``verify()`` alone cannot detect on an unkeyed chain. The key is
        never written to the database; anyone with the key can sign, so
        protect it like a password. For public verifiability (anyone
        verifies, only the signer signs), use :meth:`sign_tip_ed25519` /
        :meth:`verify_tip_ed25519` instead.

        The key must be at least 16 bytes. ``kid`` labels the key; it
        defaults to the key fingerprint. It is
        a routing hint, not a security boundary: the signature covers
        ``(name, seq, hash)`` only, so old tips without ``kid`` still
        verify. See :meth:`rotate_ed25519` for the rotation protocol.
        """
        raw = _coerce_key_bytes(key)
        if len(raw) < 16:
            # A short HMAC key is brute-forceable offline from a
            # single signed tip (a 1-byte key has 256 candidates),
            # so the tip would prove nothing. Same floor as the
            # field-encryption master key.
            raise ValueError("signing key must be at least 16 bytes")
        kid = _validate_kid(kid, "kid")
        with closing(self._connect()) as cx:
            row = cx.execute(
                "SELECT seq, hash FROM versions ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise ValueError("cannot sign the tip of an empty world")
            seq, tip_hash = int(row["seq"]), _require_tip_hash(row["hash"])
            if not self._chain_segment_ok(cx, seq, tip_hash):
                raise ValueError(
                    "refusing to sign: chain content does not verify "
                    f"up to seq {seq} (stored hash does not match row content)"
                )
        return {
            "name": self._name,
            "seq": seq,
            "hash": tip_hash,
            "sig": self._tip_mac(raw, self._name, seq, tip_hash),
            "kid": kid if kid is not None else self._key_fingerprint(raw),
        }

    def verify_tip(
        self,
        key: bytes | str,
        signed_tip: dict[str, Any],
        expected_kid: str | None = None,
    ) -> bool:
        """Check a tip signature from :meth:`sign_tip` against this world.

        Returns False when the signature is forged (wrong key or tampered
        fields), when the tip's ``kid`` does not match the expected key
        identity (the key fingerprint by default, or ``expected_kid`` when
        the signer used a custom label), or when the chain no longer
        contains that ``(seq, hash)`` pair, i.e. the history was rolled
        back or rewritten after signing.
        """
        if not isinstance(signed_tip, dict):
            return False
        if isinstance(key, memoryview):
            try:
                key.tobytes()
            except ValueError:
                return False
        raw = _coerce_key_bytes(key)
        _require_optional_str(expected_kid, "expected_kid")
        if len(raw) < 16:
            # A short HMAC key is forgeable by brute force;
            # sign_tip refuses to create one, and verification
            # must refuse to accept one. Tips signed with a short
            # key before this floor no longer verify and must be
            # re-signed with a real key.
            return False
        parsed = _parse_tip_fields(signed_tip, sig_hex_len=64, allow_alg=False)
        if parsed is None:
            return False
        name, seq, tip_hash, sig, tip_kid = parsed
        if name != self._name:
            return False
        if expected_kid is not None and tip_kid is None:
            # An explicit expected identity cannot be satisfied by a
            # kidless tip. Kidless tips still verify when no
            # expected_kid is given (pinned compatibility).
            return False
        want_kid = (
            expected_kid if expected_kid is not None else self._key_fingerprint(raw)
        )
        if tip_kid is not None and tip_kid != want_kid:
            return False
        if not hmac.compare_digest(self._tip_mac(raw, name, seq, tip_hash), sig):
            return False
        with closing(self._connect()) as cx:
            # Content, not the stored hash column: a state edited in
            # place under its original hash must not verify.
            return self._chain_segment_ok(cx, seq, tip_hash)

    @staticmethod
    def _tip_message(name: str, seq: int, tip_hash: str) -> bytes:
        return f"{name}:{seq}:{tip_hash}".encode()

    def sign_tip_ed25519(
        self, private_key: bytes, kid: str | None = None
    ) -> dict[str, Any]:
        """Sign the chain tip with an Ed25519 private key.

        Same ``(name, seq, hash)`` message as :meth:`sign_tip`, but the
        signature is publicly verifiable: anyone holding the *public* key
        can check it, while only the private-key holder can sign. Returns
        ``{"name", "seq", "hash", "sig", "alg": "ed25519", "kid"}`` with
        the signature hex-encoded. The private key is never written to the
        database; distribute the public key out-of-band (it is public,
        so a README or DNS record will do). Key generation:
        ``world.ed25519.create_keypair()``. ``kid`` defaults to the
        public-key fingerprint; see :meth:`rotate_ed25519` for rotation.
        """
        private_key = _require_bytes_like(private_key, "private_key")
        kid = _validate_kid(kid, "kid")
        if len(private_key) != 32:
            raise ValueError("Ed25519 private key must be 32 bytes")
        with closing(self._connect()) as cx:
            row = cx.execute(
                "SELECT seq, hash FROM versions ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise ValueError("cannot sign the tip of an empty world")
            seq, tip_hash = int(row["seq"]), _require_tip_hash(row["hash"])
            if not self._chain_segment_ok(cx, seq, tip_hash):
                raise ValueError(
                    "refusing to sign: chain content does not verify "
                    f"up to seq {seq} (stored hash does not match row content)"
                )
        public_key = _ed25519.publickey(private_key)
        sig = _ed25519.signature(
            self._tip_message(self._name, seq, tip_hash),
            private_key,
            public_key,
        )
        return {
            "name": self._name,
            "seq": seq,
            "hash": tip_hash,
            "sig": sig.hex(),
            "alg": "ed25519",
            "kid": kid if kid is not None else self._key_fingerprint(public_key),
        }

    def verify_tip_ed25519(
        self,
        public_key: bytes,
        signed_tip: dict[str, Any],
        expected_kid: str | None = None,
    ) -> bool:
        """Verify an Ed25519 tip signature against this world.

        The public key must come from out-of-band distribution, never from
        the signed tip itself (otherwise an attacker rewrites the chain
        *and* re-signs with their own key). Returns False for forged
        signatures, tampered fields, a ``kid`` that does not match the
        expected key identity (the public-key fingerprint by default, or
        ``expected_kid`` for a custom label), algorithm confusion (an HMAC
        tip passed here is rejected), name mismatch, or a chain that no
        longer contains the signed ``(seq, hash)`` pair.
        """
        if not isinstance(signed_tip, dict):
            return False
        if isinstance(public_key, memoryview):
            try:
                public_key.tobytes()
            except ValueError:
                return False
        pub = _require_bytes_like(public_key, "public_key")
        _require_optional_str(expected_kid, "expected_kid")
        if len(pub) != 32:
            return False
        signed_tip = dict(signed_tip)
        if signed_tip.get("alg") != "ed25519":
            return False
        parsed = _parse_tip_fields(signed_tip, sig_hex_len=128, allow_alg=True)
        if parsed is None:
            return False
        name, seq, tip_hash, sig_hex, tip_kid = parsed
        try:
            sig = bytes.fromhex(sig_hex)
        except ValueError:
            return False
        if name != self._name:
            return False
        if expected_kid is not None and tip_kid is None:
            return False
        want_kid = (
            expected_kid if expected_kid is not None else self._key_fingerprint(pub)
        )
        if tip_kid is not None and tip_kid != want_kid:
            return False
        if len(sig) != 64:
            return False
        if not _ed25519.checkvalid(sig, self._tip_message(name, seq, tip_hash), pub):
            return False
        with closing(self._connect()) as cx:
            # Content, not the stored hash column: a state edited in
            # place under its original hash must not verify.
            return self._chain_segment_ok(cx, seq, tip_hash)

    @staticmethod
    def _rotation_message(
        name: str,
        seq: int,
        tip_hash: str,
        old_kid: str,
        new_kid: str,
        new_pub_hex: str,
    ) -> bytes:
        """Length-prefixed rotation statement (v2).

        The v1 colon-joined form made kid boundaries ambiguous:
        old_kid "a:b" with new_kid "c" and old_kid "a" with
        new_kid "b:c" signed the identical message, so a cert
        could be relabeled across the boundary.
        """
        out = bytearray(b"world-rotate-v2")
        for field in (name, str(seq), tip_hash, old_kid, new_kid, new_pub_hex):
            raw = str.encode(field, "utf-8")
            out += len(raw).to_bytes(8, "big") + raw
        return bytes(out)

    @staticmethod
    def _rotation_message_legacy(
        name: str,
        seq: int,
        tip_hash: str,
        old_kid: str,
        new_kid: str,
        new_pub_hex: str,
    ) -> bytes:
        return (
            f"rotate:{name}:{seq}:{tip_hash}:{old_kid}:{new_kid}:{new_pub_hex}"
        ).encode()

    def rotate_ed25519(
        self,
        old_private_key: bytes,
        new_private_key: bytes,
        *,
        old_kid: str | None = None,
        new_kid: str | None = None,
    ) -> dict[str, Any]:
        """Rotate the Ed25519 tip-signing key with a verifiable certificate.

        The *old* private key signs a rotation statement binding the new
        public key to the current chain tip, so anyone who trusted the old
        public key can verify the succession without trusting the
        operator's word. Returns ``{"name", "seq", "hash", "old_kid",
        "new_kid", "new_pub", "sig", "alg": "ed25519-rotation"}``.

        After rotation: keep signing new tips with the new key; old tips
        still verify under the old public key (:meth:`verify_tip_ed25519`
        is per-key). Publish the certificate alongside the new public key.
        Rotation bounds *future* forgeries; it cannot un-compromise
        signatures made before the old key leaked.
        """
        old_sk = _require_bytes_like(old_private_key, "old private_key")
        new_sk = _require_bytes_like(new_private_key, "new private_key")
        old_kid = _validate_kid(old_kid, "old_kid")
        new_kid = _validate_kid(new_kid, "new_kid")
        if len(old_sk) != 32 or len(new_sk) != 32:
            raise ValueError("Ed25519 private keys must be 32 bytes")
        old_pub = _ed25519.publickey(old_sk)
        new_pub = _ed25519.publickey(new_sk)
        old_fp = old_kid if old_kid is not None else self._key_fingerprint(old_pub)
        new_fp = new_kid if new_kid is not None else self._key_fingerprint(new_pub)
        with closing(self._connect()) as cx:
            row = cx.execute(
                "SELECT seq, hash FROM versions ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise ValueError("cannot rotate on an empty world")
            seq, tip_hash = int(row["seq"]), _require_tip_hash(row["hash"])
            if not self._chain_segment_ok(cx, seq, tip_hash):
                raise ValueError(
                    "refusing to sign: chain content does not verify "
                    f"up to seq {seq} (stored hash does not match row content)"
                )
        msg = self._rotation_message(
            self._name, seq, tip_hash, old_fp, new_fp, new_pub.hex()
        )
        sig = _ed25519.signature(msg, old_sk, old_pub)
        return {
            "name": self._name,
            "seq": seq,
            "hash": tip_hash,
            "old_kid": old_fp,
            "new_kid": new_fp,
            "new_pub": new_pub.hex(),
            "sig": sig.hex(),
            "alg": "ed25519-rotation",
        }

    def verify_rotation_ed25519(
        self, old_public_key: bytes, cert: dict[str, Any]
    ) -> bool:
        """Verify a rotation certificate from :meth:`rotate_ed25519`.

        Checks the old key's signature over the rotation statement
        (which covers the kid labels as issued, custom or fingerprint)
        and that the
        certified ``(seq, hash)`` is still the chain's history (a rotation
        certified before a rollback does not validate a rewritten chain).
        """
        if not isinstance(cert, dict):
            return False
        old_public_key = _require_bytes_like(old_public_key, "public_key")
        if len(old_public_key) != 32:
            return False
        cert = dict(cert)
        if cert.get("alg") != "ed25519-rotation":
            return False
        if set(cert) - {
            "name",
            "seq",
            "hash",
            "old_kid",
            "new_kid",
            "new_pub",
            "sig",
            "alg",
        }:
            # Unknown keys are unauthenticated claims riding on an
            # authenticated certificate; reject, as verify_inclusion
            # and the tip parsers do.
            return False
        if (
            not all(
                isinstance(cert.get(k), str)
                for k in ("name", "hash", "old_kid", "new_kid", "new_pub", "sig")
            )
            or type(cert.get("seq")) is not int
        ):
            return False
        name = cert["name"]
        seq = cert["seq"]
        tip_hash = cert["hash"]
        old_kid = cert["old_kid"]
        new_kid = cert["new_kid"]
        try:
            new_pub = bytes.fromhex(cert["new_pub"])
            sig = bytes.fromhex(cert["sig"])
        except ValueError:
            return False
        if name != self._name:
            return False
        if not old_kid or not new_kid:
            return False
        if any(
            _has_surrogate(v)
            for v in (name, tip_hash, old_kid, new_kid, cert["new_pub"], cert["sig"])
        ):
            return False
        if not _is_canonical_hex_hash(tip_hash):
            return False
        # Canonical lowercase hex only: certs are issued lowercase,
        # and bytes.fromhex accepting uppercase gave one cert many
        # byte representations.
        if not _is_canonical_hex_hash(cert["new_pub"]):
            return False
        if re.fullmatch(r"[0-9a-f]{128}", cert["sig"]) is None:
            return False
        if len(new_pub) != 32 or len(sig) != 64:
            return False
        if seq < 1 or seq > _SQLITE_INT_MAX:
            return False
        if not _ed25519.is_valid_public_key(new_pub):
            # A small-order successor key is forgeable by anyone,
            # even when the old key signed the rotation to it.
            return False
        # Kids are labels the rotation signature covers, not
        # fingerprints the verifier re-derives: rotate_ed25519
        # accepts custom old_kid/new_kid labels, and verification
        # used to demand fingerprints, so such a certificate failed
        # its own verification. The signature over (old_kid,
        # new_kid, new_pub) is what binds them; tampering with a
        # label breaks it. Key substitution is still impossible
        # without the old private key.
        old_pub = old_public_key
        msg = self._rotation_message(
            name, seq, tip_hash, old_kid, new_kid, new_pub.hex()
        )
        if not _ed25519.checkvalid(sig, msg, old_pub):
            # Certs issued before the length-prefixed message use
            # the colon-joined form. Accept it only when neither
            # kid contains a colon, so the boundary is unambiguous;
            # a legacy cert with colon kids cannot be told apart
            # from its relabeling and must be reissued.
            if ":" in old_kid or ":" in new_kid:
                return False
            legacy = self._rotation_message_legacy(
                name, seq, tip_hash, old_kid, new_kid, new_pub.hex()
            )
            if not _ed25519.checkvalid(sig, legacy, old_pub):
                return False
        with closing(self._connect()) as cx:
            # Content, not the stored hash column: a state edited in
            # place under its original hash must not verify.
            return self._chain_segment_ok(cx, seq, tip_hash)

    # ------------------------------------------------------------------
    # Per-field encryption and cryptographic redaction.
    # ------------------------------------------------------------------

    def _enc_aad(self, field: str, key_id: str) -> bytes:
        # v2 AAD, decrypt-only fallback: bound to the persistent
        # world_id, not the name (two worlds can share a name, and
        # a name-bound envelope transplanted between them used to
        # decrypt), but the field is the dotted string, so nested
        # a.b and a literal "a.b" key, and a list index and a
        # numeric dict key, share one AAD and an envelope could be
        # transplanted between those locations. Envelopes written
        # before the structural binding still decrypt through this
        # fallback, transplant weakness included; new envelopes
        # use _enc_aad_structural and cannot pass this fallback
        # because they were never authenticated under it.
        return (
            b"world-field-aad-v2:"
            + json.dumps(
                [self._world_id, field, key_id], separators=(",", ":")
            ).encode()
        )

    def _enc_aad_structural(
        self, structural_path: tuple[str | int, ...], key_id: str
    ) -> bytes:
        # v3 AAD: the structural path, each element tagged as a
        # dict key ("k") or a list index ("i"), so locations that
        # spell the same dotted string authenticate differently.
        tagged = [
            ["i", part] if isinstance(part, int) else ["k", part]
            for part in structural_path
        ]
        return (
            b"world-field-aad-v3:"
            + json.dumps(
                [self._world_id, tagged, key_id], separators=(",", ":")
            ).encode()
        )

    @staticmethod
    def _structural_path(doc: Any, field: str) -> tuple[str | int, ...]:
        """Structural path of a resolved dot field in ``doc``.

        The caller has already resolved the field, so every part
        exists; a part traversing a list is an int index, a part
        traversing a dict is the string key, even when the key is
        numeric.
        """
        parts: list[str | int] = []
        cur = doc
        for part in field.split("."):
            if isinstance(cur, list):
                idx = int(part)
                parts.append(idx)
                cur = cur[idx]
            else:
                parts.append(part)
                cur = cur[part]
        return tuple(parts)

    @staticmethod
    def _enc_aad_legacy(name: str, field: str, key_id: str) -> bytes:
        # Pre-world_id AAD. Decrypt-only fallback so envelopes
        # written before the binding change still read in their
        # original world; new envelopes never use it. A legacy
        # envelope transplanted to a same-named world still
        # authenticates there: that weakness is exactly what the
        # new binding removes going forward.
        return f"{name}:{field}:{key_id}".encode()

    def encrypt_fields(
        self,
        master_key: bytes,
        state: dict[str, Any],
        fields: Iterable[str],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Encrypt fields of a state; returns ``(new_state, key_records)``.

        Each named field (dot-separated path, e.g. ``"payment.card"``;
        numeric parts index into lists, e.g. ``"items.0.secret"``)
        is replaced by an authenticated-encryption envelope; the row
        hash is computed over the ciphertext, so :meth:`verify` works
        without the key and encryption composes with tamper-evidence.
        Absent fields are skipped.

        Every field gets a fresh random 32-byte data key, wrapped with
        ``master_key``; the wrapped keys come back as ``key_records``
        for :meth:`store_field_keys`. Persist them (see
        :meth:`update_encrypted`), or the envelopes can never be
        decrypted. ``master_key`` must be at least 16 bytes; it is never
        written to the database.
        """
        master = _require_master_key(master_key)
        if not isinstance(state, dict):
            raise TypeError(f"state must be a dict, got {type(state).__name__}")
        # Dot paths cannot resolve against non-string keys; without
        # this check an int-keyed secret is skipped as absent and
        # returned as plaintext (Day 30).
        _require_string_keys(state)
        if isinstance(fields, (str, bytes)):
            raise TypeError("fields must not be a string or bytes")
        # Unbound copy for list/tuple subclasses: a lying
        # __iter__ returned the plaintext secret unencrypted.
        if isinstance(fields, list):
            field_list = list(list.__iter__(fields))
        elif isinstance(fields, tuple):
            field_list = list(tuple.__iter__(fields))
        else:
            field_list = list(fields)
        field_list = [_require_str(field, "field") for field in field_list]
        for field in field_list:
            _reject_surrogates(field, "field")
            if not field:
                # An empty field produced key records that
                # store_field_keys refuses (field must not be
                # empty), so the envelope could never be escrowed
                # or decrypted. Refuse before encrypting.
                raise ValueError("field must not be empty")
        # Overlapping fields (ancestor/descendant, or duplicates)
        # cannot round-trip: encrypting "a" after "a.b" wraps the
        # inner envelope, and decryption stops at the outer one,
        # leaving ciphertext where plaintext belongs. Reject cleanly.
        # Sorted adjacency suffices: in lexicographic order of
        # split paths, any ancestor/descendant or duplicate pair
        # has an overlapping adjacent pair between them. The
        # pairwise check was quadratic (8000 fields, 9.5 s).
        split_fields = sorted(field.split(".") for field in field_list)
        for parts, other in itertools.pairwise(split_fields):
            n = min(len(parts), len(other))
            if parts[:n] == other[:n]:
                raise ValueError(
                    "overlapping field paths cannot be encrypted "
                    f"together: {'.'.join(parts)!r} and "
                    f"{'.'.join(other)!r}"
                )
        new_state = _deepcopy_unshared(state)
        records: list[dict[str, Any]] = []
        for field in field_list:
            value = _resolve_encrypt_field(new_state, field)
            # Only a full valid envelope is skipped; a marker-only
            # dict is plaintext and gets encrypted like anything else.
            # A crypto-complete envelope with a malformed shape
            # (extra keys, missing key_id) raises instead of being
            # skipped and later misreported.
            shape_error = _envelope_shape_error(value)
            if shape_error is not None:
                raise ValueError(f"field {field!r}: {shape_error}")
            if value is _MISSING or _fieldcrypto.is_full_envelope(value):
                continue
            data_key = secrets.token_bytes(32)
            key_id = secrets.token_hex(8)
            aad = self._enc_aad_structural(
                self._structural_path(new_state, field), key_id
            )
            env = _fieldcrypto.encrypt(data_key, _fieldcrypto.encode_value(value), aad)
            env["key_id"] = key_id
            env["key_fp"] = _fieldcrypto.key_fingerprint(data_key)
            wrapped = _fieldcrypto.encrypt(master, data_key, f"wrap:{key_id}".encode())
            # Swap the plaintext for the envelope at the dot path
            # (numeric parts index into lists, same as _get_path).
            _set_path(new_state, field, env)
            records.append(
                {
                    "key_id": key_id,
                    "seq": None,
                    "field": field,
                    "wrapped_key": json.dumps(wrapped),
                    "key_fp": _fieldcrypto.key_fingerprint(data_key),
                    "created_at": _utcnow(),
                }
            )
        return new_state, records

    def store_field_keys(
        self, key_records: Iterable[dict[str, Any]], seq: int | None = None
    ) -> None:
        """Persist wrapped field keys from :meth:`encrypt_fields`.

        ``seq`` tags the rows with the version whose envelopes reference
        them (left NULL for rejected proposals, whose evidence rows stay
        decryptable).

        Escrow is append-only per key_id: re-storing an identical
        record is idempotent, but overwriting an existing key_id with
        different content is refused, since silently replacing a
        wrapped key would orphan or swap the decryption material for
        envelopes already in the chain. Record fields are type-checked
        cleanly instead of leaking sqlite or KeyError failures.
        """
        if seq is not None:
            _require_int(seq, "seq")
            if seq < 1 or seq > _SQLITE_INT_MAX:
                # Range-check even for an empty batch: the record
                # validator only ran per record, so an empty batch
                # silently accepted seq 0 or 10**30.
                raise ValueError(f"seq must be between 1 and {_SQLITE_INT_MAX}")
        if isinstance(key_records, (str, bytes, dict)):
            raise TypeError("key_records must be an iterable of records")
        rows: list[tuple[Any, ...]] = []
        seen: dict[str, tuple[Any, ...]] = {}
        for record in key_records:
            row = _validate_field_key_record(record, seq)
            prior = seen.get(row[0])
            if prior is not None:
                if prior != row:
                    raise ValueError(
                        f"conflicting key records for key_id {row[0]!r} in one batch"
                    )
                continue
            seen[row[0]] = row
            rows.append(row)
        if not rows:
            return
        with closing(self._connect()) as cx:
            cx.execute("BEGIN IMMEDIATE")
            try:
                self._validate_escrow_linkage(cx, rows, explicit_seq=seq)
                for row in rows:
                    existing = cx.execute(
                        "SELECT key_id, seq, field, wrapped_key, key_fp,"
                        " created_at FROM field_keys WHERE key_id = ?",
                        (row[0],),
                    ).fetchone()
                    if existing is not None:
                        if tuple(existing) != row:
                            raise ValueError(
                                f"field key {row[0]!r} already exists "
                                "with different content; refusing to "
                                "overwrite escrowed key material"
                            )
                        continue
                    cx.execute(
                        "INSERT INTO field_keys"
                        " (key_id, seq, field, wrapped_key, key_fp, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        row,
                    )
            except BaseException:
                cx.rollback()
                raise
            else:
                cx.commit()

    @staticmethod
    def _validate_escrow_linkage(
        cx: sqlite3.Connection,
        rows: list[tuple[Any, ...]],
        *,
        explicit_seq: int | None,
    ) -> None:
        """Refuse escrow records claiming a false seq/field linkage.

        A record tagged with a seq asserts that version's state
        holds this key's envelope at the record's field; storing
        seq=999999 or a field the envelope never sat at made
        field_keys() attest a relationship that does not exist,
        and redaction receipts keyed to it would mislead. An
        explicit ``seq`` argument must name a version in this
        world. A record-carried seq naming no version here is a
        foreign provenance tag (escrow copied from another world)
        and is kept verbatim, but when the seq does exist here
        the linkage must be real.
        """
        states: dict[int, dict[str, Any] | None] = {}
        for key_id, rec_seq, field, *_rest in rows:
            if rec_seq is None:
                continue
            if rec_seq not in states:
                hit = cx.execute(
                    "SELECT state FROM versions WHERE seq = ?", (rec_seq,)
                ).fetchone()
                if hit is None:
                    states[rec_seq] = None
                else:
                    try:
                        states[rec_seq] = _loads_state(hit["state"])
                    except ValueError:
                        raise ValueError(
                            f"field key {key_id!r}: cannot verify escrow "
                            f"linkage, state at seq {rec_seq} is corrupt"
                        ) from None
            state = states[rec_seq]
            if state is None:
                if explicit_seq is not None:
                    raise ValueError(
                        f"field key {key_id!r}: seq {rec_seq} does not "
                        "exist in this world; refusing bogus escrow linkage"
                    )
                continue
            envelopes = _envelopes_at_field(state, field)
            if not any(str(env.get("key_id")) == key_id for env in envelopes):
                raise ValueError(
                    f"field key {key_id!r}: no envelope for this key at "
                    f"field {field!r} in seq {rec_seq}; refusing bogus "
                    "escrow linkage"
                )

    def field_keys(self) -> list[dict[str, Any]]:
        """All escrowed wrapped field keys, in creation order.

        Each record carries ``key_id``, ``seq`` (the version whose
        envelope references it; NULL for keys whose proposal was
        rejected), ``field``, ``wrapped_key`` (the data key wrapped
        with the master key), ``key_fp``, and ``created_at``. Wrapped
        keys are useless without the master key, which is never stored
        in the world; export them alongside the ledger (see
        ``world export``) and carry the master key separately.
        """
        with closing(self._connect()) as cx:
            rows = [
                dict(r)
                for r in cx.execute(
                    "SELECT key_id, seq, field, wrapped_key, key_fp,"
                    " created_at FROM field_keys ORDER BY rowid"
                ).fetchall()
            ]
        for row in rows:
            for name in ("key_id", "field", "wrapped_key", "key_fp", "created_at"):
                _require_stored_text(row[name], name)
            if row["seq"] is not None and type(row["seq"]) is not int:
                raise ValueError("stored field key seq is not an integer")
        return rows

    def update_encrypted(
        self,
        master_key: bytes,
        state: dict[str, Any],
        fields: Iterable[str],
        **kw: Any,
    ) -> int:
        """Encrypt ``fields`` then :meth:`update`; returns the new seq.

        Key records are escrowed *before* the update so that even a
        REJECTED proposal's envelopes stay decryptable (the attempt is
        evidence). ``idempotency_key`` is refused: an idempotent replay
        would orphan the fresh key records, so combine the two
        explicitly via :meth:`encrypt_fields` instead.

        Crash window (audit finding C-13): this runs three separate
        transactions: escrow the keys, append the update, then tag the
        keys with the new seq. A crash (or a :class:`ConflictError`)
        between the escrow and the tagging leaves the key rows with
        ``seq = NULL``. That is audit-linkage loss only, not data
        loss: decryption looks keys up by ``key_id``, never by seq,
        so the envelopes stay decryptable, and :meth:`verify` is
        unaffected (the row hash covers ciphertext). A later
        successful update of the same fields escrows fresh keys and
        tags them normally; the untagged rows remain listed by
        :meth:`field_keys` with ``seq`` NULL.
        """
        if kw.get("idempotency_key") is not None:
            raise ValueError(
                "update_encrypted refuses idempotency_key: encrypt the state"
                " with encrypt_fields and manage the replay explicitly"
            )
        # Validate everything pre-validatable before escrowing, so a
        # bad actor type, a NaN elsewhere in the state, an unknown
        # kwarg, or a stale expected_version does not orphan escrow
        # rows for an update that never happens. Invariant rejection
        # still escrows by design (the rejected attempt is evidence).
        unknown = set(kw) - {"actor", "note", "expected_version", "idempotency_key"}
        if unknown:
            raise TypeError(
                f"update_encrypted got unexpected arguments: {sorted(unknown)}"
            )
        kw["actor"], kw["note"], _ = _validate_write_metadata(
            actor=kw.get("actor"),
            note=kw.get("note", ""),
            expected_version=kw.get("expected_version"),
            idempotency_key=None,
        )
        if not isinstance(state, dict):
            raise TypeError(f"state must be a dict, got {type(state).__name__}")
        try:
            _canonical(state)
        except TypeError as e:
            raise ValueError(f"state is not JSON-serializable: {e}") from e
        expected = kw.get("expected_version")
        if expected is not None and expected != self.version:
            raise ConflictError(
                f"expected version {expected}, current is {self.version}"
            )
        new_state, records = self.encrypt_fields(master_key, state, fields)
        # Reserved-key check before escrowing: update() raises
        # ReservedKeyError deterministically for a proposal that
        # introduces or changes a reserved trust-root key, and
        # escrowing first left orphan field_keys rows for a write
        # that never appended. Checked against the post-encryption
        # state, so encrypting a reserved field itself is caught
        # too. update() re-checks inside its transaction, so a
        # gated change racing this pre-check still cannot land.
        _check_reserved_unchanged(self.state(), new_state, frozenset())
        # A pre-encrypted envelope in the state is skipped by
        # encrypt_fields; committing it without an escrowed key
        # would create a field nobody can ever decrypt (the key
        # exists only wherever the envelope was made). Refuse
        # before escrowing or appending unless every envelope in
        # the state is covered by this call's records or by key
        # material already escrowed here. This also refuses
        # carrying a redacted envelope forward through
        # update_encrypted; plain update() remains the carry path.
        envelopes = _envelopes_in_state(new_state)
        if envelopes:
            covered = {str(r["key_id"]) for r in records}
            with closing(self._connect()) as cx:
                covered.update(
                    str(r[0]) for r in cx.execute("SELECT key_id FROM field_keys")
                )
            for path, envelope in envelopes:
                shape_error = _envelope_shape_error(envelope)
                if shape_error is not None or not _fieldcrypto.is_full_envelope(
                    envelope
                ):
                    raise ValueError(f"field {path!r}: malformed envelope")
                if str(envelope["key_id"]) not in covered:
                    raise ValueError(
                        f"field {path!r} holds a pre-encrypted envelope "
                        f"(key {envelope['key_id']}) with no escrowed key "
                        "in this world; refusing to commit an "
                        "undecryptable field"
                    )
        self.store_field_keys(records)

        def coverage_guard(cx: sqlite3.Connection) -> None:
            # The coverage check above is lock-free: a concurrent
            # redact_field landing during invariant judgment (which
            # update() runs outside the write transaction) shredded
            # the escrow after the check, and the carried envelope
            # then committed undecryptable. Recheck every envelope
            # key inside the append transaction, where redaction
            # (also BEGIN IMMEDIATE) cannot interleave.
            for path, envelope in envelopes:
                key_id = str(envelope["key_id"])
                row = cx.execute(
                    "SELECT 1 FROM field_keys WHERE key_id = ?", (key_id,)
                ).fetchone()
                if row is None:
                    raise ValueError(
                        f"field {path!r} holds a pre-encrypted envelope "
                        f"(key {key_id}) whose escrowed key is gone "
                        "(redacted while this update was judged); "
                        "refusing to commit an undecryptable field"
                    )

        seq = self.update(
            new_state,
            _pre_append_guard=coverage_guard if envelopes else None,
            **kw,
        )
        with closing(self._connect()) as cx:
            cx.executemany(
                "UPDATE field_keys SET seq = ? WHERE key_id = ?",
                [(seq, r["key_id"]) for r in records],
            )
            cx.commit()
        return seq

    def _field_data_key(
        self, master_key: bytes, key_id: str
    ) -> tuple[bytes, dict[str, Any]]:
        """Unwrap a field key; raises RedactedError/DecryptionError."""
        with closing(self._connect()) as cx:
            row = cx.execute(
                "SELECT field, wrapped_key, key_fp FROM field_keys WHERE key_id = ?",
                (key_id,),
            ).fetchone()
        if row is None:
            raise RedactedError(
                f"no decryption key for {key_id} (never escrowed, or already redacted)",
                key_id=key_id,
                field="",
            )
        master = _require_bytes_like(master_key, "master_key")
        data_key = _unwrap_wrapped_key(master, row["wrapped_key"], key_id)
        if str(row["key_fp"]) != _fieldcrypto.key_fingerprint(data_key):
            # The escrow record's fingerprint is what redaction
            # receipts are verified against; if it does not match
            # the unwrapped key, the record was tampered with or
            # swapped, and decrypting anyway would bless it.
            raise _fieldcrypto.DecryptionError(
                f"escrowed key {key_id}: key_fp does not match the unwrapped data key"
            )
        return data_key, {"field": str(row["field"])}

    def decrypt_fields(
        self, master_key: bytes, state: dict[str, Any]
    ) -> dict[str, Any]:
        """Restore encrypted fields; raises RedactedError/DecryptionError.

        A wrong master key fails the envelope authentication (no silent
        garbage). A shredded key raises :class:`RedactedError` carrying
        the ``key_id`` and ``field``. The ``field`` in errors uses the
        same dot notation as :meth:`encrypt_fields` (numeric parts for
        list indices, e.g. ``"items.0.secret"``), so it can be passed
        straight to :meth:`redact_field`.
        """
        master = _require_master_key(master_key)
        if not isinstance(state, dict):
            raise TypeError(f"state must be a dict, got {type(state).__name__}")
        _require_string_keys(state)
        if _fieldcrypto.is_envelope(state):
            # A whole-document envelope has no field path and no
            # AAD binding; returning it unchanged presented
            # ciphertext as plaintext.
            raise _fieldcrypto.DecryptionError(
                "root-level envelope is not a decryptable field"
            )
        # Unshared copy: aliased envelopes each decrypt in place
        # without one occurrence's plaintext overwriting the other.
        out = _deepcopy_unshared(state)

        # Explicit stack, not recursion: a storable state can nest past
        # the interpreter recursion limit (Day 28 13:00). Each item is
        # (parent, key, node, path); children are pushed in reverse
        # order, so popping visits depth-first, in dict insertion
        # order and list order, exactly the order the recursive walk
        # used, including which field's error surfaces first. An
        # envelope is decrypted in place and never descended into,
        # as before. The root itself is never treated as an envelope:
        # the recursive walk iterated its items, so the stack starts
        # with the root's children.
        stack: list[tuple[Any, Any, Any, str, tuple[str | int, ...]]] = [
            (out, k, v, str(k), (str(k),)) for k, v in reversed(list(out.items()))
        ]
        while stack:
            parent, key, node, path, structural = stack.pop()
            if _fieldcrypto.is_envelope(node):
                shape_error = _envelope_shape_error(node)
                if shape_error is not None or not _fieldcrypto.is_full_envelope(node):
                    raise _fieldcrypto.DecryptionError(
                        f"field {path!r}: malformed envelope"
                        + (f": {shape_error}" if shape_error else "")
                    )
                key_id = str(node["key_id"])
                try:
                    data_key, _ = self._field_data_key(master, key_id)
                except RedactedError as e:
                    raise RedactedError(str(e), key_id=key_id, field=path) from e
                if str(node["key_fp"]) != _fieldcrypto.key_fingerprint(data_key):
                    # The envelope's fingerprint claims which data
                    # key it belongs to; a mismatch means the
                    # envelope was relabeled or paired with the
                    # wrong escrow record. Reject instead of
                    # decrypting under a key the envelope does not
                    # name.
                    raise _fieldcrypto.DecryptionError(
                        f"field {path!r}: envelope key_fp does not match "
                        "the unwrapped data key"
                    )
                raw = None
                # Newest binding first: structural path (v3), then
                # the dotted-string world_id AAD (v2), then the
                # legacy name-bound AAD. Each fallback only
                # authenticates envelopes actually written under
                # it, so a v3 envelope transplanted to a location
                # with the same dotted spelling fails every form.
                for aad in (
                    self._enc_aad_structural(structural, key_id),
                    self._enc_aad(path, key_id),
                    self._enc_aad_legacy(self._name, path, key_id),
                ):
                    try:
                        raw = _fieldcrypto.decrypt(data_key, node, aad)
                        break
                    except _fieldcrypto.DecryptionError:
                        continue
                if raw is None:
                    raise _fieldcrypto.DecryptionError(
                        f"field {path!r}: envelope authentication failed "
                        "(wrong master key, wrong world, or transplanted "
                        "from another field location)"
                    )
                parent[key] = _fieldcrypto.decode_value(raw)
            elif isinstance(node, dict):
                for k, v in reversed(list(node.items())):
                    stack.append((node, k, v, f"{path}.{k}", structural + (str(k),)))
            elif isinstance(node, list):
                for i in reversed(range(len(node))):
                    stack.append((node, i, node[i], f"{path}.{i}", structural + (i,)))
        return out

    def _envelope_at(self, seq: int, field: str) -> tuple[dict, str]:
        field = _require_str(field, "field")
        # Resolve through proposal(), not state(version=): REJECTED rows
        # are never part of committed time travel, but their envelopes
        # are real ciphertext with escrowed keys, and redaction must
        # shred them too. Otherwise redact_field would report a field
        # shredded everywhere while a rejected attempt still decrypts.
        try:
            state = self.proposal(seq)["state"]
        except KeyError:
            raise ValueError(f"no committed version {seq}") from None
        envelopes = _envelopes_at_field(state, field)
        if not envelopes:
            raise ValueError(f"field {field!r} is not encrypted at version {seq}")
        for value in envelopes:
            shape_error = _envelope_shape_error(value)
            if shape_error is not None or not _fieldcrypto.is_full_envelope(value):
                raise ValueError(f"field {field!r}: malformed envelope")
        return envelopes[0], str(envelopes[0]["key_id"])

    def redact(self, seq: int, field: str, master_key: bytes) -> dict[str, Any]:
        """Crypto-shred one encrypted field: destroy its data key.

        The ciphertext stays in the chain, so :meth:`verify` keeps
        passing: erasure needs no history rewrite. Afterwards even the
        master key cannot decrypt the field. The unwrapping step
        authorizes the redaction: a wrong master key raises
        :class:`DecryptionError` and nothing is deleted.

        Returns a receipt ``{"seq", "field", "key_id", "key_fp",
        "redacted_at"}``. Anyone with the receipt and DB access can
        verify the redaction: the envelope's key fingerprint matches the
        receipt and no key row exists for the ``key_id``. The WAL is
        checkpointed and truncated before returning so the wrapped
        key does not linger in WAL file bytes; if a reader pins the
        WAL the receipt adds ``"wal_checkpoint": "deferred"`` and
        byte residue remains until that reader closes. Redaction
        does not erase copies outside this database, and a field
        stored as plaintext in an earlier version stays plaintext
        there: encrypt before the first write.
        """
        _require_int(seq, "seq")
        field = _require_str(field, "field")
        master = _require_master_key(master_key)
        # A dotted key and a nested path can both carry an envelope
        # for the same field name ({"a.b": env1, "a": {"b": env2}}).
        # Shredding only the first left the second decryptable while
        # redaction_status reported the field redacted.
        state = self.proposal(seq)["state"] if self._proposal_exists(seq) else None
        if state is None:
            raise ValueError(f"no committed version {seq}")
        envelopes = _envelopes_at_field(state, field)
        if not envelopes:
            raise ValueError(f"field {field!r} is not encrypted at version {seq}")
        key_ids: list[str] = []
        for value in envelopes:
            shape_error = _envelope_shape_error(value)
            if shape_error is not None or not _fieldcrypto.is_full_envelope(value):
                raise ValueError(f"field {field!r}: malformed envelope")
            if str(value["key_id"]) not in key_ids:
                key_ids.append(str(value["key_id"]))
        receipts = self._redact_keys(
            [(seq, field, key_id) for key_id in key_ids], master, skip_missing=False
        )
        receipt = receipts[0]
        if len(receipts) > 1:
            receipt = {**receipt, "also_redacted": receipts[1:]}
        return receipt

    def _proposal_exists(self, seq: int) -> bool:
        try:
            self.proposal(seq)
        except (KeyError, TypeError, ValueError):
            return False
        return True

    def _redact_keys(
        self,
        items: list[tuple[int, str, str]],
        master: bytes,
        *,
        skip_missing: bool,
        _cx: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Shred several keys atomically: authorize all, then delete all.

        The per-key loop deleted earlier keys before discovering a
        later key was wrapped under a different master, so a failed
        sweep still destroyed key material. Here every present key
        is unwrapped (the authorization step) inside one write
        transaction before any delete runs.

        After the delete commits, the WAL is checkpointed and
        truncated: the frame that inserted the wrapped key can
        otherwise stay in the WAL file bytes after redaction
        returns, decryptable by anyone holding the master key and
        a raw copy of the file. Connections run with
        secure_delete on, so the deleted pages are zeroed rather
        than left in the freelist. A reader pinning the WAL can
        still defer the checkpoint; then each receipt carries
        ``"wal_checkpoint": "deferred"`` and byte-level residue
        remains in the database or WAL file until that reader
        closes and a checkpoint runs. Copies outside this
        database (backups, exports, snapshots, a wrapped key
        copied earlier) are not erased by redaction.
        """
        if _cx is not None:
            # Caller holds BEGIN IMMEDIATE (redact_field's sweep):
            # authorize and delete inside that transaction, so the
            # scan that chose these keys and the delete are atomic
            # against concurrent writers. The caller commits and
            # checkpoints.
            return self._redact_keys_locked(_cx, items, master, skip_missing)
        receipts: list[dict[str, Any]] = []
        with closing(self._connect()) as cx:
            cx.execute("BEGIN IMMEDIATE")
            try:
                receipts = self._redact_keys_locked(cx, items, master, skip_missing)
            except BaseException:
                cx.rollback()
                raise
            else:
                cx.commit()
                if receipts:
                    self._wal_checkpoint_receipts(cx, receipts)
        return receipts

    def _redact_keys_locked(
        self,
        cx: sqlite3.Connection,
        items: list[tuple[int, str, str]],
        master: bytes,
        skip_missing: bool,
    ) -> list[dict[str, Any]]:
        """Authorize all, then delete all, in the caller's transaction."""
        receipts: list[dict[str, Any]] = []
        if True:
            present: list[tuple[int, str, str, Any]] = []
            for seq, field, key_id in items:
                row = cx.execute(
                    "SELECT wrapped_key, key_fp FROM field_keys WHERE key_id = ?",
                    (key_id,),
                ).fetchone()
                if row is None:
                    if skip_missing:
                        continue
                    raise RedactedError(
                        f"field {field!r} at version {seq} is already redacted",
                        key_id=key_id,
                        field=field,
                    )
                present.append((seq, field, key_id, row))
            verified_fps: dict[str, str] = {}
            for seq, field, key_id, row in present:
                try:
                    data_key = _unwrap_wrapped_key(master, row["wrapped_key"], key_id)
                except _fieldcrypto.DecryptionError as e:
                    raise _fieldcrypto.DecryptionError(
                        f"redaction refused (wrong master key): {e}"
                    ) from e
                # The receipt attests the fingerprint of the key
                # actually unwrapped, never the stored escrow
                # value: a tampered key_fp otherwise produced a
                # receipt that fails envelope verification and
                # attests a fingerprint that was never the key's.
                verified_fps[key_id] = _fieldcrypto.key_fingerprint(data_key)
            for seq, field, key_id, row in present:
                cx.execute("DELETE FROM field_keys WHERE key_id = ?", (key_id,))
                receipts.append(
                    {
                        "seq": seq,
                        "field": field,
                        "key_id": key_id,
                        "key_fp": verified_fps[key_id],
                        "redacted_at": _utcnow(),
                    }
                )
        return receipts

    @staticmethod
    def _wal_checkpoint_receipts(
        cx: sqlite3.Connection, receipts: list[dict[str, Any]]
    ) -> None:
        # Short busy timeout for the checkpoint only: with the
        # connection default a pinned reader makes TRUNCATE wait
        # the full 30 s before reporting busy. Deferred is a valid
        # outcome; hanging redaction on a reader is not.
        cx.execute("PRAGMA busy_timeout = 250")
        try:
            row = cx.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error:
            row = None
        # (busy, wal frames, checkpointed frames). A pinned reader
        # reports busy or a short checkpoint; the delete is durable
        # either way, but residue cleanup is deferred and the
        # receipt must say so.
        if row is None or row[0] != 0 or row[2] < row[1]:
            for receipt in receipts:
                receipt["wal_checkpoint"] = "deferred"

    def redact_field(self, field: str, master_key: bytes) -> list[dict[str, Any]]:
        """Redact ``field`` at every version where it is encrypted.

        ``field`` is a dot-separated path (numeric parts index into
        lists, e.g. ``"items.0.secret"``), the same notation
        :meth:`encrypt_fields` and :meth:`decrypt_fields` use.

        Returns one receipt per shredded key. Already-redacted versions
        are skipped. The sweep covers REJECTED rows as well as
        committed ones: a rejected attempt's envelope is still
        decryptable evidence, so stopping at the latest committed
        version would leave it shreddable in name only.

        A malformed envelope in some row no longer blocks the sweep
        (it used to raise before any key was shredded, leaving every
        well-formed envelope decryptable). Well-formed envelopes are
        shredded as before; each malformed row is reported in the
        result as ``{"seq", "field", "malformed_envelope": True}``
        (no ``key_id``: a malformed envelope's claimed key_id is not
        trusted, and shredding it could destroy another field's
        key). Receipts keep their previous shape, so existing
        callers filtering on ``key_id`` see no change.
        """
        field = _require_str(field, "field")
        master = _require_master_key(master_key)
        # One streaming pass over the states in a single connection
        # (Prompt 8 perf): the previous loop called proposal() per
        # seq, opening a fresh connection per row, so a sweep over N
        # rows cost N connections even when the field was encrypted
        # nowhere (measured 0.55 s over 2000 rows, 2026-12-05). The
        # scan collects the seqs whose state carries an envelope at
        # the path; the per-seq authorized redact() path (master-key
        # unwrap before any delete) runs only for those hits.
        malformed: list[dict[str, Any]] = []
        receipts: list[dict[str, Any]] = []
        with closing(self._connect()) as cx:
            # Scan and delete in one write transaction. The scan
            # used to run lock-free and the delete in a second
            # transaction, so a writer committing a fresh envelope
            # between them escaped the sweep while the receipts
            # claimed the field was shredded everywhere. Holding
            # BEGIN IMMEDIATE across both serializes writers:
            # they land before the sweep (and are swept) or after
            # it commits (new data, written after redaction).
            # Writers block for the sweep's duration; correctness
            # of an erasure claim outranks that latency.
            cx.execute("BEGIN IMMEDIATE")
            try:
                receipts = self._redact_field_locked(cx, field, master, malformed)
            except BaseException:
                cx.rollback()
                raise
            else:
                cx.commit()
                if receipts:
                    self._wal_checkpoint_receipts(cx, receipts)
        return receipts + malformed

    def _redact_field_locked(
        self,
        cx: sqlite3.Connection,
        field: str,
        master: bytes,
        malformed: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Scan every version and shred hits; caller holds the write lock."""
        hits: list[tuple[int, str]] = []
        seen_keys: set[str] = set()
        rows = cx.execute("SELECT seq, state FROM versions ORDER BY seq ASC")
        for r in rows:
            seq = int(r["seq"])
            row_malformed = False
            try:
                state = _loads_state(r["state"])
            except ValueError:
                # A corrupt row anywhere in the chain must not
                # block shredding every well-formed key: that is
                # the privacy operation failing in the unsafe
                # direction. Report the row and keep sweeping.
                malformed.append({"seq": seq, "field": field, "malformed_state": True})
                continue
            for envelope in _envelopes_at_field(state, field):
                shape_error = _envelope_shape_error(envelope)
                if shape_error is not None or not _fieldcrypto.is_full_envelope(
                    envelope
                ):
                    row_malformed = True
                    continue
                key_id = str(envelope["key_id"])
                if key_id not in seen_keys:
                    seen_keys.add(key_id)
                    hits.append((seq, key_id))
            if row_malformed:
                malformed.append(
                    {"seq": seq, "field": field, "malformed_envelope": True}
                )
        if not hits:
            return []
        return self._redact_keys(
            [(seq, field, key_id) for seq, key_id in hits],
            master,
            skip_missing=True,
            _cx=cx,
        )

    def redaction_status(self, seq: int, field: str) -> str:
        """``"active"`` | ``"redacted"`` | ``"malformed"`` | ``"not-encrypted"``.

        Active while any envelope at the field still has escrowed
        key material; a second envelope under a dotted key must not
        hide behind the first envelope's redaction. A malformed
        envelope beside a well-formed one used to report
        ``"not-encrypted"``, hiding the active envelope entirely;
        now active wins, then ``"malformed"`` (the field cannot be
        claimed fully redacted while a malformed envelope sits
        there), then redacted.
        """
        # A malformed seq type is a caller bug, as in proposal():
        # bool/str used to be masked as "not-encrypted", which reads
        # as a redaction answer about a real version. An unknown
        # integer seq still reports not-encrypted.
        _require_int(seq, "seq")
        field = _require_str(field, "field")
        try:
            state = self.proposal(seq)["state"]
        except (KeyError, ValueError):
            return "not-encrypted"
        envelopes = _envelopes_at_field(state, field)
        key_ids = []
        malformed = False
        for value in envelopes:
            if _envelope_shape_error(value) is not None or not (
                _fieldcrypto.is_full_envelope(value)
            ):
                malformed = True
                continue
            key_ids.append(str(value["key_id"]))
        if key_ids:
            with closing(self._connect()) as cx:
                for key_id in key_ids:
                    row = cx.execute(
                        "SELECT 1 FROM field_keys WHERE key_id = ?", (key_id,)
                    ).fetchone()
                    if row:
                        return "active"
        if malformed:
            return "malformed"
        if not key_ids:
            return "not-encrypted"
        return "redacted"

    @staticmethod
    def _merkle_parent(left: bytes, right: bytes) -> bytes:
        # Domain-separated: internal nodes can never be confused with
        # leaves (leaves are raw row hashes, never prefixed).
        return hashlib.sha256(b"\x01" + left + right).digest()

    def merkle_root(self) -> str:
        """Merkle root over all row hashes, hex-encoded.

        The leaves are the raw row hashes in seq order; odd levels
        duplicate the last node (Bitcoin-style). Enables selective
        disclosure: publish the root (or sign it via :meth:`sign_tip`
        over a checkpoint), then prove any single row's inclusion with
        :meth:`inclusion_proof` without revealing the other rows. See
        ``docs/research/zk-audit-spike.md`` for why this, and not
        zero-knowledge proofs, is the recommended audit-privacy
        primitive here.
        """
        # Leaves are stored hash-column values; without a chain
        # check, editing a row's state left the root unchanged and
        # inclusion proofs still verified over tampered content.
        # Refuse to attest a chain that does not verify.
        if not self.verify():
            raise ValueError(
                "chain hash does not verify; refusing a Merkle root over tampered rows"
            )
        with closing(self._connect()) as cx:
            leaves = [
                _leaf_bytes(r["hash"], int(r["seq"]))
                for r in cx.execute("SELECT seq, hash FROM versions ORDER BY seq")
            ]
        if not leaves:
            return hashlib.sha256(b"world:empty-merkle-root").hexdigest()
        level = leaves
        while len(level) > 1:
            if len(level) % 2 == 1:
                level = level + [level[-1]]
            level = [
                self._merkle_parent(level[i], level[i + 1])
                for i in range(0, len(level), 2)
            ]
        return level[0].hex()

    def inclusion_proof(self, seq: int) -> dict[str, Any]:
        """Prove row ``seq`` is in the log: leaf, sibling path, root.

        The proof verifies standalone via :meth:`verify_inclusion`,
        without database access: recompute the root from the leaf and
        siblings and compare. ``KeyError`` for an unknown seq.
        """
        seq = _require_int(seq, "seq")
        if seq < _SQLITE_INT_MIN or seq > _SQLITE_INT_MAX:
            raise KeyError(f"no row with seq {seq}")
        if not self.verify():
            raise ValueError(
                "chain hash does not verify; refusing an inclusion proof over tampered rows"
            )
        with closing(self._connect()) as cx:
            rows = cx.execute("SELECT seq, hash FROM versions ORDER BY seq").fetchall()
        seqs = [int(r["seq"]) for r in rows]
        if seq not in seqs:
            raise KeyError(f"no row with seq {seq}")
        idx = seqs.index(seq)
        leaves = [_leaf_bytes(r["hash"], int(r["seq"])) for r in rows]
        siblings: list[dict[str, Any]] = []
        level = leaves
        while len(level) > 1:
            if len(level) % 2 == 1:
                level = level + [level[-1]]
            if idx % 2 == 0:
                siblings.append({"hash": level[idx + 1].hex(), "left": False})
            else:
                siblings.append({"hash": level[idx - 1].hex(), "left": True})
            level = [
                self._merkle_parent(level[i], level[i + 1])
                for i in range(0, len(level), 2)
            ]
            idx //= 2
        row_hash = str(rows[seqs.index(seq)]["hash"])
        return {
            "seq": seq,
            "hash": row_hash,
            "leaf": leaves[seqs.index(seq)].hex(),
            "siblings": siblings,
            "root": level[0].hex(),
        }

    @staticmethod
    def verify_inclusion(proof: dict[str, Any]) -> bool:
        """Check a proof from :meth:`inclusion_proof` without the database.

        Leaf, root, and sibling hashes must be well-formed 64-char
        hex; an empty leaf/root with no siblings used to verify
        trivially. Empty siblings are valid only for a single-row
        log, where leaf equals root.
        """
        if not isinstance(proof, dict):
            return False
        # Plain copies throughout: dict/list subclasses whose
        # get() or iteration lies verified proofs whose real
        # content was never authenticated.
        proof = dict(proof)
        if set(proof) - {"seq", "hash", "leaf", "siblings", "root"}:
            # Unknown keys are unauthenticated claims riding on an
            # authenticated proof (a world name, a verifier, a
            # verdict). Reject rather than ignore, matching the
            # envelope and signed-event parsers.
            return False
        leaf, root, siblings = (
            proof.get("leaf"),
            proof.get("root"),
            proof.get("siblings"),
        )
        # Canonical lowercase hex only: proofs are produced
        # lowercase, and accepting uppercase spellings gives one
        # proof many byte representations (found by fuzzing).
        if not _is_canonical_hex_hash(leaf) or not _is_canonical_hex_hash(root):
            return False
        if "seq" in proof or "hash" in proof:
            # A proof claiming a seq must authenticate it: the leaf
            # is the digest of (seq, row hash), so a relabeled seq
            # or a swapped row hash fails here. Proofs with neither
            # field are legacy leaf-only proofs and claim no seq.
            seq, row_hash = proof.get("seq"), proof.get("hash")
            if (
                type(seq) is not int
                or not 1 <= seq <= _SQLITE_INT_MAX
                or not _is_canonical_hex_hash(row_hash)
            ):
                return False
            expect_leaf = _leaf_bytes(row_hash, seq).hex()
            if not hmac.compare_digest(expect_leaf, str(leaf).lower()):
                return False
        if not isinstance(siblings, list):
            return False
        siblings = list.copy(siblings)
        cur = bytes.fromhex(leaf)  # type: ignore[arg-type]
        for s in siblings:
            if isinstance(s, dict):
                s = dict(s)
            if not isinstance(s, dict) or set(s) - {"hash", "left"}:
                return False
            if not _is_canonical_hex_hash(s.get("hash")):
                return False
            if not isinstance(s.get("left"), bool):
                return False
            sib = bytes.fromhex(s["hash"])
            if s["left"]:
                cur = World._merkle_parent(sib, cur)
            else:
                cur = World._merkle_parent(cur, sib)
        return hmac.compare_digest(cur.hex(), root.lower())  # type: ignore[union-attr]
