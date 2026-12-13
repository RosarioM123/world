# Saga compensation verification: status claims and the plan

**Status:** mechanized and green (2026-12-13).
**Artifacts:** `spec/saga_model_check.py` (executable),
`tests/test_saga_model.py` (enumeration, inject-bug teeth, and
model-to-code conformance), `tests/test_saga_stateful.py`
(Hypothesis stateful differential machine),
`tests/test_saga_status_visibility.py` (regressions below).

## What was verified and why

A saga is an ordered set of transactions, each optionally
declaring the compensating action that undoes it. The guarantee
that matters is not that compensation transactions exist; it is
that the derived claims are honest: `compensated` must mean
every executed step was actually undone exactly once, `completed`
must not hide a rollback, and the compensation plan must never
propose a second refund or undo around a step whose outcome is
unknown. Compensation is planned and proposed, never silently
executed; each compensation is itself a transaction with the
full lifecycle verified in `docs/spec/transaction-lifecycle.md`.

Building the model found four real defects before the checker
was finished, each fixed test-first:

1. A manually committed compensation for an executed step read
   as overall `active` while another step was pending, and a
   compensation committed for a step that never executed (a
   refund without a charge) read as plain `failed`.
2. A review or committed compensation for a never-executed step
   was hidden behind a `compensated` claim earned by other
   steps, as was a merely live one.
3. A saga whose executed steps all recovered after compensation
   committed read `needs_compensation` forever with an empty
   plan: an unactionable claim.
4. Two committed compensations for one step (a double refund)
   read as clean `compensated`, and a step flagged for review
   after beginning execution (outcome unknown, no receipt) did
   not block compensation, so a saga could claim `compensated`
   while that step may have executed and was never undone.

## The model

Two explorations, reproducible with
`.venv/bin/python spec/saga_model_check.py` (about 40 seconds;
the test suite runs the two-step enumeration and the smaller
reachability spaces):

1. **Configuration enumeration.** Every abstract two-step
   configuration: 108,241 configurations. Each step carries a
   transaction status, receipt presence, history flags, whether
   a compensation was declared, and a compensation equivalence
   class (none, aborted, live, duplicate live, needs_review,
   committed, double committed, committed plus live, marker
   squat, and combinations). Manual compensations and squats
   are included because the real API admits them: anyone may
   propose a transaction carrying the saga markers. A reduced
   three-step space adds 397,008 configurations.
2. **Reachability BFS.** A two-step saga evolves under step
   lifecycle moves, manual compensation proposals, compensation
   lifecycle moves, and `begin_compensation`: 304,704 reachable
   states with both compensations declared, 9,936 with one,
   324 with none.

The overall-claim and plan functions in the checker are
transcriptions of `src/world/sagas.py`. The proof is therefore
about the compensation design; `tests/test_saga_model.py` binds
the transcription to the code by constructing real sagas across
the configuration space through the public API and comparing
overall, plan, blocked, and uncompensatable exactly, and the
Hypothesis machine checks the same agreement under random
interleavings of valid and refused calls.

## Properties

- S1. `compensated` is strict: some step executed, every
  executed step that did not recover after compensation has a
  declared committed compensation, no compensation is live or
  in review anywhere, no step has two committed compensations,
  no review or committed compensation exists for a step that
  never executed, and no step outcome is unknown.
- S2. `completed` means every step committed and no
  compensation is live, in review, or committed.
- S3. `active` and `failed` hide nothing: neither claim coexists
  with live, review, or committed compensation activity.
- S4. The plan targets only executed steps with a declared
  compensation and no non-aborted compensation, in reverse
  step order, each step at most once.
- S5. A nonempty plan requires a failed step or compensation
  already under way, and no executing or unknown-outcome step.
- S6. `compensated` and `completed` sagas have an empty plan.
- S7. `needs_compensation` is actionable: the plan is nonempty,
  an executed step is named uncompensatable, or the plan names
  the executing or unknown-outcome blocker.
- S8. Executed steps without a declared compensation are named
  uncompensatable in status and plan whenever compensation is
  in scope.
- S9. A duplicate live compensation, a compensation in
  needs_review, or a double committed compensation is never
  silently compensated and is named blocked in the plan.
- S10. `begin_compensation` is idempotent and never proposes a
  compensation for a step that already has a non-aborted one.

Five inject-bug modes reintroduce historical or plausible
defects (treating a needs_review step carrying a receipt as
merely failed, planning while a step executes, ignoring a live
duplicate, completing over compensation activity, hiding
compensation behind active or failed) and each must produce a
counterexample, proving the checker has teeth.

## Assumptions and limits

- Bounded exploration, not an unbounded proof: two steps
  exhaustively, three steps in a reduced space, compensation
  counts saturated where the logic only distinguishes zero,
  one, and more than one.
- Record-shape validation, marker matching, and payload
  equality for stored records are covered by the saga hardening
  tests, not by this model. A record forged with a fully
  consistent shape, history, and receipt is indistinguishable
  from a real one without signatures; that remains a documented
  limit.
- Recovery timing is abstracted to a flag. A step that commits
  at the same timestamp as another step's compensation is not
  counted as recovered (strict inequality), so it still demands
  its own compensation: the conservative direction.
- The model proves claims about recorded state. Whether a
  compensation actually undid the external action depends on
  the external system honoring the compensation transaction's
  idempotency key and receipt, exactly as for any transaction.
  Integrity of the record is not truth of the outcome.
