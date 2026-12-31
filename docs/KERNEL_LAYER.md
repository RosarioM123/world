# Kernel layer (Bao-inspired, free stack)

Added 2026-12-30, inspired by Bao's JARVIS design: a kernel that
routes work across model tiers by cost/latency, holds agent builders
to locked specs with failing-test contracts, and keeps bitemporal
memory retrieved by FTS5 + vectors fused with RRF and reranked.
World's core already had the tamper-evident SQLite hash chain and
checkpoint/resume work-state; this layer adds the pieces it lacked
and wires them into one loop.

## The loop (`world.kernel.Kernel.run`)

1. Recall relevant bitemporal memory (FTS5 + vectors, RRF, rerank).
2. Lock the spec; prove acceptance tests fail first (red gate).
3. Route to the cheapest eligible tier; escalate only on contract
   failure, with prior failures fed into the next tier's prompt.
   Executor errors (free-tier 429s, a down local endpoint) retry the
   same tier once with backoff, then escalate like a contract
   failure; every error is recorded on the attempt, never hidden.
   A spec edited after locking is refused outright, never re-locked.
4. Prove acceptance tests pass against the same locked hash
   (green gate).
5. Write the outcome back to memory (superseding the old belief)
   and checkpoint the work-state, so a fresh process resumes
   exactly where the run left off.

## Free stack ($0)

Haiku/Sonnet/Opus are paid APIs and EmbeddingGemma-300M is gated on
Hugging Face (anonymous download: 401), so neither is free. The
free equivalents, all running locally on CPU:

- **Embeddings**: BAAI/bge-small-en-v1.5, int8-quantized ONNX
  (~34 MB), CLS pooling, BGE query-instruction prefix.
- **Reranker**: cross-encoder/ms-marco-MiniLM-L-6-v2, int8-quantized
  ONNX (~23 MB), scoring (query, passage) pairs directly.
- **Generation tiers**: `FREE_TIERS` (free-small / free-mid /
  free-frontier, cost exactly 0) served by any OpenAI-compatible
  endpoint: local Ollama/llama.cpp (offline, $0) or a free-tier
  hosted API (Gemini, Groq, OpenRouter free models; $0 within rate
  limits, key required). Configure via `WORLD_FREE_BASE_URL` +
  `WORLD_MODEL_SMALL/MID/FRONTIER`, or `GEMINI_API_KEY`,
  `GROQ_API_KEY`, `WORLD_USE_OLLAMA=1`. See
  `world.kernel.free_executors_from_env`.

```bash
pip install 'world-engine[local]'
python examples/kernel_free_demo.py            # --offline: no downloads
python tools/bench_kernel_recall.py            # --hash-only / --json
```

Models download once (no account or key) into
`$WORLD_MODEL_CACHE` or `~/.cache/world/models`, then run offline.
The core stays dependency-free; `local` is an opt-in extra.

## Measured recall

`tools/bench_kernel_recall.py`: paraphrase queries written to
avoid the facts' keywords. Small sample, a smoke benchmark, not a
leaderboard number.

2026-12-31, expanded set (30 stored facts, 30 queries), hash
embedder only (no downloads): recall@1 0.20, recall@3 0.33,
recall@5 0.47, MRR 0.28, about 2.2ms/query. The hash embedder is
a deterministic stand-in, not a semantic model; these numbers are
the floor the local stack has to beat.

2026-12-30, original set (10 facts, 10 queries):

| stack | recall@1 | recall@3 |
|---|---|---|
| hash embedder + lexical rerank | 0.30 | 0.50 |
| BGE-small + lexical rerank | 0.60 | 0.80 |
| BGE-small + MiniLM reranker | 0.90 | 0.90 |

## Modules

- `world.routing` — `Router.route(TaskProfile)` picks the eligible
  tier minimizing weighted normalized cost+latency under hard caps
  (capability, context including output tokens, latency, cost), with
  per-tier rejection reasons. `escalation_ladder()` returns eligible
  tiers cheapest-first (equal-cost free tiers escalate by
  capability): run cheap, verify against the contract, escalate
  only on failure. Tier/profile values are validated at
  construction. `DEFAULT_TIERS` (small-fast / mid / frontier, in
  the shape of Haiku/Sonnet/Opus) carries **relative placeholder
  prices**, not provider quotes — supply current pricing per account.
- `world.contracts` — `LockedSpec.lock()` seals requirements +
  acceptance tests under a SHA-256 content hash; `to_dict` /
  `from_dict` round-trip it as JSON without recomputing the hash.
  `ContractGate` requires red before the build (every test run and
  failing) and green after (every test run and passing, builder's
  spec hash unchanged); results for unknown tests are rejected.
  Editing the spec mid-build breaks the hash and the gate.
- `world.memory` — `MemoryStore` (one SQLite file):
  - **Bitemporal facts**: valid time (`valid_from`/`valid_to`) plus
    recorded time (`recorded_at`/`superseded_at`). A new fact for the
    same `(subject, predicate)` supersedes the old belief at write
    time; the old row is never edited, so past beliefs stay queryable
    via `recall(as_of_valid=..., as_of_recorded=...)`, `history()`,
    and `belief_at()`. `retract()` withdraws a belief without
    inventing a replacement.
  - **Tamper-evident ledger**: every write appends to a SHA-256
    hash-chained `memory_ledger` in the same transaction;
    `verify_ledger()` recomputes the chain and cross-checks fact
    rows against the text hash recorded at write time.
  - **Hybrid retrieval**: FTS5 BM25 candidates + cosine over
    int8-quantized 256-dim embeddings, fused by reciprocal rank
    fusion (k=60), then a reranker hook.

- `world.local_models` — the free ONNX embedder/reranker above,
  with a tokenizer adapter covering tokenizers 0.x and 1.x.
- `world.kernel` — the loop, free tiers, prompt builder, and the
  OpenAI-compatible executor. Asymmetric embedders get their query
  encoding (`embed_query`) used automatically by `world.memory`.
  `Kernel.plan()` dry-runs a task (ladder + estimated cost, no side
  effects); attempts record routed cost estimates (exactly 0 on free
  tiers); recalled memory reaches the builder labeled untrusted and
  line-fenced. `Kernel(max_est_cost=..., max_wall_secs=...)` caps
  escalation by cumulative estimated cost and wall clock, recording
  `stopped_reason` on the run; `plan()` shows per-tier budget fit.
  `Router.explain()` scores or rejects every tier for debugging a
  route. `Kernel(recall_limit=...)` sets recall depth;
  `KernelRun.summary()` is the one-line log form of a run.
  `MemoryStore.stats()` / `subjects()` / `current_beliefs()` /
  `export_facts()` give the store shape, current beliefs, and a
  JSON audit dump, and `import_facts()` restores a dump into an
  empty store with both time axes and the supersedes chain
  intact (inconsistent chains are rejected). Recall can scope to
  one `subject=`/`predicate=`. CLI:
  `world memory stats|verify|recall|export|subjects|history|current|beliefs|belief-at|retract
  --db <file>` (read commands never create a store),
  `world memory remember --db <file> <subject> <predicate> <object> <text>`
  (creates the store if needed), and
  `world memory import --db <new-file> --file dump.json`.
  `tools/bench_kernel_escalation.py` measures the ladder against
  frontier-first on deterministic simulated tasks (200 tasks:
  198 accepted, mean 1.475 attempts, est. cost 81.6% below
  frontier-first at illustrative tier prices).

## Honest limits

- Generation quality on free tiers is not Opus quality. The loop's
  contract gate is what makes cheap tiers safe: a weak model that
  fails the tests escalates instead of shipping.
- The demo's builder tiers are deterministic stand-ins so it runs
  anywhere; real generation needs Ollama running locally or a
  free-tier API key in the environment.
- Recall numbers above are a 30-query smoke benchmark on this
  machine, not a claim against Bao's stack, whose code and evals
  are not public to us.

## Tests

`tests/test_kernel_layer.py`, `tests/test_kernel_loop.py`,
`tests/test_local_models.py`, `tests/test_kernel_bench.py`,
`tests/test_kernel_dec31.py`, `tests/test_kernel_dec31_s2.py`,
`tests/test_kernel_dec31_s3.py`: routing
selection/caps/ladder and input validation, spec-hash tamper
detection and serialization, red/green gate, supersession,
retraction, and bitemporal recall/history, ledger tamper detection
(including direct fact edits), hybrid ranks, reranker hook, int8
quantization, unicode tokenization, end-to-end escalation with
executor-error retries, checkpoint and restart, free-executor
configuration, ONNX adapter pooling and rerank ordering, bench
metrics and the offline demo (fakes, no downloads in tests).
