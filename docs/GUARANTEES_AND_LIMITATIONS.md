# Guarantees and limitations

What WORLD claims, what backs each claim, and where each claim
stops. Written 2026-12-12 against the tree at that date. Test
counts are collected counts on that date (1,798 tests collected
across `tests/`); counts move as tests are added, so the durable
pointer is the named file, not the number. A claim with no named
evidence does not belong in this document; if you find one, it is
a bug in the document.

Reading rule: a guarantee below is a statement about software
behavior under the tested or explored conditions named beside
it. None of them is a statement that WORLD improves AI agent
reliability in general. That claim is unproven (see Limitations).

## Guarantees, with evidence

### Commit protocol

- **Exactly one winner per expected version.** Two writers that
  both read version V cannot both commit with
  `expected_version=V`; the loser gets `ConflictError` and
  appends nothing. Evidence: exhaustive model checking of the
  commit protocol, 1,220,255 explored states over bounded
  configurations (2 to 3 writers, 2 to 3 operations, adversarial
  invariant verdicts), properties P1 to P6, with a mutation test
  proving the checker can fail (`spec/model_check.py`,
  `docs/spec/protocol-verification.md`,
  `tests/test_protocol_model.py`, 4 tests). Limit: bounded
  exploration, not an unbounded proof; the model assumes SQLite
  `BEGIN IMMEDIATE` writer serialization and abstracts documents
  as opaque tokens.
- **Every proposal gets exactly one verdict row.** Committed and
  rejected proposals are both appended to the hash-chained log;
  rejected rows never advance the committed version. Evidence:
  model-check properties P1 to P3 (same artifacts as above) and
  `tests/test_world_core.py` (42 tests) plus
  `tests/test_world_occ.py` (5 tests). Limit: judgment runs
  before the write lock in `update()`, so without
  `expected_version` a write is last-writer-wins on a possibly
  stale snapshot; `update_many` judges inside the transaction.
- **Idempotent retries do not double-append.** A committed
  `idempotency_key` retry returns the original version.
  Evidence: `tests/test_world_core.py` and
  `test_concurrent_duplicate_submission_commits_once` in
  `tests/test_world_adversarial.py` (8 threads, one key, one
  row). Limit: this depends on the idempotency table,
  which sits outside the hash chain (see Limitations).

### Integrity

- **Partial edits are detected.** `verify()` recomputes every
  hash link and returns False if any row field (state, status,
  note, actor, timestamp) was edited in place, a middle row was
  deleted, or rows were reordered. Evidence:
  `tests/test_redteam.py` (16 tests), whose `*_detected` tests
  pin each case, and `tests/test_verify_fuzz.py` (seeded tamper
  mutations). Limit: tamper-evident, not immutable. Tail
  truncation, full chain rewrite, and forks verify cleanly;
  those limits are themselves pinned by
  `*_undetected_documents_limit` tests in the same file and
  listed in `docs/SECURITY.md`.
- **Parser and verifier boundaries reject mutated artifacts.**
  Structured fuzzing over nine boundaries (AgentState, Actor,
  ActorRegistry, signed events, rotation certificates, inclusion
  proofs, field envelopes, field decode, stored receipt JSON):
  parsers round-trip stably or raise documented exceptions, and
  verifiers never accept a mutated artifact. Evidence:
  `fuzz/` harness and corpus, `tests/test_fuzz_targets.py`
  (800 seeded mutations per target in CI), and a recorded
  180,000-mutation run with zero crashes on 2026-12-13
  (`docs/FUZZING.md`). Limit: structure-aware mutation of valid
  seeds, not coverage-guided fuzzing; SQLite, HTTP, and CLI
  argument parsing are covered by separate abuse suites.
- **Invariant and freshness tests pin module behavior.**
  Mutation testing with a seeded sample: invariants 52/60
  mutants killed, freshness 32/40, benchmarks 28/40 (corrected
  2026-12-13 after a bool double-count in the runner invalidated
  the earlier 60/60 and 39/40 labels), each score recorded with its
  module, test subset, sample, and seed. Evidence:
  `tools/mutation.py`, `docs/MUTATION_TESTING.md`. Limit:
  syntactic operators only; unsampled mutants are not claimed
  killed.
- **Signed tips anchor the chain, if a verifier holds the key.**
  HMAC and Ed25519 signed tips detect rollback and full rewrite
  for a verifier holding key material out of band; the Ed25519
  backend is validated against RFC 8032 section 7.1 vectors.
  Evidence: `tests/test_world_signing_ed25519.py` (20 tests),
  `docs/SECURITY.md`. Limit: no key held out of band, no
  protection; there is no consensus and no third-party
  witnessing.
- **Checkpoint pins are checked before serving.** A checkpoint
  records the pinned row hash; reading or resuming it verifies
  the pin first, and `resume()` appends a new version rather
  than rewriting history. Evidence: `docs/SECURITY.md` (Prompt 3
  F3a) and `tests/test_redteam.py`. Limit: the pin lives in the
  same database, so an attacker who rewrites both the checkpoint
  target and its pin defeats the check; pre-F3a checkpoints carry
  no pin.

### Invariants and state

- **Invariant-violating documents do not commit.** Declared
  invariants judge every transition; a violation is recorded as
  REJECTED evidence and the version does not move. NaN,
  infinities, and non-JSON values are rejected before anything
  is written. Evidence: `tests/test_world_invariants.py` (30
  tests), `tests/test_redteam.py`
  (`test_api_cannot_commit_invariant_violation`). Limit:
  invariants are code, not data. The database cannot name the
  rule set that judged a historical version, and two handles on
  one world can judge by different rules.
- **Handoff state keeps its governance fields.** Decisions carry
  ids, lifecycle status, and supersession links; assumptions
  carry confidence and fact-versus-assumption status;
  `save_state` rejects revision links that do not resolve, and
  the continuation packet carries non-terminal transactions so a
  successor does not repeat finished work. Evidence:
  `tests/test_handoff.py` (19 tests),
  `tests/test_handoff_continuation.py` (14 tests),
  `tests/test_provenance.py` (15 tests). Limit: this is
  representation fidelity under scripted readers and small-n
  experiments, not evidence about what a real model recovers
  (see Limitations).

### Transactions, receipts, and recovery

- **External actions have a recorded lifecycle with
  reconciliation.** Transactions move through proposed,
  authorized, executing, observed, verified, committed (with
  aborted and needs_review exits); every transition is a judged,
  hash-chained update. After a crash, `reconcile_all` classifies
  each executing record against the receipt store as observed,
  retryable, or unknown, and unknown goes to needs_review
  rather than a blind retry. The lifecycle itself is exhaustively
  model-checked: every reachable abstract state for caps None, 1,
  2, and 3 satisfies T1 to T9 (committed implies receipt plus
  prior verification, aborted implies no receipt, no re-execution
  of a receipted action, executing returns to authorized only via
  reconcile with proof of absence), and a conformance test binds
  the model to the real API from every status. Evidence:
  `spec/tx_model_check.py`, `tests/test_tx_model.py`,
  `docs/spec/transaction-lifecycle.md`,
  `tests/test_transactions.py` (34 tests),
  `tests/test_receipt_store.py` (16 tests),
  `tests/test_sagas.py` (7 tests),
  `tests/test_crash_recovery_tx.py` (3 tests),
  `docs/TRANSACTIONS.md`. Limit: duplicate protection holds only
  where the external system honors the idempotency key and keeps
  a durable receipt. WORLD does not provide universal
  exactly-once execution across systems that do not cooperate,
  and a receipt is evidence an outcome was reported, not proof
  the outcome is true.
- **Compensation is planned, never silently executed, and the
  compensated claim is strict.** Saga compensation lists undo
  actions for executed steps in reverse order, names
  uncompensatable steps, and proposes compensation transactions
  idempotently without running them. The status and plan logic
  is exhaustively model-checked: 108,241 abstract two-step
  configurations (397,008 reduced three-step) and 304,704
  reachable states satisfy S1 to S10 (compensated implies every
  executed step undone exactly once with nothing live, in
  review, anomalous, or unknown; completed, active, and failed
  hide no compensation activity; the plan never duplicates a
  refund or undoes around an unknown outcome; begin is
  idempotent), with five inject-bug counterexamples, model-to-
  code conformance over constructed sagas, and a Hypothesis
  stateful differential machine. Evidence:
  `spec/saga_model_check.py`, `tests/test_saga_model.py`,
  `tests/test_saga_stateful.py`,
  `docs/spec/saga-compensation.md`, `tests/test_sagas.py`,
  `docs/TRANSACTIONS.md`. Limit: bounded exploration (two steps
  exhaustive, three reduced), and whether a compensation
  actually undid the external action depends on that system
  honoring its idempotency key and receipt.

### Actors, signed events, evidence freshness

- **Role checks are deterministic, and signed events bind
  actions to keys.** The actor registry answers permission
  questions from id, roles, optional Ed25519 public key, and
  revocation; signed events are verified against registered
  keys, and viewer-role actors cannot append signed events.
  Evidence: `tests/test_actors.py` (12 tests),
  `tests/test_actors_adversarial.py` (10 tests),
  `tests/test_signed_events_hardening.py` (28 tests),
  `tests/test_signed_events_adversarial.py` (10 tests). Limit:
  the registry is an authorization model, not authentication.
  Holding an actor id proves nothing without the signed-event
  key, and key custody is the operator's problem.
- **Stale evidence is labeled, never silently fresh.** Freshness
  is derived at read time from `observed_at` and `valid_until`;
  unknown age is reported as unknown, and a claim whose support
  is all stale, unknown-age, or dead triggers re-verification.
  Evidence: `tests/test_freshness.py` (7 tests),
  `src/world/freshness.py`. Limit: freshness is only as honest
  as the timestamps producers recorded; host clocks are not
  trusted time.

### Benchmarks and evaluation instruments

- **The benchmark instrument is preregistered and its simulated
  runs are labeled simulated.** Forty-eight seed tasks across
  four benches (handoff, recovery, evidence, drift; preregistration
  v2, 2026-12-13, fingerprint a61dfdb3), fair-baseline
  arms fixed in advance, dataset fingerprint pinned, bootstrap
  and Wilson intervals instead of bare point scores, paired
  arm comparison (paired bootstrap difference plus sign-flip
  permutation p), a published power table (48 tasks detect about
  a 0.10 mean-score gap at paired sd 0.25; per-bench n=12 is
  descriptive only), and dataset
  validation that rejects duplicate task ids, duplicate
  scenarios under new labels, and duplicate ground-truth sets.
  Evidence: `docs/benchmarks/PREREGISTRATION.md`,
  `tests/test_benchmarks.py` (10 tests),
  `tests/test_benchmark_runner.py` (27 tests),
  `tests/test_superhard_benchmark_rigor.py` (31 tests),
  `tests/test_benchmark_paired.py`,
  `tests/test_benchmark_seed_expansion.py`,
  `tests/test_benchmark_power.py`, `tools/bench_power.py`
  (seed 20261213). Limit:
  no model has run these tasks. There are no benchmark results,
  only an instrument and scripted simulated checks.
- **The Prompt 4 handoff scorer resists degenerate
  submissions.** Empty or constant entries, one-word substrings,
  echoing the bundle, keyword stuffing, and shotgun extras score
  low; the scripted packet, journal, and summary scores are
  1.00, 0.65, and 0.30. Evidence:
  `experiments/prompt4/PROTOCOL.md` (including the 2026-12-12
  scorer hardening amendment with before-and-after degenerate
  scores), `tests/test_prompt4_harness.py` (14 tests). Limit:
  n=1 scenario, rule-based readers, no real-model run; guessed
  ids and a guessed state version still earn their points,
  because no text rule distinguishes a guess from a recovery.
- **LangGraph conformance is real-package tested; Letta is
  block-shape tested.** `world.langgraph_saver.WorldCheckpointSaver`
  is a `BaseCheckpointSaver` subclass verified against
  langgraph 1.3.3 / langgraph-checkpoint 4.3.2 (real graph
  invoke, interrupt/resume, async, serde round-trip), and
  Letta blocks preserve the real letta-client 1.12.1
  BlockResponse fields round-trip. Evidence:
  `docs/FRAMEWORK_CONFORMANCE.md`,
  `tests/test_langgraph_conformance.py` (9 tests),
  `tests/test_letta_conformance.py` (8 tests), CI job
  `framework-conformance` failing on skips. Limits: no live
  Letta server was run (PyPI letta is now a CLI); prune and
  delete_for_runs can sever DeltaChannel history; checkpoint
  storage growth is quadratic in lineage length (1000
  checkpoints, 176 MB measured) until prune or thread
  rotation.

## Limitations, plainly

- **Tamper-evident, not immutable.** Anyone holding the database
  file can truncate the tail, rewrite the whole chain
  consistently, or fork it, and `verify()` returns True. Signed
  tips help only a verifier who holds key material out of band.
  No consensus, no third-party witnessing. Tested limits:
  `tests/test_redteam.py`, `docs/SECURITY.md`.
- **Integrity is not truth.** A valid hash chain proves the
  record was not altered after the fact. It does not prove the
  recorded decisions were right, the evidence was real, or an
  external action actually happened. A receipt proves an outcome
  was reported, not that it is true in the world.
- **Exactly-once needs external cooperation.** Idempotency keys
  dedupe retries inside WORLD and against cooperating external
  systems with durable receipts. Against a system that ignores
  keys or loses receipts, WORLD provides durable intent and
  reconciliation, not exactly-once execution. The idempotency
  table itself is outside the hash chain: deleting a key row
  lets a retry commit twice while the chain verifies.
- **No live model runs yet; simulated only.** The benchmark
  suite and the Prompt 4 harness have run scripted agents only.
  No model-provider credentials exist in this environment, so
  cross-model handoff behavior, hallucination rates, and any
  general reliability claim are unmeasured. Earlier handoff
  experiments were small-n (n=1 per run in #001 and #002, 8 tasks
  in #003), one model family, and #003's structured condition
  never exercised the shipped code; revision history is
  unresolved between #002 (failed) and #003 (ceiling tie). See
  `research/LIMITATIONS.md`.
- **Not production-ready.** v0.1.0 prototype. No external users,
  no deployments, not on PyPI. One SQLite file per world, no
  replication or sync protocol, writers serialize on the SQLite
  write lock, `verify()` is O(n) in chain length, and snapshot
  storage grows with every version. The GitHub Pages demo deploy
  is pending: the workflow fails until Pages is enabled in the
  repository settings, so there is no live demo site to point at.
- **Confidentiality is opt-in and partial.** Documents, notes,
  actors, and rejected attempts are cleartext to anyone with
  read access to the file, except fields explicitly encrypted
  with the per-field crypto layer. Timestamps come from the host
  clock and are not trusted time, though backdating a row is
  detected by the hash.
- **Test counts are not reliability evidence.** The suite
  demonstrates software behavior under tested conditions,
  including adversarial and failure-injection tests. It says
  nothing by itself about agent reliability, human auditability
  in practice, or adoption, none of which have been measured
  with external users.
