# Security findings log (T7)

Severity and status for adversarial findings. Detail lives in
`docs/SECURITY.md` and the mission log; this file is the index a
diligence reviewer can scan. Integrity is not truth: a valid hash
chain proves records were not altered after the fact, never that
their contents were correct.

## Constant-time comparison audit (2026-12-12)

Every secret comparison in `src/world` was audited:

| Comparison | Mechanism | Verdict |
|---|---|---|
| HTTP API key (`server.py`) | was `compare_digest` on raw bytes | Fixed 2026-12-12: both sides SHA-256 hashed first, closing the key-length timing oracle |
| Field-encryption MAC (`fieldcrypto.py`) | `compare_digest` on fixed-length tags | OK |
| Signed tip MAC (`core.py`) | `compare_digest` on fixed-length MACs | OK |
| Merkle leaf/root (`core.py`) | `compare_digest` on hex digests | OK |
| Chain row hash (`core.py`) | plain equality | OK: integrity check over public stored data, no secret involved |
| Ed25519 public keys (`actors.py`, `ed25519.py`) | plain equality | OK: public values |

## STRIDE per surface (2026-12-12)

| Surface | Spoofing | Tampering | Repudiation | Info disclosure | DoS | Elevation |
|---|---|---|---|---|---|---|
| Hash-chained store | actor field is self-asserted unless signed events are used | tamper-evident: verify() names first broken seq | signed events + registry bind actions to keys | field encryption + redaction; reads are unauthenticated by design, documented | body caps, rate limits, input caps | invariants and locks judge every write, including concurrent writers |
| HTTP server | API-key gate, fail-closed when unconfigured | unknown fields rejected so guards cannot be dropped silently | verdict log records proposals; denials logged | read routes unauthenticated (known limitation, operator decision) | per-IP read/write budgets, 1 MiB body cap, deep-nesting 400 | actor override pins writes to the server actor when configured |
| CLI | local trust boundary | export refuses to destroy foreign or own databases, hardlinks included | hash chain covers CLI writes identically | input caps; no secret echo | nesting and size caps exit cleanly | n/a |
| Signed events / actors | Ed25519 with prime-subgroup and canonical-point checks; small-order keys rejected | append refuses to extend a signature-invalid log | revocation is terminal and cannot be erased by registry replacement | public keys only in the registry | registry replacement gated on existing ADMIN | RBAC roles checked at transaction policy gate |
| Benchmarks | n/a | dataset fingerprint pinned in preregistration | config fingerprint on every report | simulated results labeled simulated | n/a | n/a |

## Findings index (Dec 11-12 adversarial passes)

Roughly 150 confirmed bugs were found and fixed test-first across
the Dec 11-12 passes; the mission log carries the full list. The
highest-severity classes, all fixed with regression tests:

- Critical: small-order Ed25519 public keys forgeable by anyone
  (prime-subgroup check added); concurrent writers bypassing
  invariants; CLI export destroying another world database;
  legacy v1 hash downgrading a v2 row; redaction reporting success
  while a second envelope still decrypted.
- High: idempotency replay returning false success after a wipe;
  saga reporting compensated while steps were live; registry
  replacement erasing signed-event attribution; LangGraph
  checkpoint namespace lineage merging.
- Medium: API key length timing oracle (fixed 2026-12-12);
  simulated benchmark arm scoring a rigged perfect 1.0 (fixed
  2026-12-12, T8); packet dropping failed verifications.

## Probe verification note (2026-12-12)

Three parallel read-only probes this session returned claims that
mostly did not survive verification against the current tree
(nonexistent routes, already-fixed strictness, defaults already
safe). Only verified findings were acted on. Unverified probe
output is never landed as fact; each fix above names its test.

## Supply-chain hardening (2026-12-13, T7)

- `ci.yml` had no top-level `permissions` block, so CI jobs ran
  with the repository default `GITHUB_TOKEN` scope. Now
  `contents: read`; no CI job writes to the repository.
  `pages.yml` keeps its deployment scopes (`pages: write`,
  `id-token: write`). Guarded by `tests/test_ci_hardening.py`:
  every workflow declares permissions, no `write-all`, write
  scopes only in `pages.yml`, actions pinned to version tags or
  SHAs, never floating branches.
- Remaining gap, stated plainly: actions are pinned to major
  version tags (`actions/checkout@v4`), not full commit SHAs.
  A compromised tag could still move. Dependabot already watches
  the github-actions ecosystem weekly. SHA pinning is the next
  step and needs the upstream SHAs verified at pin time, not
  copied from memory.
