# Actors, signed events, and framework adapters

Day 30, 13:00 ramp session (2026-12-11). Build order items 3
and 4 from the approved Strategic Research Sprint report:
LangGraph and Letta adapters, signed events and per-actor RBAC.
Benchmark dataset design (`world.benchmarks`) landed alongside.

## Per-actor RBAC: `world.actors`

`ActorRegistry` holds `Actor` records (id, roles, optional
Ed25519 public key, revocation flag). Roles map to permissions:
viewer reads; contributor proposes; approver approves; executor
executes; verifier verifies; admin holds all. `registry.can`
answers, `registry.require` raises `PermissionDenied` naming the
actor and permission. Revocation strips every permission and is
one-way; reinstatement is a new registration under a new id.

`save_registry` / `load_registry` persist the registry under the
reserved `actors` document key, so registry history is part of
the hash-chained ledger.

Transaction transitions accept an optional `registry=`:
`propose` requires PROPOSE, `authorize` requires APPROVE (for the
approver when one is named), `begin_execution` requires EXECUTE.
Denial writes nothing. Without a registry, actor strings remain
self-asserted exactly as before; that compatibility is pinned by
test and stated here so nobody mistakes the default for a gate.

This is authorization, not authentication. Holding an actor id
proves nothing.

## Signed events: `world.signed_events`

`sign_event` binds actor id, event type, JSON payload, timestamp,
and previous event hash into one Ed25519 signature over a
domain-separated canonical encoding (payload key order does not
matter). `verify_chain(events, registry)` checks linkage,
registration, revocation, registered key, and signature, and
returns a report naming every failure. `append_event` /
`load_events` persist the log under the reserved `signed_events`
key with optimistic-concurrency appends against the current tip.

A valid signature proves the key holder signed exactly this
payload in exactly this chain position. It does not prove the
payload is true, the timestamp is honest (signer-asserted), or
the key was not stolen. Events from revoked actors fail chain
verification by policy: revocation means the key is no longer
trusted, and accepting its events silently would hide that.

## Framework adapters: `world.adapters`

Verified against the real packages 2026-12-13 (langgraph
1.3.3, letta-client 1.12.1); full record in
`docs/FRAMEWORK_CONFORMANCE.md`. The duck layer in
`world.adapters` carries no framework dependency;
`world.langgraph_saver` is the only module importing langgraph
(optional `conformance` extra).

- `LangGraphCheckpointer` is the storage layer (`put`,
  `put_writes`, `get_tuple`, `list` with filter/before,
  `delete_thread`, `copy_thread`, `prune`, `delete_for_runs`),
  storing checkpoints and pending writes as judged WORLD state
  under `langgraph_checkpoints`.
  `world.langgraph_saver.WorldCheckpointSaver` subclasses the
  real `BaseCheckpointSaver` over it, encoding non-JSON channel
  values through LangGraph serde.
- `LettaMemoryAdapter` mirrors core-memory blocks (label, value,
  character limit) with plain-dict export/import under
  `letta_memory_blocks`, preserving real BlockResponse fields
  (id, description, read_only, tags, metadata) round-trip.
  Over-limit values and invalid imports are rejected
  atomically. No live Letta server was run.

## Benchmark design: `world.benchmarks`

Preregistered instrument, no results: task schema, 24 seed tasks
(HandoffBench, RecoveryBench, EvidenceBench, DriftBench across
research, finance, software), fair-baseline arms (full history,
summary, structured state, Mem0, Letta, LangGraph checkpointing,
WORLD), dataset validation, and deterministic scoring that
penalizes hallucinated decisions, duplicate execution, and
unsupported citations. Live runs need model credentials that do
not exist in this environment; synthetic scores must be labeled
simulated.

## Measured costs

See `experiments/perf/RESULTS.md`: registry checks are
microseconds; pure-Python Ed25519 signing is about 5.7 ms and
chain verification about 8.8 ms per event; adapter writes are
about 1 to 2 ms at small section sizes and rewrite their section
per write.

## Runnable example

`examples/actors_signed_events.py` exercises all four modules in
one pass and is pinned by `tests/test_example_actors.py`.

## Key rotation, tip pinning, hardening (Day 30, 16:00)

`registry.rotate_key(actor_id, new_public_key_hex)` retires the
current key into `previous_public_key_hexes`; historical events
signed with a retired key still verify, and revocation still
fails every event. `make_rotation_certificate` /
`verify_rotation_certificate` let the old key holder sign the
rotation so a third party can check it was authorized by the old
key, not merely asserted by whoever holds the registry. A
certificate does not prove the old key was not already stolen;
that is the revocation case.

A chain alone cannot prove it was not truncated.
`verify_chain(..., expected_tip=..., expected_length=...)` pins
the tip and length from a trusted record; a cut tail then fails
by name.

Signed-event payloads are strict JSON, copied at construction:
non-string keys (whose canonical encoding collided with the
string form), NaN/Infinity, tuples, and non-JSON values are
rejected, and mutating the caller's dict after signing cannot
change the event. Actor records reject coercion: `revoked` must
be a bool, roles a list of role names, unknown keys fail.

`world.benchmarks.run_simulated` runs a scripted, deliberately
imperfect agent over the seed tasks for each arm and returns a
report labeled simulated with a config fingerprint. No model
runs; it checks the instrument end to end only.

## Hardening (Day 30, 19:00)

One public key identifies one actor: `register` and `rotate_key`
reject a key (current or retired) already bound to another actor,
since a shared key makes attribution ambiguous and revocation
meaningless. Rotation certificates validate field shapes before
the signature is trusted, reject same-key rotation and unknown
fields, and accept `expected_actor_id` binding; registry
revocation remains a separate check the caller must make.
`verify_chain` pins fail closed: a malformed `expected_tip` or
`expected_length` is a verification failure, never a crash or a
`==` coercion pass. `sign_event` normalizes `prev_hash` case
before signing. A LangGraph checkpoint re-put updates in place:
identical content writes no ledger version, and lineage and
latest do not move. The simulated benchmark fingerprint covers
full task content, so datasets sharing task ids but differing in
ground truth or failure injection are not comparable by accident.
