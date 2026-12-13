# Framework conformance: LangGraph and Letta

Verified 2026-12-13 against the real packages from PyPI (free,
no accounts): langgraph 1.3.3, langgraph-checkpoint 4.3.2,
langchain-core 1.9.4, letta-client 1.12.1. Pinned in the
`conformance` optional extra; CI job `framework-conformance`
installs it and fails if the conformance tests skip. WORLD
itself has no framework dependency: `world.langgraph_saver` is
the only module that imports langgraph.

## LangGraph: `world.langgraph_saver.WorldCheckpointSaver`

A real `BaseCheckpointSaver` subclass delegating storage to
the duck-typed `world.adapters.LangGraphCheckpointer`, so
checkpoints land in the hash-chained ledger where invariants
judge them and history records who wrote them.

What the real package taught us, in order:

1. The duck-typed adapter alone is rejected at graph compile:
   `ensure_valid_checkpointer` requires a `BaseCheckpointSaver`
   instance. Shape compatibility was not compatibility.
2. `put_writes` and `pending_writes` are load-bearing:
   intermediate task writes (including `__interrupt__` and
   `__resume__`) are stored against a checkpoint and replayed
   on resume, in `writes_sort_key` order (task_path, task_id,
   idx), first-write-wins for ordinary channels, always
   overwrite for the special channels in `WRITES_IDX_MAP`.
3. LangGraph saves checkpoints on a background executor, so
   `put_writes` can arrive before its checkpoint `put` lands.
   Refusing writes for a missing checkpoint breaks real graph
   execution; writes are held in a pending map and served once
   the checkpoint exists, matching `InMemorySaver`.
4. Channel values are not always strict JSON (message objects,
   bytes, sets). Strict-JSON values store as plain JSON in the
   ledger; anything else is encoded through LangGraph's own
   serde into a `{"__world_serde__", "data"}` envelope. Nothing
   is silently coerced. Note LangGraph serde itself turns
   tuples into lists; that is framework behavior, preserved.
5. `list` takes `filter` (metadata equality, type-strict here
   so `True` does not match stored `1`) and `before`
   (checkpoint_id bound), and a config checkpoint_id filters
   to that checkpoint.
6. `copy_thread`, `prune`, and `delete_for_runs` are part of
   the base contract even though `InMemorySaver` leaves them
   `NotImplemented`. WORLD implements them over ledger state:
   copy carries the complete parent chain and pending writes
   and refuses an existing target; prune `keep_latest` retains
   one checkpoint per namespace and clears its parent pointer;
   delete_for_runs rewires surviving children to their nearest
   surviving ancestor. Async variants run storage in a thread.

Evidence: `tests/test_langgraph_conformance.py` (9 tests, real
StateGraph invoke, thread resume, reopen persistence,
interrupt and resume, serde round-trip, pending writes, async
execution, delete_thread), `tests/test_langgraph_pending_writes.py`
and `tests/test_langgraph_thread_ops.py` for the storage
semantics in the duck layer.

Limitations, stated plainly:

- DeltaChannel graphs reconstruct state by walking ancestors
  and their pending writes. `prune` keep_latest and
  `delete_for_runs` can sever that history; do not prune
  delta-channel threads until snapshot forcing is implemented.
  Ledger history retains pruned records in prior versions, so
  the data stays recoverable from WORLD history.
- Metadata filter matching operates on stored values; a
  serde-encoded metadata value will not match a raw filter.
  The keys LangGraph itself filters on (source, step, run_id)
  are plain JSON and match normally.
- Checkpoint storage growth is quadratic in lineage length
  (measured: 1000 checkpoints in one thread, 176 MB database,
  put-mean 49 ms; see `experiments/perf/RESULTS.md`). Prune or
  rotate long-lived threads. A delta-encoded checkpoint store
  is the known scaling limit.

Usage:

```python
from world import World
from world.langgraph_saver import WorldCheckpointSaver

saver = WorldCheckpointSaver(World("my-agent"))
app = graph.compile(checkpointer=saver)
app.invoke(state, {"configurable": {"thread_id": "t1"}})
```

## Letta: `world.adapters.LettaMemoryAdapter`

`letta` 0.34.12 on PyPI is now the Letta Code CLI, not the
server, so there is no server package to conform against.
`letta-client` 1.12.1 `BlockResponse` is the real block shape:
label, value, limit, plus id, description, read_only, tags,
metadata, template and deployment fields. `import_blocks`
previously rejected every field beyond label/value/limit, so a
real Letta block could not enter WORLD at all. Blocks now
preserve the real fields verbatim through import, storage,
export, and get; unknown fields and mistyped fields are still
refused, and a plain re-import merges rather than stripping
the stored Letta identity fields.

Evidence: `tests/test_letta_conformance.py` (8 tests, including
a real `BlockResponse.model_dump` round-trip when letta-client
is installed).

Limitation: this is block-shape conformance, not a live Letta
server integration. No Letta server was run; claiming one
would require the server, an account or local deployment, and
a separate verification pass.
