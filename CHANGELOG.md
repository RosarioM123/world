# Changelog

All notable changes to WORLD are documented here, in
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.
Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Builder session 2, 2027-01-02 (suite 3013 to 3043): canonical spec/handoff identities, renamed-DB append refusal, memory write-lock timestamps and corrupt-row verification, kernel plan retry-burn budgeting, SDK genesis/delimiter validation, fieldcrypto v4 key_id binding, receipts planted-trigger refusal, signed-log linkage on registry save, unknown record fields rejected, long saga ids cannot strand compensation. Every fix test-first.
- Builder session 1, 2027-01-02 (suite 2985 to 3013): bounded
  memory writes keep scheduled facts and recorded_at stays
  monotonic under clock skew; provider API keys only go to the
  provider's own host; shared-DAG state expansion is budgeted;
  invariants returning False reject; CLI import pre-validates
  actor/note and empty-world exports round-trip; only authorized
  compensators' saga compensations count. Every fix test-first.
- Builder session 4, 2027-01-01 (suite 2953 to 2985): bitemporal
  memory scheduled/historical writes no longer erase the current
  belief and planted supersession breaks ledger verification;
  kernel retries count against cost and wall-clock caps;
  blank-glyph identities rejected; ledger hash delimiter refused
  in entity ids/actions; `python -m world`; history rows carry
  hash. Every fix test-first.
- Builder sessions 2026-12-30 to 2027-01-01 (kernel layer landed:
  routing, contracts, bitemporal memory, free local ONNX stack,
  end-to-end loop; then three hardening sessions, suite 2620 to
  2953): SDK import/rebuild/timestamp hardening and
  `rebuild_timestamp_index`; engine API body cap, replay rate
  limit, strict query/body handling, capped `/state`; rogue
  attack can no longer commit; CLI memory write path with
  foreign-DB refusal; dashboard moved to canonical `/api/v1`
  routes. Every fix test-first.
- Day 32 19:00 super hard session (2026-12-13, T9 showcase and
  adoption plus adversarial probe, suite 2583 to 2620):
  doc-surface guard tests (every export and module documented,
  one suite count and date across README, STATUS, and the demo
  page); `tools/verify_quickstart.py` fresh-venv quickstart
  verification, recorded run in `REPRODUCE.md`;
  `world.producers` documented in `docs/API.md`; Host-header
  allowlist (`allowed_hosts`, 403 `forbidden_host`, `/health`
  exempt) with `world serve` deriving loopback names and
  refusing empty `--host`/`--api-key`/`--invariants`; field
  envelopes `world-enc-v3` (master key hashed before subkey
  derivation; zero-padded key variants are no longer
  equivalent; v2/v1 still decrypt); `encrypt_fields` overlap
  check sorted-adjacency instead of pairwise quadratic (8000
  fields: 9.5 s to 0.02 s). Three adversarial probes confirmed
  25-plus bugs, fixed test-first: encode-lying actor/note
  breaking the chain after a normal write, invariants
  container subclass silently dropping all invariants,
  `immutable_fields()` with no paths a silent no-op, receipt
  DDL spelling variants (`ON\nCONFLICT REPLACE`,
  `WITHOUT/**/ROWID`) overwriting or dropping first receipts,
  UTF-16 receipt database poisoning on first write, receipt
  removed after observed/verified reopening duplicate
  execution, executing record with foreign receipt bricking
  the transaction, `append_event` signing with an unvalidated
  secret snapshot, registry snapshot race, saver `prune("abc")`
  splintering into per-character thread ids, `put_writes`
  unpacking dict writes into their keys, recovered saga step
  exempt from compensation while the saga terminally failed,
  bootstrap CIs rounding inward past the mean, freshness
  ignoring dangling source links, CLI import breaking on
  U+2028 inside JSON strings, closed stdin traceback,
  invariants module load traceback.
- Day 32 16:00 super hard session (2026-12-13, T8 benchmark
  rigor plus T7 security, suite 2526 to 2583): seed tasks
  expanded 24 to 48 (twelve per bench, truth sizes 1 to 5)
  with preregistration v2 in
  `docs/benchmarks/PREREGISTRATION.md` (fingerprint a61dfdb3;
  v1 preserved); paired arm comparison (`compare_arms`,
  `paired_bootstrap_diff`, `sign_flip_permutation_p`, exact to
  n=20); `minimum_detectable_effect` and reproducible
  `tools/bench_power.py` power table (48 tasks detect about a
  0.10 mean-score gap at paired sd 0.25, per-bench n=12
  descriptive only); CI least-privilege `permissions:
  contents: read` with a workflow guard test. Mutation runner
  bool double-count found and fixed; published scores
  corrected (invariants 52/60, freshness 32/40, benchmarks
  28/40). Three adversarial probes confirmed 20-plus bugs,
  fixed test-first: lying str/int subclasses bypassing the
  reserved-key gate and invariants (now judged as the parsed
  canonical document), Merkle root/inclusion over tampered
  rows, receipt-store poisoning on rejected
  observation/reconcile, stale saga compensation plan,
  receipt store file permissions, prune orphan-write
  resurrection, serde-envelope collision, dangling source
  provenance, projected packet without manifest, Letta
  put_block identity stripping, CLI empty `--file` export.
- Day 32 13:00 super hard session (2026-12-13, T6 real
  framework conformance plus T5 scale, suite 2429 to 2526):
  `world.langgraph_saver.WorldCheckpointSaver`, a real
  `BaseCheckpointSaver` subclass verified against langgraph
  1.3.3 (graph invoke, interrupt/resume, async, serde
  round-trip); pending writes with InMemorySaver semantics
  and orphan writes held until their checkpoint lands;
  list filter/before, copy_thread, prune, delete_for_runs;
  Letta blocks preserve real letta-client BlockResponse
  fields; `conformance` extra and a CI job that fails on
  skipped conformance tests. Scale ceilings measured
  (`experiments/perf/bench_scale.py`): checkpoint storage
  quadratic (1000 checkpoints, 176 MB), hub impact dedupe
  fix 488 ms to 156 ms at 5000 claims, concurrent OCC writers
  exact at 8 writers. Three adversarial probes confirmed 51
  bugs, all fixed test-first across core/server/cli,
  transactions/sagas/actors/crypto, and evidence/handoff.
  Docs: `docs/FRAMEWORK_CONFORMANCE.md`.
- Day 32 10:00 super hard session (2026-12-13, T3 fuzzing plus
  T4 mutation testing, suite 2271 to 2429): `fuzz/` structured
  harness over nine parser and verifier boundaries with committed
  corpus, seeded mutator, crash artifacts, and a bounded CI pass;
  recorded run 180,000 mutations, zero crashes, after fixing
  `verify_inclusion` unknown keys and uppercase hex.
  `tools/mutation.py` seeded AST mutation runner; invariants
  41/60 to 60/60 and freshness 22/40 to 39/40 mutants killed
  after survivor tests. Three adversarial probes confirmed 27
  bugs, all fixed test-first: approval-separation str-subclass
  bypass, NFC identity policy, saga compensation order,
  planted-schema validation, stored non-finite numbers, CLI
  import pre-validation, verified-claim gate. Docs:
  `docs/FUZZING.md`, `docs/MUTATION_TESTING.md`.
- Day 32 07:00 super hard session (2026-12-13, T1 saga
  compensation verification plus T2 stateful differential,
  suite 2182 to 2271): `spec/saga_model_check.py` enumerates
  108,241 abstract two-step saga configurations (397,008
  reduced three-step) and 304,704 reachable states, asserting
  S1 to S10 (compensated is strict and exactly-once, completed,
  active, and failed hide no compensation activity, the plan
  never duplicates a refund or undoes around an unknown
  outcome, begin is idempotent), with five inject-bug
  counterexamples, model-to-code conformance over constructed
  sagas, and a Hypothesis stateful differential machine.
  Writeup: `docs/spec/saga-compensation.md`; guarantees doc
  updated with the evidence and bounds.
- Day 31 22:00 super hard session (2026-12-12, T1 formal
  verification, suite 1912 to 2182): `spec/tx_model_check.py`
  exhaustively explores the transaction lifecycle (status, receipt,
  attempts, cap, ever-verified) over every public action for caps
  None/1/2/3, asserting T1 to T9 (committed implies receipt plus
  prior verification, no re-execution of a receipted action,
  executing returns to authorized only via reconcile with proof of
  absence, terminal reachable from every state), with inject-bug
  teeth and a conformance test binding the model to the real API
  from every status; a Hypothesis stateful machine differentially
  tests random valid and invalid action sequences against the
  model. Writeup: `docs/spec/transaction-lifecycle.md`.

### Fixed
- Saga status hid compensation activity behind active, failed,
  and compensated claims (manual, anomalous, live, and double
  committed compensations, unknown-outcome steps), and a saga
  whose steps all recovered read needs_compensation forever
  with an empty plan. Unknown-outcome transactions (begun
  attempt, flagged, no receipt) could re-authorize for a blind
  retry or abort as never-happened; both now require reconcile
  proof of absence, and reconcile and reconcile_all accept the
  flagged state.
- Three adversarial probes confirmed 40 further bugs, fixed
  test-first: tip, checkpoint-pin, and rotation verification
  checked only the stored hash column, not row content; CLI
  import never verified exported row hashes and re-import
  duplicated history; plain update could forge or erase
  transactions and sagas; scoped invariants were bypassed by
  restructuring the parent; envelope AAD bound a dotted string
  instead of the structural path; planted core table definitions
  were accepted; redact_field raced concurrent writers; short
  HMAC tip keys, bogus escrow linkage, world-readable storage,
  and update_many aliasing; payload and signed-event duplicate
  canonical keys and subclass lies, zero-width approver,
  non-NFC and constructor-bypass actor identities, revocation
  during callbacks, SignedEvent copy and pickle, hostile
  verify_chain iterables; duplicate packet entity ids, projected
  packets indistinguishable from full, rendered-text spoofing
  and dropped provenance, failed verification and refuted
  claims invisible to support, state_diff handoff removal,
  impact duplicate ids, legacy checkpoint lineage, checkpoint
  list snapshot, transcript restore order and presence, and
  benchmark Unicode duplicate scenarios.
- Authorize accepted an executing transaction and returned it to
  authorized with no reconciliation lookup, returning a
  possibly-completed action to the retry pool; authorize is now
  proposed/needs_review only. A forged verified record with no
  receipt could be flagged and aborted; stored receipt and status
  must now agree.
- Reconcile did not pin the executing attempt it checked, so a
  stale absence verdict cancelled a newer in-flight attempt; a
  valid receipt found during a flag race could not land and the
  transaction re-executed. Receipts for a begun attempt now land
  from needs_review, and verify pins transitions and review reason.
- Aborted compensation revived rollback of a fully completed saga;
  save_registry allowed key-epoch rollback and previous-only
  demotion; revoke/rotate race resurrected revoked actors;
  evil-subclass identities bypassed signed-event attribution;
  subclass receipts poisoned the SQLite receipt store; export was
  not a snapshot under a concurrent writer; continuation packets
  could pin content to the wrong version. Three adversarial probes
  confirmed 70 bugs in total this session, all fixed test-first.

### Added
- Day 31 19:00 super hard session (2026-12-12, T9 showcase and
  adoption, suite 1847 to 1912): README python blocks executed by
  tests exactly as printed (caught and fixed quickstart print
  drift); `examples/demo_duplicate_and_tamper.py`, a runnable
  duplicate-refusal and tamper-detection demo with pinned output,
  and `docs/demo-script.md` rewritten around it (the old script
  described the legacy app); `docs/architecture.md` brought
  current with the transaction, actor, signed-event, evidence,
  adapter, and benchmark layers; `docs/API.md` completed to every
  public name, pinned by a completeness test.

### Fixed
- Small-scalar Ed25519 public keys (k*B and (L-k)*B for small k)
  were accepted although their discrete logs are public and
  signatures under them are forgeable by anyone; rejected in
  `is_valid_public_key` and `checkvalid`.
- Transaction idempotency keys were not bound to a world, so a
  shared receipt store could reconcile another world's
  transaction; new keys derive from the world id, legacy stored
  keys still honored.
- Signed attribution could be dropped by a bootstrap registry
  save; preservation now applies on every save.
- Internally impossible transaction records (verified with empty
  history, inconsistent counters, approval without approver) are
  rejected as malformed on read.
- Pattern-scoped `type_stable`/`monotonic` were weaker than the
  unscoped forms inside the covered subtree; scoped checks now
  judge every descendant node.
- Write routes accepted any Content-Type, allowing blind
  cross-origin writes in unauthenticated local-dev mode;
  `application/json` is now required (415 otherwise).
- One malformed envelope blocked `redact_field` entirely and
  could hide an active envelope in `redaction_status`; well-formed
  envelopes shred and malformed rows are reported.
- `update_encrypted` escrowed keys for deterministically refused
  updates and committed pre-encrypted envelopes with no escrow;
  both are refused before escrowing. Envelope AAD now binds the
  world id (legacy envelopes still decrypt in their own world)
  and `key_fp` mismatches are rejected.
- Export/import silently dropped checkpoints; checkpoints are
  carried, pin-validated, and re-pinned to the remapped seq.
- Provenance missed handoff removals and duplicate entity ids;
  packet text allowed section spoofing via embedded newlines;
  `validate_state` accepted duplicate links and lone surrogates;
  stored Letta blocks were under-validated; benchmark per-bench
  CIs lacked the degenerate flag and surrogate ids crashed the
  simulated runner.

### Added
- Day 31 16:00 scheduled continuation (2026-12-12, T7/T8/T9/T5,
  suite 1788 to 1847): `docs/GUARANTEES_AND_LIMITATIONS.md`, every
  guarantee naming its evidence; signed events bind to a persistent
  world id (v2 signing domain, legacy events verify unpinned and
  fail a world pin); `tools/bench_append_event.py` measurement and
  a verified-prefix cache in `append_event` (60 appends 20.5 s to
  1.15 s, flat per append; cache key binds exact records and
  registry, so tampering forces full re-verification).

### Fixed
- Plain `update` could replace the actor registry or empty the
  signed-event log, bypassing the gated APIs; reserved trust-root
  keys now raise `ReservedKeyError` on the plain path.
- Planted SQLite triggers, views, and indexes in a world DB are
  rejected on connect instead of silently rewriting state.
- Saga readers trusted malformed step and compensation records
  (forged committed steps reported completed, malformed records
  crashed readers); records are validated on read and fail closed.
- Redaction left the wrapped key in WAL bytes; redaction now
  checkpoints and truncates the WAL, reports
  `"wal_checkpoint": "deferred"` when a reader pins it, and every
  connection sets `secure_delete` explicitly.
- Benchmark validation accepted a cloned task under a new id,
  double-weighting one scenario; duplicate scenario and duplicate
  ground-truth representation are rejected (dataset fingerprint
  unchanged, seed data untouched).
- Prompt 4 scorer gave degenerate submissions up to 1.0 (shotgun
  hallucinations, keyword stuffing, empty entries); degenerate
  submissions now score 0.0 to 0.25, scripted scores unchanged.

### Added
- Super hard mode kickoff (2026-12-12, T7/T8, suite 1752 to
  1788): benchmark seed tasks expanded 12 to 24 (six per bench,
  six domains); bootstrap percentile confidence intervals and
  Wilson score intervals in `world.benchmarks`, reported per arm
  and per bench with a degenerate-interval flag; dataset
  fingerprint pinned in `docs/benchmarks/PREREGISTRATION.md`
  with a reproducible simulated runner
  (`tools/bench_simulated.py`, simulated only, no model ran);
  `docs/SECURITY_FINDINGS.md` with STRIDE per surface, a
  constant-time comparison audit, and a findings index.

### Fixed
- Simulated benchmark arm could score a rigged perfect 1.0:
  drop-every-Nth never fired for truth sets smaller than N.
  Drop decisions now hash (arm, task, id) at a per-arm percent.
- HTTP API key comparison hashed on both sides, closing the
  key-length timing oracle from raw `compare_digest`.

### Fixed
- Fifth adversarial hardening pass (2026-12-12, Mission Day 31,
  13:00 ramp session, suite 1657 to 1752): LangGraph
  checkpoint_ns isolates checkpoint lineages instead of merging
  namespaces; adapters validate actor, ids, and labels up front
  and reject corrupt stored blocks and checkpoint records;
  decrypt and redact refuse master keys under 16 bytes; field
  paths keep leading empty segments so redaction reaches the
  envelope; blame and tip signing reject corrupt stored hash
  and metadata; CLI import requires one strict export header
  first and huge integers fail cleanly; server detects
  duplicate query params and validates its config. Transactions:
  the verify callback runs once pinned to checked evidence,
  named approvers are recorded and self-approval never counts,
  huge integer timestamps no longer overflow, same-status
  transitions enter history, scalar subclasses normalize to
  plain JSON scalars, a saga is not compensated while steps are
  live and a step cannot masquerade as its own compensation,
  registry replacement preserves signed event attribution,
  receipt stores reject check constraints at open. Evidence:
  packet next_action skips blank actions and subtasks before
  their parent, packet text carries source links, artifact
  provenance, and failed verifications as known errors,
  provenance rejects duplicate ids, empty sources, and unknown
  pinned versions, state_diff sees duplicate-id changes,
  approve_decision rejects cyclic or missing predecessor
  chains, benchmark scoring rejects blank ids, freshness
  triggers reject duplicate subject ids, transcript import
  validates actor and bucket entry shapes.
- Fourth adversarial hardening pass (2026-12-12, Mission Day 31,
  10:00 ramp session, suite 1533 to 1657): legacy row hashes
  verify only as a chain prefix, so a v2 row cannot be downgraded
  to the ambiguous v1 form; redaction shreds every envelope at a
  field and authorizes all keys before deleting any; monotonic
  and type_stable see non-number bridges and container wrapping;
  malformed lock lists fail closed; CLI import validates every
  row before importing any, export refuses any existing world
  database under any name; idempotency key reuse with a different
  payload raises IdempotencyConflictError and deterministic
  internal writers retry under fresh keys; duplicate JSON keys
  rejected in server and CLI input; LangGraph re-put cannot form
  a parent cycle; rotation certificates bind kids unambiguously
  and refuse small-order successors. Transactions: needs_review
  with a receipt can re-verify and commit, saga compensation
  counts executed needs_review steps and compensated is strict,
  observe and reconcile never overwrite a stored receipt, verify
  and commit prove the receipt names the transaction, the receipt
  store is written before the transition, append_event verifies
  existing signatures, malformed saga records raise SagaError,
  hex whitespace is rejected. Evidence: approve_decision refuses
  a second accepted revision anywhere in the chain, projection
  keeps challengers, freshness triggers on challenged claim and
  decision support, combined parent and depends_on cycles are
  rejected, transcript reimport after deletion restores items,
  packet next_action skips blocked tasks, impact includes
  artifacts and verifications, benchmark fingerprints ignore
  ordering.
- Third adversarial hardening pass (2026-12-12, Mission Day 31,
  07:00 ramp session, suite 1378 to 1533): small-order Ed25519
  public keys were forgeable by anyone and accepted by the actor
  registry, chain verifier, and rotation certificates; decode now
  rejects non-canonical points and verification requires the prime
  subgroup. Concurrent writers could bypass invariants (judgment
  was lock-free with no recheck); updates re-judge when committed
  state moves, and checkpoint pins inside its transaction. CLI
  export could destroy another world database or its own via
  hardlink; server string "false" flags enabled unauthenticated
  writes; unknown server fields silently dropped the OCC guard;
  encrypt_fields left secrets plaintext behind dotted-prefix keys;
  benchmark ground truth with a wrong key scored a perfect 1.0;
  idempotency replay after a document wipe returned false success;
  saga compensation squats with the wrong payload counted as
  compensated; record_observation poisoned the receipt store
  before validating; reconcile_all aborted on one bad record.
  Evidence: anonymous challengers were inert, approve_decision
  checked only direct successors, branching supersession hid
  revisions, validated assumptions needed no supporting evidence,
  provenance hid removals. Merkle inclusion leaves now bind seq
  (roots change versus older versions; legacy leaf-only proofs
  still verify but claim no seq).
- Second adversarial hardening pass (2026-12-11, Mission Day 30,
  22:00 ramp session, suite 1270 to 1378): empty API key no
  longer disables server auth, non-ASCII keys compare as bytes,
  failed auth counts toward the write limit, body cap checked
  before buffering; row hash v2 length-prefixes fields so
  actor/note boundary tampering is detected (legacy rows still
  verify, C# verifier updated to match); escrow records are
  append-only; invariant dotted-key bypass and type-change
  invisibility (1 vs True vs 1.0) closed; lone surrogates and
  non-JSON types rejected at write; encryption overlap, aliasing,
  non-canonical index, and envelope-shaped plaintext traps
  closed; fieldcrypto v2 length-prefixed MAC (v1 decrypts),
  strict keys and base64. Evidence: research support status
  delegates to provenance (no divergence), validate_state
  roundtrip gate so mutated states cannot save unloadable,
  challenges targets and ambiguous serves validated, packet and
  text carry verifications, stale warnings, triggers, and all
  next actions, freshness uses claim-mediated support, diff and
  provenance cover verifications and scalars, direct
  contradictors and contested claims flag as challenged,
  challenge leaves historical claims untouched. Cross-module:
  registry replacement gated on ADMIN with revocations
  preserved, append_event validates against the persisted
  registry, retired keys cannot sign after rotation, saga
  compensation squats reported and replanned, verify only from
  observed with a real bool, adapter lineage from config,
  benchmark duplicate ids rejected. Measured costs in
  `experiments/perf/RESULTS.md`.

### Fixed
- Adversarial hardening across the Day 30 modules (2026-12-11,
  Mission Day 30, 19:00 ramp session, suite 1206 to 1270):
  receipt-bearing transactions can no longer be re-authorized,
  re-executed, or aborted through `needs_review`; `authorize`
  gates the caller, not only the approver string, and every
  transition plus saga create/compensate accepts `registry=`;
  `reconcile_all` isolates malformed stored records instead of
  crashing; saga compensation requires a failed step, retries
  under fresh ids, and reports `compensated`; receipt conflicts
  are type-strict (1, True, 1.0 distinct). Freshness triggers are
  stance-aware and cover decisions and assumptions; challenges
  record their target so decision/assumption-cited evidence is
  flagged without a claim; dead claims no longer count as
  support; projection keeps claim evidence; impact walks a
  section-typed graph and gains `impact_of_source`; stored
  records reject unknown keys. One key cannot bind to two
  actors; rotation certificates validate fields and bind to an
  expected actor; chain pins fail closed; checkpoint re-put
  updates in place; benchmark fingerprint covers full task
  content. Measured costs in `experiments/perf/RESULTS.md`.

### Added
- Key rotation, chain tip pinning, simulated benchmark runner,
  and adversarial hardening (2026-12-11, Mission Day 30, 16:00
  ramp session, suite 1100 to 1206): `ActorRegistry.rotate_key`
  with retired-key history so rotation does not break chain
  verification, old-key-signed rotation certificates,
  `verify_chain` expected_tip/expected_length truncation
  detection, `world.benchmarks.run_simulated` (scripted agent,
  labeled simulated, config fingerprint, no model runs).
  Fixed by probing: signed-event payload aliasing and canonical
  collisions (int key 1 vs string "1", NaN payloads), actor
  record coercion (`revoked: "false"` became True), adapter
  no-op deletes writing ledger versions and malformed stored
  records crashing raw, claims citing missing evidence getting
  no re-verification trigger, receipt-store parity gaps between
  in-memory and SQLite, saga payload reserved-key clobbering and
  a new `compensation_blocked` status. Measured costs in
  `experiments/perf/RESULTS.md`.

### Added
- Signed events, per-actor RBAC, framework adapters, benchmark
  design (2026-12-11, Mission Day 30, 13:00 ramp session, suite
  1012 to 1100): `world.actors` (registry, roles, permissions,
  one-way revocation, persisted under the `actors` key) with an
  optional `registry=` RBAC gate on transaction propose,
  authorize, begin_execution, verify, and commit (denial writes
  nothing; without a registry actor strings stay self-asserted);
  `world.signed_events` (Ed25519 per-actor event signing over
  domain-separated canonical payloads, chain verification against
  the registry naming tamper, reorder, impersonation, and
  revoked-actor failures, append-only log persisted under
  `signed_events`); `world.adapters` (duck-typed LangGraph-style
  checkpointer and Letta-style memory blocks over WORLD state, no
  framework dependency, not tested against the real packages,
  which are not installed here); `world.benchmarks`
  (preregistered Handoff/Recovery/Evidence/Drift task schema, 12
  seed tasks, fair-baseline arms, deterministic scoring; no model
  has run them). Guide: `docs/ACTORS_AND_ADAPTERS.md`. Example:
  `examples/actors_signed_events.py`. Measured costs in
  `experiments/perf/RESULTS.md`.

### Added
- Bet 1 O1 transaction hardening and evidence freshness (2026-12-11,
  Mission Day 30, 10:00 ramp session, suite 966 to 1012):
  `world.receipts` (in-memory and SQLite receipt stores, first
  receipt wins, conflicts loud, explicit retention pruning),
  `transactions.reconcile_all` batch crash-recovery procedure with
  classified report, `world.sagas` (multi-step actions, reverse-order
  compensation plan, idempotent compensation proposal,
  uncompensatable steps named), transaction timestamps with
  `stale_executing` detection, payload `max_attempts` caps escalating
  to needs_review, per-record audit history, outcome-less receipts
  rejected, verify callback isolated from the stored record, and
  the continuation packet now carries observed and verified
  transactions. Evidence gains `observed_at`/`valid_until`;
  `world.freshness` classifies fresh/stale/unknown and names claims
  needing re-verification with the decisions resting on them; the
  packet surfaces stale evidence ids and triggers. Guide:
  `docs/TRANSACTIONS.md`. Measured costs in
  `experiments/perf/RESULTS.md`, including the O(n^2) batch
  reconciliation limit.

### Added
- Strategic Research Sprint report (2026-12-08, Mission Day 27,
  07:00 session, Issue #38): `docs/STRATEGIC_RESEARCH_SPRINT_REPORT.md`,
  five tracks, one comprehensive report for Rosario's review. Synthesizes
  the three measured sprint experiments (transaction: WORLD 0 duplicates
  vs naive 0.4964 over 10,000 seeded scenarios; evidence: exact propagation
  in 100/100 challenges to 10,000 entities; cross-model: packet VCR 1.0 vs
  summary 0.4722 and journal 0.6667), a literature review (MemGPT,
  Generative Agents, W3C PROV), a competitor comparison grounded in sources
  checked 2026-12-08 (Mem0, Letta, LangGraph, Temporal), five ranked
  opportunities, three architecture directions, five formal hypotheses, a
  benchmark design (HandoffBench, RecoveryBench, EvidenceBench, DriftBench),
  security and failure-mode analysis, and a recommended direction: build Bet 1
  transaction lifecycle hardening first. Every number traces to an artifact on
  disk; nothing unverified is asserted. Docs only; suite stays 912.
- Zero-Budget Sprint, Assignment 5 (2026-12-06, Mission Day 26,
  13:00 session, suite 905 to 912): GitHub automation (Issue #37).
  Four cheap named jobs join ci.yml on Python 3.12 only, each over
  disjoint already-existing tests or a fast scan, running in parallel
  with the matrix test job: property (the three hypothesis files),
  adversarial (abuse, crash, soak, concurrency, redteam, fuzz, and
  the transaction/evidence failure-injection tests), security-scan
  (bandit 1.9.2 over src/, medium and high only), benchmark
  (bench_core.py at 1000/5000 rows against a recorded baseline with a
  3x tolerance). The benchmark gate is new: bench_core.py gains a
  --json mode, experiments/perf/baseline.json records the measured
  medians, and experiments/perf/check_regression.py fails only past
  the tolerance or when a size or metric has no baseline entry.
- Zero-Budget Sprint, Assignment 4 (2026-12-06, Mission Day 26,
  07:00 session, suite 893 to 905): cross-model continuity
  experiment (`experiments/sprint-crossmodel`, scripted, Issue
  #36). 15 seeded scenarios (5 seeds x 3 families: research
  diligence, finance memo, software task) x 3 conditions (WORLD
  packet, lossy summary, prose journal), 45 handoffs per phase,
  scored by an independent evaluator over 18 required elements
  (Verified Continuity Rate). Phase A measured the shipped packet
  at VCR 0.8889: 1.0 on every state element, 0.0 on the two
  transaction elements, because the packet carried no in-flight
  transactions. The fix: `continuation_packet` now carries the
  world's non-terminal transactions (proposed, authorized,
  executing, needs_review) at the pinned version, with tx id,
  kind, payload, idempotency key, status, and receipt when
  observed; terminal transactions are not carried. Phase B
  re-measured the packet at VCR 1.0 on all 18 elements in all 15
  scenarios. Summary 0.4722 and journal 0.6667 in both phases;
  duplicate and stale-claim rates 0 in every condition (fixed
  readers lose items instead of getting them wrong, as in Prompt
  4); max effect count 1 everywhere, so no interrupted action was
  ever re-executed. Packet word cost 548.2 (Phase A) to 580.9
  (Phase B) against 114.1 (summary) and 203.1 (journal). No
  real-model run is claimed: the Ollama 0.40.21 binary is installed
  and serving locally, but no model could be pulled (the registry
  endpoint times out from this VM); the investigation is recorded in
  the experiment RESULTS.md.
- Zero-Budget Sprint, Assignments 1 to 3 (2026-12-06, Mission
  Day 25 overnight session, suite 868 to 893): audit refresh
  (`docs/AUDIT_REFRESH_2026-12-06.md`); a transaction lifecycle for
  external agent actions (`world.transactions`: Proposed,
  Authorized, Executing, Observed, Verified, Committed, with
  idempotency keys, approval separation, receipt key matching, and
  reconciliation against the external receipt record; Issue #35);
  and two measured experiments. Transaction experiment
  (`experiments/sprint-txn`, simulated): 10,000 seeded failure
  scenarios, WORLD arm 0 duplicate actions and recovery correct on
  all 6,974 fault scenarios at 11.64 ms mean per scenario, naive
  retry baseline 4,964 duplicates (0.4964) and 0.2882 recovery at
  0.21 ms; 200-scenario concurrency batch, 0 duplicates. Evidence
  experiment (`experiments/sprint-evidence`, synthetic): impact
  propagation matched an independent ground-truth closure exactly
  in 100 of 100 seeded challenges across graphs of 200 to 10,000
  entities; `challenge_evidence` at 146.8 ms at 10,000 entities is
  recorded as the evidence machinery's first measured bottleneck.
  No universal exactly-once is claimed; the transaction guarantee
  requires a cooperating external system.
- Prompt 9, Priorities 1 and 2 (2026-12-05, Mission Day 25, suite
  841 to 868): the evidence model. First-class `Source`, `Claim`,
  `Artifact`, and `VerificationResult` entities join the handoff
  state as additive sections (pre-Prompt 9 states load with them
  empty). Sources and artifacts carry SHA-256 content hashes
  (`world.content_hash_for`); claims carry confidence, an
  integrity-only verification status, supersession history, and
  asserter attribution; evidence items gain a `stance`
  (`supports`, `contradicts`, `context`) and an optional typed
  `source_id`; decisions gain `claim_ids`. `validate_state`
  enforces the new graph (unique ids, links resolve, verification
  subjects resolve, tasks may serve claims). New `world.impact`
  module: `dependency_graph`, `impact_of_evidence`,
  `impact_of_claim`, and `challenge_evidence`, which preserves
  the challenged item byte for byte, records the contradiction
  beside it, and flags affected claims contested and disputed.
  Support queries (`unsupported_conclusions`,
  `thesis_challenge_report`, `explain_decision`) report live
  decisions resting on contradicted evidence as
  `evidence_challenged`; the continuation packet carries claims
  and sources verbatim. Model and limitations:
  `docs/EVIDENCE_MODEL.md`. Verification in this layer records
  integrity checks only, never factual truth.
- Prompt 8, new factors (2026-12-05, Mission Day 24c evening mega
  session, suite 827 to 841). Performance: a core benchmark
  yardstick (`experiments/perf/bench_core.py`, results recorded in
  `experiments/perf/RESULTS.md`) and a measured `redact_field` fix:
  the sweep opened one SQLite connection per row (0.55 s over
  2000 rows, hit or miss) and now streams the states in a single
  connection (0.008 s no-hit, 0.012 s with hits), semantics
  unchanged, with a regression test pinning the connection count.
  Reliability: the server answers storage failures (directory
  removed, disk full) as a logged 500 in the app error shape
  (`storage_error`) instead of FastAPI's bare plain-text 500, and
  a new test file pins file-copy backup and restore for the
  primitive (verify, checkpoints, escrowed keys, idempotency, and
  chain continuation all survive the copy; a one-byte-corrupted
  backup fails `verify()`). Observability: `verify_report()`
  names the first broken row (`seq` plus `prev_hash mismatch` or
  `hash mismatch`), `verify()` delegates to it, and `world verify`
  prints the seq and reason; REJECTED verdicts on `/v1/update`
  and `/v1/resume` are now logged, as denials already were.
  Test-infrastructure reliability: the crash-consistency and soak
  drivers delete their temp databases (they previously leaked
  them; repeated runs filled a small /tmp and later disk-full
  failures masqueraded as code failures). Debt register closures:
  L-9 (world_engine docstring names the real root shims), L-10
  (pyproject comment names `src/world` as the kernel), L-13 (demo
  tip key reads `WORLD_DEMO_TIP_KEY`, constant as fallback),
  T-14 (REPRODUCE.md clean-install claim re-verified 2026-12-05),
  D-10 (canonical note for the F5 verify RSS figure). The Python
  3.13 CI failure was investigated and remains unconfirmed: no
  version hazard was found in the source and the timing and
  concurrency suspects pass repeated local runs; see
  `experiments/mission-90/LOG.md` Day 24c for the record.
- Prompt 8 continuation: type-validation hardening across the
  whole public surface (2026-12-05, Mission Day 24b mega session,
  26 commits, suite 627 to 827). The Days 20 to 24 probing pattern
  (wrong types, nulls, oversized values at every entry point) was
  extended from the HTTP routes to every layer, one gap per commit,
  each test-first: core primitives validate version, history-limit,
  checkpoint, blame, and Merkle lookup arguments and reject
  silently coerced write metadata, HMAC and Ed25519 keys, and field
  encryption, decryption, and redaction inputs (an int key used to
  become an all-zero key via `bytes(n)`); the `World` constructor
  validates its name and invariants before opening storage; the
  invariant factories validate path arguments, the lock key, and
  `all_of` members at construction; the handoff dataclasses
  (`Task`, `Decision`, `Evidence`, `Assumption`, `AgentState`)
  validate field types instead of `str()`-coercing malformed
  packets, and `validate_state`, `project_state`, and
  `revision_chain` check their inputs; the provenance and research
  entry points validate ids, versions, and builder arguments (a
  bare string `valuation` used to unpack into a one-letter claim
  and source); `create_app` validates its rate-limit, body-cap,
  API-key, and actor configuration at startup (a string rate limit
  used to 500 every request); the CLI validates its numeric
  arguments (port range, non-negative limits, positive caps) at
  parse time; the transcript producer validates its arguments.
  Also fixed: `fieldcrypto.decrypt` now raises `DecryptionError`
  for a non-dict envelope instead of `AttributeError`, and the
  recorded `test_encrypt_decrypt_roundtrip` flake is fixed with
  its cause measured (the unquoted substring `"123"` appears by
  chance in random hex key fingerprints and base64 ciphertext,
  3 hits in 300 trials, about 1% of runs; the plaintext check now
  uses the quoted JSON string form). New direct module tests pin
  the fieldcrypto envelope contract and verify the pure-Python
  Ed25519 implementation against the RFC 8032 test vector.
- Soak timing gate is non-gating (2026-12-05, Mission Day 24,
  audit T-1, approved by Rosario Dec 4). The soak test still
  measures per-update CPU time at a 2k-row and a 20k-row chain,
  but the three timing thresholds (5x scaling, 5x drift, 50 ms
  absolute cap) now report as a `UserWarning` with the measured
  numbers instead of failing the test, so a loaded shared-CPU CI
  host can no longer turn the suite red. The version counts and
  `verify()` remain the gating asserts. 2 new tests pin the
  threshold-reporting helper. This closes the CI-red-since-Dec-3
  prime suspect; the failing CI test itself was never confirmed
  (CI job logs are not reachable from here).
- Prompt 8 security and reliability, fourth slice (2026-12-05,
  Mission Day 24). Malformed query and path params (`GET
  /v1/state?version=abc`, `GET /v1/history?limit=abc`, `GET
  /v1/proposals/abc`) used to return FastAPI's default
  `{"detail": [...]}` 422 body while every app-raised error
  answers `{"error": ..., "detail": ...}`. `create_app` now
  registers a `RequestValidationError` handler returning 422 in
  the app shape; the status stays 422 and invariant rejections
  keep their `{"status": "REJECTED"}` shape. 3 new tests.
- Prompt 8 security and reliability, third slice (2026-12-03,
  Mission Day 22). A null checkpoint name no longer 500s the
  checkpoint route or silently re-commits the tip on the resume
  route: `POST /v1/checkpoint` and `POST /v1/resume` with a
  null `name` return 400 `name must be a string`, and
  `World.checkpoint` / `World.resume` refuse a non-string name
  with `TypeError` at the primitive, so every caller gets the
  guard. A missing name still 404s as an unknown checkpoint.
  3 new tests (server-abuse null-name tests, core non-string
  name test).
- Prompt 8 security and reliability, second slice (2026-12-02,
  Mission Day 21). The local CLI surface gets the same abuse
  guards the HTTP boundary got on Day 20: CLI input files
  (`update`, `update-many`, `import`, `import-transcript`,
  file or stdin) are capped at 1 MiB
  (`--max-input-bytes`, default 1048576, same default as the
  server's `--max-body-bytes`); over the cap exits 1 with a
  one-line error and nothing is committed. A JSON input nested
  too deeply exits 1 cleanly instead of a `RecursionError`
  traceback, and a bad JSONL or import line aborts before any
  append. `main()` catches `RecursionError` as a clean error,
  covering paths that run after parsing (for example
  `world diff` on a deeply nested committed state).
  `World.history` now refuses a negative limit with
  `ValueError`, so the guard lives at the primitive, not only
  at the HTTP route (which already returned 400). CI gains a
  `dependency-audit` job running pip-audit 2.10.1 on every push.
  13 new tests in `tests/test_world_cli_abuse.py`.
- Prompt 8 security and reliability, first slice (2026-12-01,
  Mission Day 20). HTTP abuse-surface hardening in
  `src/world/server.py`: write bodies are capped at 1 MiB
  (`create_app(max_body_bytes=...)`, `world serve
  --max-body-bytes`, 413 `payload_too_large` over the cap);
  read routes have their own per-IP rate budget
  (`read_limit_per_min`, default 300/min, separate from the
  write budget; `world serve --read-rate-limit`; `/health`
  stays unlimited as a liveness probe); every 401 and 429 is
  logged with the client IP and route path, because the verdict
  log records proposals only and denials otherwise leave no
  trace. The five Prompt 8 agent attacks have tested verdicts
  in `tests/test_world_server_abuse.py` (21 tests): a
  cross-project read is impossible by construction (one world
  per server process); world-name traversal is rejected by the
  existing name check; an update cannot delete or overwrite
  evidence (history and `verify()` survive); no delete route
  exists (DELETE on a read route is 405); a forged actor is
  recorded as claimed unless the server overrides the actor,
  which pins the self-asserted-actor limit (ADR 0006 still
  open) instead of hiding it. Dependency audit 2026-12-01 with
  pip-audit 2.10.1: no known vulnerabilities in the pinned
  dependencies (fastapi 0.141.1, uvicorn 0.53.0, pytest 9.1.1,
  pytest-cov 7.1.0, hypothesis 6.168.0, httpx 0.28.1,
  setuptools 84.2.1).
- Prompt 7 developer experience (2026-11-30, Mission Day 19).
  CLI recoverable errors: a missing or unreadable input file, an
  unwritable export path, or an unopenable storage file now exits
  1 with a one-line `error:` naming the file, instead of a
  traceback (`update`, `update-many`, `import`,
  `import-transcript`); a `$WORLD_DIR` naming a file raises a
  `ValueError` naming the variable and the path; `world serve
  --invariants` with an unimportable module or a missing
  attribute is a clean error naming the module or attribute.
  `world --version` prints the installed version;
  `world list` prints the worlds in the storage dir as JSON,
  skipping `.db` files that are not WORLD databases.
  `examples/handoff_quickstart.py` is a runnable minimal example
  of the agent handoff (save state, load by name from a fresh
  handle, continuation packet, verify). `docs/API.md` is a typed
  reference for the public `world` surface, every signature
  verified against the code. Verified in a fresh venv:
  `pip install -e .` then both quickstarts and a CLI smoke run
  (`--version`, `init`, `update`, `state`, `verify`, `list`)
  all pass unaided. 13 new tests (11 CLI, 2 example subprocess
  tests).
- Prompt 6 investment research pilot (2026-11-29, Mission Day
  18). `src/world/research.py`: `new_research_project` builds a
  research project state (objective, research questions, thesis
  Decision starting `proposed`, bull and bear case Assumptions,
  valuation Evidence whose source is an artifact reference,
  tasks with owners and `serves` links); `affected_by_evidence`
  flags everything one new evidence item affects (decisions
  citing it, assumptions it validated, decisions superseding an
  affected decision, tasks serving an affected decision or
  assumption, dependent tasks, subtasks); `thesis_challenge_report`
  lists what a challenger should attack (unsupported decisions,
  unapproved proposed decisions, low-confidence assumptions,
  invalidated assumptions, open questions, blocked tasks);
  `approve_decision` moves a proposed decision to accepted (pure;
  the approval is saved with actor `human-reviewer`, a
  convention, since actor is self-asserted). `Task.serves` is a
  new optional field in `src/world/handoff.py`, validated by
  `save_state`; stored states without it load with `serves == []`.
  Scripted pilot in `demo/research_pilot.py` with a fresh-process
  resume in `demo/research_pilot_resume.py` and a preregistered
  protocol in `experiments/research-pilot/PROTOCOL.md`: on a
  fictional company with illustrative figures, the five-step loop
  (collect, evaluate, challenge, human approve, new evidence)
  commits seqs 1 to 5, the new evidence flags one decision and
  two tasks, and the resumed process recovers the accepted thesis,
  the weakened flag, and the next action from the world file
  alone. 12 acceptance tests in `tests/test_research.py`,
  including an end-to-end subprocess test of both demo scripts.
- Prompt 5 provenance and verification queries (2026-11-28,
  Mission Day 17). `src/world/provenance.py` answers the five
  Prompt 5 queries as derived views over the committed snapshots
  and the verdict log, with no schema change and no stored
  per-entity provenance fields (Prompt 3 proposal section 8.5
  stays proposed-only): `explain_decision` (why a decision is in
  the project, who introduced it and when, backing evidence,
  supersession chain, support status), `evidence_for_assumption`
  (validating evidence and the version that recorded it),
  `state_diff` (added, removed, and changed entities between two
  committed versions), `decisions_for_evidence` and
  `decisions_for_source` (reverse index from evidence and source
  to decisions), `unsupported_conclusions` (live decisions with
  no evidence, missing evidence, or evidence behind a now
  invalidated assumption), `classify_evidence` (documented
  heuristic over the free-text kind string into source fact,
  model interpretation, or unclassified; it classifies, it does
  not enforce the kind enum, which is still Rosario's open
  decision), and `reconstruct_provenance` (per entity id, the
  introducing version, actor, timestamp, and note, plus every
  later version where its content changed). Human approval is
  reported as unknown, never inferred: WORLD records no approval
  marker and actor is self-asserted. 15 acceptance tests in
  `tests/test_provenance.py`, including reconstruction after
  multiple transitions and at a pinned older version.
- Prompt 4 cross-model handoff: provider-neutral continuation packet
  (2026-11-27, Mission Day 16). `world.continuation_packet` builds
  the eleven fields Prompt 4 names a successor agent needs
  (objective, completed work, remaining tasks, decisions with
  rationale, evidence, unresolved questions, artifact references,
  dependencies, known errors, state version, next action) plus
  assumptions, pinned to the committed version it was built from,
  with REJECTED proposals carried in known errors and artifact
  references deduplicated from evidence sources (WORLD stores the
  reference, not the artifact; no Artifact entity exists). The
  packet is plain JSON plus a deterministic plain-text rendering
  (`world.render_packet_text`), names no model provider, and is a
  reading view, not a state to save back. 14 acceptance tests in
  `tests/test_handoff_continuation.py`.
- Prompt 4 scripted handoff harness (`experiments/prompt4/`, preregistered
  protocol in `PROTOCOL.md`): scripted Agent A works a fixed
  battery-supplier scenario through the shipped `World` path, then
  scripted Agent B runs in a fresh subprocess reading only its bundle
  file, under three conditions (WORLD packet, plain summary, prose
  journal), and answers a fixed 10-item questionnaire scored by the
  harness. Measured scripted run 2026-11-27: continuation success
  packet 1.00, journal 0.65, summary 0.30; lost evidence 0/2/0;
  duplicate work and wrong assumptions 0 in all conditions; bundle
  sizes 451/56/164 words. The journal ties the packet on evidence,
  remaining tasks, and known errors; the packet's edge is
  supersession links, assumption metadata, and version pinning. These
  are scripted-reader numbers (fixed rule-based readers), NOT model
  results: no model-provider credentials exist in this VM, so the
  real two-model run is pending and nothing about model behavior is
  claimed. 7 harness tests pin the scoring rules.
- Prompt 3 data model: the handoff `Task` entity (2026-11-26,
  Mission Day 15). `AgentState` gains a `tasks` section: `Task`
  carries `id`, lifecycle `status` (proposed, in_progress, blocked,
  done, dropped), `owner`, `parent_id` (subtasks), and `depends_on`
  (task dependencies), validated by `save_state` with the same
  referential-integrity rules as decision links (unique ids,
  resolvable parents and dependencies, no cycles). `project_state`
  compacts finished tasks. Additive and backward compatible: stored
  handoffs without a `tasks` key load with an empty task list, and
  no core storage changed. Evaluation, essential-versus-deferred
  decision, schema, migration plan, and the proposed-only items
  (Question entity upgrade, Artifact entity, project metadata,
  evidence `kind` enum) are in `docs/DATA_MODEL_PROPOSAL.md`;
  acceptance tests in `tests/test_handoff_tasks.py` (13 tests).
- Prompt 1 audit deliverables (2026-11-25, Mission Day 14):
  `REPOSITORY_AUDIT.md`, `ARCHITECTURE_MAP.md`, `TECHNICAL_DEBT.md`,
  `IMPLEMENTATION_STATUS.md`. They reconcile all 56 Day 1 audit findings
  (33 closed in Days 2 to 13, 23 still open, each re-verified against the
  current tree) and record 3 fresh findings: stale README test counts (409
  vs 500), a tracked `build/` directory holding a stale server copy, and a
  stale STATUS.md header date. Docs only; no code change. Gate: Rosario's
  review of the audit before Prompt 2 implementation begins.
- Experiment #003 (2026-11-03, preregistered): 8 tasks, 3 conditions,
  72 continuations, blind graded. Assumption retention was the one
  consistent structured-state advantage (A 0.721 vs B 0.500 vs
  C 0.488); revision history tied at ceiling; unverifiable additions
  only under A (12). PRELIMINARY. Full record:
  `experiments/experiment-003/REPORT.md`.
- Prompt 6 release-preparation artifacts (2026-11-05):
  `REPRODUCE.md` (verified reproduction workflow and clean-install
  test), `research/PAPER.md` (unpublished manuscript draft),
  `research/EVIDENCE_REGISTER.md`, `docs/architecture.md` and
  `docs/architecture.mmd`, `demo/` (two-process demonstration), and
  the audit, release-readiness, and validation-protocol documents
  in `experiments/prompt6/`. Nothing in this entry is a release.
- Versioned API under `/api/v1` with deprecated `/api/*` aliases,
  uniform JSON error envelope, and request-ID plus structured logging
  middleware.
- Claim-proving tests: concurrent-write serialization (16 racing
  threads), hash-chain property tests (hypothesis), FastAPI TestClient
  integration tests.
- Coverage gate: pytest-cov enforced at 85% in CI.
- Architecture decision records in `docs/adr/`.
- `docs/SECURITY.md` threat model for the hash-chained ledger.
- `tools/bench.py` ledger benchmarks with published numbers.
- `docs/demo-script.md`: the 2-minute demo script.
- `docs/VISION.md`: the one-page thesis.
- `CONTRIBUTING.md`, issue and pull request templates, Dependabot.
- Multi-entity support for the ledger service: entity registration
  and a paginated ledger query API.
- Multi-agent intent schema: `actor`, `kind`, and `idempotency_key`
  fields on intents.
- The `src/world` primitive: a named, durable JSON document whose
  proposed updates are judged by declared invariants and recorded,
  COMMITTED or REJECTED, in a SHA-256 hash-chained SQLite log, with
  `expected_version` optimistic concurrency.
- Agent handoff interface: typed `AgentState` with `save_state` and
  `load_state`.
- Fleet mission example (`examples/`): WORLD as the shared mission
  layer across processes.
- Invariant helpers `monotonic`, `immutable_fields`, and
  `type_stable`, plus invariant composition with `all_of` and
  documented composition semantics (`docs/spec/`).
- `world diff`, `world export`, and `world import` CLI commands.
- `World.read()` for one-round-trip optimistic concurrency, and
  `World.update_many` batch updates in a single transaction.
- `World.blame`: per-field provenance for the current document.
- HMAC-signed chain tips, Ed25519 signed checkpoints, and a key
  rotation ceremony for tip signing.
- Merkle inclusion proofs for selective disclosure of individual
  versions. A ZK audit spike was evaluated and not adopted.
- Per-field encryption with cryptographic redaction: crypto-shredding
  a field keeps `verify()` green.
- Mechanized verification of the commit protocol: explicit-state
  model checker (`spec/model_check.py`, 1,220,255 explored states,
  properties P1 to P6), a TLA+ transcription, and the writeup in
  `docs/spec/protocol-verification.md`.
- Red-team test suite (database-write attacker vs `verify()`),
  Hypothesis stateful testing against a reference model, `verify()`
  mutation fuzzing, a linearizability checker for `World.update`,
  deterministic simulation testing, and a crash-consistency
  fault-injection harness (`experiments/crash-consistency/`).
- Preregistered lost-update experiment (`experiments/lost-update/`):
  scripted agents lost 33 of 50 updates with no control and 0 of 50
  with `expected_version` plus retry.
- Soak test at 1.06M chained rows (`experiments/soak/`).
- Independent C# chain verifier for the primitive
  (`tools/ChainVerifyWorld/`), sharing no code with the Python
  implementation.
- Primitive benchmarks (`tools/bench_world.py`,
  `tools/bench_contention.py`) with dated records in
  `docs/benchmarks/`.
- Research documentation: rewritten README research framing,
  `research/RESEARCH_OVERVIEW.md`, `research/HYPOTHESIS.md`,
  `research/LIMITATIONS.md`, `research/RELATED_WORK.md`, and a
  refreshed `STATUS.md`.
- Prompt 3 (2026-11-04): handoff schema brought up to the research
  state model. `AgentState` gains an `assumptions` section;
  `Decision` gains `id`, `status`, `supersedes`, and `evidence_ids`;
  `Evidence` gains `id` and `kind`; a new `Assumption` type carries
  `confidence`, `status`, and `validated_by`. `save_state` validates
  the revision graph's referential integrity before proposing.
  All additive: pre-F1 stored handoffs load with defaults.
- Prompt 3 (2026-11-04): `world.handoff.revision_chain(world,
  decision_id)` derives one decision's revision history (original,
  changes, actor, reason, evidence links, current status) from the
  committed snapshots.
- Prompt 3 (2026-11-04): `world.handoff.project_state(state)` builds
  a continuation-ready projection: live decisions and assumptions in
  full, superseded/reversed/invalidated items as compact
  status-marked entries, evidence filtered to referenced items.
- Prompt 3 (2026-11-04): checkpoints record the pinned row's hash;
  `state(checkpoint=...)` and `resume()` verify it before serving
  and refuse repointed checkpoints (`InvariantViolation`). Existing
  databases gain the column additively; pre-F3a checkpoints carry no
  pin and are served unverified.
- Prompt 3 (2026-11-04): the HTTP server accepts a fixed `actor`
  configuration that overrides body-supplied actor labels on writes.

### Changed
- Python dependencies are now declared only in `pyproject.toml`
  (`requirements.txt` removed); install with `pip install -e ".[test]"`.
- CI test matrix is now Python 3.11, 3.12, and 3.13.
- License switched to MIT.
- `docs/SECURITY.md` expanded with a tested threat model for the
  `src/world` primitive, and updated again when signed checkpoints
  closed its top two stated limits.
- Prompt 3 (2026-11-04): the HTTP server fails closed. With no API
  key configured, write routes return 401 unless unauthenticated
  writes were explicitly allowed (`allow_unauthenticated_writes` /
  `world serve --allow-unauthenticated`). The previous fail-open
  default (startup warning, then open writes) is removed.
- Prompt 3 (2026-11-04): `World.verify()` and `World.blame()` stream
  rows instead of materializing the chain; verification memory no
  longer grows with chain length.

### Fixed
- Non-string state keys are rejected, never silently coerced
  (Mission Day 30, 07:00 session, suite 953 to 966):
  `json.dumps` stringifies int, bool, None, and float keys, so
  `update({1: "a"})` committed `{"1": "a"}` with no error: the
  stored document was not the document the caller wrote, and a
  later `{"1": ...}` update overwrote the coerced entry as if it
  were the same field. Worse, `encrypt_fields(key, {1: "secret"},
  ["1"])` skipped the field as absent, because dot paths do not
  resolve against int keys, and returned plaintext with no key
  records and no error. One iterative `_require_string_keys`
  walk (explicit stack, visited set, deep states unaffected)
  now runs at the top of `_canonical`, covering `update`,
  `update_many`, and every writer built on them, and at the top
  of `encrypt_fields` and `decrypt_fields` for direct callers.
  It raises `ValueError` naming the offending key type;
  numeric-looking string keys (`"1"`, `"true"`) commit
  unchanged. Migration for any caller who relied on coercion:
  stringify keys at the call site, where the meaning is known.
  CI run 48678310725 on the Day 29 tip completed success.
- CLI prints deep states instead of exiting 1 (Mission Day 29,
  19:00 session, suite 950 to 953): a committed 1200-deep state
  reads back through the library, the HTTP routes, and
  `world export`, but `world state`, `world read`,
  `world proposal`, and `world blame` exited 1 with "input nested
  too deeply", and `world diff` did the same when an added or
  removed subtree was deep. Those commands printed with
  `json.dumps(indent=2)`, whose encoder recurses per level, while
  the compact encoder storage canonicalizes with does not trip at
  storable depths. One `_print_json` helper now measures depth
  iteratively (early exit past 200 levels) and prints compact past
  that, with a RecursionError catch as backstop; shallow output is
  byte-identical, pinned by test. CI run 48611042123 on the 13:00
  tip completed success, confirming the 3.11 fix.
- Deep payloads, receipts, and transcript merges no longer trip
  on recursion, and the Day 29 deep CLI tests are version-tolerant
  (Mission Day 29, 13:00 session, suite 946 to 950): CI run
  48541924497 on the 07:00 tip failed test (3.11), 2 failed, 944
  passed, named from the job log: the two new deep CLI tests seed
  by committing a 1200-deep state, which the 3.11 JSON encoder
  cannot canonicalize. They now follow the Day 28 pattern (clean
  ValueError on 3.11, full assertions where the state commits),
  plus a direct _diff_values unit test at 1200 levels that runs
  on every interpreter. Same class, probed live: transactions
  propose with a 1200-deep payload, record_observation with a
  1200-deep receipt, and transcript _merge_items on a 1200-deep
  state all raised a raw RecursionError from copy.deepcopy.
  Every copy site in transactions.py and producers/transcript.py
  now uses the iterative _deepcopy_state from core. Four new
  tests pin the deep payload, deep receipt, deep merge, and the
  diff walk.
- CLI diff and import work on deep states (Mission Day 29,
  07:00 session, suite 942 to 946): a 1200-deep state commits and
  reads back, but the two recursive walks left in
  `src/world/cli.py` still tripped on it. `world diff` between two
  committed 1200-deep versions exited 1 with "input nested too
  deeply" for a state WORLD accepted, and `world import` of an
  export holding a 1200-deep version exited 1 the same way after
  the version was already imported, so a partial import was
  reported as a failure and later rows and field-key storage were
  never reached. `_diff_values` and `_envelope_key_ids` now walk
  with an explicit stack, children pushed in reverse so visit
  order (sorted keys, depth-first, list indices; dict insertion
  order for the envelope scan) is exactly the recursive order.
  Fixed edge found while rewriting: the envelope scan checked
  dict values only, so an envelope sitting directly in a list was
  silently missed on import (its key never remapped, no warning);
  the iterative scan checks every child and finds it. Four new
  tests pin the deep diff, diff order, the deep export/import
  round trip, and envelope order and paths.
- Deep-state encryption tests no longer trip on Python 3.11
  (Mission Day 28, 19:00 session, suite 940 to 942): CI run
  48372899209 on the 13:00 tip failed test (3.11) with 3 failed,
  937 passed, and the job log finally names the failing test
  (the log download works again). All three failures are the
  Day 28 13:00 deep-state tests, failing at the test's own
  `assert` line with `RecursionError: maximum recursion depth
  exceeded in comparison`, not in production code: `dict.__eq__`
  recurses per level and on 3.11 counts against the Python
  recursion limit (default 1000), so comparing two 1200-deep
  dicts trips it, while on 3.12 the C recursion limit is separate
  and higher, so the local suite stayed green. The production
  calls all completed on 3.11 (the `problem is None` asserts
  passed on CI). A new iterative `_deep_equal` helper in the test
  file compares with an explicit stack (plus a visited id-pair
  set so cycles terminate), and the four deep comparisons in the
  file use it, including the latent fourth in
  `test_update_encrypted_deep_state_no_recursion`, which passed
  on 3.11 only because `_canonical` trips first there. Two new
  tests pin the helper (1200-deep equal and unequal at the top
  and bottom, a 20000-deep comparison where `==` itself raises
  even on 3.12, shallow cases, cycles). Probed: sibling
  operations (`state`, `verify`, `history`, `blame`,
  `state_diff`, `packet_from_state`) are clean on a committed
  1200-deep state.
- Field encryption works on deep states (Mission Day 28, 13:00
  session, suite 932 to 940): a 1200-deep state commits through
  `World.update`, but `encrypt_fields` and `decrypt_fields` raised a
  raw `RecursionError` (`copy.deepcopy` in both methods, plus the
  recursive inner walk in `decrypt_fields`). A new iterative
  `_deepcopy_state` helper in `src/world/core.py` copies dict/list
  structure with an explicit stack and an id-keyed memo (shared
  references keep their identity, cycles copy without recursion),
  and the decrypt walk is iterative with the exact traversal order
  preserved (depth-first, dict insertion order, list order), so
  which field's error surfaces first is unchanged. Eight new tests,
  including 1200-deep encrypt/decrypt roundtrips, an order pin, and
  the copy guarantees. Fixed edge found while rewriting the walk:
  the old walk checked envelopes only on dict values, so an
  envelope sitting directly in a list was silently left encrypted;
  the iterative walk decrypts it, so encrypt/decrypt roundtrips at
  any path. Measured: `_deepcopy_state` takes about 0.66 ms at 1200
  levels and 2.89 ms at 5000 (linear); a 1200-deep encrypt/decrypt
  roundtrip takes about 1 ms / 3 ms.
- Invariant judgment is iterative, not recursive (Mission Day 28,
  07:00 session, suite 923 to 932): judging a state nested past the
  interpreter recursion limit (about 1000 frames) raised a raw
  `RecursionError` from `World.update` and `World.update_many`,
  even though the state parses and stores fine (json handles about
  5000 levels on 3.12). `_walk_leaves` and `_resolve` in
  `src/world/invariants.py` now use explicit stacks with the exact
  yield order preserved (depth-first, dict insertion order, list
  order), so every shipped invariant judges any parseable state; a
  5000-deep walk takes about 5 ms and a 20000-deep walk about 26 ms.
  Nine new tests, including order pins and version-tolerant
  end-to-end tests through `update` and `update_many` (a clean
  `ValueError` on 3.11, where `_canonical` trips first; never a raw
  `RecursionError`). Test-design note recorded with the tests:
  a raw RecursionError from a deep generator chain must never escape
  a test body, because pytest's `recursionindex()` compares every
  traceback frame's locals (each holding the deep document) and
  spins for minutes formatting the failure.
- Deeply nested stored states are clean errors, not 500s (Mission
  Day 27, 19:00 session, suite 916 to 923): a world file whose state
  was committed on another interpreter version could hold a document
  this interpreter cannot parse (the C parser trips between 5000 and
  10000 levels on 3.12, below 1500 on 3.11). Reading it raised a raw
  `RecursionError` from `state()`, `read()`, `proposal()`, `blame()`,
  and `redact_field()`, and `GET /v1/state`, `GET /v1/proposals/{seq}`,
  and `POST /v1/resume` all returned 500. A new `_loads_state`
  helper converts the parser failure to `ValueError` at all seven
  stored-state parse sites (including the current-tip parse in
  `update()` and `update_many()`), and the three routes return 400
  in the app error shape. `history()` never parsed state (metadata
  columns only) and needed no fix. Seven new tests: the conversion
  pinned by stub, seeded-row read paths that never raise a raw
  `RecursionError`, and the resume route returning 400 with the
  version unmoved.
- Benchmark gate tolerance 3x to 5x (Mission Day 27, 13:00
  session, suite 915 to 916): the benchmark CI job failed twice
  in a row on `append_ms` (1.621/1.498 ms, then 1.501/1.667 ms
  vs 3.0x lines of 1.602/1.467) while every other metric ran at
  or faster than baseline and the local bench on the same tree
  sat at baseline (0.514/0.499 ms). The GitHub runner's write
  path runs stably ~3x this VM's baseline (max observed 3.41x),
  so 3x sat on the runner noise floor. The tolerance is now 5x
  with the observed factors recorded in `baseline.json`; the
  gate still catches >=5x regressions. One new checker test pins
  that 3.5x passes (observed runner noise) and the breach test
  now uses 6.0x.
- CI red test named and fixed at the source (Mission Day 27,
  13:00 session, suite 912 to 915): CI runs 48056420401 and
  47687978117 failed test (3.11) on
  `test_cli_diff_deeply_nested_state_is_clean_error`, a raw
  `RecursionError` from `json.dumps` inside `World.update` of a
  1500-deep state. `_canonical` now converts `RecursionError` to
  `ValueError("state nested too deeply to serialize")`, and
  `update`/`update_many` let that `ValueError` through instead of
  wrapping only `TypeError`; `POST /v1/update` maps it to 400 so
  the server cannot 500 on it. The diff test no longer commits
  the deep state through the library (version-dependent: 3.11
  cannot canonicalize 1500 levels, 3.12 can); it seeds the
  COMMITTED row directly with a valid hash chain and pins that
  `world diff` never tracebacks: exit 1 with a clean error where
  the interpreter trips, valid JSON output where it handles the
  depth (3.13 prints the diff). Two new core tests pin the
  `ValueError` for `update` and `update_many` at 20000 levels,
  and a server test pins the 400. The 3.13 job failures on the
  Dec 6 runs stay unconfirmed: those job logs are truncated
  server-side before the test step.
- A deeply nested JSON body no longer 500s the HTTP server
  (Mission Day 20, Prompt 8): a 120 KB body nested 20,000 levels
  deep returned 500 from an uncaught `RecursionError`. The body
  parser now returns 400 `bad_request` for a body nested too
  deeply, and `POST /v1/update` returns 400 when canonicalization
  hits the same limit; nothing is committed in either case.
- `GET /v1/history?limit=-5` no longer returns the full history
  (Mission Day 20, Prompt 8): SQLite treats a negative LIMIT as
  unlimited, and the route never validated the parameter. A
  negative limit is now 400 `bad_request`.
  a shallow clone (2026-11-26, CI fix): `changed_since` treated the
  truncated history of the default CI checkout (actions/checkout,
  depth 1) as real history, so the boundary commit appeared to touch
  every file and `test_staleness_ok_and_stale` failed on GitHub
  (Python 3.13 at 52b180c, Python 3.11 at 75f75c2) while passing
  locally. `changed_since` now returns None (history unavailable)
  when `git rev-parse --is-shallow-repository` is true. The test is
  hermetic now: it builds a throwaway repo with dated commits and
  asserts ok, sha-ok, uncheckable, and changed verdicts against it,
  plus a shallow-clone regression test. Suite: 511 passed.
- `World._connect` now retries the WAL mode switch briefly when it
  reports "database is locked" (Mission Day 15 continuation,
  Prompt 2): several handles opening a *fresh* world at once could
  raise `OperationalError` from `PRAGMA journal_mode=WAL`, because
  SQLite can report that lock at once instead of honouring the busy
  timeout. The failure was exposed by a new adversarial test
  (concurrent duplicate submission, same idempotency key, 8 racing
  threads); the dedup itself was already atomic, and with the retry
  the event commits exactly once and every submitter gets the
  original seq.
- Prompt 2 adversarial state-integrity tests
  (`tests/test_world_adversarial.py`, 6 tests): concurrent duplicate
  submission commits once; a late-arriving write appends at the tip
  and a raw mid-chain insertion is refused by the schema; a
  checkpoint pointing at a deleted row, or carrying a garbled pin,
  is refused at serve time; a locked-field change attempted by
  another actor is rejected and recorded as evidence. Scenarios the
  suite already covered (concurrent OCC race, sequential
  duplicates, tampered rows, crash mid-update, stale versions) were
  re-verified in place and not duplicated. The guarantees, limits,
  and failure behavior are documented in `docs/SECURITY.md`. Suite:
  510 passed.
- `POST /v1/resume` and `world resume` now accept `expected_version`
  and `idempotency_key`, and `world update-many` now accepts a
  repeatable `--idempotency-key` (Mission Day 15, Prompt 2, audit
  findings C-10 and C-11): the core already supported both
  parameters, but the surfaces could not express them, so a guarded
  resume or an idempotent batch retry was impossible from HTTP or
  the CLI. The resume route validates both fields like the update
  route (wrong types are 400) and returns 409 on a stale version
  instead of succeeding silently; the CLI reports conflicts and
  key-count mismatches as clean errors with exit 1. A stale guard
  wins over a seen key (the version check runs before dedup). Four
  new tests; suite 504 passed.
- README test counts updated from 409 to 504 (Mission Day 15, audit
  finding F-1); STATUS.md header date corrected to 2026-11-26
  (finding F-3). Finding F-2 did not reproduce on this branch: no
  file under `build/` is tracked (`build/` is already gitignored);
  the stale on-disk build copy was removed.
- `tools/export_ledger.py` no longer creates a ledger database on a
  fresh checkout (Mission Day 13, audit finding L-12): the old
  `init_db()` call created `world_state.db` (tables plus the seeded
  entity) as a side effect of a read-only export. A missing database
  now fails clearly with exit 1 naming the path and refusing to
  create one. The export still reads through the engine connection,
  so a WAL sidecar may appear beside an existing database; no rows
  are written.
- `tools/`, `demo/`, and the root shims are now measured by the
  coverage gate (Mission Day 13, audit finding T-9): the coverage
  source in `pyproject.toml` adds `tools`, `demo`, `app`, `engine`,
  and `import_transcript`, and `tests/test_tools_demo_shims.py` adds
  14 smoke tests for their entry points (ledger export round trip
  and missing-database failure, the three bench scripts at tiny
  sizes, guardrail audit pass and flag cases, staleness ok and stale
  cases, write-cost record and report, the demo invariant and the
  agent A then B handoff, the root-shim imports, and the `engine.py`
  and `import_transcript.py` entry points as subprocesses).
  Measured before the tests, the expanded scope was 73% total; with
  them it is 95% and the 85% gate still passes.
- CI now fails unless the independent C# verifier tests actually run
  (Mission Day 13, audit finding T-6): a new `csharp-verifier` job
  runs `tests/test_csharp_verifier.py` and requires "4 passed", so a
  runner without dotnet fails loudly instead of passing the suite
  with the cross-language check silently skipped. The guard was
  verified both ways: 4 passed with dotnet present, and it fails
  with the skip message when dotnet is hidden. dotnet SDK 8.0.426
  is present in this VM, so the verifier tests run locally too.
- A bare `pip install -e .` no longer passes the suite while silently
  skipping the API, security, and property tests (Mission Day 12,
  audit finding T-7): a new guard test in `tests/test_packaging.py`
  asserts `fastapi`, `httpx`, and `hypothesis` are importable and fails
  naming the missing extras and the `pip install -e ".[test]"` fix.
  Measured with the three extras blocked: only 379 of 486 tests
  collect, and 107 API, security, and property tests were silently
  absent before the guard. README no longer says a bare install
  "skips cleanly".
- Hypothesis slowness detection is restored in the property tests
  (Mission Day 12, audit finding T-8): all six settings in
  `tests/test_stateful.py`, `tests/test_chain_properties.py`, and
  `tests/test_backend_parity.py` now use
  `deadline=timedelta(seconds=60)` instead of `None`, and the
  `too_slow` health-check suppression is removed, so pathological
  slowness fails loudly instead of passing silently. All six tests
  pass under the restored settings.
- README no longer overstates atomicity (Mission Day 11, audit finding
  C-5): invariant judgment runs before the write lock, so only the
  version re-check and append are atomic; without `expected_version` a
  write is last-writer-wins on a snapshot that may already be stale.
  `update_many` judges inside the transaction instead.
- CLI and core coverage gaps closed (Mission Day 11, audit findings
  T-4, T-5, T-12): 51 new tests. `world serve` is now tested through
  a stubbed uvicorn (app construction, `--invariants` loading, API-key
  gate, rate limit) plus the missing-extra error path; `update` and
  `update-many` conflict/rejection paths, malformed export lines,
  blank-line skipping, list diffs, and `KeyboardInterrupt` (exit 130)
  are covered through `main()`; malformed Ed25519 tips and rotation
  certificates return False instead of raising; short master keys are
  refused; empty `store_field_keys` is a no-op; `redact_field` skips
  unencrypted and already-redacted versions; `_set_path` error and
  success branches are covered; a pre-F3a database without the
  `pinned_hash` column gains it on open. The `"def serve"` coverage
  exclusion and both serve `pragma: no cover` markers are removed, so
  the gate now measures the serve paths. Measured locally 2026-11-22:
  `src/world/cli.py` 100%, `src/world/core.py` 100%, total 97% (was
  92% overall, cli.py 83%, core.py 96%).
- Writers now wait out a held SQLite write lock instead of failing
  with `OperationalError: database is locked` (Mission Day 10, audit
  finding C-12): every connection through `World._connect` sets
  `PRAGMA busy_timeout = 30000` (was the Python default of 5 s), so
  `update`, `update_many`, and `checkpoint` all wait up to 30 s for a
  legitimate concurrent writer; a pathological hold still fails
  loudly instead of blocking forever. Two new tests cover it: an
  update racing a 6 s held write lock commits once the lock releases
  (it raised `OperationalError` on the pre-fix code), and 16 threads
  x 10 updates each all commit with the chain verifying.
- The `update_encrypted` crash window is now documented in its
  docstring (Mission Day 10, audit finding C-13): escrow, append,
  and seq-tagging are three separate transactions, so a crash or
  `ConflictError` between escrow and tagging leaves key rows with
  `seq = NULL`. That is audit-linkage loss only: decryption looks
  keys up by `key_id`, never by seq, so the envelopes stay
  decryptable and `verify()` is unaffected. A new test pins this: a
  conflicting `update_encrypted` leaves the key escrowed with
  `seq` NULL, appends nothing, and the attempted state's envelopes
  still decrypt.
- CLI commands no longer leak tracebacks on ordinary errors (Mission
  Day 9, audit findings C-9 and C-14): `world diff` and `world blame`
  catch `KeyError`/`ValueError` for unknown or rejected versions and
  print `error: ...` with exit 1, as `world state` already did;
  `world import` catches `InvariantViolation`/`ConflictError` from a
  replay row and aborts with a message naming the row and how many
  versions were already imported; `world import-transcript` catches
  `ImportError` when the `world_engine` package is absent and prints a
  clean error naming the missing package with the install command
  (exit 2, mirroring `world serve` without its extra). `world state
  --checkpoint` also catches `InvariantViolation`, so a repointed
  checkpoint reports cleanly instead of tracing. Seven new tests
  cover the unknown-version, rejected-version, repointed-checkpoint,
  import-abort (both exception types), and missing-`world_engine`
  cases; all seven fail on the pre-fix code.
- Dated reports no longer read as current state on the commit
  question (Mission Day 8, audit findings D-3 and D-11): dated
  addenda appended (bodies untouched) to
  `experiments/prompt3/REPORT.md`, `experiments/prompt6/REPORT.md`,
  `experiments/prompt6/RELEASE_READINESS.md`,
  `experiments/experiment-003/REPORT.md`, and
  `research/EVIDENCE_REGISTER.md`, recording that Experiment #003,
  Prompt 3, and Prompt 6 were committed locally 2026-11-11
  (`0dca725`, `8288dd4`, `9ef3591`) and the same content pushed to
  remote main (`44b0ff2`, `db5b477`, `5e38886`). The release-readiness
  blocker stays open: the work is still unreviewed with no release
  approval.
- `world export` now carries wrapped field keys and `world import`
  stores them, so encrypted fields survive an export/import round trip
  (Mission Day 7, audit finding C-6): the export gains a first line
  naming the source world plus one `{"type": "field_key", ...}` line per
  escrowed key, and import re-tags each key with the new seq of the
  first imported version whose state holds its envelope. Wrapped keys
  are useless without the master key, which is never stored in the
  world and must be carried separately. Import warns on stderr when an
  imported envelope has no escrowed key (a pre-fix export, or a field
  redacted in the source) and when the export comes from a differently
  named world (envelopes are bound to the source world name, so they
  will not decrypt in the new name by design). Three new tests cover
  the same-name round trip, the orphan warning on a legacy export, and
  the name-mismatch warning. `World.field_keys()` lists the escrow.
- Transcript import no longer has a lost-update race (Mission Day 6,
  audit finding C-7): `import_transcript` now runs the optimistic
  concurrency loop, reading `(state, version)` with `World.read()` and
  passing `expected_version=version` to `update()`, re-reading and
  retrying (bounded at 10 attempts) on `ConflictError`. Two different
  transcripts imported concurrently both land; previously the second
  writer silently overwrote the first's merged items. Three new tests
  cover the retry after an injected conflict, a two-thread concurrent
  import of different transcripts, and bounded-retry exhaustion.
- Field paths now use one dot notation with numeric parts for list
  indices (`"items.0.secret"`) across encrypt, decrypt, redact, and
  blame (Mission Day 5, audit findings C-8 and C-15): `_get_path`
  descends through lists, `encrypt_fields` swaps envelopes via a new
  `_set_path` helper instead of a dict-only loop, and
  `decrypt_fields` builds list paths as `items.0.secret` instead of
  `items[0].secret`, so the AAD matches encryption and the `field` in
  decrypt errors matches the identifier `redact_field` expects.
  Previously `encrypt_fields` silently skipped list-nested fields and
  a hand-built list-nested envelope failed authentication on decrypt.
  Five new tests cover the list-nested roundtrip, out-of-range and
  non-numeric indices, the dot-form error name, redaction, and blame.
- CI lint tools are now pinned and the lint scope covers the whole repo
  (Mission Day 4, audit findings T-2 and T-3): the lint job installs
  `ruff==0.17.5` and `mypy==2.4.1` instead of floating latest, and
  `ruff check`, `ruff format --check`, and `mypy` now run over `spec/`,
  `tools/`, `demo/`, and the root shims (`app.py`, `engine.py`,
  `import_transcript.py`) in addition to `src/`, `tests/`, `examples/`,
  and `experiments/`. The build dependency is pinned as
  `setuptools==84.2.1` in `pyproject.toml`. The newly covered scope
  needed 46 ruff findings fixed plus formatting, and 4 mypy errors
  fixed. The preserved `experiments/prompt3/bench.py` is excluded from
  mypy because it shares the module name `bench` with `tools/bench.py`
  in one run (same pattern as the existing Experiment #003 exclusion).
- `Scheduler` in `spec/detsim.py` no longer closes over loop variables
  (Mission Day 4, audit finding T-3, B023): the two `wait_for`
  predicates that captured the loop variables `cid` and `nxt` are now a
  `_wait_for` helper taking the client id as a parameter.
- `test_soak_no_latency_drift` is now load-insensitive (Mission Day 3,
  audit finding T-1): latencies are measured with `time.process_time()`
  (per-process CPU time) instead of wall clock, and the drift check is a
  row-count scaling check (per-update cost at a 20k-row chain within 5x
  of the cost at a 2k-row chain) instead of a same-window comparison
  that could not catch linear growth. The old test failed 2 of 3 runs
  under two concurrent suites; the new test passed 3 of 3 under the
  same load, and a scratch simulation of an O(n) append path (a full
  history scan per update) trips the scaling gate at 5.9x.
- Malformed POST bodies on `/v1/update`, `/v1/checkpoint`, and
  `/v1/resume` now return 400 `bad_request` instead of 500 (Mission
  Day 3, audit finding C-3): malformed JSON, a non-object JSON body,
  and mistyped `actor`, `note`, `idempotency_key`, `name`, or
  `expected_version` fields (including a boolean `expected_version`,
  which used to surface as a misleading 409) are validated before
  reaching the core.
- `GET /v1/state?checkpoint=...` now verifies the checkpoint pin (Prompt 3
  F3a) through `World.state(checkpoint=...)` instead of resolving the
  checkpoint to a seq and reading by version, which served repointed
  checkpoints silently over HTTP. A mismatched pin returns 422
  `checkpoint_pin_mismatch`. (Mission Day 2, audit finding C-1.)
- `GET /v1/state` on an empty world returns `{"version": 0, "state": {}}`
  instead of 404. (Mission Day 2, audit finding C-4.)
- `World.redact_field` now shreds encrypted fields in REJECTED rows too:
  it stopped at the latest committed version, so a rejected attempt's
  envelope stayed decryptable while the receipt implied the field was
  shredded everywhere. `World.redact` and `World.redaction_status`
  resolve envelopes through `proposal(seq)` for the same reason.
  (Mission Day 2, audit finding C-2.)
- `World.update` re-validates `expected_version` inside the write
  transaction, closing a lost-update race where two writers that both
  passed the pre-lock check could overwrite each other. Without
  `expected_version` the write remains last-writer-wins (now documented).
- The HTTP rate limiter no longer trusts `X-Forwarded-For` by default:
  the header is client-controlled, so any client could spoof a fresh IP
  per request and bypass the limit. Opt in with
  `trust_forwarded_for=True` only behind a trusted reverse proxy, and the
  per-IP hit table is now bounded by periodic eviction of stale entries.
- `World.state(version=N)` is now committed-only: a REJECTED proposal's
  seq raises `KeyError` instead of returning the rejected document as if
  it were history. Rejected attempts stay auditable through the new
  `World.proposal(seq)`, also exposed as `GET /v1/proposals/{seq}` and the
  `world proposal` CLI command.
- `fleet_mission` example: `execute_mission` now uses its
  `mission_name` parameter.
- Crash-consistency harness: the SIGKILL now waits for the worker's
  first committed update instead of racing worker startup. The old
  timing made the test fail deterministically on a real disk with no
  durability violation; investigation and evidence in
  `experiments/crash-consistency/FINDINGS-2026-11-02.md`.

## [0.1.0] - 2026-09-21

### Added
- Deterministic append-only state ledger: intents validated by a
  constraint engine (COMMITTED/REJECTED), every attempt hash-chained
  (SHA-256) into a tamper-evident SQLite ledger.
- `verify_chain()`: full chain verification naming the first broken
  record.
- Transcript importer: deterministic stdlib-only parsing of chat
  transcripts into ledger intents (decisions, assumptions, questions,
  constraints, notes), idempotent re-imports.
- FastAPI backend with live dashboard, live Open-Meteo ingestion, and
  rogue-attack simulation.
- `src/` packaging (`world_engine`) with root compatibility shims.
- Independent C# chain verifier (`tools/ChainVerify`).
- 45-test suite, CI on Python 3.12/3.13, ruff + mypy enforcement.
