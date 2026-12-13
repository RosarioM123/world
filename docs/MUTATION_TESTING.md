# Mutation testing

`tools/mutation.py` is a small dependency-free AST mutation
runner. It enumerates single-site mutants (comparison, arithmetic,
boolean, negation, and constant perturbations) in preorder,
samples them deterministically from a recorded seed, and runs a
targeted test subset against each mutant in a copied source
overlay. The repository tree is never modified. A mutant is
killed when the targeted tests fail and survives when they pass.

A score is meaningful only with its module, test subset, sample
size, and seed. All four are recorded for every run below.
Reproduce with the exact command shown.

## invariants.py

```sh
python tools/mutation.py --module src/world/invariants.py \
    --tests tests/test_world_invariants.py \
            tests/test_world_invariants_types.py \
            tests/test_invariants_mutation_survivors.py \
    --sample 60 --seed 20261213
```

114 mutants total in the module; seeded sample of 60.

- 2026-12-13, existing invariant tests only
  (`test_world_invariants.py`, `test_world_invariants_types.py`):
  41/60 killed, score 0.683. Survivors clustered in shadow-target
  branches, canonical-equality container checks, lock-pattern
  validation, and index-part boundaries: behavior the suite
  exercised only through the World write gate, if at all.
- Same day, after `tests/test_invariants_mutation_survivors.py`
  (19 tests, each naming the mutant it kills): 60/60 killed,
  score 1.000 on the same seeded sample.

The remaining 54 unsampled mutants are not claimed killed. The
next run should sample the complement or raise the sample size;
at roughly one second per mutant against this subset, the full
114 is about two minutes.

## freshness.py

```sh
python tools/mutation.py --module src/world/freshness.py \
    --tests tests/test_freshness.py \
            tests/test_adapters_freshness_hardening.py \
            tests/test_freshness_mutation_survivors.py \
    --sample 40 --seed 20261213
```

105 mutants total after excluding annotation mutants; seeded
sample of 40.

- 2026-12-13, existing freshness tests only: 22/40 killed,
  score 0.550. The re-verification trigger logic (dead and
  missing claim basis, decision trigger deduplication, contested
  claims) was largely unpinned by the module's own tests.
- Same day, after `tests/test_freshness_mutation_survivors.py`
  (15 tests): 39/40 killed, score 0.975, with the last survivor
  (finite float `max_age_seconds` policy) then pinned by a
  further test. The seeded sample has not been re-run after that
  final test; the 0.975 figure is the last measured score.

## Limits

- Operators are syntactic. String-constant, statement-deletion,
  and return-value mutants are not generated, so whole classes of
  test weakness are invisible to this score.
- No equivalence detection. A survivor may be an equivalent
  mutant; each survivor must be killed with a test or documented
  equivalent with a reason, never silently dropped.
- The targeted subset decides the score. A mutant killed only by
  a distant integration test reads as a survivor here, which is
  the point: the module's own tests should pin its behavior.
- Timeout counts as killed and is reported as such in the JSON
  output.

## Correction (2026-12-13, Day 32 16:00): bool double-count

`visit_Constant` counted bool literals twice in apply (bool is
an int subclass, and both branches called the counter) while
enumeration counted them once. Every mutant after the first
bool literal in a module landed on a different site than its
label. The invariants and freshness scores above were measured
with that bug: the killed counts were real kills of shifted
mutants, but the survivor labels and the seeded sample identity
were wrong, and the survivor-killing tests written from those
labels killed partly different mutants than named.

Re-run after the fix, same commands, same seed, same test
subsets:

- invariants.py: 52/60 killed, score 0.867 (not 60/60).
- freshness.py: 32/40 killed, score 0.800 (not 39/40).
- benchmarks.py (new, sample 40, seed 20261213, benchmark test
  subset): 28/40 killed, score 0.700; survivors mostly in the
  paired-statistics validation added the same day.

The earlier figures stay in this file as history, superseded by
this correction. No score above this section should be quoted
without it.
