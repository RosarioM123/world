# Fuzzing

WORLD has two fuzz layers. Both are seeded and reproducible; no
result is reported without the seed and iteration count that
produced it.

## Parser and verifier boundaries (T3)

`fuzz/` holds a structured mutational harness for every boundary
where untrusted or stored data enters the system:

| Target | Boundary | Invariant |
|---|---|---|
| `agent_state` | `AgentState.from_dict` | accepted input round-trips stably |
| `actor` | `Actor.from_dict` | accepted input round-trips stably |
| `actor_registry` | `ActorRegistry.from_dict` | accepted input round-trips stably |
| `signed_event` | `SignedEvent.from_dict` + `verify_event` | mutated event never verifies |
| `rotation_certificate` | `verify_rotation_certificate` | mutated certificate never verifies |
| `inclusion_proof` | `World.verify_inclusion` | mutated proof never verifies |
| `field_envelope` | `fieldcrypto.decrypt` | mutated envelope never decrypts |
| `field_decode` | `fieldcrypto.decode_value` | decode/encode round-trips |
| `receipt_json` | stored-receipt JSON parser | only documented exceptions |

Documented exceptions: parsers may raise `ValueError`, `TypeError`,
or `KeyError`. Anything else, a round-trip drift, or a verifier
false accept is a crash. Two acceptances are by design and encoded
in the targets: the legacy leaf-only inclusion proof (both `seq`
and `hash` deleted, nothing else changed) and the envelope
`key_id`/`key_fp` annotations, which are unauthenticated metadata
the caller uses to select an escrowed key.

Seeds live in `fuzz/corpus/` and are drift-guarded against the
seed builders in `fuzz/targets.py` by
`tests/test_fuzz_targets.py`, which also runs a bounded pass
(800 mutations per target, seed 20261213) in CI.

Run a larger pass:

```sh
python fuzz/run_fuzz.py --iterations 20000 --seed 20261213
```

Crash artifacts are written to `fuzz/crashes/` as JSON named by
target, seed, and iteration. A crash becomes a regression test;
the artifact input is the test case.

### Recorded runs

- 2026-12-13, seed 20261213, 20,000 iterations per target
  (180,000 mutations, 67 s): zero crashes. The first harness run
  the same day found `verify_inclusion` ignoring unknown keys
  (153 of 2,000 mutations verified with extra unauthenticated
  claims attached) and accepting uppercase hex spellings; both
  are fixed and pinned by
  `test_verify_inclusion_rejects_unknown_keys`.

### Limits

This is structure-aware mutation of valid seeds, not
coverage-guided fuzzing. It does not explore grammar corners a
seed does not reach, and it does not fuzz the SQLite layer, the
HTTP server, or the CLI argument parser; those have dedicated
abuse suites. Acceptance counts are reported per target so a
target that silently accepts or rejects everything is visible.

## Database tamper fuzzing

`tests/test_verify_fuzz.py` builds worlds, mutates rows via raw
SQL as a database-write attacker would, and asserts `verify()`
detects every mutation (500 seeded trials). Tail truncation and
full-chain rewrites with recomputed hashes are out of scope for
an unkeyed chain by construction and are documented as limits in
`docs/SECURITY.md`.
