"""Framework adapters: LangGraph-style checkpoints, Letta-style blocks.

Prompt 9 Priority 6 (framework interoperability), verified
against the real packages 2026-12-13 (langgraph 1.3.3,
letta-client 1.12.1; see docs/FRAMEWORK_CONFORMANCE.md). This
module stays dependency-free duck-typed storage over a
:class:`world.core.World`:

- :class:`LangGraphCheckpointer` is the storage layer under
  ``world.langgraph_saver.WorldCheckpointSaver``, the real
  ``BaseCheckpointSaver`` subclass a StateGraph accepts (the
  duck layer alone is rejected at compile). It stores each
  checkpoint and its pending writes as judged, hash-chained
  WORLD state instead of an opaque blob, with InMemorySaver
  write semantics and orphan writes held until their
  checkpoint lands.
- :class:`LettaMemoryAdapter` mirrors Letta core-memory blocks
  (label, value, character limit, plus the real BlockResponse
  identity fields preserved verbatim) with export/import in
  the plain dict shape, so blocks can move between a Letta
  agent and WORLD without either side importing the other.

The point of both: framework state lands in the ledger, where
invariants judge it, history records who wrote it, and a
continuation packet can carry it to a different framework or
model. Checkpoint and block payloads must be JSON-serializable
dicts/strings; WORLD rejects anything else at write time.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Iterator
from typing import Any

from .core import ConflictError, World, _deepcopy_state

__all__ = ["LangGraphCheckpointer", "LettaMemoryAdapter"]

_CHECKPOINT_KEY = "langgraph_checkpoints"
# Pending writes live beside the lineages under a key no thread
# id can collide with (ids never contain NUL): real LangGraph
# saves checkpoints on a background executor, so put_writes can
# arrive before its checkpoint put lands, and InMemorySaver
# holds such writes separately from checkpoint records.
_PENDING_KEY = "\x00pending_writes"
_BLOCK_KEY = "letta_memory_blocks"
# Sentinel distinguishing an omitted put_block argument (preserve
# the stored value) from an explicit None (clear it).
_UNSET: Any = object()
_MAX_WRITE_ATTEMPTS = 8
# Mirrors langgraph-checkpoint WRITES_IDX_MAP (4.3.2, inspected
# 2026-12-13): special channels take negative write indices and
# always overwrite; ordinary writes are first-write-wins per
# (task_id, idx) so a retried task cannot replace its first
# recorded write.
_WRITES_IDX_MAP = {
    "__error__": -1,
    "__scheduled__": -2,
    "__interrupt__": -3,
    "__resume__": -4,
}


def _strict_json_copy(value: Any, label: str) -> dict[str, Any]:
    """Strict JSON dict copy: no tuples, non-string keys, or NaN.

    Checkpoint payloads used to coerce silently on the way into
    the ledger, so the stored checkpoint differed from the one
    the caller handed over. Containers are read through unbound
    slots and scalars plainified in a single snapshot: iterating
    ``items()`` for validation and then re-reading through
    ``json.dumps`` let a lying subclass store a different value
    than the one validated, and duplicate plain keys (two keys
    with the same text under identity hashing) collapsed
    silently. Integers are capped at 4096 bits, matching the
    other modules, instead of dying on the digit limit.
    """
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be a dict")

    def snapshot(node: Any, depth: int, ancestors: frozenset[int]) -> Any:
        if isinstance(node, dict):
            if depth > 200:
                raise ValueError(f"{label} is nested too deeply to serialize")
            if id(node) in ancestors:
                raise ValueError(f"{label} must not contain cycles")
            out: dict[str, Any] = {}
            for key, item in dict.items(node):
                if not isinstance(key, str):
                    raise TypeError(f"{label} keys must be strings")
                plain_key = str.__str__(key)
                if plain_key in out:
                    raise ValueError(
                        f"{label} has duplicate key {plain_key!r}"
                    )
                out[plain_key] = snapshot(
                    item, depth + 1, ancestors | {id(node)}
                )
            return out
        if isinstance(node, list):
            if depth > 200:
                raise ValueError(f"{label} is nested too deeply to serialize")
            if id(node) in ancestors:
                raise ValueError(f"{label} must not contain cycles")
            return [
                snapshot(
                    list.__getitem__(node, i),
                    depth + 1,
                    ancestors | {id(node)},
                )
                for i in range(list.__len__(node))
            ]
        if isinstance(node, bool) or node is None:
            return node
        if isinstance(node, int):
            plain_int = int.__int__(node)
            if plain_int.bit_length() > 4096:
                raise ValueError(f"{label} integer is too large to represent")
            return plain_int
        if isinstance(node, float):
            plain_float = float.__float__(node)
            if not math.isfinite(plain_float):
                raise ValueError(f"{label} numbers must be finite")
            return plain_float
        if isinstance(node, str):
            return str.__str__(node)
        raise TypeError(
            f"{label} values must be JSON values, got {type(node).__name__}"
        )

    result: dict[str, Any] = snapshot(value, 0, frozenset())
    return result


SERDE_ENVELOPE_KEY = "__world_serde__"
_PLAIN_ESCAPE_TYPE = "__world_plain_json__"


def _is_serde_envelope(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {SERDE_ENVELOPE_KEY, "data"}
        and isinstance(value[SERDE_ENVELOPE_KEY], str)
        and isinstance(value["data"], str)
    )


def encode_channel_value(value: Any, serde: Any) -> Any:
    """Encode a channel value for ledger storage.

    Strict-JSON values store plain. A plain dict shaped exactly
    like the serde envelope is escaped as plain JSON, because
    storing it verbatim made decode silently transform it into
    the serde payload it happened to resemble. Anything strict
    JSON cannot represent goes through the framework serde.
    """
    import base64

    try:
        plain = _strict_json_copy({"value": value}, "value")["value"]
    except (TypeError, ValueError):
        type_name, payload = serde.dumps_typed(value)
        return {
            SERDE_ENVELOPE_KEY: type_name,
            "data": base64.b64encode(payload).decode("ascii"),
        }
    if _is_serde_envelope(plain):
        return {
            SERDE_ENVELOPE_KEY: _PLAIN_ESCAPE_TYPE,
            "data": base64.b64encode(
                json.dumps(plain, sort_keys=True).encode("utf-8")
            ).decode("ascii"),
        }
    return plain


def _decode_b64_canonical(data: str) -> bytes:
    """Base64 decode that rejects anything encode never emits.

    Bare ``b64decode`` ignores junk characters, so a tampered
    payload with a garbage suffix decoded as if clean.
    """
    import base64
    import binascii

    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("serde envelope data is not valid base64") from None
    if base64.b64encode(raw).decode("ascii") != data:
        raise ValueError("serde envelope data is not canonical base64")
    return raw


def decode_channel_value(value: Any, serde: Any) -> Any:
    """Inverse of :func:`encode_channel_value`."""
    if _is_serde_envelope(value):
        raw = _decode_b64_canonical(value["data"])
        if value[SERDE_ENVELOPE_KEY] == _PLAIN_ESCAPE_TYPE:
            # Strict JSON only: duplicate keys collapsed silently
            # and NaN decoded to a float encode can never produce.
            def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                out: dict[str, Any] = {}
                for key, item in pairs:
                    if key in out:
                        raise ValueError(f"duplicate key {key!r} in plain escape")
                    out[key] = item
                return out

            def reject_constant(name: str) -> Any:
                raise ValueError(f"non-JSON constant {name} in plain escape")

            decoded = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=reject_duplicates,
                parse_constant=reject_constant,
            )
            return _strict_json_copy({"value": decoded}, "value")["value"]
        return serde.loads_typed((value[SERDE_ENVELOPE_KEY], raw))
    return value


def _canonical(value: Any) -> str:
    """Type-strict identity: 1, True, and 1.0 are distinct."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _require_id(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    if not value:
        raise ValueError(f"{label} must be nonempty")
    if value != value.strip():
        # " t1 " was a separate thread and delete_thread(" t1 ")
        # silently no-opped against the stored "t1".
        raise ValueError(f"{label} must not have surrounding whitespace")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        # A surrogate id cannot be stored; it used to surface as a
        # misleading "note must not contain lone surrogates" from
        # the ledger write, naming the wrong field.
        raise ValueError(f"{label} must not contain lone surrogates") from None
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL")
    # Plain text only: a str subclass with identity hashing made
    # delete/get silently no-op against the stored plain key.
    return str.__str__(value)


def _require_actor(value: Any) -> str:
    """Adapter actor label: validated once, at construction.

    An int or empty actor used to pass construction and either
    fail at the first real write or, on a no-op delete, never
    fail at all, so the misconfiguration stayed invisible.
    """
    if not isinstance(value, str):
        raise TypeError(f"actor must be a string, got {type(value).__name__}")
    if not value.strip():
        raise ValueError("actor must be nonempty and non-blank")
    if "\x00" in value:
        raise ValueError("actor must not contain NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("actor must not contain lone surrogates") from None
    return str.__str__(value)


def _coerce_world(world: World | str) -> World:
    return world if isinstance(world, World) else World(world)


def _mutate_section(
    world: World,
    key: str,
    actor: str,
    note: str,
    change: Any,
) -> Any:
    """Read-modify-write one top-level section with OCC retry."""
    last_error: ConflictError | None = None
    for _ in range(_MAX_WRITE_ATTEMPTS):
        doc, version = world.read()
        section = doc.get(key, {})
        if not isinstance(section, dict):
            raise TypeError(f"document key {key!r} is not a mapping")
        new_section, result = change(_deepcopy_state(section))
        if _canonical(new_section) == _canonical(section):
            # No-op mutation (deleting what is absent, importing
            # identical blocks): writing would add a ledger version
            # that records no change and misleads history readers.
            return result
        new_doc = dict(doc)
        new_doc[key] = new_section
        try:
            world.update(new_doc, actor=actor, note=note, expected_version=version)
        except ConflictError as exc:
            last_error = exc
            continue
        return result
    raise ConflictError(
        f"section {key!r} stayed contended after {_MAX_WRITE_ATTEMPTS} attempts"
    ) from last_error


def _configurable(config: dict[str, Any]) -> dict[str, Any]:
    """The configurable mapping of a config, with clean type errors.

    A non-dict configurable used to raise a raw AttributeError from
    .get, and a non-dict config was silently treated as empty.
    """
    if not isinstance(config, dict):
        raise TypeError(f"config must be a dict, got {type(config).__name__}")
    configurable = config.get("configurable", {})
    if not isinstance(configurable, dict):
        raise TypeError(
            f"config configurable must be a dict, got {type(configurable).__name__}"
        )
    return configurable


def _thread_id(config: dict[str, Any]) -> str:
    thread_id = _configurable(config).get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("config must carry configurable.thread_id")
    return _require_id(thread_id, "thread_id")


def _checkpoint_ns(config: dict[str, Any]) -> str:
    """The config checkpoint namespace, defaulting to "".

    LangGraph configs carry ``checkpoint_ns`` alongside
    ``thread_id``; ignoring it merged every namespace of a
    thread into one lineage, so a subgraph checkpoint became
    the parent (and latest) of the main graph.
    """
    ns = _configurable(config).get("checkpoint_ns", "")
    if not isinstance(ns, str):
        raise TypeError(f"checkpoint_ns must be a string, got {type(ns).__name__}")
    if ns:
        return _require_id(ns, "checkpoint_ns")
    return ns


def _section_key(thread_id: str, checkpoint_ns: str) -> str:
    """Storage key for one (thread, namespace) lineage.

    The default namespace keeps the bare thread_id key existing
    worlds already store; a named namespace appends it after a
    NUL separator, which ids are validated to never contain.
    """
    return thread_id if not checkpoint_ns else f"{thread_id}\x00{checkpoint_ns}"


def _split_section_key(key: str) -> tuple[str, str]:
    thread_id, sep, checkpoint_ns = key.partition("\x00")
    return thread_id, checkpoint_ns if sep else ""


def _config_dict(
    thread_id: str, checkpoint_ns: str, checkpoint_id: Any
) -> dict[str, Any]:
    configurable: dict[str, Any] = {"thread_id": thread_id}
    if checkpoint_ns:
        configurable["checkpoint_ns"] = checkpoint_ns
    configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


def _effective_parents(records: list[dict[str, Any]]) -> dict[str, str | None]:
    """Recorded parent per checkpoint id, legacy records included.

    A legacy record without ``parent_checkpoint_id`` takes the
    previous record as its parent, the same rule get_tuple
    serves. Every lineage reader must use this map: the put
    path once read the raw field, so a legacy parent read as
    None, an identical re-put erased it, and re-putting an
    ancestor under its legacy descendant wrote a cycle that
    only the next read rejected.
    """
    parents: dict[str, str | None] = {}
    for index, record in enumerate(records):
        if "parent_checkpoint_id" in record:
            parents[record["checkpoint"]["id"]] = record["parent_checkpoint_id"]
        elif index > 0:
            parents[record["checkpoint"]["id"]] = records[index - 1]["checkpoint"]["id"]
        else:
            parents[record["checkpoint"]["id"]] = None
    return parents


def _validate_pending_writes(writes: Any, thread_id: str) -> list[dict[str, Any]]:
    """Stored pending writes must match what put_writes writes.

    A planted write with a mistyped task or channel used to be
    the only shape a reader could meet once pending writes
    exist; refuse corrupt state instead of serving it as the
    writes a resumed graph would replay.
    """
    if not isinstance(writes, list):
        raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
    seen: set[tuple[str, int]] = set()
    for write in writes:
        if not isinstance(write, dict) or set(write) != {
            "task_id",
            "channel",
            "value",
            "task_path",
            "idx",
        }:
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        try:
            _require_id(write["task_id"], "task_id")
            _require_id(write["channel"], "channel")
        except (TypeError, ValueError):
            raise TypeError(
                f"malformed checkpoint record in thread {thread_id!r}"
            ) from None
        if (
            not isinstance(write["task_path"], str)
            or isinstance(write["idx"], bool)
            or not isinstance(write["idx"], int)
        ):
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        # idx is derived from channel and position at write time;
        # a special channel carrying a nonnegative idx (or the
        # reverse) is not a write put_writes could have stored.
        special = _WRITES_IDX_MAP.get(write["channel"])
        if special is not None and write["idx"] != special:
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        if special is None and write["idx"] < 0:
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        key = (write["task_id"], write["idx"])
        if key in seen:
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        seen.add(key)
    return writes


def _merged_pending(
    record: dict[str, Any], pending: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Legacy in-record writes merged with the pending map bucket."""
    merged = list(record.get("pending_writes", []))
    if pending:
        _merge_writes(merged, _deepcopy_state(pending))
    return merged


def _pending_map(section: dict[str, Any]) -> dict[str, Any]:
    """Validated pending-writes map: lineage key to checkpoint id to writes."""
    pending = section.get(_PENDING_KEY, {})
    if not isinstance(pending, dict):
        raise TypeError("malformed pending writes in checkpoint section")
    for lineage_key, buckets in pending.items():
        thread_id, _ = _split_section_key(lineage_key)
        if not isinstance(buckets, dict):
            raise TypeError("malformed pending writes in checkpoint section")
        for checkpoint_id, writes in buckets.items():
            try:
                _require_id(checkpoint_id, "checkpoint id")
            except (TypeError, ValueError):
                raise TypeError(
                    "malformed pending writes in checkpoint section"
                ) from None
            _validate_pending_writes(writes, thread_id)
    return pending


def _merge_writes(
    existing: list[dict[str, Any]], prepared: list[dict[str, Any]]
) -> None:
    by_key = {(w["task_id"], w["idx"]): w for w in existing}
    for write in prepared:
        wkey = (write["task_id"], write["idx"])
        if write["idx"] >= 0 and wkey in by_key:
            continue
        if wkey in by_key:
            existing[existing.index(by_key[wkey])] = write
        else:
            existing.append(write)
        by_key[wkey] = write


def _validate_records(records: Any, thread_id: str) -> list[dict[str, Any]]:
    if not isinstance(records, list):
        raise TypeError(f"checkpoints for thread {thread_id!r} are not a list")
    seen_ids: set[str] = set()
    for record in records:
        if not isinstance(record, dict) or not isinstance(
            record.get("checkpoint"), dict
        ):
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        # Deeper shape: a record whose metadata, new_versions, or
        # parent is mistyped, or whose checkpoint has no usable
        # id, used to be served as-is (parent_config naming an
        # int, metadata silently defaulted), so lineage readers
        # trusted corrupt state. Legacy records may omit the
        # optional fields; present fields must be well-typed.
        checkpoint_id = record["checkpoint"].get("id")
        try:
            # Same id rules as the put path: a stored NUL or
            # surrogate id was listed as fact even though no config
            # can address it.
            _require_id(checkpoint_id, "checkpoint id")
        except (TypeError, ValueError):
            raise TypeError(
                f"malformed checkpoint record in thread {thread_id!r}"
            ) from None
        if checkpoint_id in seen_ids:
            raise TypeError(
                f"duplicate checkpoint id {checkpoint_id!r} in thread {thread_id!r}"
            )
        seen_ids.add(checkpoint_id)
        for field in ("metadata", "new_versions"):
            if field in record and not isinstance(record[field], dict):
                raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        if "pending_writes" in record:
            _validate_pending_writes(record["pending_writes"], thread_id)
        parent = record.get("parent_checkpoint_id")
        if parent is not None:
            try:
                _require_id(parent, "parent_checkpoint_id")
            except (TypeError, ValueError):
                raise TypeError(
                    f"malformed checkpoint record in thread {thread_id!r}"
                ) from None
    # Lineage must be real: the put path refuses self-parents,
    # ghost parents, and cycles, so a stored record carrying one
    # is corrupt state, not a lineage to serve. Legacy records
    # without the field take the previous record as parent.
    parents = _effective_parents(records)
    for checkpoint_id, parent in parents.items():
        if parent is not None and parent not in seen_ids:
            raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
        seen: set[str] = set()
        cursor: str | None = checkpoint_id
        while cursor is not None:
            if cursor in seen:
                raise TypeError(f"malformed checkpoint record in thread {thread_id!r}")
            seen.add(cursor)
            cursor = parents.get(cursor)
    return records


class LangGraphCheckpointer:
    """Duck-typed LangGraph checkpointer backed by WORLD state."""

    def __init__(self, world: World | str, *, actor: str = "langgraph-adapter"):
        self._world = _coerce_world(world)
        self._actor = _require_actor(actor)

    def put(
        self,
        config: dict[str, Any],
        checkpoint: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        new_versions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        thread_id = _thread_id(config)
        checkpoint_ns = _checkpoint_ns(config)
        if not isinstance(checkpoint, dict):
            raise TypeError("checkpoint must be a dict")
        # LangGraph checkpoint shape: malformed fields stored
        # verbatim splintered or crashed on resume, far from put.
        for field_name in (
            "channel_values", "channel_versions", "versions_seen",
        ):
            if field_name in checkpoint and not isinstance(
                checkpoint[field_name], dict
            ):
                raise TypeError(
                    f"checkpoint {field_name} must be a dict"
                )
        updated = checkpoint.get("updated_channels")
        if updated is not None and (
            isinstance(updated, (str, bytes))
            or not isinstance(updated, (list, tuple))
            or not all(isinstance(c, str) for c in updated)
        ):
            raise TypeError(
                "checkpoint updated_channels must be a list of "
                "channel names or None"
            )
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("metadata must be a dict or None")
        stored_versions = (
            _strict_json_copy(new_versions, "new_versions")
            if new_versions is not None
            else {}
        )
        # The parent is the checkpoint named in config, recorded
        # at put time. Deriving it from list position rewired
        # lineage whenever a branch was written after a sibling.
        config_parent = _configurable(config).get("checkpoint_id")
        if config_parent is not None:
            _require_id(config_parent, "config checkpoint_id")
        if isinstance(updated, tuple):
            # Some LangGraph versions hand back a tuple; normalize
            # the one field whose shape check allows it instead of
            # letting strict-JSON copy reject it generically.
            checkpoint = {**checkpoint, "updated_channels": list(updated)}
        stored = _strict_json_copy(checkpoint, "checkpoint")
        raw_id = stored.get("id")
        if raw_id is not None:
            _require_id(raw_id, "checkpoint id")
        checkpoint_id = raw_id or uuid.uuid4().hex
        if config_parent is not None and config_parent == checkpoint_id:
            raise ValueError("checkpoint cannot be its own parent")
        stored["id"] = checkpoint_id
        record = {
            "checkpoint": stored,
            "metadata": _strict_json_copy(metadata or {}, "metadata"),
            # new_versions was validated then discarded; store it so
            # get_tuple/list can return what the caller handed over.
            "new_versions": stored_versions,
            "parent_checkpoint_id": config_parent,
        }

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            # Reset per attempt: on an OCC retry this closure runs
            # again against fresh state, and a parent derived from
            # the first attempt's tip survived into a retry whose
            # lineage was empty, recording a ghost parent.
            record["parent_checkpoint_id"] = config_parent
            key = _section_key(thread_id, checkpoint_ns)
            records = _validate_records(section.setdefault(key, []), thread_id)
            if config_parent is not None and all(
                existing["checkpoint"].get("id") != config_parent
                for existing in records
            ):
                # A parent that does not exist in this thread is a
                # lineage lie; refuse instead of recording a ghost.
                raise ValueError(
                    f"parent checkpoint {config_parent!r} does not exist "
                    f"in thread {thread_id!r}"
                )
            # Effective parents, legacy records included: reading
            # the raw field made a legacy parent None here.
            parents = _effective_parents(records)
            if config_parent is not None:
                # Re-putting an ancestor with a descendant as its
                # parent creates a lineage cycle (a -> b -> a);
                # only the direct self-parent case was refused.
                seen: set[Any] = set()
                cursor: Any = config_parent
                while cursor is not None:
                    if cursor == checkpoint_id or cursor in seen:
                        raise ValueError(
                            "parent checkpoint would create a lineage cycle"
                        )
                    seen.add(cursor)
                    cursor = parents.get(cursor)
            for index, existing in enumerate(records):
                if existing["checkpoint"].get("id") == checkpoint_id:
                    # Re-put of an existing id updates in place.
                    # Moving it to the tip regressed latest and
                    # rewired parent lineage on an idempotent
                    # retry; identical content is a no-op the
                    # section guard turns into no ledger write.
                    # Without a config parent, keep the effective
                    # parent (legacy previous record included)
                    # rather than deriving or erasing one.
                    if config_parent is None:
                        record["parent_checkpoint_id"] = parents[checkpoint_id]
                    # A checkpoint re-put must not erase the
                    # pending writes recorded against it.
                    if "pending_writes" in existing:
                        record["pending_writes"] = existing["pending_writes"]
                    if (
                        _canonical(existing["checkpoint"])
                        == _canonical(record["checkpoint"])
                        and _canonical(existing.get("metadata", {}))
                        == _canonical(record["metadata"])
                        and _canonical(existing.get("new_versions", {}))
                        == _canonical(record["new_versions"])
                        and record["parent_checkpoint_id"] == parents[checkpoint_id]
                    ):
                        # Semantically identical re-put: leave the
                        # stored record (legacy shape included)
                        # untouched so no ledger version is written.
                        return section, None
                    records[index] = record
                    return section, None
            if config_parent is None and records:
                # No parent named: the previous tip is the parent,
                # recorded now so later branches cannot rewire it.
                record["parent_checkpoint_id"] = records[-1]["checkpoint"].get("id")
            records.append(record)
            return section, None

        _mutate_section(
            self._world,
            _CHECKPOINT_KEY,
            self._actor,
            f"langgraph checkpoint {checkpoint_id} thread {thread_id}",
            change,
        )
        return _config_dict(thread_id, checkpoint_ns, checkpoint_id)

    def put_writes(
        self,
        config: dict[str, Any],
        writes: Any,
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Store intermediate task writes against a checkpoint.

        Semantics mirror langgraph-checkpoint's InMemorySaver
        (4.3.2): ordinary writes are first-write-wins per
        (task_id, position), special channels in _WRITES_IDX_MAP
        always overwrite, and get_tuple serves the writes in
        (task_path, task_id, idx) order. Values must be strict
        JSON here; the real-package saver in
        world.langgraph_saver encodes non-JSON values through
        LangGraph serde before they reach this layer.
        """
        thread_id = _thread_id(config)
        checkpoint_ns = _checkpoint_ns(config)
        checkpoint_id = _configurable(config).get("checkpoint_id")
        if checkpoint_id is None:
            raise ValueError("config must carry configurable.checkpoint_id")
        checkpoint_id = _require_id(checkpoint_id, "config checkpoint_id")
        task_id = _require_id(task_id, "task_id")
        if not isinstance(task_path, str):
            raise TypeError(
                f"task_path must be a string, got {type(task_path).__name__}"
            )
        if "\x00" in task_path:
            raise ValueError("task_path must not contain NUL")
        try:
            task_path.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("task_path must not contain lone surrogates") from None
        if isinstance(writes, (str, bytes)) or not isinstance(writes, (list, tuple)):
            raise TypeError("writes must be a list of (channel, value) pairs")
        prepared: list[dict[str, Any]] = []
        for idx, write in enumerate(writes):
            if not isinstance(write, (list, tuple)) or len(write) != 2:
                raise TypeError("each write must be a (channel, value) pair")
            channel, value = write
            channel = _require_id(channel, "channel")
            copied = _strict_json_copy({"value": value}, "write value")["value"]
            prepared.append(
                {
                    "task_id": task_id,
                    "channel": channel,
                    "value": copied,
                    "task_path": task_path,
                    "idx": _WRITES_IDX_MAP.get(channel, idx),
                }
            )
        if not prepared:
            return

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            key = _section_key(thread_id, checkpoint_ns)
            if key in section:
                _validate_records(section[key], thread_id)
            pending = _pending_map(section)
            buckets = pending.setdefault(key, {})
            existing = buckets.setdefault(checkpoint_id, [])
            _merge_writes(existing, prepared)
            section[_PENDING_KEY] = pending
            return section, None

        _mutate_section(
            self._world,
            _CHECKPOINT_KEY,
            self._actor,
            f"langgraph writes {checkpoint_id} thread {thread_id} task {task_id}",
            change,
        )

    def _section(self) -> dict[str, Any]:
        section = self._world.state().get(_CHECKPOINT_KEY, {})
        if not isinstance(section, dict):
            raise TypeError(f"document key {_CHECKPOINT_KEY!r} is not a mapping")
        return section

    def _records(self, thread_id: str, checkpoint_ns: str = "") -> list[dict[str, Any]]:
        section = self._section()
        key = _section_key(thread_id, checkpoint_ns)
        return _validate_records(section.get(key, []), thread_id)

    def _tuple(
        self,
        thread_id: str,
        records: list[dict[str, Any]],
        index: int,
        checkpoint_ns: str = "",
        pending: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        record = records[index]
        checkpoint_id = record["checkpoint"].get("id")
        parent_id = record.get("parent_checkpoint_id")
        if "parent_checkpoint_id" not in record and index > 0:
            # Legacy record written before parents were recorded.
            parent_id = records[index - 1]["checkpoint"].get("id")
        parent_config = None
        if parent_id is not None:
            parent_config = _config_dict(thread_id, checkpoint_ns, parent_id)
        return {
            "config": _config_dict(thread_id, checkpoint_ns, checkpoint_id),
            "checkpoint": _deepcopy_state(record["checkpoint"]),
            "metadata": _deepcopy_state(record.get("metadata", {})),
            "new_versions": _deepcopy_state(record.get("new_versions", {})),
            "parent_config": parent_config,
            # writes_sort_key order (task_path, task_id, idx):
            # the order live execution applies a super-step, so a
            # resumed graph replays writes as they first ran.
            "pending_writes": [
                [write["task_id"], write["channel"], _deepcopy_state(write["value"])]
                for write in sorted(
                    _merged_pending(record, pending),
                    key=lambda w: (w["task_path"], w["task_id"], w["idx"]),
                )
            ],
        }

    def get_tuple(self, config: dict[str, Any]) -> dict[str, Any] | None:
        thread_id = _thread_id(config)
        checkpoint_ns = _checkpoint_ns(config)
        wanted = _configurable(config).get("checkpoint_id")
        if wanted is not None:
            # Validate before the empty-thread return: an invalid
            # id read as absent on an empty thread and raised on a
            # nonempty one.
            _require_id(wanted, "config checkpoint_id")
        section = self._section()
        key = _section_key(thread_id, checkpoint_ns)
        records = _validate_records(section.get(key, []), thread_id)
        if not records:
            return None
        buckets = _pending_map(section).get(key, {})

        def pending_for(index: int) -> list[dict[str, Any]]:
            return buckets.get(records[index]["checkpoint"]["id"], [])

        if wanted is None:
            index = len(records) - 1
            return self._tuple(
                thread_id, records, index, checkpoint_ns, pending_for(index)
            )
        for index, record in enumerate(records):
            if record["checkpoint"].get("id") == wanted:
                return self._tuple(
                    thread_id, records, index, checkpoint_ns, pending_for(index)
                )
        return None

    def list(
        self,
        config: dict[str, Any] | None = None,
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        # filter and before mirror BaseCheckpointSaver.list
        # (langgraph-checkpoint 4.3.2): filter is metadata
        # equality, before bounds checkpoint_id from above.
        # Comparison is type-strict via _canonical, so a filter
        # for True does not match stored 1.
        if filter is not None and not isinstance(filter, dict):
            raise TypeError("filter must be a dict or None")
        if filter is not None:
            # Validate values up front: NaN, huge ints, and
            # non-JSON objects reached _canonical during iteration
            # and raised raw json/interpreter errors naming
            # neither the filter nor the bad value.
            filter = _strict_json_copy(filter, "filter")
        before_id = None
        if before is not None:
            if not isinstance(before, dict):
                raise TypeError("before must be a config dict or None")
            before_id = _configurable(before).get("checkpoint_id")
            if before_id is not None:
                _require_id(before_id, "before checkpoint_id")
        # Validate eagerly: as a generator function, bad limits
        # and configs used to surface only on first iteration.
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise TypeError("limit must be a nonnegative int or None")
        # One snapshot at call time for both paths: lineages used
        # to be captured eagerly while records were read lazily
        # at iteration, so a listing created before a put mixed
        # the old thread set with the new checkpoints, a hybrid
        # state that never existed.
        section = self._world.state().get(_CHECKPOINT_KEY, {})
        if not isinstance(section, dict):
            # Same clean error as the per-thread path; a corrupt
            # section used to read as an empty listing here.
            raise TypeError(f"document key {_CHECKPOINT_KEY!r} is not a mapping")
        if config is None:
            lineages = []
            for key in sorted(section):
                if key == _PENDING_KEY:
                    continue
                thread_id, checkpoint_ns = _split_section_key(key)
                # A stored key no config can address (empty thread,
                # NUL inside the namespace, or a trailing separator
                # for the default namespace) was listed with a
                # config get_tuple then rejected. Reject it here,
                # under the same id rules as the config path.
                _require_id(thread_id, "thread_id")
                if "\x00" in key and not checkpoint_ns:
                    raise ValueError(
                        "checkpoint section key carries an empty namespace"
                    )
                if checkpoint_ns:
                    _require_id(checkpoint_ns, "checkpoint_ns")
                lineages.append((thread_id, checkpoint_ns))
        else:
            # A config checkpoint_id filters to that checkpoint,
            # as InMemorySaver.list does; an invalid one must not
            # read as a valid listing either.
            wanted = _configurable(config).get("checkpoint_id")
            if wanted is not None:
                _require_id(wanted, "config checkpoint_id")
            lineages = [(_thread_id(config), _checkpoint_ns(config))]

        wanted_id = None
        if config is not None:
            wanted_id = _configurable(config).get("checkpoint_id")
        pending = _pending_map(section)
        snapshot: list[dict[str, Any]] = []
        for thread_id, checkpoint_ns in lineages:
            lineage_key = _section_key(thread_id, checkpoint_ns)
            records = _validate_records(section.get(lineage_key, []), thread_id)
            buckets = pending.get(lineage_key, {})
            for index in range(len(records) - 1, -1, -1):
                record = records[index]
                checkpoint_id = record["checkpoint"].get("id")
                if wanted_id is not None and checkpoint_id != wanted_id:
                    continue
                if before_id is not None and checkpoint_id >= before_id:
                    continue
                if filter:
                    metadata = record.get("metadata", {})
                    if not all(
                        key in metadata
                        and _canonical(metadata[key]) == _canonical(value)
                        for key, value in filter.items()
                    ):
                        continue
                if limit is not None and len(snapshot) >= limit:
                    return iter(snapshot)
                snapshot.append(
                    self._tuple(
                        thread_id,
                        records,
                        index,
                        checkpoint_ns,
                        buckets.get(checkpoint_id, []),
                    )
                )
        return iter(snapshot)

    def delete_thread(self, thread_id: str) -> None:
        thread_id = _require_id(thread_id, "thread_id")

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            # Deleting a thread removes every namespace lineage
            # under it, not only the default namespace.
            prefix = f"{thread_id}\x00"
            keys = [k for k in section if k == thread_id or k.startswith(prefix)]
            for key in keys:
                section.pop(key, None)
            pending = _pending_map(section)
            for key in [k for k in pending if k == thread_id or k.startswith(prefix)]:
                pending.pop(key, None)
            if pending:
                section[_PENDING_KEY] = pending
            else:
                section.pop(_PENDING_KEY, None)
            return section, None

        _mutate_section(
            self._world,
            _CHECKPOINT_KEY,
            self._actor,
            f"langgraph delete thread {thread_id}",
            change,
        )

    def copy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        """Copy every namespace lineage of a thread to a new thread.

        The complete parent chain and pending writes copy, not
        only the head, so delta-channel history stays
        reconstructable. Refuses a missing source, an existing
        target, and copying a thread onto itself: silently
        overwriting a live thread would destroy its lineage.
        """
        source_thread_id = _require_id(source_thread_id, "source_thread_id")
        target_thread_id = _require_id(target_thread_id, "target_thread_id")
        if source_thread_id == target_thread_id:
            raise ValueError("cannot copy a thread onto itself")

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            prefix = source_thread_id + chr(0)
            pending = _pending_map(section)
            # Pending-only namespaces (orphan writes for a
            # checkpoint that has not landed) are thread state
            # too, as prune and delete_thread already treat them:
            # deriving keys from the section alone silently dropped
            # those writes from the copy, and a pending-only thread
            # read as missing.
            keys = [
                k
                for k in list(section) + [k for k in pending if k not in section]
                if k == source_thread_id or k.startswith(prefix)
            ]
            if not keys:
                raise ValueError(f"source thread {source_thread_id!r} does not exist")
            target_prefix = target_thread_id + chr(0)
            if any(
                k == target_thread_id or k.startswith(target_prefix)
                for k in list(section) + list(pending)
            ):
                raise ValueError(f"target thread {target_thread_id!r} already exists")
            for key in keys:
                _, checkpoint_ns = _split_section_key(key)
                target_key = _section_key(target_thread_id, checkpoint_ns)
                if key in section:
                    _validate_records(section[key], source_thread_id)
                    section[target_key] = _deepcopy_state(section[key])
                if key in pending:
                    pending[target_key] = _deepcopy_state(pending[key])
            if pending:
                section[_PENDING_KEY] = pending
            return section, None

        _mutate_section(
            self._world,
            _CHECKPOINT_KEY,
            self._actor,
            f"langgraph copy thread {source_thread_id} to {target_thread_id}",
            change,
        )

    def prune(self, thread_ids: Any, *, strategy: str = "keep_latest") -> None:
        """Prune checkpoints for threads: keep_latest or delete.

        keep_latest retains the most recent checkpoint per
        namespace and clears its parent pointer, since the
        parent record is gone. Limitation, stated plainly:
        graphs using LangGraph DeltaChannel reconstruct state
        by walking ancestors and their pending writes, so
        keep_latest can sever that history and delta channels
        may reconstruct empty. Do not prune delta-channel
        threads until snapshot forcing is implemented; the
        ledger history still holds every pruned checkpoint in
        prior versions, so the data is recoverable from WORLD
        history even when the live lineage is pruned.
        """
        if strategy not in ("keep_latest", "delete"):
            raise ValueError(
                f"unknown prune strategy {strategy!r}: use keep_latest or delete"
            )
        if isinstance(thread_ids, (str, bytes)) or not isinstance(
            thread_ids, (list, tuple)
        ):
            raise TypeError("thread_ids must be a list of thread ids")
        thread_ids = [_require_id(t, "thread_id") for t in thread_ids]

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            pending = _pending_map(section)
            for thread_id in thread_ids:
                prefix = thread_id + chr(0)
                # Pending-only keys (orphan writes for a checkpoint
                # that has not landed) are thread state too:
                # deriving keys from the section alone left them
                # behind, and they resurrected on a later put of
                # that checkpoint id.
                keys = [
                    k
                    for k in list(section) + [k for k in pending if k not in section]
                    if k == thread_id or k.startswith(prefix)
                ]
                for key in keys:
                    if strategy == "delete":
                        section.pop(key, None)
                        pending.pop(key, None)
                        continue
                    records = (
                        _validate_records(section[key], thread_id)
                        if key in section
                        else []
                    )
                    if len(records) <= 1:
                        if records:
                            records[0]["parent_checkpoint_id"] = None
                            kept_id = records[0]["checkpoint"]["id"]
                            buckets = pending.get(key, {})
                            pending[key] = {
                                cid: writes
                                for cid, writes in buckets.items()
                                if cid == kept_id
                            }
                        else:
                            pending.pop(key, None)
                        continue
                    kept = _deepcopy_state(records[-1])
                    kept["parent_checkpoint_id"] = None
                    section[key] = [kept]
                    buckets = pending.get(key, {})
                    kept_id = kept["checkpoint"]["id"]
                    pending[key] = {
                        cid: writes for cid, writes in buckets.items() if cid == kept_id
                    }
            if pending:
                section[_PENDING_KEY] = pending
            else:
                section.pop(_PENDING_KEY, None)
            return section, None

        _mutate_section(
            self._world,
            _CHECKPOINT_KEY,
            self._actor,
            f"langgraph prune {strategy} {sorted(thread_ids)}",
            change,
        )

    def delete_for_runs(self, run_ids: Any) -> None:
        """Delete checkpoints whose metadata run_id matches.

        A surviving child of a deleted checkpoint is rewired to
        its nearest surviving ancestor (or None), so lineage
        stays walkable; the deletion itself is recorded as a
        ledger version, and prior versions retain the deleted
        records. Same DeltaChannel caveat as prune: deleting
        ancestor writes can break delta reconstruction.
        """
        if isinstance(run_ids, (str, bytes)) or not isinstance(run_ids, (list, tuple)):
            raise TypeError("run_ids must be a list of run ids")
        wanted = {_require_id(run_id, "run_id") for run_id in run_ids}

        def _matches(record: dict[str, Any]) -> bool:
            # A stored run_id need not be a string (put() accepts
            # arbitrary metadata); an unhashable one crashed the
            # membership test and poisoned deletion store-wide.
            run_id = record.get("metadata", {}).get("run_id")
            return isinstance(run_id, str) and run_id in wanted

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            pending = _pending_map(section)
            for key in list(section):
                if key == _PENDING_KEY:
                    continue
                thread_id, _ = _split_section_key(key)
                records = _validate_records(section[key], thread_id)
                if not any(_matches(record) for record in records):
                    continue
                parents = _effective_parents(records)
                surviving = {
                    record["checkpoint"]["id"]
                    for record in records
                    if not _matches(record)
                }
                kept_records = []
                for record in records:
                    if record["checkpoint"]["id"] not in surviving:
                        continue
                    kept = _deepcopy_state(record)
                    cursor = parents[record["checkpoint"]["id"]]
                    while cursor is not None and cursor not in surviving:
                        cursor = parents.get(cursor)
                    kept["parent_checkpoint_id"] = cursor
                    kept_records.append(kept)
                if kept_records:
                    section[key] = kept_records
                else:
                    section.pop(key, None)
                buckets = pending.get(key, {})
                pending[key] = {
                    cid: writes for cid, writes in buckets.items() if cid in surviving
                }
                if not pending[key]:
                    pending.pop(key, None)
            if pending:
                section[_PENDING_KEY] = pending
            else:
                section.pop(_PENDING_KEY, None)
            return section, None

        _mutate_section(
            self._world,
            _CHECKPOINT_KEY,
            self._actor,
            f"langgraph delete runs {sorted(wanted)}",
            change,
        )


# Real Letta block fields beyond label/value/limit, from
# letta-client 1.12.1 BlockResponse (inspected 2026-12-13).
# Values are preserved verbatim so a block can round-trip
# between Letta and WORLD; unknown fields are still refused.
_LETTA_STR_FIELDS = {
    "id",
    "base_template_id",
    "created_by_id",
    "deployment_id",
    "description",
    "entity_id",
    "last_updated_by_id",
    "project_id",
    "template_id",
    "template_name",
}
_LETTA_BOOL_FIELDS = {"hidden", "is_template", "preserve_on_migration", "read_only"}
_LETTA_EXTRA_FIELDS = _LETTA_STR_FIELDS | _LETTA_BOOL_FIELDS | {"metadata", "tags"}


def _validate_letta_extra(extra: Any) -> dict[str, Any]:
    if extra is None:
        return {}
    if not isinstance(extra, dict):
        raise TypeError("block extra fields must be a dict or None")
    unknown = set(extra) - _LETTA_EXTRA_FIELDS
    if unknown:
        names = sorted(str(key) for key in unknown)
        raise ValueError(f"block record has unknown keys {names}")
    validated: dict[str, Any] = {}
    for key, value in extra.items():
        if key in _LETTA_STR_FIELDS:
            if value is not None and not isinstance(value, str):
                raise TypeError(f"block field {key!r} must be a string or None")
            if isinstance(value, str):
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    raise ValueError(
                        f"block field {key!r} must not contain lone surrogates"
                    ) from None
            validated[key] = value
        elif key in _LETTA_BOOL_FIELDS:
            if value is not None and not isinstance(value, bool):
                raise TypeError(f"block field {key!r} must be a bool or None")
            validated[key] = value
        elif key == "tags":
            if value is not None and (
                not isinstance(value, list)
                or not all(isinstance(tag, str) for tag in value)
            ):
                raise TypeError("block field 'tags' must be a list of strings or None")
            validated[key] = list(value) if value is not None else None
        elif key == "metadata":
            validated[key] = (
                _strict_json_copy(value, "block metadata")
                if value is not None
                else None
            )
    return validated


def _flatten_block(block: dict[str, Any]) -> dict[str, Any]:
    flat = {"label": block["label"], "value": block["value"], "limit": block["limit"]}
    flat.update(_deepcopy_state(block.get("extra", {})))
    return flat


class LettaMemoryAdapter:
    """Letta-style core-memory blocks backed by WORLD state."""

    def __init__(self, world: World | str, *, actor: str = "letta-adapter"):
        self._world = _coerce_world(world)
        self._actor = _require_actor(actor)

    @staticmethod
    def _validate_block(
        label: Any, value: Any, limit: Any, extra: Any = None
    ) -> dict[str, Any]:
        # Same id rules as delete_block: a NUL label used to be
        # creatable and importable but never deletable.
        label = _require_id(label, "block label")
        if not isinstance(value, str):
            raise TypeError("block value must be a string")
        for text, label_name in ((label, "block label"), (value, "block value")):
            try:
                text.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    f"{label_name} must not contain lone surrogates"
                ) from None
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise TypeError("block limit must be a nonnegative int or None")
            if len(value) > limit:
                raise ValueError(
                    f"block {label!r} value length {len(value)} exceeds limit {limit}"
                )
        block: dict[str, Any] = {"label": label, "value": value, "limit": limit}
        validated_extra = _validate_letta_extra(extra)
        if validated_extra:
            block["extra"] = validated_extra
        return block

    def put_block(
        self,
        label: str,
        value: str,
        limit: int | None = _UNSET,
        extra: dict[str, Any] | None = _UNSET,
    ) -> dict[str, Any]:
        """Create or update a block.

        Omitting ``limit``/``extra`` preserves the stored values
        on update; passing them explicitly replaces, so
        ``limit=None`` clears a limit and ``extra=None`` clears
        the Letta identity fields.
        """
        label = _require_id(label, "block label")
        block = self._validate_block(
            label,
            value,
            None if limit is _UNSET else limit,
            None if extra is _UNSET else extra,
        )

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            nonlocal block
            # Refuse to build on a malformed existing section:
            # writing alongside a planted invalid block preserved
            # it as fact for every later list/export.
            self._validate_section(section)
            existing = section.get(label)
            if isinstance(existing, dict):
                # A value update must not strip the block's limit
                # or Letta identity (id/tags in extra), matching
                # import_blocks merge behavior. Omitted limit/extra
                # preserve; explicit values replace.
                if limit is _UNSET and existing.get("limit") is not None:
                    block = self._validate_block(
                        label,
                        value,
                        existing["limit"],
                        None if extra is _UNSET else extra,
                    )
                if extra is _UNSET and existing.get("extra"):
                    block["extra"] = _deepcopy_state(existing["extra"])
            section[label] = block
            return section, _flatten_block(block)

        return _mutate_section(
            self._world,
            _BLOCK_KEY,
            self._actor,
            f"letta block {label}",
            change,
        )

    @classmethod
    def _validate_section(cls, section: dict[str, Any]) -> dict[str, Any]:
        for label, block in section.items():
            if not isinstance(block, dict):
                raise TypeError(f"malformed memory block {label!r}")
            # Full _validate_block rules, not a subset: a planted
            # block with a NUL or empty label, a lone surrogate, or
            # a value longer than its limit used to be listed and
            # exported as-is, so corrupt state round-tripped as
            # fact even though put/import would reject it.
            if (
                not {"label", "value", "limit"}
                <= set(block)
                <= {
                    "label",
                    "value",
                    "limit",
                    "extra",
                }
                or block["label"] != label
            ):
                raise TypeError(f"malformed memory block {label!r}")
            try:
                cls._validate_block(
                    block["label"],
                    block["value"],
                    block["limit"],
                    block.get("extra"),
                )
            except (TypeError, ValueError) as exc:
                raise type(exc)(f"malformed memory block {label!r}: {exc}") from None
        return section

    def _section(self) -> dict[str, Any]:
        section = self._world.state().get(_BLOCK_KEY, {})
        if not isinstance(section, dict):
            raise TypeError(f"document key {_BLOCK_KEY!r} is not a mapping")
        return self._validate_section(section)

    def get_block(self, label: str) -> dict[str, Any] | None:
        # Same id rules as put/delete: an empty or NUL label read
        # as absent here even though it can never exist.
        label = _require_id(label, "block label")
        block = self._section().get(label)
        return _flatten_block(block) if block is not None else None

    def list_blocks(self) -> list[dict[str, Any]]:
        section = self._section()
        return [_flatten_block(section[label]) for label in sorted(section)]

    def delete_block(self, label: str) -> None:
        label = _require_id(label, "block label")

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            # Same guard as put/import: deleting alongside a planted
            # invalid block built on (and preserved) a section
            # every other path refuses.
            self._validate_section(section)
            section.pop(label, None)
            return section, None

        _mutate_section(
            self._world, _BLOCK_KEY, self._actor, f"letta delete block {label}", change
        )

    def export_blocks(self) -> list[dict[str, Any]]:
        return self.list_blocks()

    def import_blocks(self, blocks: list[dict[str, Any]]) -> None:
        if not isinstance(blocks, list):
            raise TypeError("blocks must be a list")
        for block in blocks:
            if not isinstance(block, dict):
                raise TypeError("each block must be a dict")
        for block in blocks:
            unknown = set(block) - {"label", "value", "limit"} - _LETTA_EXTRA_FIELDS
            if unknown:
                # sorted() on mixed-type keys crashed with a raw
                # TypeError instead of naming the unknown keys.
                names = sorted(str(key) for key in unknown)
                raise ValueError(f"block record has unknown keys {names}")
        # A missing limit preserves the existing block's limit
        # instead of overwriting it with None; an explicit limit
        # (including None) replaces it.
        validated = [
            (
                self._validate_block(
                    block.get("label"),
                    block.get("value"),
                    block.get("limit"),
                    {k: block[k] for k in block if k in _LETTA_EXTRA_FIELDS} or None,
                ),
                "limit" in block,
            )
            for block in blocks
        ]
        labels = [block["label"] for block, _ in validated]
        if len(set(labels)) != len(labels):
            raise ValueError("import contains duplicate block labels")

        def change(section: dict[str, Any]) -> tuple[dict[str, Any], None]:
            # Same guard as put_block: importing alongside a planted
            # invalid block preserved it as fact for later reads,
            # even though put_block refuses to build on it.
            self._validate_section(section)
            for block, limit_present in validated:
                existing = section.get(block["label"])
                if (
                    not limit_present
                    and isinstance(existing, dict)
                    and existing.get("limit") is not None
                ):
                    block = self._validate_block(
                        block["label"],
                        block["value"],
                        existing["limit"],
                        block.get("extra"),
                    )
                # Letta identity fields merge: an import carrying
                # none preserves the stored extra, a partial one
                # updates the fields it names. Stripping id/tags
                # on a plain re-import would orphan the block
                # from its Letta identity silently.
                if isinstance(existing, dict) and existing.get("extra"):
                    merged = dict(existing["extra"])
                    merged.update(block.get("extra", {}))
                    block = self._validate_block(
                        block["label"], block["value"], block["limit"], merged
                    )
                section[block["label"]] = block
            return section, None

        _mutate_section(
            self._world, _BLOCK_KEY, self._actor, "letta import blocks", change
        )
