# Transactional execution: receipts, reconciliation, sagas

WORLD's ledger records state writes. The transaction stack records
what an agent did in the outside world, so a crash or timeout does
not turn into a duplicate external action. It implements Bet 1
opportunity O1 from `docs/STRATEGIC_RESEARCH_SPRINT_REPORT.md`.

## Components

- `world.transactions`: the lifecycle
  `proposed -> authorized -> executing -> observed -> verified ->
  committed`, with `aborted` and `needs_review` side exits. Every
  transition is a judged, hash-chained ledger update carrying an
  idempotency key. Records carry `created_at`, `updated_at`,
  `executing_since`, an `attempts` count with an optional
  `max_attempts` cap in the payload, and a per-record audit
  `history` (from, to, actor, at).
- `world.receipts`: the receipt store, the external system's side of
  the idempotency contract. `InMemoryReceiptStore` for process-local
  use, `SqliteReceiptStore` durable on disk. First receipt for a key
  wins; an identical replay returns the stored receipt; a
  conflicting receipt raises `ReceiptConflictError` and the original
  is preserved. Retention is explicit (`prune_before`): pruning
  removes deduplication evidence, so prune only terminal keys past
  the dispute window.
- `world.sagas`: multi-step actions. Each step is a transaction that
  may declare a compensation. `plan_compensation` lists undo actions
  for completed steps in reverse order and names uncompensatable
  steps; `begin_compensation` proposes compensation transactions
  idempotently. Compensation is never executed by the module itself.

## Crash recovery procedure

A successor agent that inherits a world runs, in order:

1. `stale_executing(world, max_age_seconds=...)` to find crash
   suspects (records with no timestamp are always reported).
2. `reconcile_all(world, receipt_store.lookup, actor=...)` to
   classify each: `observed` (receipt found, do not re-execute),
   `retryable` (receipt definitively absent, back to authorized for
   a deliberate retry), `unknown` (lookup failed or receipt key
   mismatched, moved to needs_review), `skipped` (not executing).
3. Verify and commit observed transactions; escalate needs_review.

The continuation packet carries every non-terminal transaction,
including observed and verified ones: an action that already
happened but is not yet committed must stay visible, or a successor
may repeat it.

## Guarantees and limits

- Duplicate protection holds because the external system honors the
  idempotency key and keeps a durable receipt record. This stack
  provides durable intent, deduplication, and reconciliation. It does
  not and cannot provide universal exactly-once execution across
  arbitrary external systems that do not cooperate.
- A receipt is evidence an external system reported an outcome, not
  proof the outcome is true in the world. Verification checks the
  receipt against the intended payload: an integrity and consistency
  check, not a truth oracle. The verify callback receives copies and
  cannot mutate the stored record; a crashing callback moves the
  transaction to needs_review.
- Authorization is a recorded policy check (approval separation when
  the payload declares `requires_approval`), not actor
  authentication. Actor strings are self-asserted unless a
  `registry=` RBAC gate is passed; every transition accepts one,
  and `authorize` gates the caller as well as any distinct
  approver, so naming a registered approver does not authorize an
  unregistered caller.
- A transaction carrying a receipt cannot be re-authorized,
  re-executed, or aborted, including through `needs_review`: the
  external action happened, and the record must not pretend
  otherwise. Resolution is verify/commit or compensation.
- An executing transaction cannot be re-authorized directly.
  Executing returns to authorized only through `reconcile` with
  lookup evidence that the external action did not happen;
  `authorize` is proposed/needs_review only. The lifecycle is
  exhaustively model-checked (T1 to T9) with a conformance test
  binding the model to this API; see
  `docs/spec/transaction-lifecycle.md`.
- Saga compensation requires a failed step; compensating a
  completed or active saga is refused. An aborted compensation
  replans under a fresh id instead of blocking forever, and
  `saga_status` reports `compensated` once every completed
  compensatable step has a committed compensation.
- One malformed stored transaction record does not stop
  `reconcile_all`: it is reported `unknown` under its mapping key
  and left untouched. Bad or future `executing_since` timestamps
  read as unknown age in `stale_executing`, never as fresh.
- Receipt identity is the canonical JSON body, so `1`, `True`,
  and `1.0` are three different receipts, not one.
- Each transition rewrites the whole document, so reconciliation of
  n executing transactions in a world with many records is O(n^2) in
  record count (measured in `experiments/perf/RESULTS.md`). A
  per-transaction row store is the known scaling limit.
- Saga step creation is sequential, not atomic; a failed creation
  aborts the steps it proposed, but a crash mid-creation can leave
  proposed step transactions without a saga record. Their payloads
  carry the saga_id, so orphans are detectable. Recovery is
  aborting the orphans and retrying under a new saga_id with new
  step tx_ids, because transaction ids are never reused.
