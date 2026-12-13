# Core performance measurements

All numbers measured on the mission VM (shared CPU, 1.5 vCPU class),
Python 3.12.3, 2026-12-05, with `experiments/perf/bench_core.py`
(median of repeated runs, state doc 1144 bytes canonical). They are
a local before/after yardstick, not a published performance claim.

## Chain-length scaling (before any Day 24c change)

| rows | append | verify | state | history | merkle root | inclusion proof | blame (worst) | resume |
|------|--------|--------|-------|---------|-------------|-----------------|---------------|--------|
| 1000 | 0.75 ms | 0.008 s | 0.37 ms | 0.003 s | 0.003 s | 4.97 ms | 0.013 s | 0.87 ms |
| 5000 | 0.48 ms | 0.034 s | 0.40 ms | 0.014 s | 0.012 s | 13.81 ms | 0.056 s | 1.44 ms |
| 20000 | 0.50 ms | 0.129 s | 0.28 ms | 0.058 s | 0.046 s | 52.04 ms | 0.216 s | 1.43 ms |

Append, state, and resume are flat in chain length. Verify, history,
merkle root, and blame are linear in chain length, as designed.
Inclusion proof costs about the same as a full merkle root, which is
inherent: the sibling path can only be computed by folding every
level from the stored leaves.

## redact_field connection churn (fixed in Day 24c)

Probe: 2000-row chain, field encrypted at 4 versions (and a no-hit
field). Before: the sweep opened one SQLite connection per row via
`proposal()`; 0.567 s with hits, 0.547 s no-hit. After the
single-connection streaming scan: 0.012 s with hits, 0.008 s no-hit.

## Benchmark regression baseline (Assignment 5, 2026-12-06)

`experiments/perf/baseline.json` records the bench_core.py medians
at 1000 and 5000 rows (mission VM, Python 3.12.3, 2026-12-06).
`bench_core.py --json` emits one JSON object per size row, and
`experiments/perf/check_regression.py` fails the CI benchmark job
only when a metric exceeds baseline x 3.0, or when a measured size
or metric has no baseline entry, so a renamed metric can never
silently pass. The tolerance is deliberately generous: shared CI
runners vary, and a 3x median regression is a real signal, not
noise. The baseline is a local yardstick, not a published claim;
re-record it deliberately when the machine or the workload changes,
never by floating it to whatever the last run produced.

## _row_hash micro-benchmark (no change made)

Join-then-encode (current) vs incremental `hashlib.update` per field
on a 1.1 KB state: 2.96 vs 2.99 us per row over 3000 iterations. No
measurable gain, so the simpler current implementation stays.

## blame duplicate-skip probe (no change made)

Worst-case blame over 3000 rows cost 0.022 s whether every state
was distinct or the chain repeated one document 3000 times, so a
shortcut that skips `json.loads` for byte-identical consecutive
states would save little: row iteration, not parsing, dominates at
this state size. Not implemented.

## Transaction stack (2026-12-11, Bet 1 O1)

Measured with `experiments/perf/bench_transactions.py` on the mission
VM, Python 3.12.3, median of 5 runs. Local yardstick, not a claim.

| operation | cost |
|-----------|------|
| InMemoryReceiptStore.record x1000 | 6.2 ms |
| InMemoryReceiptStore.get x1000 | 2.7 ms |
| SqliteReceiptStore.record x1000 | 31.5 ms |
| SqliteReceiptStore.get x1000 | 8.2 ms |
| reconcile_all, 100 executing, all absent | 700 ms (7 ms/tx) |

Reconciliation cost is dominated by the ledger write per transition:
each transition rewrites the whole document, so a world carrying many
transaction records pays O(records) per transition and O(n^2) for a
batch of n. Fine at agent scale; a per-transaction row store is the
known scaling limit, recorded here rather than hidden.

## Actors, signed events, adapters (2026-12-11, Day 30 13:00)

Measured with `experiments/perf/bench_actors.py` on the mission VM,
Python 3.12.3, medians. Local yardstick, not a claim.

| operation | cost |
|-----------|------|
| ActorRegistry.can, 100 actors | 0.001 ms |
| sign_event (pure-Python Ed25519) | 5.7 ms |
| verify_chain, 10 events | 88 ms (about 8.8 ms/event) |
| LangGraphCheckpointer.put, growing thread | 1.2 ms |
| LangGraphCheckpointer.get_tuple latest | 0.53 ms |
| LettaMemoryAdapter.put_block, 500 chars | 1.6 ms |

Signed-event verification is the expensive path and scales
linearly in chain length; the vendored pure-Python Ed25519 is
the bottleneck, as its module docstring already states. Adapter
writes rewrite their document section per write, the same
O(section) ledger-write cost as transactions.

## Rotation, tip pinning, simulated benchmarks (2026-12-11, Day 30 16:00)

Measured with `experiments/perf/bench_actors.py`, medians, same
caveats as above.

| operation | cost |
|-----------|------|
| make_rotation_certificate | 5.7 ms |
| verify_rotation_certificate | 8.5 ms |
| verify_chain, 10 events, 1 retired key | 95 ms (172 ms before the last-good-key cache) |
| run_simulated, 12 seed tasks, 7 arms | 0.5 to 0.7 ms |

Retired-key history initially doubled verification: every
historical event failed against the current key before reaching
its retired key. verify_chain now tries the last key that
verified for that actor first, restoring near-baseline cost.

## Hardening paths (2026-12-11, Day 30 19:00)

Medians on the mission VM, Python 3.12.3, inline timing script
(not committed; operations are small). Local yardstick only.

| operation | cost |
|-----------|------|
| register 100 keyed actors (uniqueness check) | 1.6 ms total |
| reverification_triggers, 100 claims/decisions | 0.90 ms |
| impact_of_evidence, 100-claim state | 0.15 ms |

Key uniqueness is a linear scan over registered actors per
registration, so bulk registration is O(n^2) in actor count;
fine at registry scale, recorded rather than hidden.

## Hardening paths (2026-12-11, Day 30 22:00)

Medians on the mission VM, Python 3.12.3, inline timing script
(not committed). Local yardstick only.

| operation | cost |
|-----------|------|
| validate_state, 100 evidence/claims/decisions (roundtrip gate) | 3.2 ms |
| packet_from_state, same state | 2.4 ms |
| 200 updates with v2 row hash | 97 ms total |
| verify, 200-row v2 chain | 2.3 ms |

The validate_state roundtrip gate is the visible new cost: it
re-parses the serialized state so a mutated object cannot save
unloadable. At handoff scale this is milliseconds; states with
thousands of entities pay linearly, recorded rather than hidden.

## Scale ceilings (2026-12-13, Day 32 13:00, T5)

Measured with `experiments/perf/bench_scale.py` on the mission VM,
Python 3.12.3. Local yardstick, not a published claim.

Hub impact (one evidence item bearing on N claims, each resting
one decision): 100 claims 2.7 ms, 1000 claims 38 ms, 5000 claims
488 ms. Superlinear; profiled and addressed in the same session
(see below).

LangGraph checkpoint accumulation in one thread (200-byte memo
per checkpoint): 100 checkpoints put-mean 6.2 ms, DB 1.9 MB;
500 checkpoints put-mean 28.8 ms, DB 44 MB; 1000 checkpoints
put-mean 48.9 ms, DB 176 MB (176 KB per checkpoint stored).
This is the quadratic snapshot growth, measured: every put
rewrites the whole lineage section into a new ledger snapshot,
so storage is O(n^2) in checkpoint count and put latency grows
linearly with lineage size. list and get_latest at 1000
checkpoints cost 95 ms and 85 ms (full section parse and
validation). Bound, not fix: prune keep_latest collapses the
live lineage to one checkpoint (ledger history retains pruned
records), and long-lived threads should prune or rotate
threads. A delta-encoded checkpoint store is the real fix and
is recorded as the known scaling limit, not hidden.

Concurrent OCC writers, 25 commits each: 2 writers 50 commits
in 0.42 s; 8 writers 200 commits in 6.0 s, final version exact,
chain verifies, no errors. Contention cost is retry churn on
one document; correctness holds.

Hub impact after the same-session fix (set-based edge dedupe
in both graph builders, precomputed serves id sets; linear
bucket scans made hub construction quadratic): 100 claims
2.7 ms, 1000 claims 26 ms, 5000 claims 156 ms (was 488 ms).
Remaining cost is deepcopy of reached entities, linear in
blast radius, kept for copy independence.
