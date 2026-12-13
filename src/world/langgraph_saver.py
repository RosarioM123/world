"""Real LangGraph checkpointer: BaseCheckpointSaver over WORLD.

Verified against langgraph 1.3.3 / langgraph-checkpoint 4.3.2
(2026-12-13, see docs/FRAMEWORK_CONFORMANCE.md). The duck-typed
:class:`world.adapters.LangGraphCheckpointer` alone is rejected
by a real StateGraph compile, which requires a
BaseCheckpointSaver instance; this subclass is that instance,
delegating storage to the duck layer so checkpoints land in the
hash-chained ledger with invariants, history, and provenance.

Values: strict-JSON channel values store as plain JSON in the
ledger, readable by any WORLD consumer. A value strict JSON
cannot represent exactly (tuples, message objects, datetimes)
is encoded through LangGraph's own serde and stored as an
envelope ``{"__world_serde__": <type>, "data": <base64>}``;
nothing is silently coerced. Metadata filter matching operates
on stored values, so filtering on a serde-encoded metadata
value does not match; filter keys LangGraph itself uses
(source, step, run_id) are plain JSON and match normally.

Importing this module requires langgraph (optional extra
``world[conformance]``); the rest of WORLD never imports it.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple

from .adapters import LangGraphCheckpointer, _strict_json_copy
from .core import World

__all__ = ["WorldCheckpointSaver"]

_SERDE_KEY = "__world_serde__"


class WorldCheckpointSaver(BaseCheckpointSaver):
    """LangGraph checkpointer backed by a WORLD ledger."""

    def __init__(
        self,
        world: World | str,
        *,
        actor: str = "langgraph-adapter",
        serde: Any = None,
    ) -> None:
        super().__init__(serde=serde)
        self._inner = LangGraphCheckpointer(world, actor=actor)

    # -- value encoding -------------------------------------------------

    def _encode(self, value: Any) -> Any:
        try:
            return _strict_json_copy({"value": value}, "value")["value"]
        except (TypeError, ValueError):
            type_name, payload = self.serde.dumps_typed(value)
            return {
                _SERDE_KEY: type_name,
                "data": base64.b64encode(payload).decode("ascii"),
            }

    def _decode(self, value: Any) -> Any:
        if (
            isinstance(value, dict)
            and set(value) == {_SERDE_KEY, "data"}
            and isinstance(value[_SERDE_KEY], str)
            and isinstance(value["data"], str)
        ):
            return self.serde.loads_typed(
                (value[_SERDE_KEY], base64.b64decode(value["data"]))
            )
        return value

    def _encode_mapping(self, mapping: dict[str, Any] | None) -> dict[str, Any]:
        return {key: self._encode(value) for key, value in (mapping or {}).items()}

    def _decode_mapping(self, mapping: dict[str, Any]) -> dict[str, Any]:
        return {key: self._decode(value) for key, value in mapping.items()}

    def _encode_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        encoded = dict(checkpoint)
        if isinstance(encoded.get("channel_values"), dict):
            encoded["channel_values"] = self._encode_mapping(encoded["channel_values"])
        return encoded

    def _to_tuple(self, record: dict[str, Any] | None) -> CheckpointTuple | None:
        if record is None:
            return None
        checkpoint = dict(record["checkpoint"])
        if isinstance(checkpoint.get("channel_values"), dict):
            checkpoint["channel_values"] = self._decode_mapping(
                checkpoint["channel_values"]
            )
        return CheckpointTuple(
            config=record["config"],
            checkpoint=checkpoint,
            metadata=self._decode_mapping(record.get("metadata", {})),
            parent_config=record.get("parent_config"),
            pending_writes=[
                (task_id, channel, self._decode(value))
                for task_id, channel, value in record.get("pending_writes", [])
            ],
        )

    # -- sync surface ---------------------------------------------------

    def get_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:
        return self._to_tuple(self._inner.get_tuple(config))

    def list(
        self,
        config: dict[str, Any] | None,
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        for record in self._inner.list(
            config, filter=filter, before=before, limit=limit
        ):
            converted = self._to_tuple(record)
            assert converted is not None
            yield converted

    def put(
        self,
        config: dict[str, Any],
        checkpoint: dict[str, Any],
        metadata: dict[str, Any],
        new_versions: dict[str, Any],
    ) -> dict[str, Any]:
        return self._inner.put(
            config,
            self._encode_checkpoint(checkpoint),
            self._encode_mapping(metadata),
            self._encode_mapping(new_versions),
        )

    def put_writes(
        self,
        config: dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        self._inner.put_writes(
            config,
            [(channel, self._encode(value)) for channel, value in writes],
            task_id,
            task_path,
        )

    def delete_thread(self, thread_id: str) -> None:
        self._inner.delete_thread(thread_id)

    def copy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        self._inner.copy_thread(source_thread_id, target_thread_id)

    def prune(
        self, thread_ids: Sequence[str], *, strategy: str = "keep_latest"
    ) -> None:
        self._inner.prune(list(thread_ids), strategy=strategy)

    def delete_for_runs(self, run_ids: Sequence[str]) -> None:
        self._inner.delete_for_runs(list(run_ids))

    # -- async surface --------------------------------------------------
    # Storage is synchronous SQLite under OCC retry; async
    # methods run it in a thread so the event loop never blocks
    # on ledger writes.

    async def aget_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(
        self,
        config: dict[str, Any] | None,
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        records = await asyncio.to_thread(
            lambda: list(self.list(config, filter=filter, before=before, limit=limit))
        )
        for record in records:
            yield record

    async def aput(
        self,
        config: dict[str, Any],
        checkpoint: dict[str, Any],
        metadata: dict[str, Any],
        new_versions: dict[str, Any],
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.put, config, checkpoint, metadata, new_versions
        )

    async def aput_writes(
        self,
        config: dict[str, Any],
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)

    async def acopy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        await asyncio.to_thread(self.copy_thread, source_thread_id, target_thread_id)

    async def aprune(
        self, thread_ids: Sequence[str], *, strategy: str = "keep_latest"
    ) -> None:
        await asyncio.to_thread(self.prune, thread_ids, strategy=strategy)

    async def adelete_for_runs(self, run_ids: Sequence[str]) -> None:
        await asyncio.to_thread(self.delete_for_runs, run_ids)
