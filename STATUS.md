# WORLD: Status Dashboard

**Purpose:** single-pointer dashboard. Long-form state lives in
`research/RESEARCH_OVERVIEW.md` and the evidence register in
`research/EVIDENCE_REGISTER.md`.

**Updated 2027-01-02** (builder session 2: contracts canonical spec text and surrogate rejection; handoff canonical ids, blank objective, by-name reads create no world; renamed world DB refuses appends; malformed lock patterns reject; memory surrogate errors, bounded writes keep resuming future beliefs, corrupt rows fail verification cleanly, timestamps inside the write lock; kernel plan counts retry burn and explains ineligible tasks; router rejects mutated NaN tiers; empty cache_dir rejected; duplicate source ids rejected; LangGraph tuple channels normalized; SDK import rejects non-dict intent, non-contiguous genesis, delimiter fields; fieldcrypto v4 binds key_id; receipts trigger planted after open fails closed; save_registry verifies signed-log linkage/world and caches last verified key; SignedEvent identity cached; registry approver must be the caller; unknown tx/saga record fields rejected; abort reasons bounded/display-safe; long saga step ids cannot strand compensation; suite 3043). Before it, **Updated 2027-01-02** (builder session 1: bounded memory writes keep scheduled facts, retract only withdraws the currently-valid belief, recorded_at monotonic under clock skew, current()/belief_at() agreement, Unicode-canonical belief keys, caller embeddings survive export/import; provider keys only go to the provider's host, kernel cost overflow saturates, router rejects negative estimates, unique download .part files; shared-DAG expansion budgeted, invariant False rejects, require_keys() raises, Windows reserved world names rejected; CLI import pre-validates actor/note, empty-world export round-trips, broken pipe exits quietly; only authorized compensators' saga compensations count, actor records require every field; suite 3013). Before it, **Updated 2027-01-01** (builder session 4: memory scheduled/historical facts no longer supersede current belief and planted superseded_at breaks verify_ledger; kernel checkpoint names, retry cost/wall-clock caps, prompt fencing, bounded error reads; routing token caps and finite explain; receipts validation cache and :memory: refusal; signed-event payload eq, malformed-registry verify, blank-glyph identities; update_many key cap, genesis state(version=0), history hash; server state 400, CLI no-create-on-failure and long-note import, python -m world; SDK/engine pipe-delimiter refusal, BLOB verify, sidecar dim race, timestamp rebuild replace, chunked bodyless guard; suite 2985). Before it, **Updated 2027-01-01** (builder session 3: rogue attack can no longer commit on huge/spoof-registered entities; engine API body cap, replay rate limit, bounded rate buckets, no Host redirect, strict query/body, capped /state, dashboard on /api/v1; replay/verify report crafted rows; SDK import identity check, sidecar cannot fail committed writes, rebuild_timestamp_index, intent returns tx id; CLI memory write refuses foreign DBs, empty import/update-many refused; transcript speaker/keyword fixes; kernel surrogate output; suite 2953). Before it, **Updated 2027-01-01** (builder session 2: Dec 31 halt recovery pushed after full-suite verification; ModelSpec traversal fix; SDK import/rebuild/timestamp hardening; surrogate and whitespace-name rejection; API 400/415/duplicate-key and rate-limit env fixes; CLI foreign-DB and symlink cleanup; suite 2919). Before it, **Updated 2026-12-31** (session 3: memory CLI write path (remember/retract/belief-at/beliefs), current_beliefs, scoped recall, kernel recall_limit/summary, escalation bench (81.6% below frontier-first on simulated tasks), reserved-action and infinite-state engine fixes, SDK lock replay, strict API models; suite 2884). Before it, **Updated 2026-12-31** (session 2: memory import/subjects/history CLI, kernel cost-budget and wall-clock caps, recall bench 30 queries, adversarial fixes across routing/contracts/impact/research/local models/adapters; suite 2845). Before it, **Updated 2026-12-31** (kernel layer hardened further: plan/explain, memory stats/export/CLI, ledger planted-fact detection; suite 2816). Before it, **Updated 2026-12-30** (kernel layer landed and hardened: routing,
contracts, bitemporal memory, free local ONNX stack, end-to-end
loop; suite count below). Before it, **Updated 2026-12-13** (Day 32 19:00 super hard session, T9 showcase and adoption plus adversarial probe: doc-surface guard tests (exports/modules documented, one suite count and date across README, STATUS, and the demo page, which still claimed 622 tests from Dec 3); tools/verify_quickstart.py fresh-venv verification recorded in REPRODUCE.md (all six steps PASS, about 8.5 s); world.producers documented; Host-header allowlist against DNS rebinding with serve deriving loopback names; envelope v3 with normalized master key (zero-padded key variants no longer equivalent, v2/v1 still decrypt); encrypt_fields overlap check quadratic to sorted-adjacency (8000 fields 9.5 s to 0.02 s). Three probes confirmed 25-plus bugs fixed test-first, including encode-lying actor/note breaking the chain after a normal write, invariants container subclass dropping all invariants, immutable_fields() no-path no-op, receipt DDL spelling variants (ON newline CONFLICT REPLACE) overwriting first receipts, UTF-16 receipt database poisoning, receipt removed after observed reopening duplicate execution, append_event signing with an unvalidated secret snapshot, saver prune string splinter, recovered saga step exempt while saga terminally failed. Suite 2583 to 2620. Before it, Day 32 16:00 super hard session, T8 benchmark rigor plus T7 security and adversarial probe: seed tasks 24 to 48 with preregistration v2 (fingerprint a61dfdb3), paired arm comparison (paired bootstrap diff plus sign-flip permutation), published power table (48 tasks detect about a 0.10 mean-score gap at paired sd 0.25); CI least-privilege token permissions with guard test; mutation runner bool double-count found and fixed, scores corrected (invariants 52/60, freshness 32/40, benchmarks 28/40, superseding 60/60 and 39/40); three probes confirmed 20-plus bugs fixed test-first, including lying-subclass reserved-key and invariant bypass, Merkle root over tampered rows, receipt-store poisoning on rejected observation, stale saga compensation plan, prune orphan-write resurrection, serde-envelope collision. Suite 2526 to 2583. Before it, Day 32 13:00 super hard session, T6 real framework conformance plus T5 scale and adversarial probe: WorldCheckpointSaver verified against langgraph 1.3.3 with pending writes, orphan-write holding, copy/prune/delete_for_runs, Letta BlockResponse field preservation, conformance CI job; scale ceilings measured, checkpoint storage quadratic at 1000 checkpoints/176 MB, hub impact 488 to 156 ms at 5000 claims; three probes confirmed 51 bugs fixed test-first. Suite 2429 to 2526. Before it, Day 32 10:00 super hard session, T3 fuzzing plus T4 mutation testing and adversarial probe: structured fuzz harness over nine parser and verifier boundaries with committed corpus and bounded CI pass, 180,000 seeded mutations zero crashes after fixing verify_inclusion unknown keys and uppercase hex; seeded AST mutation runner, invariants 41/60 to 60/60 and freshness 22/40 to 39/40 killed after survivor tests; three probes confirmed 27 bugs, all fixed test-first, including approval-separation str-subclass bypass, NFC identity canonicalization across transactions, sagas, signed events and receipts, saga compensation blocked while steps unsettled, planted-schema conflict clauses, stored-state non-finite numbers, CLI import linkage validated before replay, verified-claim gate on challenged or failed support. Suite 2271 to 2429. Before it, Day 32 07:00 super hard session, T1 saga compensation model check plus T2 stateful differential and adversarial probe: saga status and plan exhaustively checked over 108,241 two-step configurations and 304,704 reachable states (S1 to S10, five inject-bug teeth, conformance and Hypothesis machine); modeling found compensation activity hidden behind active, failed, and compensated claims, double refunds reading compensated, unknown-outcome steps not blocking compensation, and all-recovered sagas needing compensation forever, all fixed test-first. Unknown-outcome transactions can no longer re-authorize or abort without reconcile proof of absence (tx model T9 extended, 44 states cap None). Three probes confirmed 40 bugs, fixed across core, transactions, actors, signed events, handoff, provenance, adapters, transcript, and benchmarks, including tip and checkpoint verification checking row content, import verifying the exported chain, plain update unable to forge transactions or sagas, scoped invariants surviving parent restructuring, structural envelope AAD, and failed verification flagging support. Suite 2182 to 2271. Before it, Day 31 22:00 super hard session, T1 formal verification plus adversarial probe and day close: transaction lifecycle exhaustively model-checked (T1-T9, caps None/1/2/3) with model-to-code conformance and a Hypothesis stateful differential machine; modeling found authorize-from-executing bypassing reconciliation. Three probes confirmed 70 bugs, all fixed test-first, including reconcile stale-attempt and receipt-lost-on-flag duplicate-execution races, aborted compensation reviving completed-saga rollback, save_registry key-epoch rollback, revoke/rotate race, evil-subclass signed-event attribution bypass, receipt-store poisoning, export snapshot race, and packet version pinning. Suite 1912 to 2182. Before it, Day 31 19:00 super hard session, T9 showcase and adoption plus adversarial probe: README blocks executed by tests, duplicate/tamper demo, architecture and API docs current, 23 probe bugs fixed including forgeable small-scalar Ed25519 keys and cross-world transaction receipts, suite 1847 to 1912. Before it, Day 31 16:00 scheduled continuation, T7/T8/T9/T5: reserved trust-root keys, world-bound signed events, planted-trigger rejection, saga record validation, redaction WAL checkpoint, append_event verified-prefix cache (60 appends 20.5 s to 1.15 s), benchmark duplicate-representation rejection, Prompt 4 scorer degenerate-submission fix, guarantees and limitations doc, suite 1788 to 1847. Before it, super hard mode kickoff, T7/T8: benchmark preregistration with pinned dataset fingerprint, 24 seed tasks, bootstrap CIs and per-bench breakdown, security findings log with STRIDE and constant-time audit, API key length-oracle fix, suite 1752 to 1788. Before it, Mission Day 31 13:00 ramp session: fifth adversarial hardening pass, LangGraph checkpoint_ns isolation, verify callback runs once, saga compensated strictness, packet completeness, suite 1657 to 1752. Before it, the Mission Day 31 10:00 ramp session: fourth adversarial hardening pass, legacy hash downgrade closed, needs_review resolution path, strict saga compensated, challenger-preserving projection, suite 1533 to 1657. Before it, the Mission Day 31 07:00 ramp session: third adversarial hardening pass, small-order Ed25519 forgery closed, concurrent-writer invariant bypass closed, CLI export destruction closed, suite 1378 to 1533. Before it, the Mission Day 30 22:00 ramp session: second adversarial hardening pass across core, evidence, and cross-module surfaces, row hash v2, fieldcrypto v2, registry and append gates, suite 1270 to 1378. Before it, the Mission Day 30 19:00 ramp session: adversarial hardening of the day's modules, receipt re-execution closed, RBAC parity, saga compensation gating and retry, stance-aware freshness, explicit challenge targets, typed impact graph with impact_of_source, one-key-one-actor, cert and pin validation, suite 1206 to 1270. Before it, the Mission Day 30 16:00 ramp session: key rotation with retired-key history and old-key-signed certificates, chain tip pinning against truncation, simulated benchmark runner, adversarial hardening of signed events, actors, adapters, freshness, receipts, and sagas, suite 1100 to 1206. Before it, the Mission Day 30 13:00 ramp session: signed events, per-actor RBAC with transaction policy gate, duck-typed LangGraph/Letta adapters, benchmark dataset design, suite 1012 to 1100. Before it, the Mission Day 30 10:00 ramp session: Bet 1 O1 landed, receipt store (in-memory and SQLite), reconcile_all batch procedure, sagas with reverse-order compensation, transaction timestamps, stale detection, attempt caps, audit history, packet carries observed/verified transactions, evidence freshness with re-verification triggers in the packet, suite 966 to 1012. Before it, the Mission Day 30 07:00 session: CI run
48678310725 on the Day 29 tip completed success; non-string
state keys are rejected instead of silently coerced, so
update({1: "a"}) no longer commits {"1": "a"} and
encrypt_fields no longer returns an int-keyed secret as
plaintext with no error, suite 953 to 966. Before it, the
Mission Day 29 19:00 session: CI run
48611042123 on the 13:00 tip completed success, confirming the
3.11 fix; CLI state/read/proposal/blame/diff print a committed
1200-deep state compactly instead of exiting 1, because the
indented JSON encoder recurses per level while the compact one
storage uses does not, suite 950 to 953. Before it, the Day 29
13:00 session: CI run
48541924497 on the 07:00 tip failed test (3.11) on the two new
deep CLI tests, which seed by committing a 1200-deep state the
3.11 JSON encoder cannot canonicalize; they are now
version-tolerant with a direct diff-walk unit test, and
transactions payload/receipt copies plus transcript merge use
the iterative deep copy instead of recursive copy.deepcopy,
suite 946 to 950. Before it, the Day 29 07:00 session: CLI diff
and import work on deep states, so `world diff` walks a committed
1200-deep state instead of exiting 1, and `world import` no longer
reports a partial import as a failure when the envelope scan trips
after the version landed; the envelope scan also finds envelopes
sitting directly in a list, which it silently missed before, suite
942 to 946. Before it, the Day 28 19:00 session: the CI
red-test failure is finally named from the job log, and it is a
test-only `==` recursion on 3.11, fixed with an iterative deep
comparison in the encryption tests, suite 940 to 942. Before it,
the Day 28 13:00 session, follow-up
to the 07:00 session: field encryption works on deep states, so
`encrypt_fields` and `decrypt_fields` no longer raise a raw
`RecursionError` on a storable 1200-deep state (iterative deep copy
and iterative decrypt walk, traversal order preserved), suite 932
to 940. Before it, the Day 28 07:00 session, follow-up
to the Day 27 CI-red repair: invariant judgment is iterative, so
a parseable deep state is judged instead of crashing with a raw
`RecursionError`, suite 923 to 932. Before it, the Day 27 19:00
session, follow-ups
to the 13:00 CI-red repair: a too-deep stored state is a clean
`ValueError` from every read path and a clean 400 from the state,
proposal, and resume routes, suite 916 to 923. Before it, the Day
27 13:00 session, CI red test named and fixed at the source:
`_canonical` converts a too-deep state to a clean `ValueError`,
the diff test seeds its deep row instead of committing it through
the library, suite 912 to 916, benchmark tolerance 3x to 5x after
two marginal false-positive breaches. Before it, the Day 27 07:00
session's Strategic Research Sprint report, Issue #38: five tracks,
one comprehensive report for Rosario's review, recommending Bet 1
transaction lifecycle hardening first. Before it, the Day 26 13:00
session's Zero-Budget Sprint Assignment 5: CI automation, named test
suites, security scanning, benchmark regression; the lint failure is
named and fixed at the source).
**Version:** 0.1.0.
**License:** MIT. **Not deployed, not production-ready, no external
users.**

**Tests:** 3043 passing, 0 failing (full suite run locally
2027-01-02, Python 3.12.3, 10 skipped; before that 2919 passing
2027-01-01, 2789 passing
2026-12-30, and before that 2620 passing
2026-12-13; the Day 30 10:00 ramp session added 46 tests (receipt store, sagas, freshness, crash recovery, batch reconciliation, attempt caps, audit history). The Day 30 07:00 session added 13
tests pinning non-string key rejection (parametrized key types
top-level and nested, batch atomicity, encrypt/decrypt
rejection, numeric-looking string keys, deep state). The Day 29
19:00 session added 3 tests
pinning deep CLI printing (state/read/proposal/blame, deep
added-subtree diff, shallow output byte-identical). The Day 29
13:00 session added 4 tests
pinning deep transaction payload and receipt copies, deep
transcript merge, and the diff walk at 1200 levels. The Day 29
07:00 session added 4 tests
pinning CLI diff and import on deep states (1200-deep diff and
export/import round trip, diff order, envelope scan order and
paths). The Day 28 19:00 session added 2 tests
pinning the iterative deep-equality helper used by the deep-state
encryption tests (1200-deep equal and unequal, 20000-deep,
shallow cases, cycles). The Day 28 13:00 session added 8 tests
pinning field encryption on deep states (1200-deep encrypt/decrypt
roundtrips, error-order preservation, the iterative deep copy,
a bare list-element envelope roundtrip). The Day 28 07:00 session added 9 tests
pinning iterative invariant judgment (deep `_walk_leaves` and
`_resolve`, order preservation, end-to-end `update` and
`update_many` on deep states). The Day 27 19:00 session added 7 tests
pinning the too-deep stored-state `ValueError` (conversion by stub,
seeded-row read paths, update and update_many on a deep tip, resume
and read routes returning 400). The Day 27 13:00 session added 4 tests
pinning the too-deep-state `ValueError` (update, update_many,
server 400), the benchmark tolerance (3.5x passes, 6.0x breaches),
and redesigned the diff deep-nesting test to seed
its row. The Day 26 13:00 session added 7 tests
pinning the benchmark regression checker (pass, breach, boundary,
missing size, missing metric, exit codes, bench JSON shape). The
Day 26 07:00 session added 12 tests:
10 pinning the cross-model experiment's evaluator rules, bundle
builders, and readers, and 2 pinning the packet transactions
section. The overnight sprint session added 25 tests: 19 for the
transaction lifecycle (regression, adversarial,
failure-injection, concurrency) and 6 pinning the experiment's
test-double contract. Day 25 kickoff added 27 tests: the evidence
model entities and their validation graph, the impact and
challenge propagation rules, and the challenged-evidence support
queries. Day 24c added 14 tests: the
redact_field single-connection scan, shaped storage-error 500s
on read and write routes, file-copy backup and restore,
verify_report diagnostics, REJECTED-verdict logging, the
crash-round temp-dir cleanup, and the demo tip-key env override.
Day 24b added 200 tests: type
validation at every public entry point (core primitives, signing
and encryption inputs, World constructor, invariant factories,
handoff dataclasses, provenance and research queries, server
configuration, CLI numeric arguments, transcript producer), the
encrypt-roundtrip flake fix with its cause measured, and direct
fieldcrypto and Ed25519 module tests including the RFC 8032
vector. Day 24 added the 422 error-shape slice and the T-1 soak
timing fix).
**Model checker:** 1,220,255 states explored (three
configurations), properties P1 to P6 hold; mutation test catches
the injected P4 violation. **CI:** pytest on Python 3.11, 3.12,
3.13; ruff and mypy in a separate lint job on Python 3.12
(unpinned tool installs, a known weakness, see open items).
**CI status note:** main was red Dec 3 to Dec 6 with one test job
failing per run (failing Python version rotating between 3.11 and
3.13; the others cancelled by fail-fast) and, from Dec 6, the lint
job failing too. The lint failure is now NAMED and fixed: mypy
reported a duplicate module `run_experiment` across the three new
sprint experiment drivers, then 73 type errors in those scripts
that had never been type-checked because mypy stops at the first
duplicate; the drivers were renamed to unique names, the scripts
annotated, and mypy 2.4.1 plus ruff 0.17.5 are clean over the full
CI scope locally. The test (3.11) failure is now NAMED and fixed
(Day 27 13:00): `test_cli_diff_deeply_nested_state_is_clean_error`
failed with a raw `RecursionError` from `json.dumps` while
committing a 1500-deep state, because `_canonical` did not
convert it; the fix converts it to a clean `ValueError` and the
test seeds its deep row instead of committing it through the
library. Correction the same session: the redesigned test
asserted the diff exits 1, but CI run 48127160456 on the new tip
failed test (3.13) on it with `assert 0 == 1`: 3.13 handles 1500
levels end to end and prints the diff, so the test now pins
"never tracebacks" (exit 1 cleanly where the interpreter trips,
valid JSON where it handles the depth). That run also failed the
benchmark job marginally (append 1.621/1.498 ms vs a 3.0x line of
1.602/1.467; every other metric at or faster than baseline, and
the local bench on the same tree is at baseline 0.514/0.499 ms).
The second run on the corrected tip failed it again the same way
(append 1.501/1.667 ms, max 3.41x the VM baseline), confirming
the runner's write path runs stably ~3x the baseline, so the
tolerance is now 5x with the observed factors recorded in
`baseline.json`; the gate still catches >=5x regressions, and a
genuine 3x to 5x slowdown now passes by design. The job logs do download
from the mission environment now (the earlier timeouts are
stale); the two failing 3.13 runs' logs from Dec 6 are truncated
server-side before the test step. Locally the suite passes
repeatedly (916, two full runs) and the abuse/soak/concurrency
subset passes 5x, so no local reproduction exists. Assignment 5
adds named property, adversarial, security-scan, and benchmark
jobs so a future failure is attributable to a suite instead of
hiding inside a whole-matrix failure. The Day 27 13:00 entry of
the prompt-sequence log records the CI status of the new main
tip after the push.

**Committed and pushed 2026-11-11:** Prompt 3 (below) and
Experiment #003 were committed locally as `0dca725` (Experiment #003),
`8288dd4` (Prompt 3), and `9ef3591` (Prompt 6), and pushed to remote
main (remote commits `44b0ff2`, `db5b477`, `5e38886`, plus CI follow-ups
to `b2d63c4`). Local main (`2c5c3b2`) and remote main (`b2d63c4`) have
diverged histories but content-identical trees (verified by the mission
Day 1 audit, 2026-11-12). The work is unreviewed; every Prompt 3 line
below describes the shipped tree, not a working-tree-only state.

---

## Shipped (primitive, `src/world/`)

**World primitive.** One named world = one SQLite file. Stateless
handles, opaque JSON document, invariants judge every proposal,
COMMITTED and REJECTED verdicts appended to a SHA-256 hash
chain. Optimistic concurrency (`expected_version`: exactly one
winner), idempotent retries, checkpoints, committed-only time
travel via full snapshots, `blame`, `update_many` batches,
atomic `read()`. Documented in `docs/adr/0008-world-primitive.md`.

**Prompt 3 architecture strengthening (2026-11-04, committed locally
2026-11-11 as `8288dd4`, pushed as `db5b477`).**

- F1: handoff schema upgrade (`Assumption`, decision `id`,
  `status`, `supersedes`, `evidence_ids`, referential-integrity
  validation in `save_state`), `revision_chain` view.
- F2: HTTP server fails closed; `--allow-unauthenticated` is the
  explicit local-development opt-in.
- F3a: checkpoint `pinned_hash` tamper evidence (verify on read
  and resume).
- F4: server-side actor override.
- F5: streaming `verify()` and `blame()`; peak-RSS delta on a
  20,000-version chain 19.7 MB to 0.8 MB.
- F6: `project_state` projection view.

**Optional layers.** Signed tips (HMAC, Ed25519 with rotation),
Merkle inclusion proofs, per-field encryption with
crypto-shredding redaction, transcript producer.

**Surfaces.** Python API, `world` CLI, `world serve` HTTP API.
Core dependency-free (stdlib only).

---

## Experiments (handoff evidence, `docs/` and `experiments/`)

- **#001 Block (2026-09-17):** WORLD won on governance, 5/5
  decisions with rationales, 7/7 assumptions with confidence,
  zero errors. n=1. DOCUMENTED.
- **#002 Intel + Disney replication (2026-09-17 to 23):** WORLD
  preserved decision governance best in both runs (Intel 3.92 vs
  3.58 vs 3.33; Disney 4.45 vs 4.09 vs 2.82, reference means);
  failed revision history in both runs (2/5). n=1 per run.
  DOCUMENTED, preliminary.
- **#003 (2026-11-03, preregistered, 8 tasks, 72 continuations,
  blind graded):** assumption retention is the one consistent
  advantage (A 0.721 vs B 0.500 vs C 0.488); decisions slightly
  favored baselines; revision history tied at ceiling (1.000
  all); unverifiable additions only under A (12); bundles cost
  2.7x to 3.3x the words. PRELIMINARY, single model family.
  Condition A was hand-authored Markdown; the `World` class was
  never exercised. Committed locally 2026-11-11 as `0dca725`, pushed
  as `44b0ff2`.
- **Prompt 3 revalidation (2026-11-04):** first runs through the
  shipped code path (R1, R2, C1, n=3 per cell). Preservation at
  or near the #003 structured level; no revision regression
  from projection. PRELIMINARY.
- **Prompt 8 security and reliability, first slice (2026-12-01):**
  the HTTP abuse surface is hardened and the five Prompt 8 agent
  attacks have verdicts. Write bodies are capped at 1 MiB (413 over
  it); a deeply nested body is a 400, not a 500; a negative history
  limit is a 400; read routes have their own per-IP rate budget
  (300/min, `/health` exempt); every 401 and 429 is logged with the
  client IP and path. Attack verdicts, all tested: a cross-project
  read is impossible by construction (one world per server process);
  world-name traversal is rejected; an update cannot delete or
  overwrite evidence (history and `verify()` survive); no delete
  route exists; a forged actor is recorded as claimed unless the
  server overrides the actor (the self-asserted-actor limit,
  ADR 0006 still open). Dependency audit 2026-12-01 (pip-audit
  2.10.1): no known vulnerabilities in the pinned deps.
  **Second slice (2026-12-02):** the same guards reach the
  local CLI: input files are capped at 1 MiB
  (`--max-input-bytes`), deeply nested input is a clean error,
  `World.history` refuses a negative limit at the primitive,
  and CI runs pip-audit on every push.
  **Third slice (2026-12-03):** a null checkpoint `name` is a
  400 on the checkpoint and resume routes instead of a 500
  (checkpoint) or a silent re-commit of the tip (resume);
  `World.checkpoint` and `World.resume` refuse a non-string
  name with `TypeError` at the primitive.
- **Prompt 7 developer experience (2026-11-30):** missing input
  files, a `$WORLD_DIR` naming a file, and bad `--invariants`
  specs are now one-line CLI errors instead of tracebacks;
  `world --version` and `world list` exist; a runnable handoff
  quickstart (`examples/handoff_quickstart.py`) and a typed API
  reference (`docs/API.md`) cover the agent-facing surface.
  Verified in a fresh venv: `pip install -e .`, both quickstarts,
  and a CLI smoke run all pass unaided. The handoff example
  imports `Assumption` from `world.handoff`, not from `world`:
  the top-level export gap is open decision D-8, still waiting
  for Rosario's call.
- **Prompt 6 research pilot (2026-11-29):** `src/world/research.py`
  builds a research project state, challenges the thesis, approves
  it as a human, and flags everything new evidence affects, with
  `Task.serves` linking tasks to the decisions and assumptions
  they serve. Scripted pilot (`demo/research_pilot.py`, fictional
  company, illustrative figures) runs collect, evaluate,
  challenge, human approve, and new evidence as seqs 1 to 5; the
  new evidence flags one decision and two tasks, the revised
  thesis is weakened by the invalidated assumption, and a fresh
  process resumes it from the world file alone. SCRIPTED RUN
  ONLY: the roles are fixed scripts, not models, and no investment
  conclusion is claimed. Full record:
  `experiments/research-pilot/PROTOCOL.md` and
  `experiments/research-pilot/results/run-2026-11-29.json`.
- **Prompt 5 provenance queries (2026-11-28):** `src/world/provenance.py`
  derives per-entity provenance and the five Prompt 5 queries from
  committed snapshots and the verdict log, with no schema change:
  why a decision is in the project, what evidence supports an
  assumption, what changed between two versions, which decisions
  depend on a source or evidence item, and which live conclusions
  are no longer supported. Human approval is reported as unknown,
  never inferred; evidence classification is a documented heuristic
  over the free-text kind string. Full record: `tests/test_provenance.py`
  (15 tests) and `docs/state-model.md` (provenance status note).
- **Prompt 4 scripted handoff (2026-11-27):** preregistered
  protocol, one fixed scenario, scripted Agent A through the
  shipped `World` path, scripted Agent B in a fresh subprocess
  reading only its bundle. Continuation success: packet 1.00,
  journal 0.65, summary 0.30; bundle words 451/164/56. The journal
  ties the packet on evidence, remaining tasks, and known errors.
  SCRIPTED RUN ONLY: no model-provider credentials exist in this
  VM, so no two-model run happened and nothing about model behavior
  is claimed. Full record: `experiments/prompt4/PROTOCOL.md` and
  `experiments/prompt4/results/run-2026-11-27.json`.

---

## Verification (primitive)

- **Model checker:** 1,220,255 states, P1 to P6 hold; mutation
  test proves it can fail. `docs/spec/protocol-verification.md`.
- **Lost-update:** 33/50 lost unprotected vs 0/50 with
  `expected_version` + retry (scripted agents). DOCUMENTED.
- **Crash consistency:** 15/15 recorded mid-transaction kills
  recovered; 39 further rounds (2026-11-02) with zero durability
  violations.
- **Soak:** 1.06M rows, integrity held; `verify()` at 75,921
  rows/s and 659 MB RSS in the 2026-10-15 run. Pre-F5 record;
  the soak has not been re-run at scale since streaming
  `verify()` landed.
- **Independent C# verifier:** reproduces chain verification
  with no shared code.
- **Coverage:** 95.16% total over the package plus `tools/`,
  `demo/`, and the root shims (measured 2026-11-24 with the CI
  command, mission Day 13); the CI gate is 85%.

---

## Open items (designed gaps and open decisions)

- **Revision history: unresolved.** #002 failure (2/5, both
  runs) against #003 ceiling (1.000, all conditions). Next:
  harder revision chains with no parity gate on revision
  elements, plus human grading of the preserved #003 25%
  subset.
- **F3b undecided:** bind idempotency keys into the row hash.
  Would break verification of existing databases; the
  idempotency table currently sits outside the chain.
- **Invariants are code, not data:** the database cannot name
  the rule set that judged a historical version. Persisted
  registry is designed, not built.
- **No per-actor identity:** `actor` is self-asserted; no RBAC.
  Prompt 8 (2026-12-01) tested the five agent attacks and hardened
  the abuse surface, but per-actor authorization (ADR 0006),
  requiring auth on read routes, and whole-world deletion semantics
  are still Rosario's decisions, not implemented.
- **External validation: pending.** The protocol is written
  (`experiments/prompt6/VALIDATION_PROTOCOL.md`); zero external
  reviewers have completed it.
- **Release blockers:** Prompt 3 and #003 unreviewed; no release
  approval. See
  `experiments/prompt6/RELEASE_READINESS.md`.
- **Legacy `world_engine` package** still ships in the repo;
  retire-or-merge is a roadmap item.
