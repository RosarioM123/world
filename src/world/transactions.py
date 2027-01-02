"""Transactional execution records for external agent actions.

WORLD's ledger records state writes. It did not, until this module,
record what an agent did in the outside world: an action that was
proposed, authorized, executed against an external system, and whose
outcome was observed and verified. That gap is where duplicate and
incorrectly reported actions live. If an external call times out, the
agent cannot tell from a plain state write whether the action happened,
and a retry can silently perform it twice.

This module adds a durable transaction lifecycle on top of the existing
``World`` ledger, stored under the reserved ``"transactions"`` document
key, in the same style as the ``"handoff"`` key in
:mod:`world.handoff`. Every transition is a judged, hash-chained
``World.update`` carrying an idempotency key, so replaying a transition
write returns the original version instead of appending a duplicate.

Lifecycle::

    proposed -> authorized -> executing -> observed -> verified
             -> committed

Side exits: ``aborted`` (from proposed or authorized, before any
execution), and ``needs_review`` (verification failed, reconciliation
found the outcome ambiguous, or a human must decide). A transaction in
``executing`` whose executor crashed can be reconciled: the external
system's durable receipt log is consulted by idempotency key. A found
receipt moves the transaction to ``observed`` without re-executing. A
definitive absence moves it back to ``authorized`` so it can be safely
retried. Nothing here re-executes an external action on its own.

Guarantees and limits, stated plainly:

- The duplicate protection holds because the external system honors
  the idempotency key and keeps a durable receipt record. This module
  provides durable intent, deduplication, and reconciliation; it does
  not and cannot provide universal exactly-once execution across
  arbitrary external systems that do not cooperate.
- A receipt is evidence an external system reported an outcome. It is
  not proof the reported outcome is true in the world; verification
  here checks the receipt against the intended payload, which is an
  integrity and consistency check, not a truth oracle.
- Authorization is a recorded policy check inside this module
  (approval separation for transactions that declare
  ``requires_approval``). Passing ``registry=`` (an
  :class:`world.actors.ActorRegistry`) to any transition
  additionally requires the matching RBAC
  permission and writes nothing on denial. Without a registry,
  actor strings remain self-asserted, as documented before; the
  registry is authorization, and signed events
  (:mod:`world.signed_events`) are the authentication layer.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import unicodedata
import uuid
from collections.abc import Callable
from itertools import pairwise
from typing import Any

from .actors import ActorRegistry, Permission
from .core import ConflictError, IdempotencyConflictError, World, _deepcopy_state

TX_KEY = "transactions"

PROPOSED = "proposed"
AUTHORIZED = "authorized"
EXECUTING = "executing"
OBSERVED = "observed"
VERIFIED = "verified"
COMMITTED = "committed"
ABORTED = "aborted"
NEEDS_REVIEW = "needs_review"

_TRANSITIONS: dict[str, frozenset[str]] = {
    PROPOSED: frozenset({AUTHORIZED, ABORTED}),
    AUTHORIZED: frozenset({EXECUTING, ABORTED, NEEDS_REVIEW}),
    EXECUTING: frozenset({OBSERVED, AUTHORIZED, NEEDS_REVIEW}),
    OBSERVED: frozenset({VERIFIED, NEEDS_REVIEW}),
    VERIFIED: frozenset({COMMITTED, NEEDS_REVIEW}),
    COMMITTED: frozenset(),
    ABORTED: frozenset(),
    # NEEDS_REVIEW may re-verify when a receipt is present (the
    # resolution path for a failed verification) and may stay in
    # review when that check fails again. It may also move to
    # observed when a valid receipt for a begun attempt is
    # recorded (record_observation gates that edge on no receipt
    # yet and attempts >= 1, so a failed verification cannot be
    # erased by re-recording). Authorize and abort remain
    # receipt-gated in their own functions.
    NEEDS_REVIEW: frozenset({AUTHORIZED, ABORTED, OBSERVED, VERIFIED, NEEDS_REVIEW}),
}

_MAX_WRITE_ATTEMPTS = 8


def _unknown_outcome(record: dict[str, Any]) -> bool:
    """A begun attempt in needs_review with no receipt.

    The external action may or may not have happened. Flagging an
    executing transaction for review must not launder the
    reconcile requirement: returning it to the retry pool or
    aborting it as never-happened both need proof of absence,
    which only reconcile (or a recorded receipt) provides.
    """
    if record.get("status") != NEEDS_REVIEW or record.get("receipt") is not None:
        return False
    # History decides, not the attempt count: a transaction that
    # reconciled absent, returned to authorized, and then hit the
    # attempt cap lands in needs_review with attempts >= 1 but a
    # known outcome. Unknown means review was entered from
    # executing (flagged mid-flight or by a failed lookup) and
    # no later transition resolved it.
    history = record.get("history")
    if not isinstance(history, list):
        return False
    for entry in reversed(history):
        if not isinstance(entry, dict):
            return False
        if entry.get("from") == NEEDS_REVIEW and entry.get("to") == NEEDS_REVIEW:
            continue
        return entry.get("from") == EXECUTING and entry.get("to") == NEEDS_REVIEW
    return False


class TransactionError(Exception):
    """A transaction transition or record was rejected."""


def _reject_surrogates(value: str, label: str) -> None:
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise ValueError(f"{label} must not contain lone surrogates")


def _safe_exception_reason(exc: BaseException) -> str:
    """Render a callback exception for durable storage, safely.

    The message is attacker-controlled text: it may carry lone
    surrogates (which state storage rejects, so the failure would
    propagate and strand the transaction in observed) or come
    from an exception whose __str__ itself raises. Either way the
    verification outcome is unknown and must land in needs_review
    with a storable reason, never propagate.
    """
    try:
        name = type(exc).__name__
    except Exception:  # noqa: BLE001 - a hostile metaclass proves nothing
        name = "Exception"
    if not isinstance(name, str) or not name:
        name = "Exception"
    try:
        message = str(exc)
    except Exception:  # noqa: BLE001 - evil __str__ must not propagate
        message = ""
    if not isinstance(message, str):
        message = ""
    rendered = f"{name}: {message}" if message else name
    rendered = "".join(
        "\ufffd" if 0xD800 <= ord(char) <= 0xDFFF else char for char in rendered
    )
    if len(rendered) > 1000:
        rendered = rendered[:1000] + "... (truncated)"
    return rendered


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or isinstance(value, bool):
        raise TypeError(f"{label} must be a string, got {type(value).__name__}")
    # Plain text and the actor-id character policy: a zero-width
    # or control character must not mint a second identity that
    # displays as an existing actor, approver, or transaction.
    value = str.__str__(value)
    if len(value) > 200:
        # Core caps actor/idempotency_key at 200; an identity
        # longer than that was accepted here and stranded later.
        raise ValueError(f"{label} is too long (max 200)")
    if not value.strip():
        raise ValueError(f"{label} must not be empty")
    if value != value.strip():
        raise ValueError(f"{label} must not have surrounding whitespace")
    _reject_surrogates(value, label)
    for char in value:
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char in "\u2800\u3164\uffa0\u115f\u1160":
            raise ValueError(f"{label} must not contain control or format characters")
    if value != unicodedata.normalize("NFC", value):
        # Canonically equivalent spellings display identically
        # but compare unequal: a decomposed approver or tx_id
        # would be a second identity beside the composed one.
        raise ValueError(f"{label} must be in NFC normalized form")
    return value


def _derived_key(key: str) -> str:
    """Idempotency key within core's 200 cap, deterministically.

    Derived keys embed tx/saga ids; a long-but-legal id pushed
    the key past 200 and stranded the lifecycle mid-flight.
    Hashing the whole key keeps it deterministic and unique.
    """
    if len(key) <= 200:
        return key
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"derived:{digest}"


def _require_reason(reason: Any) -> str:
    """Audit-record reason: bounded and display-safe.

    Bidi/control characters spoof how the record renders, and an
    unbounded reason bloats every later copy of the record; core
    caps notes at 10,000 for the same reason. Newlines/tabs stay.
    """
    if not isinstance(reason, str):
        raise TypeError("reason must be a string")
    reason = str.__str__(reason)
    _reject_surrogates(reason, "reason")
    if len(reason) > 10_000:
        raise ValueError("reason is too long (max 10000)")
    for char in reason:
        if char in "\n\t":
            continue
        if unicodedata.category(char) in ("Cc", "Cf"):
            raise ValueError(
                "reason must not contain control or format characters"
            )
    return reason


def _is_canonical_identity(value: Any, *, max_len: int = 200) -> bool:
    """Stored-record form of the _require_str identity policy."""
    if type(value) is not str or len(value) > max_len:
        return False
    if not value.strip() or value != value.strip():
        return False
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        return False
    return all(
        unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp")
        and char not in "\u2800\u3164\uffa0\u115f\u1160"
        for char in value
    ) and value == unicodedata.normalize("NFC", value)


def _recheck_permission(
    registry: ActorRegistry | None, actor: str, permission: Permission
) -> None:
    """Re-run a permission gate after a caller callback.

    The check, lookup, and receipt-store callbacks can revoke
    the acting actor mid-call; the gate at entry would still
    let the write land under a revoked identity.
    """
    if registry is not None:
        registry.require(actor, permission)


#: Integers beyond this many bits cannot be rendered by the
#: standard JSON encoder under the interpreter digit limit, so a
#: payload carrying one could be proposed but never canonically
#: compared, stored, or read back. Reject at the boundary.
_MAX_INT_BITS = 4096


def _validate_payload_semantics(payload: dict[str, Any]) -> None:
    """Semantic checks on declared payload policy fields.

    Shared by propose and saga step validation, so a saga cannot
    propose early steps and only discover a later step's invalid
    policy when its turn comes. Stored payloads are re-checked
    with the same rules and never coerced: max_attempts "2",
    True, or 1.5 in a hand-edited record is malformed, not a cap.
    """
    if "requires_approval" in payload and not isinstance(
        payload["requires_approval"], bool
    ):
        raise TypeError("payload requires_approval must be a bool")
    if "max_attempts" in payload:
        cap = payload["max_attempts"]
        if isinstance(cap, bool) or not isinstance(cap, int):
            raise TypeError("payload max_attempts must be an integer")
        if cap < 1:
            raise ValueError("payload max_attempts must be at least 1")


def _stored_max_attempts(record: dict[str, Any]) -> int | None:
    """The declared cap from a stored record, or TransactionError."""
    cap = record["payload"].get("max_attempts")
    if cap is None:
        return None
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise TransactionError(
            f"transaction {record['tx_id']!r} record is malformed: "
            "stored max_attempts is not a positive integer; refusing to coerce"
        )
    return cap


def _strict_json_copy(value: Any, label: str = "payload") -> dict[str, Any]:
    """Strict JSON only, mirroring signed_events payload validation.

    Tuples used to coerce to lists, int keys to strings, and NaN
    to a non-JSON token, so the returned record differed from the
    stored one. Reject instead, iteratively, and return an
    isolated copy.
    """
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be a dict, got {type(value).__name__}")
    seen: set[int] = set()
    stack: list[Any] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                raise ValueError(f"{label} must not contain cycles or shared nodes")
            seen.add(id(node))
        if isinstance(node, dict):
            # dict.items bypasses a subclass items() override, and
            # plain key text decides duplicates: a key subclass
            # with identity equality can hold two entries that
            # canonicalize to one key and silently drop a value.
            plain_keys: set[str] = set()
            for key, item in dict.items(node):
                if not isinstance(key, str):
                    raise TypeError(
                        f"{label} keys must be strings, got {type(key).__name__}"
                    )
                plain_key = str.__str__(key)
                if plain_key in plain_keys:
                    raise ValueError(f"{label} has duplicate key {plain_key!r}")
                plain_keys.add(plain_key)
                _reject_surrogates(plain_key, f"{label} key")
                stack.append(item)
        elif isinstance(node, list):
            stack.extend(
                list.__getitem__(node, index) for index in range(list.__len__(node))
            )
        elif isinstance(node, bool) or node is None:
            pass
        elif isinstance(node, int):
            if int.__int__(node).bit_length() > _MAX_INT_BITS:
                raise ValueError(f"{label} integer is too large to represent")
        elif isinstance(node, str):
            _reject_surrogates(str.__str__(node), f"{label} string")
        elif isinstance(node, float):
            if not math.isfinite(float.__float__(node)):
                raise ValueError(f"{label} numbers must be finite")
        else:
            raise TypeError(
                f"{label} values must be JSON values, got {type(node).__name__}"
            )
    copies: dict[int, Any] = {}
    order: list[Any] = []
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, (dict, list)):
            order.append(node)
            if isinstance(node, dict):
                stack.extend(item for _key, item in dict.items(node))
            else:
                stack.extend(
                    list.__getitem__(node, index) for index in range(list.__len__(node))
                )

    def plain(item: Any) -> Any:
        # Underlying values only: str()/int()/float() honor
        # subclass overrides, so a scalar could be checked as
        # one value and stored as another.
        if isinstance(item, bool) or item is None:
            return item
        if isinstance(item, str):
            return str.__str__(item)
        if isinstance(item, int):
            return int.__int__(item)
        if isinstance(item, float):
            return float.__float__(item)
        return copies[id(item)]

    for node in reversed(order):
        if isinstance(node, dict):
            copies[id(node)] = {
                str.__str__(key): plain(item) for key, item in dict.items(node)
            }
        else:
            copies[id(node)] = [
                plain(list.__getitem__(node, index))
                for index in range(list.__len__(node))
            ]
    return copies[id(value)]


def _canonical_json(value: dict[str, Any]) -> str:
    """Canonical JSON, iteratively so deep receipts do not recurse."""
    parts: list[str] = []
    stack: list[tuple[str, Any]] = [("value", value)]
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


def _receipt_store_methods(receipt_store: Any) -> tuple[Any, Any]:
    get = getattr(receipt_store, "get", None)
    record = getattr(receipt_store, "record", None)
    if not callable(get) or not callable(record):
        raise TypeError("receipt_store must provide get() and record()")
    return get, record


def _check_receipt_store_conflict(receipt: dict[str, Any], receipt_store: Any) -> None:
    """Raise if the store already holds a different receipt.

    Read-only: recording happens only after the transaction
    transition succeeds, so a rejected observation cannot poison
    the store and block the real receipt later.
    """
    if receipt_store is None:
        return
    get, _record = _receipt_store_methods(receipt_store)
    try:
        existing = get(receipt["idempotency_key"])
        existing_canonical = (
            None
            if existing is None
            else _canonical_json(_strict_json_copy(existing, "receipt"))
        )
    except (TypeError, ValueError) as exc:
        raise TransactionError(
            "receipt store holds a malformed receipt for this "
            "idempotency key; original preserved"
        ) from exc
    if existing_canonical is not None and existing_canonical != _canonical_json(
        receipt
    ):
        raise TransactionError(
            "receipt conflicts with the receipt already in the "
            "receipt store for this idempotency key; original preserved"
        )


def _record_receipt_store(receipt: dict[str, Any], receipt_store: Any) -> None:
    if receipt_store is None:
        return
    _get, record = _receipt_store_methods(receipt_store)
    record(_deepcopy_state(receipt))


def _coerce_world(world: World | str) -> World:
    return world if isinstance(world, World) else World(world)


def _records(doc: dict[str, Any]) -> dict[str, Any]:
    raw = doc.get(TX_KEY, {})
    if not isinstance(raw, dict):
        raise TransactionError(f"document key {TX_KEY!r} is not a mapping")
    return raw


def get_transaction(world: World | str, tx_id: str) -> dict[str, Any]:
    """Return a copy of one transaction record. KeyError if unknown."""
    tx_id = _require_str(tx_id, "tx_id")
    w = _coerce_world(world)
    records = _records(w.state())
    try:
        return _deepcopy_state(records[tx_id])
    except KeyError:
        raise KeyError(f"unknown transaction {tx_id!r}") from None


def list_transactions(world: World | str) -> list[dict[str, Any]]:
    """Return copies of all transaction records, ordered by tx_id."""
    w = _coerce_world(world)
    records = _records(w.state())
    return [_deepcopy_state(records[k]) for k in sorted(records)]


#: Statuses a successor agent still needs to know about. Committed and
#: aborted transactions are history: their outcomes are already in the
#: handoff state (or the action never happened), so the continuation
#: packet does not carry them. Observed and verified transactions are
#: NOT history: the external action already happened but the outcome
#: is not yet committed, and hiding one invites a duplicate execution.
NON_TERMINAL_STATUSES = frozenset(
    {PROPOSED, AUTHORIZED, EXECUTING, OBSERVED, VERIFIED, NEEDS_REVIEW}
)


def live_transactions(
    world: World | str, *, version: int | None = None
) -> list[dict[str, Any]]:
    """Non-terminal transaction records at a version, for the packet.

    A successor agent reading only a continuation packet cannot
    reconcile an interrupted action it cannot see. These records
    (tx id, kind, payload, idempotency key, status, receipt when
    observed) are what it needs to reconcile instead of re-executing.
    The records are copies of the stored rows at the pinned version.
    """
    w = _coerce_world(world)
    records = _records(w.state(version=version))
    live = []
    for k in sorted(records):
        record = records[k]
        if (
            isinstance(record, dict)
            and isinstance(record.get("status"), str)
            and record.get("status") in NON_TERMINAL_STATUSES
        ):
            # Fail closed like saga reads: a forged executing
            # record presented to a successor as reconcilable
            # invites acting on invented state.
            _validate_record(record, k)
            live.append(_deepcopy_state(record))
    return live


def _validate_record(record: Any, tx_id: str) -> dict[str, Any]:
    """Shape-check a stored record; malformed means TransactionError.

    Stored records can be hand-edited or corrupted. Coercing
    transitions="7", attempts=True, or history="abc" and persisting
    the result rewrites evidence; crashing with a raw KeyError
    hides which record is bad. Legitimate records always carry
    these fields with these types.
    """
    if not isinstance(record, dict):
        raise TransactionError(
            f"transaction {tx_id!r} record is malformed: not a mapping"
        )
    problems: list[str] = []
    unknown = set(record) - {
        "tx_id", "kind", "payload", "actor", "status", "attempts",
        "transitions", "reconciliations", "idempotency_key",
        "history", "receipt", "approver", "review_reason",
        "abort_reason", "created_at", "updated_at",
        "executing_since",
    }
    if unknown:
        # Smuggled claims (admin_override, approved_by) persisted
        # through transitions as record content.
        problems.append(
            f"unknown fields {sorted(unknown, key=str)}"
        )
    if record.get("tx_id") != tx_id:
        problems.append("tx_id does not match its record key")
    if (
        not isinstance(record.get("status"), str)
        or record.get("status") not in _TRANSITIONS
    ):
        problems.append(f"unknown status {record.get('status')!r}")
    for field_name in ("transitions", "attempts", "reconciliations"):
        value = record.get(field_name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            problems.append(f"{field_name} must be a nonnegative integer")
    if not isinstance(record.get("payload"), dict):
        problems.append("payload must be a mapping")
    if not _is_canonical_identity(tx_id):
        problems.append("tx_id must be a canonical string")
    for field_name in ("kind", "actor"):
        if not _is_canonical_identity(record.get(field_name)):
            problems.append(f"{field_name} must be a canonical string")
    # The record key embeds world_id + tx_id and is presented to
    # the external system; it is not core's capped update key.
    if not _is_canonical_identity(
        record.get("idempotency_key"), max_len=512
    ):
        problems.append("idempotency_key must be a canonical string")
    approver = record.get("approver")
    if approver is not None and not _is_canonical_identity(approver):
        problems.append("approver must be a canonical string")
    history = record.get("history")
    if not isinstance(history, list) or not all(
        isinstance(entry, dict) for entry in history
    ):
        problems.append("history must be a list of mappings")
    receipt = record.get("receipt")
    if receipt is not None and not isinstance(receipt, dict):
        problems.append("receipt must be a mapping or None")
    if problems:
        raise TransactionError(
            f"transaction {tx_id!r} record is malformed: " + "; ".join(problems)
        )
    # Internal consistency, mirroring the saga layer: a record
    # whose claimed status its own history cannot produce is
    # impossible, however well-typed its fields are. A verified
    # or committed record with empty or non-chaining history, a
    # transitions counter that disagrees with the history, an
    # attempts counter that disagrees with the executions the
    # history records (attempts=0 on an executed transaction),
    # or a requires_approval payload that reached authorization
    # with no distinct approver on record could not have been
    # written by this module; trusting the status alone would
    # commit an outcome no lifecycle ever produced.
    try:
        _validate_payload_semantics(record["payload"])
        # Stored payloads get the same strict-JSON check receipts
        # do: a huge int planted in the payload stranded the tx in
        # observed with a raw ValueError at verify canonicalization.
        _strict_json_copy(record["payload"])
    except (TypeError, ValueError) as exc:
        problems.append(f"payload semantics are malformed: {exc}")
    if not history:
        problems.append("history must not be empty")
    else:
        previous_to: Any = None
        for index, entry in enumerate(history):
            if set(entry) - {"from", "to", "actor", "at"}:
                problems.append(
                    f"history entry {index} has unknown fields"
                )
            from_status, to_status = entry.get("from"), entry.get("to")
            at = entry.get("at")
            if index == 0:
                if from_status is not None or to_status != PROPOSED:
                    problems.append("history must start with the proposed transition")
            elif from_status != previous_to:
                problems.append(f"history entry {index} does not chain")
            elif (
                not isinstance(from_status, str)
                or not isinstance(to_status, str)
                or from_status not in _TRANSITIONS
                or to_status not in _TRANSITIONS[from_status]
            ):
                problems.append(f"history entry {index} is not a legal transition")
            if not isinstance(to_status, str) or to_status not in _TRANSITIONS:
                problems.append(f"history entry {index} has an unknown status")
            if not _is_canonical_identity(entry.get("actor")):
                problems.append(f"history entry {index} actor is malformed")
            if (
                isinstance(at, bool)
                or not isinstance(at, (int, float))
                or (isinstance(at, float) and not math.isfinite(at))
                or at < 0
            ):
                problems.append(f"history entry {index} at is malformed")
            previous_to = to_status
        ats = [entry.get("at") for entry in history]
        if all(
            isinstance(at, (int, float)) and not isinstance(at, bool)
            for at in ats
        ) and any(b < a for a, b in pairwise(ats)):
            # Time-travel history: recovery ordering trusts these
            # stamps, and no lived lifecycle writes them backwards.
            problems.append("history timestamps must be nondecreasing")
        if history[0].get("actor") != record.get("actor"):
            # The record actor is the proposer approval separation
            # is checked against. Renaming it while history keeps
            # the real proposer would let the proposer approve
            # their own transaction under the new name.
            problems.append("record actor does not match the proposing actor")
        if previous_to != record["status"]:
            problems.append("history does not end at the claimed status")
        if record["transitions"] != len(history) - 1:
            problems.append("transitions does not match history length")
        executions = sum(1 for entry in history if entry.get("to") == EXECUTING)
        if record["attempts"] != executions:
            problems.append("attempts does not match executions in history")
        cap = record["payload"].get("max_attempts")
        if (
            isinstance(cap, int)
            and not isinstance(cap, bool)
            and record["attempts"] > cap
        ):
            # begin_execution could never produce this record;
            # observing/verifying/committing it launders a planted
            # over-cap execution into a committed outcome.
            problems.append("attempts exceeds payload max_attempts")
        if record["reconciliations"] > record["transitions"]:
            # Each reconciliation lands exactly one transition;
            # a larger counter was planted, not lived.
            problems.append("reconciliations exceeds transitions in history")
        approver = record.get("approver")
        if approver is not None:
            if approver == record.get("actor"):
                problems.append("approver must differ from the proposing actor")
            if not any(entry.get("to") == AUTHORIZED for entry in history):
                problems.append(
                    "approver on record but history never reached authorization"
                )
        if record.get("receipt") is not None and executions == 0:
            # A receipt reports an external outcome, so some attempt
            # must have begun. A needs_review, verified, or committed
            # record carrying a receipt whose history never passed
            # through executing (attempts 0) was planted, not lived:
            # verify and commit would launder it into a real outcome
            # no executor ever produced.
            problems.append(
                "record carries a receipt but its history never "
                "passed through executing"
            )
        if record["payload"].get("requires_approval") is True and any(
            entry.get("to") == AUTHORIZED for entry in history
        ):
            approver = record.get("approver")
            if (
                not isinstance(approver, str)
                or not approver.strip()
                or approver != approver.strip()
                or any(0xD800 <= ord(char) <= 0xDFFF for char in approver)
            ):
                problems.append(
                    "requires_approval transaction reached authorization "
                    "without an approver on record"
                )
            elif approver == record["actor"]:
                problems.append("approver must differ from the proposing actor")
    for field_name in ("created_at", "updated_at", "executing_since"):
        if field_name in record:
            value = record[field_name]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))
                or value < 0
            ):
                problems.append(f"{field_name} must be a finite nonnegative number")
    # Receipt and status must agree (model properties T3/T4, and
    # the same rule the saga layer already enforces on step
    # records). Observed, verified, and committed claim an external
    # outcome, so they must carry a valid receipt for this
    # transaction; without one, flag-then-abort laundered a forged
    # verified record into "it never happened". Proposed,
    # authorized, and aborted claim no outcome, so a receipt there
    # hides a completed action behind a retryable or terminal
    # status. Executing may carry a receipt (reconcile resolves
    # that defensive case) and needs_review may or may not.
    status = record.get("status")
    receipt = record.get("receipt")
    for field_name, allowed in (
        ("review_reason", (NEEDS_REVIEW, OBSERVED, ABORTED)),
        ("abort_reason", (ABORTED,)),
    ):
        if field_name in record:
            value = record[field_name]
            if not isinstance(value, str) or any(
                0xD800 <= ord(c) <= 0xDFFF for c in value
            ):
                problems.append(f"{field_name} must be a string")
            elif status not in allowed:
                # A bogus reason survived commit: a stale
                # review_reason on a committed record reads as a
                # live objection, an abort_reason claims an abort
                # that never happened.
                problems.append(
                    f"{field_name} present on status {status!r}"
                )
    reached_outcome = isinstance(history, list) and any(
        isinstance(entry, dict) and entry.get("to") in (OBSERVED, VERIFIED, COMMITTED)
        for entry in history
    )
    if reached_outcome and receipt is None:
        # Receipt removed after the outcome was observed: the
        # record claims the action may not have happened, and
        # authorize/begin/abort reopened duplicate execution or
        # recorded a completed action as never happened.
        problems.append("history reached an outcome status but the receipt is missing")
    if status in (OBSERVED, VERIFIED, COMMITTED) or (
        status in (NEEDS_REVIEW, EXECUTING) and receipt is not None
    ):
        try:
            _validate_stored_receipt(record)
        except TransactionError as exc:
            problems.append(str(exc))
    elif status in (PROPOSED, AUTHORIZED, ABORTED) and receipt is not None:
        problems.append(
            f"status {status!r} carries a receipt; the external "
            "action happened and the status hides it"
        )
    if problems:
        raise TransactionError(
            f"transaction {tx_id!r} record is malformed: " + "; ".join(problems)
        )
    return record


def _validate_stored_receipt(record: dict[str, Any]) -> dict[str, Any]:
    """The record's receipt, proven to belong to this transaction.

    Verify and commit used to trust the status alone: an observed
    or verified record with a missing or foreign receipt (hand
    edit, corruption, partial restore) verified and committed an
    outcome no external system ever reported for this action.
    """
    receipt = record.get("receipt")
    if not isinstance(receipt, dict):
        raise TransactionError(
            f"transaction {record['tx_id']!r} has no receipt; "
            "there is no reported outcome to verify or commit"
        )
    try:
        receipt = _strict_json_copy(receipt, "receipt")
    except (TypeError, ValueError) as exc:
        raise TransactionError(
            f"transaction {record['tx_id']!r} receipt is malformed: {exc}"
        ) from exc
    if receipt.get("idempotency_key") != record["idempotency_key"]:
        raise TransactionError(
            f"transaction {record['tx_id']!r} receipt names a different "
            "idempotency key; refusing to verify or commit foreign evidence"
        )
    if set(receipt) <= {"idempotency_key"}:
        raise TransactionError(
            f"transaction {record['tx_id']!r} receipt carries no outcome"
        )
    return receipt


def _check_existing_receipt(record: dict[str, Any], receipt: dict[str, Any]) -> None:
    """Refuse to overwrite a different receipt already on record."""
    existing = record.get("receipt")
    if existing is None:
        return
    try:
        existing_canonical = _canonical_json(_strict_json_copy(existing, "receipt"))
    except (TypeError, ValueError) as exc:
        raise TransactionError(
            f"transaction {record['tx_id']!r} already carries a malformed "
            "receipt; refusing to overwrite it"
        ) from exc
    if existing_canonical != _canonical_json(receipt):
        raise TransactionError(
            f"transaction {record['tx_id']!r} already carries a different "
            "receipt; conflicting evidence is never overwritten"
        )


def _mutate(
    world: World,
    tx_id: str,
    actor: str,
    note: str,
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Apply ``change`` to one record as a judged, idempotent update.

    Optimistic concurrency: the write carries the version it was based
    on; a concurrent writer causes a ConflictError and the change is
    recomputed against the fresh state, so two executors racing the
    same transition serialize instead of both succeeding.
    """
    last_error: ConflictError | None = None
    key_override: str | None = None
    for _ in range(_MAX_WRITE_ATTEMPTS):
        doc, version = world.read()
        records = _records(doc)
        try:
            current = records[tx_id]
        except KeyError:
            raise KeyError(f"unknown transaction {tx_id!r}") from None
        _validate_record(current, tx_id)
        for other_id, other in records.items():
            if other_id == tx_id or not isinstance(other, dict):
                continue
            other_key = other.get("idempotency_key")
            if (
                isinstance(other_key, str)
                and str.__str__(other_key) == current["idempotency_key"]
            ):
                # Two transactions naming one external action:
                # the same receipt would reconcile both, and a
                # retry of either could duplicate the action.
                raise TransactionError(
                    f"duplicate idempotency key "
                    f"{current['idempotency_key']!r} also held by "
                    f"transaction {other_id!r}; refusing to transition"
                )
        updated = change(_deepcopy_state(current))
        # Clamp to the last history timestamp: a wall clock moving
        # backwards (NTP correction) otherwise writes a record the
        # validator rejects as malformed on every later transition.
        last_at = max(
            (h.get("at", 0) for h in current.get("history") or []),
            default=0,
        )
        updated["updated_at"] = max(time.time(), last_at)
        # Same-status moves (needs_review to needs_review on a
        # repeated flag or failed re-verification) are real
        # transitions: transitions increments, so history must
        # record who did it and when, not silently drop the event.
        if (
            updated["status"] != current["status"]
            or updated["transitions"] != current["transitions"]
        ):
            history = list(updated.get("history") or [])
            history.append(
                {
                    "from": current["status"],
                    "to": updated["status"],
                    "actor": actor,
                    "at": updated["updated_at"],
                }
            )
            updated["history"] = history
        new_records = dict(records)
        new_records[tx_id] = updated
        new_doc = dict(doc)
        new_doc[TX_KEY] = new_records
        key = _derived_key(
            key_override
            or f"tx:{tx_id}:{updated['status']}:{updated['transitions']}"
        )
        try:
            seq = world.update(
                new_doc,
                actor=actor,
                note=note,
                expected_version=version,
                idempotency_key=key,
                _allow_reserved={TX_KEY},
            )
        except IdempotencyConflictError:
            # Deterministic key squatted by a different payload:
            # retrying it can never land. Fresh key, same change.
            key_override = f"{key}:retry:{uuid.uuid4().hex}"
            continue
        except ConflictError as e:
            last_error = e
            continue
        if seq <= version:
            # Idempotency replay: no row was appended. That is a
            # legitimate dedupe only if the stored record already
            # equals the intended one. After a document wipe (or a
            # squatted key) it does not, and returning success
            # would report a transition that never landed. Retry
            # under an incarnation-unique key instead.
            stored = _records(world.state()).get(tx_id)
            if stored == updated:
                return _deepcopy_state(updated)
            key_override = f"{key}:retry:{uuid.uuid4().hex}"
            continue
        return _deepcopy_state(updated)
    raise TransactionError(
        f"transaction {tx_id!r} stayed contended after {_MAX_WRITE_ATTEMPTS} attempts"
    ) from last_error


def _move(record: dict[str, Any], to_status: str) -> dict[str, Any]:
    if (
        not isinstance(record.get("status"), str)
        or record.get("status") not in _TRANSITIONS
    ):
        raise TransactionError(
            f"transaction record is malformed: unknown status {record.get('status')!r}"
        )
    allowed = _TRANSITIONS[record["status"]]
    if to_status not in allowed:
        raise TransactionError(
            f"transaction {record['tx_id']!r} cannot move from "
            f"{record['status']} to {to_status}"
        )
    record["status"] = to_status
    record["transitions"] = int(record["transitions"]) + 1
    return record


def _is_flag_only_move(
    record: dict[str, Any],
    pinned_status: str,
    pinned_transitions: int,
    pinned_attempts: int,
) -> bool:
    """The record moved only by one flag into needs_review.

    A receipt found for the pinned attempt may still land after
    such a flag: the flag records uncertainty the receipt
    resolves, and verification still gates commitment. Any other
    move (a newer attempt, an authorization, a second flag)
    means the pinned verdict is stale.
    """
    history = record.get("history") or []
    return (
        record.get("status") == NEEDS_REVIEW
        and record.get("transitions") == pinned_transitions + 1
        and record.get("attempts") == pinned_attempts
        and bool(history)
        and history[-1].get("from") == pinned_status
        and history[-1].get("to") == NEEDS_REVIEW
    )


def propose(
    world: World | str,
    tx_id: str,
    kind: str,
    payload: dict[str, Any],
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Record an intent to perform an external action.

    The transaction receives a stable idempotency key derived from
    the world identity and its id, so the same tx_id in two worlds
    never names the same external action and a receipt recorded
    for one world cannot reconcile the other world's transaction
    through a shared receipt store. Records stored before world
    binding carry the legacy ``txkey-{tx_id}`` key; that stored key
    is honored as-is on read, observation, and reconciliation, so
    existing records keep working under the key the external
    system already saw. The same intent proposed again under the
    same tx_id is rejected rather than silently duplicated.
    """
    tx_id = _require_str(tx_id, "tx_id")
    kind = _require_str(kind, "kind")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.PROPOSE)
    payload = _strict_json_copy(payload)
    _validate_payload_semantics(payload)
    w = _coerce_world(world)
    now = time.time()
    record: dict[str, Any] = {
        "created_at": now,
        "updated_at": now,
        "tx_id": tx_id,
        "kind": kind,
        "payload": payload,
        "actor": actor,
        "idempotency_key": f"txkey-{w.world_id}-{tx_id}",
        "status": PROPOSED,
        "attempts": 0,
        "transitions": 0,
        "receipt": None,
        "reconciliations": 0,
        "history": [{"from": None, "to": PROPOSED, "actor": actor, "at": now}],
    }
    last_error: ConflictError | None = None
    key_override: str | None = None
    for _ in range(_MAX_WRITE_ATTEMPTS):
        doc, version = w.read()
        records = _records(doc)
        if tx_id in records:
            raise TransactionError(f"transaction {tx_id!r} already exists")
        for other_id, other in records.items():
            if isinstance(other, dict):
                other_key = other.get("idempotency_key")
                if (
                    isinstance(other_key, str)
                    and str.__str__(other_key) == record["idempotency_key"]
                ):
                    raise TransactionError(
                        f"duplicate idempotency key "
                        f"{record['idempotency_key']!r} already held by "
                        f"transaction {other_id!r}"
                    )
        new_records = dict(records)
        new_records[tx_id] = record
        new_doc = dict(doc)
        new_doc[TX_KEY] = new_records
        try:
            seq = w.update(
                new_doc,
                actor=actor,
                note=f"propose transaction {tx_id}",
                expected_version=version,
                idempotency_key=_derived_key(key_override or f"tx:{tx_id}:proposed:0"),
                _allow_reserved={TX_KEY},
            )
        except IdempotencyConflictError:
            key_override = f"tx:{tx_id}:proposed:0:retry:{uuid.uuid4().hex}"
            continue
        except ConflictError as e:
            last_error = e
            continue
        if seq <= version:
            # Replay of a deterministic key whose write is no
            # longer in the document (wipe or squat): retry under
            # an incarnation-unique key rather than fake success.
            if _records(w.state()).get(tx_id) == record:
                return _deepcopy_state(record)
            key_override = f"tx:{tx_id}:proposed:0:retry:{uuid.uuid4().hex}"
            continue
        return _deepcopy_state(record)
    raise TransactionError(
        f"transaction {tx_id!r} stayed contended after {_MAX_WRITE_ATTEMPTS} attempts"
    ) from last_error


def authorize(
    world: World | str,
    tx_id: str,
    *,
    actor: str,
    approver: str | None = None,
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Move proposed to authorized, enforcing declared approval policy.

    If the payload declares ``requires_approval`` true, an approver
    distinct from the proposing actor is required. This is a recorded
    policy check, not authentication.
    """
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if approver is not None:
        approver = _require_str(approver, "approver")
    if registry is not None:
        # The caller is gated, not only the approver string: naming
        # a registered approver must not let an unregistered caller
        # authorize. A distinct approver is gated too.
        registry.require(actor, Permission.APPROVE)
        if approver is not None and approver != actor:
            registry.require(approver, Permission.APPROVE)
            # With a registry the caller is the gated identity, so
            # naming a different approver attests approval by
            # someone who never acted. Without a registry the
            # approver stays a recorded claim, as documented.
            raise TransactionError(
                "approver must be the authorizing actor when a "
                "registry is supplied"
            )
    w = _coerce_world(world)

    def change(record: dict[str, Any]) -> dict[str, Any]:
        if record["status"] not in (PROPOSED, NEEDS_REVIEW):
            # Executing to authorized is reconcile()'s move, and it
            # requires lookup evidence that the external action did
            # not happen. Authorizing an executing transaction
            # directly would return a possibly-completed action to
            # the retry pool with no proof of absence.
            raise TransactionError(
                f"transaction {tx_id!r} cannot be authorized from "
                f"{record['status']}; an executing transaction must "
                "be reconciled, not re-authorized"
            )
        if _unknown_outcome(record):
            raise TransactionError(
                f"transaction {tx_id!r} has a begun attempt with "
                "an unknown outcome; reconcile it against the "
                "external record before any retry"
            )
        if record.get("receipt") is not None:
            # The external action already happened and its receipt
            # is recorded. Re-authorizing would invite a duplicate
            # execution that overwrites that receipt. Resolution
            # from here is verify/commit or a new transaction that
            # supersedes this one, never a silent retry.
            raise TransactionError(
                f"transaction {tx_id!r} already has a receipt; "
                "it cannot be re-authorized or re-executed"
            )
        cap = _stored_max_attempts(record)
        if (
            record["status"] == NEEDS_REVIEW
            and cap is not None
            and int(record["attempts"]) >= cap
        ):
            # Re-authorizing would loop straight back to
            # needs_review at the next begin_execution. The clean
            # exits are abort (only when no attempt outcome is
            # unknown) or a new transaction with a fresh attempt
            # budget, decided by a human.
            raise TransactionError(
                f"transaction {tx_id!r} reached max_attempts {cap}; "
                "it cannot be re-authorized, only aborted or superseded"
            )
        declared = record["payload"].get("requires_approval", False)
        if not isinstance(declared, bool):
            raise TransactionError(
                "stored requires_approval is not a bool; refusing to guess"
            )
        if declared and approver is None:
            raise TransactionError(f"transaction {tx_id!r} requires an approver")
        if approver is not None:
            # A named approver is evidence, recorded whether or
            # not policy required one; silently dropping it left
            # callers believing approval was on record. Naming
            # the proposer is never approval separation.
            if approver == record["actor"]:
                raise TransactionError("approver must differ from the proposing actor")
            record["approver"] = approver
        else:
            # Re-authorization without an approver must not keep
            # a stale approver from an earlier authorization:
            # this field is the only approval evidence on record.
            record.pop("approver", None)
        record = _move(record, AUTHORIZED)
        record.pop("review_reason", None)
        return record

    return _mutate(w, tx_id, actor, f"authorize transaction {tx_id}", change)


def begin_execution(
    world: World | str,
    tx_id: str,
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> str:
    """Move authorized to executing; return the idempotency key.

    The caller performs the external action itself, presenting this key
    to the external system. This function never performs the action.
    """
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.EXECUTE)
    w = _coerce_world(world)
    current = _validate_record(get_transaction(w, tx_id), tx_id)
    cap = _stored_max_attempts(current)
    if (
        current["status"] == AUTHORIZED
        and cap is not None
        and int(current["attempts"]) >= cap
    ):
        # Fail closed: flagging is a VERIFY transition, so an
        # EXECUTE-only actor gets PermissionDenied here and the
        # transaction stays authorized instead of escalating
        # under a permission the actor does not hold.
        flag_for_review(
            w,
            tx_id,
            actor=actor,
            reason=f"max_attempts {cap} reached; escalating instead of retrying",
            registry=registry,
        )
        raise TransactionError(
            f"transaction {tx_id!r} reached max_attempts {cap}; moved to needs_review"
        )

    def change(record: dict[str, Any]) -> dict[str, Any]:
        if record["status"] != AUTHORIZED:
            raise TransactionError(
                f"transaction {tx_id!r} cannot move from "
                f"{record['status']} to {EXECUTING}"
            )
        if record.get("receipt") is not None:
            raise TransactionError(
                f"transaction {tx_id!r} already has a receipt; "
                "refusing to execute it again"
            )
        # Re-check the cap against the fresh record: the pre-read
        # above can race a concurrent attempt.
        fresh_cap = _stored_max_attempts(record)
        if fresh_cap is not None and int(record["attempts"]) >= fresh_cap:
            raise TransactionError(
                f"transaction {tx_id!r} reached max_attempts {fresh_cap}"
            )
        record = _move(record, EXECUTING)
        record["attempts"] = int(record["attempts"]) + 1
        record["executing_since"] = time.time()
        return record

    updated = _mutate(w, tx_id, actor, f"begin execution {tx_id}", change)
    return str(updated["idempotency_key"])


def record_observation(
    world: World | str,
    tx_id: str,
    receipt: dict[str, Any],
    *,
    actor: str,
    registry: ActorRegistry | None = None,
    receipt_store: Any = None,
) -> dict[str, Any]:
    """Move executing to observed, storing the external receipt.

    Also recordable from needs_review when an attempt had begun
    and no receipt is on record yet: a transaction flagged while
    its outcome was unknown must be able to take the receipt
    that resolves it, or re-authorization would invite a
    duplicate execution. A needs_review transaction already
    carrying a receipt (a failed verification) cannot be moved
    back to observed by re-recording.

    The receipt must carry the transaction's idempotency key; a receipt
    naming any other key is rejected, so a stray or forged receipt for
    a different action cannot complete this transaction. Pass
    ``receipt_store=`` to cross-check against the durable receipt
    store (conflict raises, absence records); without it, keeping
    the two records in agreement is the caller's responsibility.
    """
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.EXECUTE)
    receipt = _strict_json_copy(receipt, "receipt")
    w = _coerce_world(world)
    current = _validate_record(get_transaction(w, tx_id), tx_id)
    # Validate the transition and receipt before touching the
    # receipt store: a rejected observation must not plant its
    # receipt there and block the real one.
    if current["status"] == NEEDS_REVIEW and (
        current.get("receipt") is not None or int(current["attempts"]) < 1
    ):
        raise TransactionError(
            f"transaction {tx_id!r} cannot move from {current['status']} "
            f"to {OBSERVED}: no begun attempt is awaiting a receipt"
        )
    if current["status"] not in (EXECUTING, NEEDS_REVIEW):
        raise TransactionError(
            f"transaction {tx_id!r} cannot move from {current['status']} to {OBSERVED}"
        )
    pinned = (current["status"], current["transitions"], current["attempts"])
    if receipt.get("idempotency_key") != current["idempotency_key"]:
        raise TransactionError("receipt idempotency key does not match the transaction")
    if set(receipt) <= {"idempotency_key"}:
        raise TransactionError("receipt carries no outcome beyond its idempotency key")
    _check_existing_receipt(current, receipt)
    _check_receipt_store_conflict(receipt, receipt_store)
    _recheck_permission(registry, actor, Permission.EXECUTE)
    # The store conflict check is a callback boundary: a concurrent
    # writer (or reentrant store) can move the transaction to a new
    # attempt during get(), and recording then planted a receipt
    # the pinned transition went on to reject, poisoning the store
    # against the real receipt. Re-read and re-check the pin
    # immediately before recording.
    fresh = _validate_record(get_transaction(w, tx_id), tx_id)
    if (
        fresh["status"],
        fresh["transitions"],
        fresh["attempts"],
    ) != pinned and not (pinned[0] == EXECUTING and _is_flag_only_move(fresh, *pinned)):
        raise TransactionError(
            f"transaction {tx_id!r} changed during observation; "
            "re-record against the current attempt"
        )
    # Record in the store BEFORE the transition: if the store
    # write fails, the transaction is untouched and the caller can
    # retry; the old order left the transaction observed with no
    # store receipt when recording raised. If the transition then
    # fails on a race, the store receipt is still true evidence
    # that reconciliation can pick up. Pre-validation above keeps
    # a rejected observation from planting its receipt.
    _record_receipt_store(receipt, receipt_store)
    _recheck_permission(registry, actor, Permission.EXECUTE)

    def change(record: dict[str, Any]) -> dict[str, Any]:
        # Pin the attempt, allowing only a flag raised during
        # the call (receipt store callbacks can reenter): the
        # receipt resolves that flag's uncertainty, and the
        # review reason stays on the observed record until a
        # passing verification clears it.
        if (
            record["status"],
            record["transitions"],
            record["attempts"],
        ) != pinned and not (
            pinned[0] == EXECUTING and _is_flag_only_move(record, *pinned)
        ):
            raise TransactionError(
                f"transaction {tx_id!r} changed during observation; "
                "re-record against the current attempt"
            )
        if record.get("receipt") is not None and pinned[0] == NEEDS_REVIEW:
            raise TransactionError(f"transaction {tx_id!r} already carries a receipt")
        if receipt.get("idempotency_key") != record["idempotency_key"]:
            raise TransactionError(
                "receipt idempotency key does not match the transaction"
            )
        if set(receipt) <= {"idempotency_key"}:
            raise TransactionError(
                "receipt carries no outcome beyond its idempotency key"
            )
        _check_existing_receipt(record, receipt)
        record = _move(record, OBSERVED)
        record["receipt"] = _deepcopy_state(receipt)
        return record

    return _mutate(w, tx_id, actor, f"observe transaction {tx_id}", change)


def verify(
    world: World | str,
    tx_id: str,
    check: Callable[[dict[str, Any], dict[str, Any]], bool],
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Check the stored receipt against the intended payload.

    ``check(receipt, payload)`` returning true moves the transaction to
    verified; false moves it to needs_review. A failed check is never
    silently treated as success. The callback receives copies, so it
    cannot mutate the stored receipt or payload. A callback that
    raises proves nothing either way: the transaction moves to
    needs_review with the error recorded, never to verified.
    Verification runs only from observed, before the callback is
    invoked, and the callback must return an actual bool: a truthy
    string like "false" is an error with no state change, never a
    verification. A needs_review transaction carrying a receipt
    can be re-verified, which is how a failed check resolves.
    """
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.VERIFY)
    if not callable(check):
        raise TypeError("check must be callable")
    w = _coerce_world(world)
    current = _validate_record(get_transaction(w, tx_id), tx_id)
    if current["status"] not in (OBSERVED, NEEDS_REVIEW):
        raise TransactionError(
            f"only an observed transaction can be verified, "
            f"this one is {current['status']}"
        )
    # A needs_review transaction with a receipt re-verifies: that
    # is the resolution path for a failed check. Without a valid
    # receipt for this transaction there is nothing to verify,
    # whatever the status claims.
    _validate_stored_receipt(current)
    # Invoke the callback exactly once, outside the optimistic
    # write: _mutate recomputes its change on contention, so a
    # callback inside it ran again per retry and a side-effecting
    # or nondeterministic check could flip its own verdict. The
    # verdict is pinned to the receipt and payload actually
    # checked; if either changed meanwhile, refuse and let the
    # caller re-verify against the new evidence.
    checked_status = current["status"]
    # Pin the transition count and review reason too: a flag
    # raised during the check from needs_review keeps the same
    # status, receipt, and payload, and landing verified would
    # silently erase that new objection.
    checked_transitions = current["transitions"]
    checked_review_reason = current.get("review_reason")
    checked_receipt = _canonical_json(_strict_json_copy(current["receipt"], "receipt"))
    checked_payload = _canonical_json(_strict_json_copy(current["payload"]))
    failure_reason: str | None = None
    try:
        ok = check(
            _deepcopy_state(current["receipt"]),
            _deepcopy_state(current["payload"]),
        )
    except Exception as e:  # noqa: BLE001 - a crashing check is unknown
        ok = False
        failure_reason = f"verification check raised: {_safe_exception_reason(e)}"
    if failure_reason is None and not isinstance(ok, bool):
        raise TypeError(
            f"verification check must return a bool, got {type(ok).__name__}"
        )
    _recheck_permission(registry, actor, Permission.VERIFY)

    def change(record: dict[str, Any]) -> dict[str, Any]:
        if (
            record["status"] != checked_status
            or record["transitions"] != checked_transitions
            or record.get("review_reason") != checked_review_reason
        ):
            raise TransactionError(
                f"transaction {tx_id!r} changed during verification; "
                "re-verify against the current record"
            )
        _validate_stored_receipt(record)
        if (
            _canonical_json(_strict_json_copy(record["receipt"], "receipt"))
            != checked_receipt
            or _canonical_json(_strict_json_copy(record["payload"])) != checked_payload
        ):
            raise TransactionError(
                f"transaction {tx_id!r} changed during verification; "
                "re-verify against the current record"
            )
        if ok:
            record = _move(record, VERIFIED)
            # A passing verdict resolves the review; a stale
            # review_reason on a verified or committed record
            # reads as a live objection that no longer exists.
            record.pop("review_reason", None)
            return record
        record = _move(record, NEEDS_REVIEW)
        record["review_reason"] = failure_reason or "verification check returned false"
        return record

    return _mutate(w, tx_id, actor, f"verify transaction {tx_id}", change)


def commit(
    world: World | str,
    tx_id: str,
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Move verified to committed: the outcome enters durable history."""
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.EXECUTE)
    w = _coerce_world(world)

    def change(record: dict[str, Any]) -> dict[str, Any]:
        _validate_stored_receipt(record)
        return _move(record, COMMITTED)

    return _mutate(w, tx_id, actor, f"commit transaction {tx_id}", change)


def abort(
    world: World | str,
    tx_id: str,
    *,
    actor: str,
    reason: str = "",
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Abort a transaction that has not executed (or is in review).

    A transaction carrying a receipt cannot be aborted: the
    external action happened, and aborting would record that it
    did not. Compensate it instead.
    """
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.APPROVE)
    reason = _require_reason(reason)
    w = _coerce_world(world)

    def change(record: dict[str, Any]) -> dict[str, Any]:
        if _unknown_outcome(record):
            raise TransactionError(
                f"transaction {tx_id!r} has a begun attempt with "
                "an unknown outcome; reconcile it against the "
                "external record before recording that it never "
                "happened"
            )
        if record.get("receipt") is not None:
            raise TransactionError(
                f"transaction {tx_id!r} already has a receipt; "
                "it cannot be aborted, only compensated"
            )
        record = _move(record, ABORTED)
        record["abort_reason"] = reason
        return record

    return _mutate(w, tx_id, actor, f"abort transaction {tx_id}", change)


def flag_for_review(
    world: World | str,
    tx_id: str,
    *,
    actor: str,
    reason: str = "",
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Move an in-flight transaction to needs_review."""
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.VERIFY)
    reason = _require_reason(reason)
    w = _coerce_world(world)

    def change(record: dict[str, Any]) -> dict[str, Any]:
        record = _move(record, NEEDS_REVIEW)
        # An empty reason must not erase the specific reason an
        # earlier flag recorded; that evidence is why it is here.
        if reason:
            record["review_reason"] = reason
        return record

    return _mutate(w, tx_id, actor, f"flag transaction {tx_id}", change)


def reconcile(
    world: World | str,
    tx_id: str,
    lookup: Callable[[str], dict[str, Any] | None],
    *,
    actor: str,
    registry: ActorRegistry | None = None,
    receipt_store: Any = None,
) -> str:
    """Resolve a transaction whose outcome is unknown.

    Accepts an executing transaction, or a needs_review
    transaction with a begun attempt and no receipt (flagged
    after a crash, or flagged by an earlier failed lookup).

    ``lookup(idempotency_key)`` consults the external system's durable
    receipt record. A found receipt moves the transaction to observed
    (classification ``"observed"``) without re-executing. A definitive
    absence (lookup returns None) moves it back to authorized
    (classification ``"retryable"``). If lookup itself raises, the
    transaction is flagged needs_review and the classification is
    ``"unknown"``: an unreachable external record is never treated as
    proof the action did not happen. Pass ``receipt_store=`` to
    cross-check: a store receipt that conflicts with the lookup
    receipt raises with no state change, and a store receipt found
    when lookup reports absence is used as the observation rather
    than declaring the action retryable. Without it, agreement
    between lookup source and any store is the caller's problem.
    Internal flag-for-review transitions honor ``registry=`` and
    fail closed: PermissionDenied propagates and the transaction
    stays executing.
    """
    tx_id = _require_str(tx_id, "tx_id")
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.EXECUTE)
    if not callable(lookup):
        raise TypeError("lookup must be callable")
    w = _coerce_world(world)
    current = _validate_record(get_transaction(w, tx_id), tx_id)
    if current["status"] != EXECUTING and not _unknown_outcome(current):
        raise TransactionError(
            f"only an executing or unknown-outcome transaction "
            f"can be reconciled, this one is {current['status']}"
        )
    # Pin the executing attempt the lookup is about. The lookup
    # callback (or a concurrent writer) can resolve this attempt,
    # return the transaction to authorized, and begin a newer
    # attempt while the lookup runs; a stale absence verdict must
    # not cancel that newer attempt, a stale receipt must not
    # land on it, and a stale unknown must not flag it.
    pinned = (current["status"], current["transitions"], current["attempts"])

    def check_pin(record: dict[str, Any]) -> None:
        if (record["status"], record["transitions"], record["attempts"]) != pinned:
            raise TransactionError(
                f"transaction {tx_id!r} changed during reconciliation; "
                "re-reconcile against the current attempt"
            )

    def flag_pinned(reason: str) -> None:
        _recheck_permission(registry, actor, Permission.EXECUTE)
        if registry is not None:
            registry.require(actor, Permission.VERIFY)

        def change(record: dict[str, Any]) -> dict[str, Any]:
            check_pin(record)
            record = _move(record, NEEDS_REVIEW)
            record["review_reason"] = reason
            return record

        try:
            _mutate(w, tx_id, actor, f"flag transaction {tx_id}", change)
        except TransactionError:
            # The attempt moved on during the lookup; whoever
            # moved it owns the outcome. The verdict stays
            # unknown, but the newer state is not flagged.
            current_now = get_transaction(w, tx_id)
            if (
                current_now.get("status"),
                current_now.get("transitions"),
                current_now.get("attempts"),
            ) == pinned:
                raise

    try:
        receipt = lookup(str(current["idempotency_key"]))
    except Exception:  # noqa: BLE001 - any lookup failure means unknown
        flag_pinned("reconciliation lookup failed; outcome unknown")
        return "unknown"
    _recheck_permission(registry, actor, Permission.EXECUTE)
    existing_receipt = current.get("receipt")
    if receipt is None and receipt_store is not None:
        get = getattr(receipt_store, "get", None)
        if not callable(get):
            raise TypeError("receipt_store must provide get() and record()")
        try:
            receipt = get(str(current["idempotency_key"]))
        except (TypeError, ValueError) as exc:
            # A corrupt store row is not proof of absence and not
            # a raw store error either: same TransactionError the
            # conflict check raises, transaction left executing.
            raise TransactionError(
                "receipt store holds a malformed receipt for this "
                "idempotency key; original preserved"
            ) from exc
        _recheck_permission(registry, actor, Permission.EXECUTE)
    if receipt is not None:
        try:
            receipt = _strict_json_copy(receipt, "receipt")
        except (TypeError, ValueError):
            receipt = {"idempotency_key": None}
        if receipt.get("idempotency_key") != current["idempotency_key"] or set(
            receipt
        ) <= {"idempotency_key"}:
            flag_pinned("reconciliation found a receipt with a wrong key")
            return "unknown"

        if existing_receipt is not None:
            try:
                _check_existing_receipt(current, receipt)
            except TransactionError:
                flag_pinned(
                    "reconciliation receipt conflicts with the "
                    "receipt already on record; original preserved"
                )
                return "unknown"
        _check_receipt_store_conflict(receipt, receipt_store)
        _recheck_permission(registry, actor, Permission.EXECUTE)
        # Same callback-boundary re-check as record_observation:
        # the lookup/store callbacks can move the transaction to a
        # new attempt, and recording then planted a receipt the
        # pinned transition rejected.
        fresh = _validate_record(get_transaction(w, tx_id), tx_id)
        if not _is_flag_only_move(fresh, *pinned):
            check_pin(fresh)
        # Store first, as in record_observation: a store failure
        # leaves the transaction executing for a clean retry.
        _record_receipt_store(receipt, receipt_store)
        _recheck_permission(registry, actor, Permission.EXECUTE)

        def found(record: dict[str, Any]) -> dict[str, Any]:
            # A flag raised during the lookup does not block the
            # receipt: it resolves the flag's uncertainty, the
            # review reason stays until verification passes, and
            # authorize can no longer invite a duplicate. Any
            # other move makes the verdict stale.
            if not _is_flag_only_move(record, *pinned):
                check_pin(record)
            _check_existing_receipt(record, receipt)
            record = _move(record, OBSERVED)
            record["receipt"] = _deepcopy_state(receipt)
            record["reconciliations"] = int(record["reconciliations"]) + 1
            return record

        _mutate(w, tx_id, actor, f"reconcile transaction {tx_id}", found)
        return "observed"

    if existing_receipt is not None:
        # A receipt is already on record but the lookup found
        # nothing: the action evidently happened, so declaring it
        # retryable would invite a duplicate execution that
        # overwrites the stored receipt.
        flag_pinned(
            "receipt already on record but reconciliation lookup "
            "found none; outcome needs review"
        )
        return "unknown"

    def absent(record: dict[str, Any]) -> dict[str, Any]:
        check_pin(record)
        record = _move(record, AUTHORIZED)
        # Absence resolves the flag's uncertainty, as authorize
        # and passing verify do: leaving review_reason on the
        # retryable (then re-executing) record read as a live
        # objection nobody had cleared.
        record.pop("review_reason", None)
        record["reconciliations"] = int(record["reconciliations"]) + 1
        return record

    _mutate(w, tx_id, actor, f"reconcile transaction {tx_id}", absent)
    return "retryable"


def reconcile_all(
    world: World | str,
    lookup: Callable[[str], dict[str, Any] | None],
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> dict[str, list[str]]:
    """Reconcile every unknown-outcome transaction; classified report.

    This is the procedure a successor agent runs after a crash: it
    inspects every transaction left in ``executing`` or flagged
    ``needs_review`` with a begun attempt and no receipt, and
    resolves each against the external receipt record (see
    :func:`reconcile` for the per-transaction semantics). One
    transaction's unreachable external record does not stop the
    others; it lands in ``unknown`` and ``needs_review``. All
    other transactions are listed under ``skipped`` and left
    untouched. Nothing here re-executes an
    external action: ``retryable`` only means the record is back in
    ``authorized`` for a deliberate retry by the caller.
    """
    actor = _require_str(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.EXECUTE)
    if not callable(lookup):
        raise TypeError("lookup must be callable")
    w = _coerce_world(world)
    report: dict[str, list[str]] = {
        "observed": [],
        "retryable": [],
        "unknown": [],
        "skipped": [],
    }
    stored = _records(w.state())
    for key in sorted(stored):
        record = stored[key]
        # One malformed stored record must not stop reconciliation
        # of every other transaction after a crash. It is reported
        # unknown under its mapping key and left untouched.
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("tx_id"), str)
            or record.get("tx_id") != key
        ):
            report["unknown"].append(str(key))
            continue
        tx_id = str(record["tx_id"])
        if record.get("status") in (EXECUTING, NEEDS_REVIEW):
            try:
                _validate_record(record, tx_id)
            except TransactionError:
                # Malformed in-flight record: unknown, not skipped.
                # _unknown_outcome returns False for corrupted
                # history, so it was silently skipped before.
                report["unknown"].append(tx_id)
                continue
        if record.get("status") != EXECUTING and not _unknown_outcome(record):
            report["skipped"].append(tx_id)
            continue
        try:
            classification = reconcile(w, tx_id, lookup, actor=actor, registry=registry)
        except TransactionError:
            # A race means another writer moved it out of executing
            # and owns the outcome: skipped. Still executing means
            # this record itself failed (malformed, conflicting
            # receipt): unknown, and the sweep continues either way.
            current = _records(w.state()).get(tx_id)
            if isinstance(current, dict) and (
                current.get("status") == EXECUTING or _unknown_outcome(current)
            ):
                report["unknown"].append(tx_id)
            else:
                report["skipped"].append(tx_id)
            continue
        except Exception:  # noqa: BLE001 - one tx must not abort the sweep
            # PermissionDenied from flag-for-review (EXECUTE-only
            # actor) and any other per-transaction failure land in
            # unknown; the remaining transactions still reconcile.
            report["unknown"].append(tx_id)
            continue
        report[classification].append(tx_id)
    return report


def stale_executing(
    world: World | str,
    *,
    max_age_seconds: float,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Executing transactions older than ``max_age_seconds``.

    These are the crash suspects a successor should reconcile first.
    Each returned record gains ``age_seconds``. A record written
    before timestamps existed has no ``executing_since``; its age is
    unknown, so it is always reported (with ``age_seconds`` None)
    rather than silently assumed fresh.
    """
    if isinstance(max_age_seconds, bool) or not isinstance(
        max_age_seconds, (int, float)
    ):
        raise TypeError("max_age_seconds must be a number")
    # Plain values before any comparison: a float subclass with
    # lying __lt__ smuggled a negative or infinite bound past
    # validation, the same lie receipt pruning already rejects.
    max_age_seconds = (
        float.__float__(max_age_seconds)
        if isinstance(max_age_seconds, float)
        else int.__int__(max_age_seconds)
    )
    if now is not None and isinstance(now, (int, float)) and not isinstance(now, bool):
        now = float.__float__(now) if isinstance(now, float) else int.__int__(now)
    # Integers are always finite; math.isfinite on a huge int
    # raises OverflowError converting it to float. Only floats
    # need the finite check, and comparisons stay in int space.
    if (
        isinstance(max_age_seconds, float) and not math.isfinite(max_age_seconds)
    ) or max_age_seconds < 0:
        raise ValueError("max_age_seconds must be finite and nonnegative")
    if now is not None and (
        isinstance(now, bool)
        or not isinstance(now, (int, float))
        or (isinstance(now, float) and not math.isfinite(now))
    ):
        raise ValueError("now must be a finite number")
    w = _coerce_world(world)
    moment: int | float = time.time() if now is None else now
    stale: list[dict[str, Any]] = []
    records = _records(w.state())
    for tx_id in sorted(records):
        raw = records[tx_id]
        if not isinstance(raw, dict) or raw.get("status") != EXECUTING:
            continue
        # Fail closed like live_transactions: a forged executing
        # record presented as a crash suspect invites reconciling
        # invented state. A bad executing_since alone stays
        # reportable with unknown age (below), so validate a
        # copy with that field sanitized.
        probe = dict(raw)
        probe["executing_since"] = 0
        _validate_record(probe, tx_id)
        record = _deepcopy_state(raw)
        since = record.get("executing_since")
        if isinstance(since, float):
            since = float.__float__(since)
        elif isinstance(since, int) and not isinstance(since, bool):
            since = int.__int__(since)
        # Missing, non-numeric, boolean, non-finite, or future
        # timestamps (clock skew) have unknown age: always report,
        # never silently assume fresh, never crash the scan.
        if (
            isinstance(since, bool)
            or not isinstance(since, (int, float))
            or (isinstance(since, float) and not math.isfinite(since))
            or since > moment
        ):
            record["age_seconds"] = None
            stale.append(record)
        else:
            # Age without float conversion overflow when either
            # side is a huge integer timestamp.
            if isinstance(moment, int) and isinstance(since, float):
                age: int | float = moment - int(since)
            elif (
                isinstance(moment, float)
                and isinstance(since, int)
                and since < -(10**308)
            ):
                age = -since
            else:
                age = moment - since
            if age > max_age_seconds:
                record["age_seconds"] = age
                stale.append(record)
    return stale
