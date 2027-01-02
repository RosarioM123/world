"""Sagas: multi-step external actions with compensation.

A saga is an ordered set of transactions (see
:mod:`world.transactions`), each step optionally declaring the
compensating action that undoes it. The saga record lives under the
reserved ``"sagas"`` document key; each step is a normal transaction,
so every step keeps the full lifecycle, idempotency, and
reconciliation semantics.

When a step fails (aborted or needs_review) after earlier steps
completed, :func:`plan_compensation` lists the compensations for the
completed steps in reverse order, and :func:`begin_compensation`
proposes them as ordinary transactions. Compensation is never
executed by this module: a compensation is an external action like
any other and goes through authorization and execution explicitly.
A completed step with no declared compensation is reported as
uncompensatable, never silently skipped: some actions cannot be
undone, and the record says so.

Limits: steps are proposed sequentially, not atomically. If
creation fails after proposing steps (a concurrent create_saga
with the same saga_id won, or a step id collided midway), the
steps this call created and that are still proposed are aborted
before the error propagates, so no orphan is left executable. A
crash mid-creation can still leave proposed steps without a saga
record; they are detectable (step payloads carry the saga_id).
Recovery is aborting the orphaned steps and retrying under a new
saga_id with new step tx_ids: transaction ids are never reused,
so an aborted orphan id collides forever.
"""

from __future__ import annotations

import hashlib
import math
import time
import unicodedata
import uuid
from typing import Any

from . import transactions as tx
from .actors import ActorRegistry, Permission
from .core import ConflictError, IdempotencyConflictError, World, _deepcopy_state

SAGA_KEY = "sagas"

_COMPLETED = frozenset({tx.OBSERVED, tx.VERIFIED, tx.COMMITTED})
_FAILED = frozenset({tx.ABORTED, tx.NEEDS_REVIEW})


def _executed(record: dict[str, Any]) -> bool:
    """The step's external action happened and may need undoing.

    Observed, verified, and committed steps executed. So did a
    needs_review step carrying a receipt: its verification failed,
    but the money already moved. Treating it as merely failed let
    a saga report compensated while that step was never undone.
    A needs_review step without a receipt never confirmed
    execution and is a failure trigger, not an undo target.
    """
    if record.get("status") in _COMPLETED:
        return True
    return record.get("status") == tx.NEEDS_REVIEW and record.get("receipt") is not None


def _unknown_outcome(record: dict[str, Any]) -> bool:
    """A begun attempt flagged for review with no receipt.

    The external action may or may not have happened. That is not
    "did not happen": compensating around it could undo in the
    wrong order and miss it entirely if it landed, and a
    compensated claim would hide a possibly executed step that
    was never undone. It blocks compensation exactly like an
    executing step until reconciliation resolves it.
    """
    return tx._unknown_outcome(record)


class SagaError(Exception):
    """A saga definition or operation was rejected."""


def _unknown_keys_text(unknown: set[Any]) -> str:
    """Sorted unknown-key labels for an error message.

    Unknown keys can mix types (1 and "x"), where sorted() on
    the raw keys raises TypeError and masks the clean ValueError
    the caller is owed. Labels are reprs, with a type-name
    fallback for a key whose repr itself raises.
    """
    labels = []
    for key in unknown:
        try:
            labels.append(repr(key))
        except Exception:  # noqa: BLE001 - hostile repr must not mask the error
            labels.append(f"<{type(key).__name__} key>")
    return "[" + ", ".join(sorted(labels)) + "]"


def _require_canonical(value: Any, label: str) -> str:
    if not isinstance(value, str):
        # ValueError is the established saga validation contract;
        # stored-record checks catch it as malformed.
        raise ValueError(  # noqa: TRY004
            f"{label} must be a nonempty string without surrounding whitespace"
        )
    # Plain text only: a str subclass can lie in __eq__/__hash__,
    # so a duplicate step tx_id hid behind a false hash and a
    # compensation kind was stored as the lying subclass. The
    # character policy matches transactions and actors: no
    # control/format characters, NFC only, so a zero-width or
    # decomposed spelling cannot mint a second identity.
    value = str.__str__(value)
    if len(value) > 200:
        raise ValueError(f"{label} is too long (max 200)")
    if not value.strip() or value != value.strip():
        raise ValueError(
            f"{label} must be a nonempty string without surrounding whitespace"
        )
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise ValueError(f"{label} must not contain lone surrogates")
    for char in value:
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or char in "\u2800\u3164\uffa0\u115f\u1160":
            raise ValueError(f"{label} must not contain control or format characters")
    if value != unicodedata.normalize("NFC", value):
        raise ValueError(f"{label} must be in NFC normalized form")
    return value


def _derived_key(key: str) -> str:
    """Saga idempotency key within core's 200 cap (see tx layer)."""
    if len(key) <= 200:
        return key
    return "derived:" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def _records(doc: dict[str, Any]) -> dict[str, Any]:
    raw = doc.get(SAGA_KEY, {})
    if not isinstance(raw, dict):
        raise SagaError(f"document key {SAGA_KEY!r} is not a mapping")
    return raw


def _snapshot_mapping(value: dict, label: str) -> dict[str, Any]:
    """Plain copy of a step mapping through unbound slots.

    A dict subclass overriding get() declared one step while
    storing another; the stored items are the declaration.
    """
    out: dict[str, Any] = {}
    for key, item in dict.items(value):
        plain_key = str.__str__(key) if isinstance(key, str) else key
        if plain_key in out:
            raise ValueError(f"{label} has duplicate key {plain_key!r}")
        out[plain_key] = item
    return out


def _validate_steps(steps: Any, *, stored: bool = False) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not list.__len__(steps):
        raise ValueError("steps must be a non-empty list")
    # Stored elements only: a list subclass __iter__ yielded
    # steps the caller never stored in the list.
    steps = [list.__getitem__(steps, i) for i in range(list.__len__(steps))]
    seen: set[str] = set()
    clean: list[dict[str, Any]] = []
    for i, raw_step in enumerate(steps):
        if not isinstance(raw_step, dict):
            raise TypeError(f"step {i} must be a dict")
        step = _snapshot_mapping(raw_step, f"step {i}")
        unknown = set(step) - {"tx_id", "kind", "payload", "compensation"}
        if unknown:
            raise ValueError(f"step {i} has unknown keys {_unknown_keys_text(unknown)}")
        tx_id, kind, payload = step.get("tx_id"), step.get("kind"), step.get("payload")
        tx_id = _require_canonical(tx_id, f"step {i} tx_id")
        if tx_id in seen:
            raise ValueError(f"duplicate step tx_id {tx_id!r}")
        seen.add(tx_id)
        kind = _require_canonical(kind, f"step {i} kind")
        if not isinstance(payload, dict):
            raise TypeError(f"step {i} payload must be a dict")
        # Strict JSON upfront for every step and compensation, so
        # an invalid later payload cannot orphan earlier steps.
        payload = tx._strict_json_copy(payload, f"step {i} payload")
        # Semantic policy fields too, for every step and every
        # compensation, before create_saga proposes anything: an
        # invalid max_attempts on step 3 used to orphan steps 1-2.
        tx._validate_payload_semantics(payload)
        # compensates is the compensation marker: a step payload
        # carrying it could masquerade as another step's
        # compensation. Stored legacy sagas keep loading (the
        # matcher excludes own steps), new sagas may not declare it.
        reserved = {"saga_id", "step_index"} & set(payload)
        if not stored:
            reserved |= {"compensates"} & set(payload)
        if reserved:
            raise ValueError(
                f"step {i} payload uses reserved keys {sorted(reserved)}; "
                "they are set by create_saga and must not be clobbered"
            )
        compensation = step.get("compensation")
        if compensation is not None:
            if not isinstance(compensation, dict):
                raise TypeError(f"step {i} compensation must be a dict or None")
            compensation = _snapshot_mapping(compensation, f"step {i} compensation")
            unknown = set(compensation) - {"kind", "payload"}
            if unknown:
                raise ValueError(
                    f"step {i} compensation has unknown keys "
                    f"{_unknown_keys_text(unknown)}"
                )
            compensation_kind = _require_canonical(
                compensation.get("kind"), f"step {i} compensation kind"
            )
            if not isinstance(compensation.get("payload"), dict):
                raise TypeError(f"step {i} compensation payload must be a dict")
            compensation = {
                "kind": compensation_kind,
                "payload": tx._strict_json_copy(
                    compensation["payload"], f"step {i} compensation payload"
                ),
            }
            tx._validate_payload_semantics(compensation["payload"])
            reserved = {"saga_id", "compensates"} & set(compensation["payload"])
            if not stored:
                # step_index is stamped on step transactions; a
                # compensation payload declaring it is how a step
                # record was made to match a declared compensation.
                reserved |= {"step_index"} & set(compensation["payload"])
            if reserved:
                raise ValueError(
                    f"step {i} compensation payload uses reserved keys "
                    f"{sorted(reserved)}"
                )
        if compensation is not None and len(tx_id) > 187:
            # Compensation id is f"{tx_id}:compensate" (plus a
            # retry suffix); past 187 it exceeds the identity cap
            # and compensation becomes impossible after acceptance.
            raise ValueError(
                f"step {i} tx_id is too long for a compensation "
                "id (max 187 with compensation declared)"
            )
        clean.append(
            {
                "tx_id": tx_id,
                "kind": kind,
                "payload": _deepcopy_state(payload),
                "compensation": _deepcopy_state(compensation),
            }
        )
    return clean


def _existing_tx_ids(world: World) -> set[str]:
    """Record keys AND tx_id fields: either one collides.

    A hand-edited record whose key differs from its tx_id field
    squats both names. Checking only the field let create_saga
    propose earlier steps and then fail on the squatted key,
    orphaning them; checking only keys would miss the field.
    """
    raw = world.state().get(tx.TX_KEY, {})
    ids = set(raw) if isinstance(raw, dict) else set()
    ids |= {
        r["tx_id"]
        for r in tx.list_transactions(world)
        if isinstance(r, dict) and isinstance(r.get("tx_id"), str)
    }
    return ids


def create_saga(
    world: World | str,
    saga_id: str,
    steps: list[dict[str, Any]],
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> dict[str, Any]:
    """Propose every step transaction and record the saga."""
    actor = _require_canonical(actor, "actor")
    if registry is not None:
        registry.require(actor, Permission.PROPOSE)
    saga_id = _require_canonical(saga_id, "saga_id")
    clean = _validate_steps(steps)
    w = world if isinstance(world, World) else World(world)
    if saga_id in _records(w.state()):
        raise SagaError(f"saga {saga_id!r} already exists")
    existing = _existing_tx_ids(w)
    collisions = [s["tx_id"] for s in clean if s["tx_id"] in existing]
    if collisions:
        raise SagaError(
            f"step transactions already exist: {collisions}; "
            "transaction ids are never reused (aborted orphans "
            "included), retry with new step tx_ids"
        )
    created_steps: list[str] = []

    def abort_created_steps() -> list[str]:
        """Abort steps this call proposed; return ids it could not."""
        unaborted: list[str] = []
        for step_tx_id in created_steps:
            try:
                current = tx.get_transaction(w, step_tx_id)
                if current.get("status") == tx.PROPOSED:
                    # No registry gate for cleanup: the actor was
                    # already PROPOSE-gated and created this step
                    # in this call, while abort demands APPROVE.
                    # Gating cleanup on APPROVE orphaned proposed
                    # steps for every propose-only creator.
                    tx.abort(
                        w,
                        step_tx_id,
                        actor=actor,
                        reason="saga creation failed; orphan cleanup",
                    )
                elif current.get("status") != tx.ABORTED:
                    unaborted.append(step_tx_id)
            except Exception:  # noqa: BLE001 - cleanup failure is reported
                unaborted.append(step_tx_id)
        return unaborted

    try:
        for i, step in enumerate(clean):
            payload = dict(step["payload"])
            payload["saga_id"] = saga_id
            payload["step_index"] = i
            tx.propose(
                w, step["tx_id"], step["kind"], payload, actor=actor, registry=registry
            )
            created_steps.append(step["tx_id"])
        record: dict[str, Any] = {
            "saga_id": saga_id,
            "actor": actor,
            "steps": clean,
            "created_at": time.time(),
            "compensating": False,
        }
        key_override: str | None = None
        for _ in range(8):
            doc, version = w.read()
            records = _records(doc)
            if saga_id in records:
                raise SagaError(f"saga {saga_id!r} already exists")
            new_doc = dict(doc)
            new_doc[SAGA_KEY] = {**records, saga_id: record}
            try:
                seq = w.update(
                    new_doc,
                    actor=actor,
                    note=f"create saga {saga_id}",
                    expected_version=version,
                    idempotency_key=_derived_key(key_override or f"saga:{saga_id}:created"),
                    _allow_reserved={SAGA_KEY},
                )
            except IdempotencyConflictError:
                key_override = f"saga:{saga_id}:created:retry:{uuid.uuid4().hex}"
                continue
            except ConflictError:
                continue
            if seq <= version:
                # Deterministic-key replay whose record is not in the
                # document (wipe or squat): retry incarnation-unique
                # instead of reporting a creation that never landed.
                if _records(w.state()).get(saga_id) == record:
                    return _deepcopy_state(record)
                key_override = f"saga:{saga_id}:created:retry:{uuid.uuid4().hex}"
                continue
            return _deepcopy_state(record)
        raise SagaError(f"saga {saga_id!r} stayed contended")
    except Exception as exc:
        # A concurrent create with the same saga_id, or a step id
        # collision midway, must not orphan this call's steps in
        # proposed, where someone could execute work no saga
        # record governs.
        unaborted = abort_created_steps()
        if unaborted and isinstance(exc, (SagaError, tx.TransactionError)):
            raise type(exc)(
                f"{exc}; orphan cleanup could not abort {unaborted}"
            ) from exc
        raise


def _validate_saga_record(record: Any, saga_id: str) -> dict[str, Any]:
    """Shape-check a stored saga; malformed means SagaError.

    Stored records can be hand-edited or partially restored.
    saga_status used to crash with raw KeyError or TypeError on
    steps="nope" or a step without tx_id, hiding which saga was
    bad. Legitimate records always carry this shape.
    """
    if not isinstance(record, dict):
        raise SagaError(f"saga {saga_id!r} record is malformed: not a mapping")
    problems: list[str] = []
    unknown = set(record) - {
        "saga_id", "actor", "steps", "created_at", "compensating",
        "compensators",
    }
    if unknown:
        problems.append(f"unknown fields {sorted(unknown, key=str)}")
    try:
        _require_canonical(saga_id, "saga_id")
    except ValueError:
        problems.append("saga_id must be a canonical string")
    if record.get("saga_id") != saga_id:
        problems.append("saga_id does not match its record key")
    try:
        _require_canonical(record.get("actor"), "actor")
    except ValueError:
        problems.append("actor must be a canonical string")
    if not isinstance(record.get("compensating"), bool):
        problems.append("compensating must be a bool")
    compensators = record.get("compensators")
    if compensators is not None:
        if not isinstance(compensators, list):
            problems.append("compensators must be a list of actor strings")
        else:
            # Compensator identities under the same canonical
            # policy as every other actor string, no duplicates:
            # padded/zero-width names are second identities.
            seen_compensators: set[str] = set()
            for entry in compensators:
                try:
                    canonical = _require_canonical(entry, "compensator")
                except ValueError:
                    problems.append(
                        "compensators must be canonical actor strings"
                    )
                    break
                if canonical in seen_compensators:
                    problems.append("compensators must not repeat")
                    break
                seen_compensators.add(canonical)
    created = record.get("created_at")
    if (
        isinstance(created, bool)
        or not isinstance(created, (int, float))
        or (isinstance(created, float) and not math.isfinite(created))
        or created < 0
    ):
        problems.append("created_at must be a finite nonnegative number")
    steps = record.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append("steps must be a non-empty list")
    else:
        try:
            _validate_steps(steps, stored=True)
        except (TypeError, ValueError) as exc:
            problems.append(f"steps are malformed: {exc}")
    if problems:
        raise SagaError(f"saga {saga_id!r} record is malformed: " + "; ".join(problems))
    return record


def _validate_tx_record(
    record: Any, tx_id: str, saga_id: str, role: str
) -> dict[str, Any]:
    """Shape and consistency check for a step or compensation record.

    Saga readers used to trust the stored transaction records raw:
    a step hand-edited to status committed with no receipt read as
    a completed saga, a minimal forged compensation read as
    compensated, and an unhashable status crashed the reader with
    a raw TypeError. The transaction layer already refuses to
    verify or commit such records; saga reads now fail closed the
    same way, with SagaError naming the saga and record.

    Beyond the transaction shape check, the record must be
    internally consistent: history is a legal transition chain
    ending at the claimed status, the transition counter matches
    it, and the receipt agrees with the status (observed, verified,
    and committed records carry a receipt proven to belong to
    this transaction; a receipt on a proposed, authorized,
    executing, or aborted record means the external action
    happened and the status is hiding it). A record forged with a
    fully consistent shape, history, and receipt is
    indistinguishable from a real one without signatures; that is
    a documented limit, not a claim this check can make.
    """
    try:
        tx._validate_record(record, tx_id)
    except tx.TransactionError as exc:
        raise SagaError(
            f"saga {saga_id!r} {role} transaction {tx_id!r} record is malformed: {exc}"
        ) from exc
    problems: list[str] = []
    try:
        tx._validate_payload_semantics(record["payload"])
    except (TypeError, ValueError) as exc:
        problems.append(f"payload semantics are malformed: {exc}")
    for field_name in ("created_at", "updated_at"):
        value = record.get(field_name)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            problems.append(f"{field_name} must be a finite number")
    history = record["history"]
    if not history:
        problems.append("history must not be empty")
    else:
        previous_to: Any = None
        for index, entry in enumerate(history):
            from_status, to_status = entry.get("from"), entry.get("to")
            at = entry.get("at")
            if index == 0:
                if from_status is not None or to_status != tx.PROPOSED:
                    problems.append("history must start with the proposed transition")
            elif from_status != previous_to:
                problems.append(f"history entry {index} does not chain")
            elif (
                not isinstance(from_status, str)
                or not isinstance(to_status, str)
                or from_status not in tx._TRANSITIONS
                or to_status not in tx._TRANSITIONS[from_status]
            ):
                problems.append(f"history entry {index} is not a legal transition")
            if not isinstance(to_status, str) or to_status not in tx._TRANSITIONS:
                problems.append(f"history entry {index} has an unknown status")
            try:
                _require_canonical(entry.get("actor"), "history actor")
            except ValueError:
                problems.append(f"history entry {index} actor is malformed")
            if (
                isinstance(at, bool)
                or not isinstance(at, (int, float))
                or (isinstance(at, float) and not math.isfinite(at))
            ):
                problems.append(f"history entry {index} at is malformed")
            previous_to = to_status
        if previous_to != record["status"]:
            problems.append("history does not end at the claimed status")
        if record["transitions"] != len(history) - 1:
            problems.append("transitions does not match history length")
    status = record["status"]
    receipt = record.get("receipt")
    if status in (tx.OBSERVED, tx.VERIFIED, tx.COMMITTED) or (
        status == tx.NEEDS_REVIEW and receipt is not None
    ):
        try:
            tx._validate_stored_receipt(record)
        except tx.TransactionError as exc:
            problems.append(str(exc))
    elif receipt is not None:
        problems.append(
            f"status {status!r} carries a receipt; the external "
            "action happened and the status hides it"
        )
    if problems:
        raise SagaError(
            f"saga {saga_id!r} {role} transaction {tx_id!r} "
            "record is malformed: " + "; ".join(problems)
        )
    return record


def get_saga(world: World | str, saga_id: str) -> dict[str, Any]:
    """Return a copy of one saga record. KeyError if unknown."""
    saga_id = _require_canonical(saga_id, "saga_id")
    w = world if isinstance(world, World) else World(world)
    records = _records(w.state())
    try:
        record = records[saga_id]
    except KeyError:
        raise KeyError(f"unknown saga {saga_id!r}") from None
    return _deepcopy_state(_validate_saga_record(record, saga_id))


def _step_records(world: World, saga: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Live step transaction records by tx_id; missing is SagaError.

    Each record is validated and bound to its declared step: the
    kind must match, the payload must carry this saga's markers
    for this step index, and every declared payload field must
    still hold its declared value. A committed record for a
    different kind or amount is not this step completing. Extra
    payload keys are tolerated for legacy records (a stored step
    carrying a compensates marker still loads; it is excluded
    from compensation matching by tx_id), except undeclared
    policy fields (requires_approval, max_attempts), which are
    malformed: they would silently change authorization and
    retry behavior the saga never declared.
    """
    records: dict[str, dict[str, Any]] = {}
    for index, step in enumerate(saga["steps"]):
        try:
            record = tx.get_transaction(world, step["tx_id"])
        except KeyError:
            raise SagaError(
                f"saga {saga['saga_id']!r} step transaction "
                f"{step['tx_id']!r} is missing"
            ) from None
        _validate_tx_record(record, step["tx_id"], saga["saga_id"], "step")
        problems: list[str] = []
        if record["actor"] != saga["actor"]:
            # create_saga proposes every step as the saga actor;
            # renaming either side passed, breaking attribution.
            problems.append("step actor does not match saga actor")
        if record["kind"] != step["kind"]:
            problems.append(
                f"kind {record['kind']!r} does not match declared "
                f"step kind {step['kind']!r}"
            )
        payload = record["payload"]
        if payload.get("saga_id") != saga["saga_id"]:
            problems.append("payload saga_id does not match this saga")
        step_index = payload.get("step_index")
        if (
            isinstance(step_index, bool)
            or not isinstance(step_index, int)
            or step_index != index
        ):
            problems.append("payload step_index does not match this step")
        for policy_field in ("requires_approval", "max_attempts"):
            if policy_field in payload and policy_field not in step["payload"]:
                # Extra keys are tolerated for legacy records, but
                # policy fields change authorization and retry
                # behavior; an undeclared one is injected policy,
                # not legacy data.
                problems.append(
                    f"payload carries undeclared policy field {policy_field!r}"
                )
        for key, declared in step["payload"].items():
            if key not in payload:
                problems.append(f"payload is missing declared field {key!r}")
                continue
            try:
                matches = tx._canonical_json({key: payload[key]}) == tx._canonical_json(
                    {key: declared}
                )
            except (TypeError, ValueError):
                matches = False
            if not matches:
                problems.append(
                    f"payload field {key!r} does not match its declared value"
                )
        if problems:
            raise SagaError(
                f"saga {saga['saga_id']!r} step transaction "
                f"{step['tx_id']!r} record is malformed: " + "; ".join(problems)
            )
        records[step["tx_id"]] = record
    return records


def saga_status(world: World | str, saga_id: str) -> dict[str, Any]:
    """Derive saga state from its step transactions' live statuses.

    ``compensated`` is strict: every executed step (including a
    needs_review step carrying a receipt) has a committed
    compensation, no executed step is uncompensatable, and no
    duplicate compensation is still live. Anything short of that
    is compensating, needs_compensation, or compensation_blocked,
    never a silent compensated.
    """
    w = world if isinstance(world, World) else World(world)
    saga = get_saga(w, saga_id)
    records = _step_records(w, saga)
    completed, failed, pending = [], [], []
    for step in saga["steps"]:
        status = records[step["tx_id"]].get("status")
        if status == tx.COMMITTED:
            completed.append(step["tx_id"])
        elif status in _FAILED:
            failed.append(step["tx_id"])
        else:
            pending.append(step["tx_id"])
    executed = [step for step in saga["steps"] if _executed(records[step["tx_id"]])]
    uncompensatable = [
        step["tx_id"]
        for step in executed
        if step.get("compensation") is None
        and not _recovered_after_compensation(w, saga, step, records[step["tx_id"]])
    ]
    needs_undo = bool(executed)
    inflight, committed_comp = _compensation_activity(w, saga)
    progressing = _compensation_progressing(w, saga)
    blocked = _compensation_blocked(w, saga, records)
    done = _compensation_done(w, saga, records)
    if len(completed) == len(saga["steps"]):
        if inflight and blocked:
            # A compensation stuck in needs_review cannot progress
            # without a human verdict; plan_compensation already
            # names it blocked, so status must not promise
            # compensating forever.
            overall = "compensation_blocked"
        elif inflight:
            overall = "compensating"
        elif committed_comp and done:
            overall = "compensated"
        elif committed_comp and blocked:
            overall = "compensation_blocked"
        elif committed_comp:
            overall = "needs_compensation"
        else:
            overall = "completed"
    elif (
        failed
        and needs_undo
        and done
        and any(
            records[step["tx_id"]].get("status") not in (tx.COMMITTED, *_FAILED)
            and not _executed(records[step["tx_id"]])
            for step in saga["steps"]
        )
    ):
        # Every executed step is undone, but an unsettled step
        # (proposed, authorized, executing) may yet execute and
        # need undoing itself, so compensated would be a claim
        # the saga cannot make yet. An observed step already
        # compensated is settled and does not block.
        overall = "compensating"
    elif failed and needs_undo and done:
        # Derive from the compensation transactions themselves: a
        # correct compensation committed manually (flag never set,
        # begin_compensation a no-op) is compensated, not
        # needs_compensation forever.
        overall = "compensated"
    elif failed and needs_undo and progressing:
        overall = "compensating"
    elif failed and needs_undo and blocked:
        # An executed step cannot be undone, or its compensation
        # executed and failed verification: no new compensation
        # transaction can fix that, so name it blocked instead of
        # compensating forever. Re-verifying the compensation or
        # resolving the step is the human path out.
        overall = "compensation_blocked"
    elif failed and needs_undo and (inflight or committed_comp):
        overall = "compensating"
    elif failed and needs_undo:
        overall = "needs_compensation"
    elif any(_unknown_outcome(records[step["tx_id"]]) for step in saga["steps"]):
        # A begun attempt with no receipt may have executed;
        # plain failed or active would claim it did not.
        overall = "compensation_blocked"
    elif inflight:
        # A live compensation is visible even when no executed
        # step needs undoing (a manual compensation for a step
        # that never executed can still refund money that never
        # moved). Plain failed or active would hide it.
        overall = "compensating"
    elif committed_comp and not needs_undo:
        # A compensation committed although nothing executed:
        # a refund without a charge. No new transaction fixes
        # that; a human verdict is the path out.
        overall = "compensation_blocked"
    elif committed_comp and done:
        # Every executed step is undone but the saga neither
        # failed nor completed: unsettled steps may yet execute
        # and need undoing, so this is still compensating, not
        # active work proceeding as if nothing was rolled back.
        overall = "compensating"
    elif committed_comp and blocked:
        overall = "compensation_blocked"
    elif committed_comp:
        overall = "needs_compensation"
    elif failed:
        overall = "failed"
    else:
        overall = "active"
    return {
        "saga_id": saga_id,
        "overall": overall,
        "completed": completed,
        "failed": failed,
        "pending": pending,
        # Mirror the plan gate: name uncompensatable steps when
        # a step failed or compensation is under way, so status
        # and plan never disagree about the same saga.
        "uncompensatable": uncompensatable
        if failed or inflight or committed_comp
        else [],
    }


def _step_tx_ids(saga: dict[str, Any]) -> frozenset[str]:
    return frozenset(step["tx_id"] for step in saga["steps"])


def _compensator_actors(saga: dict[str, Any]) -> frozenset[str]:
    """Actors whose compensations count for this saga."""
    recorded = saga.get("compensators")
    actors = {saga["actor"]}
    if isinstance(recorded, list):
        actors.update(a for a in recorded if isinstance(a, str))
    return frozenset(actors)


def _compensation_records(
    world: World,
    saga: dict[str, Any],
    step: dict[str, Any],
    exclude_tx_ids: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Valid compensations for one step: markers AND declared kind.

    A transaction that merely carries the saga markers with an
    unrelated kind is a squat, not a compensation; counting it
    blocked compensation forever. Squats are reported separately
    by :func:`_squatted_compensations`. A record that matches the
    declared kind and payload exactly is claiming to be the
    compensation, so it is fully validated: a minimal forged
    record claiming committed, or one whose tx_id field differs
    from its record key, raises SagaError instead of reading as
    compensated.
    """
    compensation = step.get("compensation")
    if compensation is None:
        return []
    declared = {
        **compensation.get("payload", {}),
        "saga_id": saga["saga_id"],
        "compensates": step["tx_id"],
    }
    out = []
    for key, record in _marker_records(
        world, saga["saga_id"], step["tx_id"]
    ):
        if key in exclude_tx_ids:
            # The saga's own step transaction is never its
            # compensation, however its payload is shaped.
            continue
        if record.get("kind") != compensation.get("kind"):
            continue
        actor = record.get("actor")
        if (
            isinstance(actor, str)
            and actor
            and actor not in _compensator_actors(saga)
        ):
            # A compensation counts only from the saga actor or
            # an actor recorded by begin_compensation. Anyone
            # else's exact copy is a plant/squat: counting it let
            # a planted compensation open rollback of a completed
            # saga and read as compensated on a failed one. A
            # record with no usable actor is malformed, not a
            # squat: it falls through to validation and raises.
            continue
        payload = record.get("payload")
        # Payload minus markers must equal the declared payload:
        # a same-kind squat refunding $1 for a declared $100 is
        # not a compensation and must not block the real one.
        # Canonical JSON keeps 1, True, and 1.0 distinct.
        if not isinstance(payload, dict):
            continue
        try:
            matches = tx._canonical_json(payload) == tx._canonical_json(declared)
        except (TypeError, ValueError):
            # A marker record whose payload cannot be canonicalized
            # (huge int, non-JSON value in a tampered record) is a
            # squat, not a crash for every saga read.
            matches = False
        if matches:
            _validate_tx_record(
                record, key, saga["saga_id"], "compensation"
            )
            out.append(record)
    return out


def _marker_records(
    world: World, saga_id: str, step_tx_id: str
) -> list[tuple[str, dict[str, Any]]]:
    """Marker-carrying transaction records with their record keys.

    Keys are kept because identity is the key: a record whose
    tx_id field is a list, or names a different transaction, must
    neither crash the reader on an unhashable lookup nor count
    as a compensation under a name it does not hold.
    """
    try:
        records = tx._records(world.state())
    except tx.TransactionError as exc:
        raise SagaError(f"saga {saga_id!r} cannot read transactions: {exc}") from exc
    out = []
    for key in sorted(records):
        record = records[key]
        if not isinstance(record, dict):
            continue
        payload = record.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("saga_id") == saga_id
            and payload.get("compensates") == step_tx_id
        ):
            out.append((key, record))
    return out


def _squatted_compensations(
    world: World,
    saga: dict[str, Any],
    step: dict[str, Any],
    exclude_tx_ids: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    compensation = step.get("compensation")
    if compensation is None:
        return []
    valid_keys = {
        record["tx_id"]
        for record in _compensation_records(world, saga, step, exclude_tx_ids)
    }
    return [
        record
        for key, record in _marker_records(world, saga["saga_id"], step["tx_id"])
        if key not in valid_keys and key not in exclude_tx_ids
    ]


def _compensation_activity(world: World, saga: dict[str, Any]) -> tuple[bool, bool]:
    """(any valid compensation in flight, any committed)."""
    inflight = False
    committed = False
    for step in saga["steps"]:
        for record in _compensation_records(world, saga, step, _step_tx_ids(saga)):
            if record.get("status") == tx.COMMITTED:
                committed = True
            elif record.get("status") != tx.ABORTED:
                inflight = True
    return inflight, committed


def _commit_time(record: dict[str, Any]) -> float | None:
    times = [
        entry["at"]
        for entry in record.get("history", [])
        if isinstance(entry, dict)
        and entry.get("to") == tx.COMMITTED
        and isinstance(entry.get("at"), (int, float))
        and not isinstance(entry.get("at"), bool)
    ]
    return max(times) if times else None


def _recovered_after_compensation(
    world: World,
    saga: dict[str, Any],
    step: dict[str, Any],
    record: dict[str, Any],
) -> bool:
    """A failed step that later succeeded once compensation landed.

    The saga resolved: the step that triggered compensation
    recovered and committed after another step's compensation
    committed, so demanding a compensation for the recovered step
    too would undo the successful outcome. Timing matters: a step
    that recovered before any compensation committed is ordinary
    completed work and still needs undoing if the saga then fails.
    """
    if record.get("status") != tx.COMMITTED:
        return False
    # The exemption is for a saga that resolved. If another step
    # is terminally failed (aborted, or needs_review), the saga
    # failed and this step's executed work still needs undoing;
    # exempting it reported compensated with executed work
    # standing and no API path left to undo it.
    records = _step_records(world, saga)
    if any(
        other["tx_id"] != step["tx_id"]
        and records[other["tx_id"]].get("status") in _FAILED
        for other in saga["steps"]
    ):
        return False
    history = record.get("history", [])
    if not any(
        isinstance(entry, dict) and entry.get("to") in _FAILED for entry in history
    ):
        return False
    committed_at = _commit_time(record)
    if committed_at is None:
        return False
    for other in saga["steps"]:
        if other["tx_id"] == step["tx_id"]:
            continue
        for comp in _compensation_records(
            world, saga, other, _step_tx_ids(saga)
        ):
            if comp.get("status") != tx.COMMITTED:
                continue
            comp_at = _commit_time(comp)
            if comp_at is not None and comp_at < committed_at:
                return True
    return False


def _compensation_under_way(world: World, saga: dict[str, Any]) -> bool:
    """Compensation genuinely in progress, for plan and begin gates.

    A live or committed compensation counts. An aborted-only
    compensation and the compensating flag do not: after the
    failed step recovers and the saga completes, that stale
    residue must not revive a rollback nobody asked for. While a
    step remains failed, the failed gate alone lets an aborted
    compensation be retried.
    """
    return any(
        record.get("status") != tx.ABORTED
        for step in saga["steps"]
        for record in _compensation_records(world, saga, step, _step_tx_ids(saga))
    )


def _live_compensations(
    world: World, saga: dict[str, Any], step: dict[str, Any]
) -> list[dict[str, Any]]:
    return [
        record
        for record in _compensation_records(world, saga, step, _step_tx_ids(saga))
        if record.get("status") not in (tx.ABORTED, tx.COMMITTED)
    ]


def _compensation_progressing(world: World, saga: dict[str, Any]) -> bool:
    """A live compensation that can still move without a human verdict."""
    progressing = {tx.PROPOSED, tx.AUTHORIZED, tx.EXECUTING, tx.OBSERVED, tx.VERIFIED}
    return any(
        record.get("status") in progressing
        for step in saga["steps"]
        for record in _live_compensations(world, saga, step)
    )


def _anomalous_compensation(
    world: World,
    saga: dict[str, Any],
    step_records: dict[str, dict[str, Any]],
) -> bool:
    """A review or committed compensation for a step that never ran.

    A refund without a charge, or one stuck in review that may
    still land: no status claim (compensated, completed, active,
    failed) may hide it, and no new compensation transaction
    fixes it. A merely live compensation is not anomalous here;
    it already surfaces as compensating while it can still move.
    """
    return any(
        not _executed(step_records[step["tx_id"]])
        and any(
            record.get("status") in (tx.NEEDS_REVIEW, tx.COMMITTED)
            for record in _compensation_records(world, saga, step, _step_tx_ids(saga))
        )
        for step in saga["steps"]
    )


def _duplicate_committed_compensation(world: World, saga: dict[str, Any]) -> bool:
    """More than one committed compensation for a single step.

    A double refund is not a clean compensated saga, however
    exact each compensation was. No new transaction fixes it;
    a human verdict is the path out.
    """
    return any(
        sum(
            1
            for record in _compensation_records(world, saga, step, _step_tx_ids(saga))
            if record.get("status") == tx.COMMITTED
        )
        > 1
        for step in saga["steps"]
    )


def _compensation_blocked(
    world: World,
    saga: dict[str, Any],
    step_records: dict[str, dict[str, Any]],
) -> bool:
    """Executed work that no new compensation transaction can undo.

    Either the step declared no compensation, or its compensation
    landed in needs_review (with a receipt it may already have
    refunded; without one a human must still release or abort
    it): planning a second compensation could refund twice, so
    the saga is blocked on a human verdict, matching the blocked
    naming in plan_compensation, never compensating forever. An
    anomalous compensation for a step that never executed blocks
    the same way.
    """
    if _anomalous_compensation(world, saga, step_records):
        return True
    if _duplicate_committed_compensation(world, saga):
        return True
    if any(_unknown_outcome(step_records[step["tx_id"]]) for step in saga["steps"]):
        return True
    for step in saga["steps"]:
        if not _executed(step_records[step["tx_id"]]):
            continue
        if _recovered_after_compensation(
            world, saga, step, step_records[step["tx_id"]]
        ):
            continue
        if step.get("compensation") is None:
            return True
        if any(
            record.get("status") == tx.NEEDS_REVIEW
            for record in _compensation_records(world, saga, step, _step_tx_ids(saga))
        ):
            return True
    return False


def _compensation_done(
    world: World,
    saga: dict[str, Any],
    step_records: dict[str, dict[str, Any]],
) -> bool:
    """Strictly compensated: every executed step undone, none live.

    An executed uncompensatable step, an executed needs_review
    step without a committed compensation, or a duplicate live
    compensation that could still execute all mean not done. So
    does an anomalous review or committed compensation for a
    step that never executed.
    """
    if _anomalous_compensation(world, saga, step_records):
        return False
    if _duplicate_committed_compensation(world, saga):
        return False
    if any(_unknown_outcome(step_records[step["tx_id"]]) for step in saga["steps"]):
        return False
    if any(_live_compensations(world, saga, step) for step in saga["steps"]):
        # A live compensation anywhere, including one for a step
        # that never executed, may still execute; the done branch
        # in saga_status precedes the progressing branch, so done
        # itself must refuse while anything is live.
        return False
    saw_executed = False
    for step in saga["steps"]:
        if not _executed(step_records[step["tx_id"]]):
            continue
        saw_executed = True
        if _recovered_after_compensation(
            world, saga, step, step_records[step["tx_id"]]
        ):
            # Recovered steps need no undo, and recovery itself
            # required another step's compensation to have
            # committed, so a saga whose executed steps all
            # recovered is done, not needs_compensation forever
            # with an empty plan.
            continue
        if step.get("compensation") is None:
            return False
        comps = _compensation_records(world, saga, step, _step_tx_ids(saga))
        if not any(c.get("status") == tx.COMMITTED for c in comps):
            return False
    return saw_executed


def _fresh_compensation_id(world: World, step_tx_id: str) -> str:
    existing = _existing_tx_ids(world)
    base = f"{step_tx_id}:compensate"
    if base not in existing:
        return base
    n = 2
    while f"{base}:{n}" in existing:
        n += 1
    return f"{base}:{n}"


def _unsettled_steps(
    saga: dict[str, Any], records: dict[str, dict[str, Any]]
) -> list[str]:
    """Proposed/authorized steps that could still execute.

    Compensation runs in reverse step order. Beginning it while
    a step is still proposed or authorized lets that step execute
    after earlier steps were already undone, so its own undo
    would land out of order (or never, if nobody replans). The
    step must settle first: execute, abort, or fail.
    """
    return [
        step["tx_id"]
        for step in saga["steps"]
        if records[step["tx_id"]].get("status") in (tx.PROPOSED, tx.AUTHORIZED)
    ]


def plan_compensation(world: World | str, saga_id: str) -> dict[str, Any]:
    """Reverse-order compensation plan for executed steps.

    Compensation exists to undo a failure: with no failed step
    (aborted or needs_review) and no compensation already under
    way, the plan is empty, so a completed or still-active saga
    never plans to undo itself. Executed steps need undoing:
    observed, verified, committed, and needs_review steps carrying
    a receipt. An executed step without a declared compensation
    is named in ``uncompensatable``. A step whose compensation is
    in flight, committed, duplicated live, or executed into
    needs_review is named in ``blocked`` when it needs a human
    verdict and is never replanned, so a second refund cannot be
    proposed while the first may already have happened. A
    compensation that was itself aborted, or whose conventional
    id was squatted by an unrelated transaction, is replanned
    under a fresh id instead of blocking forever.
    """
    saga_id = _require_canonical(saga_id, "saga_id")
    w = world if isinstance(world, World) else World(world)
    saga = get_saga(w, saga_id)
    records = _step_records(w, saga)
    failed = any(record.get("status") in _FAILED for record in records.values())
    under_way = _compensation_under_way(w, saga)
    if not failed and not under_way:
        return {"plan": [], "uncompensatable": [], "blocked": []}
    executing = [
        step["tx_id"]
        for step in saga["steps"]
        if records[step["tx_id"]].get("status") == tx.EXECUTING
        or _unknown_outcome(records[step["tx_id"]])
    ]
    if executing:
        # An executing step's outcome is unknown and it sits
        # later in reverse order than the steps before it:
        # compensating now could undo in the wrong order and
        # miss the executing step entirely if it lands. Wait
        # for reconciliation; name the blocker.
        return {
            "plan": [],
            "uncompensatable": [
                step["tx_id"]
                for step in saga["steps"]
                if _executed(records[step["tx_id"]])
                and step.get("compensation") is None
                and not _recovered_after_compensation(
                    w, saga, step, records[step["tx_id"]]
                )
            ],
            "blocked": executing,
        }
    unsettled = _unsettled_steps(saga, records)
    if unsettled:
        # Same reverse-order argument as an executing step: a
        # proposed or authorized step may still execute after
        # earlier compensations begin. Name it blocked; settle
        # it (execute, abort, or fail) before compensating.
        return {
            "plan": [],
            "uncompensatable": [
                step["tx_id"]
                for step in saga["steps"]
                if _executed(records[step["tx_id"]])
                and step.get("compensation") is None
                and not _recovered_after_compensation(
                    w, saga, step, records[step["tx_id"]]
                )
            ],
            "blocked": unsettled,
        }
    plan: list[dict[str, Any]] = []
    uncompensatable: list[str] = []
    blocked: list[str] = []
    for step in reversed(saga["steps"]):
        if not _executed(records[step["tx_id"]]):
            continue
        if _recovered_after_compensation(w, saga, step, records[step["tx_id"]]):
            continue
        compensation = step.get("compensation")
        if compensation is None:
            uncompensatable.append(step["tx_id"])
            continue
        comps = _compensation_records(w, saga, step, _step_tx_ids(saga))
        live = _live_compensations(w, saga, step)
        committed = any(c.get("status") == tx.COMMITTED for c in comps)
        if sum(1 for c in comps if c.get("status") == tx.COMMITTED) > 1:
            # A double refund is named blocked, never silently
            # treated as already undone.
            blocked.append(step["tx_id"])
            continue
        if committed and not live:
            # This step is already undone. A marker squat beside
            # the committed compensation does not make the saga
            # blocked after it compensated.
            continue
        review = any(c.get("status") == tx.NEEDS_REVIEW for c in comps)
        if _squatted_compensations(w, saga, step, _step_tx_ids(saga)):
            # Marker squat by an unrelated transaction: name it
            # blocked and still plan the real compensation under
            # a fresh id below.
            blocked.append(step["tx_id"])
        elif review or len(live) > 1 or (committed and live):
            # Executed into review, or a duplicate is still live:
            # a human resolves the existing compensation first.
            blocked.append(step["tx_id"])
        if any(c.get("status") != tx.ABORTED for c in comps):
            continue  # in flight or done; recomputing stays a no-op
        plan.append(
            {
                "for_tx_id": step["tx_id"],
                "compensation_tx_id": _fresh_compensation_id(w, step["tx_id"]),
                "kind": compensation["kind"],
                "payload": _deepcopy_state(compensation["payload"]),
            }
        )
    return {"plan": plan, "uncompensatable": uncompensatable, "blocked": blocked}


def _record_compensator(
    world: World, saga_id: str, actor: str
) -> dict[str, Any]:
    """Persist ``actor`` as an authorized compensator; return saga."""
    for _ in range(8):
        doc, version = world.read()
        records = _records(doc)
        if saga_id not in records:
            raise SagaError(f"saga {saga_id!r} disappeared")
        record = _deepcopy_state(
            _validate_saga_record(records[saga_id], saga_id)
        )
        compensators = record.get("compensators") or []
        if actor in compensators or actor == record["actor"]:
            return record
        record["compensators"] = [*compensators, actor]
        new_doc = dict(doc)
        new_doc[SAGA_KEY] = {**records, saga_id: record}
        try:
            world.update(
                new_doc,
                actor=actor,
                note=f"record compensator for saga {saga_id}",
                expected_version=version,
                idempotency_key=_derived_key(
                    f"saga:{saga_id}:compensator:{actor}:{version}"
                ),
                _allow_reserved={SAGA_KEY},
            )
            return record
        except ConflictError:
            continue
    raise SagaError(
        f"saga {saga_id!r} compensator record stayed contended"
    )


def begin_compensation(
    world: World | str,
    saga_id: str,
    *,
    actor: str,
    registry: ActorRegistry | None = None,
) -> list[str]:
    """Propose compensation transactions in plan order; return new ids.

    Refused when no step has failed and no compensation is under
    way: compensating a completed or still-active saga would undo
    work nobody asked to undo.
    Idempotent: a second call proposes nothing new, because the
    plan excludes steps whose compensation is already in flight.
    Raises SagaError naming any executing step: its outcome is
    unknown, compensation must wait for reconciliation, and a
    silent empty return would read as nothing left to do.
    """
    actor = _require_canonical(actor, "actor")
    saga_id = _require_canonical(saga_id, "saga_id")
    if registry is not None:
        registry.require(actor, Permission.PROPOSE)
    w = world if isinstance(world, World) else World(world)
    saga = get_saga(w, saga_id)
    records = _step_records(w, saga)
    failed = any(record.get("status") in _FAILED for record in records.values())
    under_way = _compensation_under_way(w, saga)
    if not failed and not under_way:
        raise SagaError(f"saga {saga_id!r} has no failed step; nothing to compensate")
    executing = [
        step["tx_id"]
        for step in saga["steps"]
        if records[step["tx_id"]].get("status") == tx.EXECUTING
        or _unknown_outcome(records[step["tx_id"]])
    ]
    if executing:
        raise SagaError(
            f"saga {saga_id!r} compensation blocked by executing "
            f"step(s) {executing}; reconcile them first"
        )
    unsettled = _unsettled_steps(saga, records)
    if unsettled:
        raise SagaError(
            f"saga {saga_id!r} compensation blocked by unsettled "
            f"step(s) {unsettled}; a proposed or authorized step "
            "could still execute after earlier steps are undone, "
            "breaking reverse order; settle it first"
        )
    # Record who is authorized to compensate before proposing:
    # only the saga actor's and recorded compensators'
    # compensations count, so a planted exact copy by anyone
    # else stays a squat. Recording first also makes a crash
    # after proposing recoverable by the same actor's retry.
    saga = _record_compensator(w, saga_id, actor)
    plan = plan_compensation(w, saga_id)["plan"]
    steps_by_id = {step["tx_id"]: step for step in saga["steps"]}
    created: list[str] = []
    for entry in plan:
        payload = dict(entry["payload"])
        payload["saga_id"] = saga_id
        payload["compensates"] = entry["for_tx_id"]
        compensation_tx_id = entry["compensation_tx_id"]
        for _attempt in range(8):
            try:
                tx.propose(
                    w,
                    compensation_tx_id,
                    entry["kind"],
                    payload,
                    actor=actor,
                    registry=registry,
                )
            except tx.TransactionError as exc:
                # A concurrent begin may have created this exact
                # compensation after the plan was computed. If it
                # now exists as a valid, non-aborted compensation
                # for this step, it is already begun, not an
                # error. A valid but aborted one is retried under
                # a fresh id; an unrelated squat is a SagaError.
                # Fresh saga: a concurrent winner may have
                # recorded itself as compensator after our
                # snapshot; its compensation is already begun,
                # not a collision.
                fresh_saga = get_saga(w, saga_id)
                existing = [
                    record
                    for record in _compensation_records(
                        w,
                        fresh_saga,
                        steps_by_id[entry["for_tx_id"]],
                        _step_tx_ids(fresh_saga),
                    )
                    if record.get("tx_id") == compensation_tx_id
                ]
                if existing and existing[0].get("status") != tx.ABORTED:
                    break
                if existing:
                    compensation_tx_id = _fresh_compensation_id(w, entry["for_tx_id"])
                    continue
                raise SagaError(
                    f"saga {saga_id!r} compensation transaction "
                    f"{compensation_tx_id!r} collided with an "
                    "existing transaction that is not this compensation"
                ) from exc
            created.append(compensation_tx_id)
            # The plan was computed before proposing; a concurrent
            # recovery can complete the saga during propose, and
            # the compensation then sits proposed against a
            # completed saga, ready for a caller to refund work
            # that succeeded. Revalidate: if no step is failed
            # any more, abort what was just created and refuse.
            fresh_records = _step_records(w, get_saga(w, saga_id))
            if not any(
                record.get("status") in _FAILED for record in fresh_records.values()
            ):
                unaborted = []
                for created_id in created:
                    try:
                        tx.abort(
                            w,
                            created_id,
                            actor=actor,
                            reason=(
                                "saga recovered during begin_compensation; stale plan"
                            ),
                            registry=registry,
                        )
                    except Exception:  # noqa: BLE001 - named in the error below
                        unaborted.append(created_id)
                raise SagaError(
                    f"saga {saga_id!r} recovered during "
                    "begin_compensation; compensation aborted"
                    + (
                        f"; could not abort {unaborted}, abort them "
                        "before executing anything"
                        if unaborted
                        else ""
                    )
                )
            break
        else:
            raise SagaError(
                f"saga {saga_id!r} compensation for "
                f"{entry['for_tx_id']!r} stayed contended"
            )
    # Set the flag also when compensation transactions already
    # exist (crash after proposing, before the flag write): a
    # second begin proposes nothing, but the flag must still land.
    fresh_saga = get_saga(w, saga_id)
    has_activity = any(
        _compensation_records(
            w, fresh_saga, step, _step_tx_ids(fresh_saga)
        )
        for step in fresh_saga["steps"]
    )
    if created or has_activity:
        key_override = None
        flag_landed = False
        last_conflict: ConflictError | None = None
        for _ in range(8):
            doc, version = w.read()
            records = _records(doc)
            if saga_id not in records:
                raise SagaError(f"saga {saga_id!r} disappeared")
            record = _deepcopy_state(_validate_saga_record(records[saga_id], saga_id))
            if record.get("compensating") is True and not created:
                flag_landed = True
                break
            record["compensating"] = True
            new_doc = dict(doc)
            new_doc[SAGA_KEY] = {**records, saga_id: record}
            try:
                seq = w.update(
                    new_doc,
                    actor=actor,
                    note=f"begin compensation for saga {saga_id}",
                    expected_version=version,
                    idempotency_key=_derived_key(key_override or f"saga:{saga_id}:compensating"),
                    _allow_reserved={SAGA_KEY},
                )
            except IdempotencyConflictError:
                key_override = f"saga:{saga_id}:compensating:retry:{uuid.uuid4().hex}"
                continue
            except ConflictError as exc:
                last_conflict = exc
                continue
            if seq <= version:
                stored = _records(w.state()).get(saga_id)
                if isinstance(stored, dict) and stored.get("compensating") is True:
                    flag_landed = True
                    break
                key_override = f"saga:{saga_id}:compensating:retry:{uuid.uuid4().hex}"
                continue
            flag_landed = True
            break
        if not flag_landed:
            # Like every other write path, contention that never
            # resolves is an error the caller hears about, not a
            # silent return with the flag unset. The proposed
            # compensations stay; a retry lands the flag without
            # proposing duplicates.
            raise SagaError(
                f"saga {saga_id!r} compensating flag stayed contended after 8 attempts"
            ) from last_conflict
    return created
