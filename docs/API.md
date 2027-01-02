# WORLD API reference (`world` package)

Version 0.1.0 (`world.__version__`), verified against the code
2026-12-12. A test pins that every name in `world.__all__`
appears in this document.
Every signature below was read from the shipped code, not typed
from memory. The legacy `world_sdk` client has its own reference
in `docs/SDK.md`; the legacy `world_engine` package is documented
in `ARCHITECTURE_MAP.md` and is not covered here.

Install: `pip install -e .` (core, stdlib only);
`pip install -e ".[server]"` adds the HTTP API;
`pip install -e ".[test]"` adds the test tools.
Start here: `examples/quickstart.py` (primitive),
`examples/handoff_quickstart.py` (agent handoff),
`examples/demo_duplicate_and_tamper.py` (duplicate refusal and
tamper detection).

## Configuration

One named world is one SQLite file. Storage dir resolution, in
order: `--dir` (CLI) or the `dir=` argument (Python), then
`$WORLD_DIR`, then `~/.world`. The dir is created if missing. A
`$WORLD_DIR` that names a file (not a directory) raises
`ValueError` naming the variable and the path; the CLI reports
it as a one-line `error:` with exit 1.

## Errors

- `world.core.InvariantViolation(reason, seq=None)`: a proposal
  was judged and rejected. `seq` is the rejected row's sequence
  number. The CLI prints `rejected (seq N): <reason>` and exits 1.
- `world.core.ConflictError`: an `expected_version` guard failed.
  The CLI prints `conflict: ...` and exits 1; the HTTP API
  returns 409.
- `ValueError`: invalid input (bad world name, bad config, a
  revision-graph violation in `validate_state`, a malformed
  export). The CLI prints `error: ...` and exits 1.
- `TypeError`: a mistyped argument (a non-dict state, a
  non-string checkpoint name). The CLI prints `error: ...`
  and exits 1; the HTTP API returns 400 for a null checkpoint
  name.
- `KeyError`: an unknown version, checkpoint, proposal seq, or a
  world with no saved handoff state. The CLI prints `error: ...`
  and exits 1.
- `OSError` and `sqlite3.Error` at the CLI boundary (missing
  input file, unwritable output path, unopenable storage) are
  reported as one-line `error:` messages with exit 1, never as
  tracebacks.
- `world.core.IdempotencyConflictError`: an idempotency key was
  reused for a different payload. The write is refused, never
  silently applied or silently dropped.
- `world.core.ReservedKeyError`: a plain update tried to change
  a reserved trust-root key (`world.RESERVED_TRUST_KEYS`, the
  `actors` registry, the `signed_events` log, and the
  `transactions` and `sagas` records). Those keys
  change only through their gated APIs.
- `world.core.RedactedError`: a read touched a field whose key
  was crypto-shredded by redaction.
- `actor` on a plain update is self-asserted. Identity is
  verified only where opted into: a persisted actor registry
  (`world.actors`) gates transaction transitions and signed
  events (`world.signed_events`) by role and Ed25519 key. See
  `docs/SECURITY.md` and `docs/SECURITY_FINDINGS.md`.

## Primitive: `world.core.World`

`World(name, *, dir=None, invariants=None) -> None`. The name
must match `[A-Za-z0-9][A-Za-z0-9_-]*`. Opening creates the
database when absent; the same call reopens an existing world.

- `World.update(state: dict[str, Any], *, actor: str | None = None, note: str = "", expected_version: int | None = None, idempotency_key: str | None = None) -> int`
  Replace the document wholesale. Returns the committed seq, or
  raises `InvariantViolation` (rejected rows are still appended
  to the log as evidence). A repeated `idempotency_key` returns
  the original seq without appending. A stale
  `expected_version` raises `ConflictError`.
- `World.update_many(states: Iterable[dict[str, Any]], *, actor: str | None = None, note: str = "", expected_version: int | None = None, idempotency_keys: Iterable[str | None] | None = None) -> list[int]`
  Judge and append a batch inside one transaction; returns the
  seqs. A key-count mismatch raises `ValueError` before anything
  is appended.
- `World.state(*, version: int | None = None, checkpoint: str | None = None) -> dict[str, Any]`
  Current document, or the committed snapshot at a version or
  checkpoint. Time travel is committed-only: a REJECTED seq
  raises `KeyError`. Checkpoint reads verify the pin recorded at
  creation.
- `World.read() -> tuple[dict[str, Any], int]`
  Atomic `(state, version)` pair: the OCC read half, for use
  with `update(..., expected_version=version)`.
- `World.checkpoint(name: str) -> int`
  Pin the current version under a name; returns the pinned seq.
- `World.resume(name: str, *, actor: str | None = None, note: str | None = None, expected_version: int | None = None, idempotency_key: str | None = None) -> int`
  Restore a checkpoint's document as a new version. History is
  append-only; resume never rewrites it.
- `World.checkpoints() -> list[dict[str, Any]]`
- `World.history(limit: int | None = None, *, since_seq: int | None = None, tail: bool = False) -> list[dict[str, Any]]`
  The verdict log, oldest first: every COMMITTED and REJECTED
  row with seq, timestamp, actor, note, status, and hash. A
  negative limit raises `ValueError` (Prompt 8: SQLite would
  otherwise treat it as unlimited and return the full log).
- `World.proposal(seq: int) -> dict[str, Any]`
  One proposal row, any status.
- `World.verify() -> bool`
  Recompute the whole hash chain (streaming, constant memory in
  chain length). True only if every link matches.
- `World.blame(path: str, *, version: int | None = None) -> dict[str, Any] | None`
  Who last changed a dot-separated field path, and when.
- `World.version -> int` (property)
  Sequence number of the latest COMMITTED version, 0 when empty.
- `World.name -> str`, `World.path -> Path`
  The world name and the database file path.

Optional layers on the same class: signed tips
(`sign_tip`, `sign_tip_ed25519`, `verify_tip`,
`verify_tip_ed25519`, `rotate_ed25519`), Merkle inclusion
proofs (`merkle_root`, `inclusion_proof`, `verify_inclusion`),
and per-field encryption with crypto-shredding redaction
(`encrypt_fields`, `decrypt_fields`, `redact_field`,
`redact`, `field_keys`, `store_field_keys`,
`redaction_status`). See `docs/SECURITY.md` for their limits.

## Handoff: `world.handoff`

The agent-facing layer. States are stored under the reserved
document key `"handoff"`; other document keys are preserved.

Types (all dataclasses with `to_dict` / `from_dict`):

- `AgentState(objective: str, decisions: list[Decision] = [], evidence: list[Evidence] = [], open_questions: list[str] = [], next_actions: list[str] = [], assumptions: list[Assumption] = [], tasks: list[Task] = [], sources: list[Source] = [], claims: list[Claim] = [], artifacts: list[Artifact] = [], verifications: list[VerificationResult] = [])`
- `Decision(text: str, rationale: str = "", id: str = "", status: str = "accepted", supersedes: str | None = None, evidence_ids: list[str] = [])`
  Status is one of `("proposed", "accepted", "superseded",
  "reversed")`.
- `Evidence(claim: str, source: str = "", id: str = "", kind: str = "", source_id: str | None = None, stance: str = "supports", observed_at: str = "", valid_until: str = "", challenges: str | None = None)`
  `stance` is `"supports"` or `"contradicts"`; `challenges` names
  the evidence id this item contradicts.
- `Source(reference: str, id: str = "", title: str = "", kind: str = "", content_hash: str = "", retrieved_by: str = "", retrieved_at: str = "")`
  A first-class source a claim or evidence item rests on.
- `Claim(text: str, id: str = "", status: str = "asserted", confidence: str = "medium", verification: str = "unverified", evidence_ids: list[str] = [], supersedes: str | None = None, asserted_by: str = "", asserted_at: str = "")`
  An assertion whose support can be inspected and challenged.
- `Artifact(location: str, id: str = "", kind: str = "", title: str = "", produced_by: str | None = None, content_hash: str = "")`
  A produced file or object the work refers to.
- `VerificationResult(subject_id: str, check: str, outcome: str, id: str = "", subject_kind: str = "claim", detail: str = "", verified_by: str = "", verified_at: str = "")`
  The recorded outcome of one deterministic verification check.
- `content_hash_for(content: str | bytes) -> str`
  SHA-256 hex digest of source or artifact content.
- `Assumption(text: str, id: str = "", confidence: str = "medium", status: str = "active", validated_by: str | None = None)`
  Confidence is one of `("low", "medium", "high")`; status is
  one of `("active", "validated", "invalidated", "stale")`.
- `Task(title: str, id: str = "", status: str = "proposed", owner: str = "", parent_id: str | None = None, depends_on: list[str] = [], serves: list[str] = [])`
  Status is one of `("proposed", "in_progress", "blocked",
  "done", "dropped")`. `serves` lists decision or assumption
  ids the task serves (Prompt 6).

Functions:

- `save_state(world: World | str, state: AgentState, *, actor: str = "agent", note: str = "handoff save", expected_version: int | None = None, idempotency_key: str | None = None) -> int`
  Validate the revision graph, then save as a judged version.
  Accepts a world name, so the caller needs no prior handle.
  Returns the committed seq.
- `load_state(world: World | str, *, version: int | None = None, checkpoint: str | None = None) -> AgentState`
  Load the canonical handoff state. Raises `KeyError` when no
  handoff was ever saved.
- `validate_state(state: AgentState) -> None`
  Referential integrity of the revision graph: unique ids,
  supersession targets exist and have no cycles, a
  `"superseded"` decision has exactly one successor, every
  `evidence_ids` / `validated_by` / `parent_id` / `depends_on` /
  `serves` entry resolves. Raises `ValueError` on the first
  violation.
- `project_state(state: AgentState) -> AgentState`
  Reading view that compacts finished items without ever
  presenting superseded items as current.
- `revision_chain(world: World | str, decision_id: str) -> list[dict[str, Any]]`
  One decision's history across versions.
- `continuation_packet(world: World | str, *, version: int | None = None, projected: bool = False) -> dict[str, Any]`
  The provider-neutral bundle a successor agent consumes,
  pinned to the committed version it was built from
  (`state_version` in the packet). Format
  `"world-continuation/1"`. REJECTED proposals at or before
  that version are carried in `known_errors`. Every packet
  carries additive `projected` (bool) and `projection` fields
  within that format: a full packet has `projected` False and
  `projection` None; a `projected=True` packet has
  `projected` True and a manifest naming compacted items,
  dropped evidence and verifications (failed ones stay in
  `known_errors`), and pruned links, so it cannot be mistaken
  for the full state.
- `packet_from_state(state: AgentState, *, state_version: int, world_name: str = "", rejected: list[dict[str, Any]] | None = None) -> dict[str, Any]`
  Pure builder for the same packet from an in-memory state.
- `render_packet_text(packet: dict[str, Any]) -> str`
  Deterministic plain-text rendering of a packet.

Top-level exports: `world` exports `AgentState`, `Decision`,
`Evidence`, `Task`, `Source`, `Claim`, `Artifact`,
`VerificationResult`, `content_hash_for`, `save_state`,
`load_state`, `continuation_packet`, `packet_from_state`, and
`render_packet_text`. `Assumption`, `project_state`,
`revision_chain`, and `validate_state` are importable only from
`world.handoff` today; closing that gap is open decision D-8
(`TECHNICAL_DEBT.md`), which still waits for Rosario's call.
`world.HUMAN_REVIEWER_ACTOR` is the `"human-reviewer"` actor
convention recorded by `approve_decision`; it is a label, not
verified identity.

## Evidence impact: `world.impact`

Deterministic dependency propagation over the handoff links.
Challenging evidence preserves the original, records the
challenge next to it, and flags everything downstream; nothing
resting on contradicted evidence keeps reading as settled.

- `dependency_graph(state: AgentState) -> dict[str, list[str]]`
  Who depends on whom, as an adjacency map over entity ids.
- `impact_of_evidence(state: AgentState, evidence_id: str) -> dict[str, list[Any]]`
- `impact_of_claim(state: AgentState, claim_id: str) -> dict[str, list[Any]]`
- `impact_of_source(state: AgentState, source_id: str) -> dict[str, list[Any]]`
  Everything that rests on the named item, transitively.
- `challenge_evidence(state: AgentState, evidence_id: str, *, challenge: Evidence) -> tuple[AgentState, dict[str, list[Any]]]`
  Record a contradiction against one evidence item; returns the
  new state and the impact report. Evidence freshness
  classification and re-verification triggers live in
  `world.freshness`.

## Provenance: `world.provenance`

Derived views over committed snapshots and the verdict log. No
schema change, no new storage. `actor` stays self-asserted, so
introduced-by answers which actor string recorded an entity,
never which human. `human_approved` is reported as null with
the reason recorded: no approval marker exists.

- `reconstruct_provenance(world: World | str, *, version: int | None = None) -> dict[str, dict[str, dict[str, Any]]]`
  Per entity id, first appearance (seq, actor, timestamp, note)
  and every version where it changed.
- `explain_decision(world: World | str, decision_id: str, *, version: int | None = None) -> dict[str, Any]`
- `evidence_for_assumption(world: World | str, assumption_id: str, *, version: int | None = None) -> dict[str, Any]`
- `state_diff(world: World | str, from_version: int, to_version: int) -> dict[str, Any]`
  Added, removed, and changed decisions, assumptions, evidence,
  and tasks between two committed versions.
- `decisions_for_evidence(world: World | str, evidence_id: str, *, version: int | None = None) -> list[dict[str, Any]]`
- `decisions_for_source(world: World | str, source: str, *, version: int | None = None) -> list[dict[str, Any]]`
- `unsupported_conclusions(world: World | str, *, version: int | None = None) -> list[dict[str, Any]]`
  Live decisions whose support is gone or weakened.
- `classify_evidence(evidence: Evidence) -> str`
  Documented heuristic over the free-text `kind` string into
  `source_fact`, `model_interpretation`, or `unclassified`. It
  classifies; it does not enforce. A real kind enum is open
  decision D-8 territory (proposal section 8.4).

## Research pilot: `world.research`

- `new_research_project(*, company: str, objective: str, research_questions: list[str] | None = None, thesis: str, thesis_rationale: str = "", bull_case: str, bear_case: str, valuation: tuple[str, str] | None = None, tasks: list[Task] | None = None) -> AgentState`
  Thesis starts `proposed`; bull and bear cases are
  assumptions; valuation evidence carries kind `"valuation"`
  with an artifact reference as source.
- `affected_by_evidence(state: AgentState, evidence_id: str) -> dict[str, list[Any]]`
  Decisions, assumptions, and tasks new evidence affects.
  Raises `KeyError` on an unknown evidence id.
- `thesis_challenge_report(state: AgentState) -> dict[str, Any]`
- `approve_decision(state: AgentState, decision_id: str) -> AgentState`
  Pure: `proposed` to `accepted`, else `ValueError`; input
  unmutated. Approval is recorded with actor
  `"human-reviewer"`, a convention, not verified identity.

## Invariants: `world.invariants`

Callables `(old_state, new_state)` judging a transition.
Builders: `no_negative(*paths)`, `require_keys(*paths)`,
`monotonic(*paths, strict=False)`, `type_stable(*paths)`,
`immutable_fields(*paths)`, `finite_numbers(*paths)`,
`respect_locks(lock_key="_locks")`, `all_of(*invs)`.
Paths are dot-separated field paths. Combine with
`World(..., invariants=[...])`.

## Modules exported at top level

`world` re-exports submodules for the layers on the primitive.
Each module docstring states its limits; the short forms:

- `world.actors`: actor registry (`Actor`, `ActorRegistry`,
  `Role`, `Permission`, `load_registry`, `save_registry`) and
  per-actor RBAC. When a registry is persisted, transaction
  transitions and signed-event appends are gated by role;
  revocations survive registry replacement.
- `world.signed_events`: Ed25519-signed, hash-linked event
  chain (`append_event`, `verify_chain` returning a
  `ChainReport`) bound to a persistent world id, so events
  cannot replay into another world. Legacy unbound events
  verify unpinned and fail a world pin.
- `world.fieldcrypto`: per-field authenticated encryption
  envelopes and crypto-shredding redaction primitives behind
  `World.encrypt_fields` / `redact_field`. Master keys are
  caller-supplied and never stored.
- `world.adapters`: `LangGraphCheckpointer` and
  `LettaMemoryAdapter` over a `World`, duck-typed against the
  documented interface shapes. For real-framework conformance
  use `world.langgraph_saver.WorldCheckpointSaver`, a
  `BaseCheckpointSaver` subclass verified against langgraph
  1.3.3; Letta blocks preserve the letta-client 1.12.1
  BlockResponse shape. See `docs/FRAMEWORK_CONFORMANCE.md`.
- `world.benchmarks`: preregistered benchmark design for
  Handoff, Recovery, Evidence, and Drift benches (seed tasks,
  fair-baseline arms, `dataset_fingerprint`, bootstrap and
  Wilson confidence intervals, paired arm comparison via
  `compare_arms`, `minimum_detectable_effect`). No live model
  has run these
  tasks; simulated results are labeled simulated. Protocol:
  `docs/benchmarks/PREREGISTRATION.md`.

- `world.routing`: cost/latency model routing (`ModelTier`,
  `TaskProfile`, `Router.route`, `Router.escalation_ladder`,
  `Router.explain`,
  `NoRouteError`). `DEFAULT_TIERS` prices are relative
  placeholders, not provider quotes.
- `world.contracts`: locked specs with failing-test contracts
  (`LockedSpec.lock` / `to_dict` / `from_dict`, `TestContract`,
  `ContractGate.check_red` / `check_green`). Editing a locked spec
  breaks its content hash and the gate.
- `world.memory`: bitemporal fact store (`MemoryStore.remember` /
  `recall` / `history` / `belief_at` / `retract` /
  `verify_ledger` / `stats` / `export_facts`) with FTS5 + int8-vector hybrid retrieval fused
  by reciprocal rank fusion. `HashEmbedder` is a deterministic
  offline stand-in, not a semantic model.
- `world.kernel`: the end-to-end loop (`Kernel.run` / `Kernel.plan`,
  `KernelTask`, `FREE_TIERS`, `OpenAICompatibleExecutor`,
  `free_executors_from_env`, `build_prompt`): recall, red gate,
  cheapest-tier-first escalation with bounded executor retries,
  green gate, memory write-back, and work-state checkpoint.
  Generation runs on free tiers (local Ollama/llama.cpp or
  free-tier hosted endpoints); see `docs/KERNEL_LAYER.md`.
  `world.local_models` (optional `local` extra) provides the free
  ONNX BGE-small embedder and MiniLM cross-encoder reranker.
- `world.producers`: producers fold outside data into a
  `World` as versioned document updates.
  `world.producers.import_transcript(work, text, *, actor=None)`
  parses a chat transcript with the deterministic parser and
  merges extracted decisions, assumptions, questions,
  constraints, and notes into `state["transcript"]`, scoped by
  the SHA-256 of the transcript text. Re-importing the same text
  is a no-op while its items are present; deleted items are
  restored on re-import. The merge runs an optimistic
  concurrency loop (bounded retries, then `ConflictError`), so a
  concurrent writer is never silently overwritten. The CLI form
  is `world import-transcript`.

Transactional execution, sagas, and receipts
(`world.transactions`, `world.sagas`, `world.receipts`) are
documented in `docs/TRANSACTIONS.md`; guarantees and
limitations with named evidence are in
`docs/GUARANTEES_AND_LIMITATIONS.md`.

## CLI: `world`

Also runnable as `python -m world` (the `__main__` module).

Global flags: `--dir` (storage dir), `--version` (prints
`world 0.1.0`). Commands: `list`, `init`, `update`,
`update-many`, `state`, `read`, `checkpoint`, `resume`,
`history`, `proposal`, `checkpoints`, `verify`, `diff`,
`blame`, `export`, `import`, `import-transcript`, `memory`
(subcommands: `stats`, `verify`, `recall`, `export`,
`history`, `current`, `subjects`, `remember`, `retract`,
`belief-at`, `beliefs`, `import`), `serve`.
`list` prints the world names in the storage dir as JSON,
skipping `.db` files that are not WORLD databases. `update`,
`update-many`, `import`, and `import-transcript` read JSON or
JSONL from a file, or `-` for stdin. `world --help` and
`world <command> --help` print usage. Exit codes: 0 success,
1 clean error, 2 missing server extra, 130 keyboard
interrupt. `world serve` needs `".[server]"`; without an API
key, writes fail closed unless `--allow-unauthenticated` is
passed (local development only). CLI input files (`update`,
`update-many`, `import`, `import-transcript`) are capped at
1 MiB by `--max-input-bytes` (default 1048576); over the cap,
or a JSON input nested too deeply, exits 1 with a one-line
error and nothing is committed. `world serve` also takes
`--rate-limit` (writes/min/IP, default 60),
`--read-rate-limit` (reads/min/IP, default 300; `/health` is
exempt), and `--max-body-bytes` (default 1048576; a larger write
body is refused with 413).

## HTTP API: `world.server.create_app`

`create_app(name: str, *, dir: str | None = None, invariants: list[Invariant] | tuple[Invariant, ...] = (), api_key: str | None = None, write_limit_per_min: int = 60, read_limit_per_min: int = 300, max_body_bytes: int = 1048576, trust_forwarded_for: bool = False, allow_unauthenticated_writes: bool = False, actor: str | None = None, allowed_hosts: list[str] | tuple[str, ...] | None = None) -> FastAPI`

Routes: `GET /health`, `GET /v1/state`, `POST /v1/update`,
`POST /v1/checkpoint`, `POST /v1/resume`, `GET /v1/history`,
`GET /v1/proposals/{seq}`, `GET /v1/checkpoints`,
`GET /v1/verify`. Stale `expected_version` returns 409;
mistyped fields return 400; unauthenticated writes return 401
unless explicitly allowed; a write body over `max_body_bytes`
returns 413 `payload_too_large`; a body nested too deeply
returns 400; a stored state nested too deeply to parse on this
interpreter returns 400 on the state, proposal, and resume routes;
a negative history `limit` returns 400; a null
checkpoint `name` returns 400; a malformed query or path param
(for example `version=abc`) returns 422 in the same
`{"error": "bad_request", "detail": ...}` shape as every other
client error; reads over
`read_limit_per_min` return 429 with `Retry-After: 60`. Every
401 and 429 is logged with the client IP and route path. Run with
`world serve <name> [--host 127.0.0.1] [--port 8000]`.
`allowed_hosts` is a DNS-rebinding guard: when set, requests whose
Host header (port stripped, case-insensitive) is not in the list
get 403 `forbidden_host`, except `GET /health`. `world serve`
derives it automatically: loopback names for a loopback bind, the
bind host plus loopback names otherwise, and no allowlist for an
explicit wildcard bind (`0.0.0.0`/`::`); `--allowed-host` overrides.
Empty `--host`, `--api-key`, and `--invariants` values are refused
at startup instead of silently widening the bind or dropping the
key. Field-encryption envelopes are `world-enc-v3` (master key
hashed before subkey derivation, so zero-padded key variants are
not equivalent); v2 and v1 envelopes still decrypt.
