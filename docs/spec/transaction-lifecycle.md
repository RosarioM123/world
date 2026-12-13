# Lifecycle verification: the transaction state machine

**Status:** mechanized and green (2026-12-12; unknown-outcome gates added 2026-12-13).
**Artifacts:** `spec/tx_model_check.py` (executable, CI-checked),
`tests/test_tx_model.py` (exploration, inject-bug teeth, and
model-to-code conformance).

## What was verified and why

The duplicate-action guarantee lives in `src/world/transactions.py`:
an external action is proposed, authorized, executed, observed,
verified, and committed, and a crashed executor's transaction is
reconciled against the external receipt record instead of being
blindly retried. The commit protocol underneath is verified
separately (`docs/spec/protocol-verification.md`); this document
covers the lifecycle each actor observes on top of it.

Writing the model found a real bug before the checker ever ran:
`authorize()` accepted an executing transaction and returned it to
authorized with no reconciliation lookup, so a possibly-completed
action re-entered the retry pool with no proof of absence.
`reconcile()` is the only legitimate executing-to-authorized path
because it requires lookup evidence. The fix (authorize is
proposed/needs_review only) landed with its regression test, and
property T9 below now pins the rule in the model.

## The transition system

Abstract state: `(status, has_receipt, attempts, cap,
ever_verified, unknown)`, where `unknown` marks needs_review
entered from executing with no receipt, `cap` is the payload
`max_attempts` (None
for uncapped) and attempts saturates above every cap in the
configuration. Each action mirrors one public function and its
guards: authorize, abort, begin_execution (including the
at-cap escalation to needs_review, which is a real transition a
caller observes), record_observation, verify pass and fail,
commit, flag_for_review, and the three reconcile outcomes (found,
absent, unknown). Breadth-first search explores every reachable
state; there is no sampling and no depth bound inside a
configuration.

Exploration sizes, reproducible with
`.venv/bin/python spec/tx_model_check.py`: cap None 44 states and
120 edges, cap 1 14 states and 35 edges, cap 2 24 states and 63
edges, cap 3 34 states and 91 edges. Record_observation also
lands from needs_review with no receipt and a begun attempt, so
a receipt found after a flag is recordable instead of leaving
re-authorization open to a duplicate execution.

## Properties

- T1. Committed implies a receipt and a prior passing verification.
- T2. Aborted implies no receipt was ever recorded.
- T3. A receipt, once present, is never removed; observed,
  verified, and committed always carry one.
- T4. Proposed, authorized, and executing never carry a receipt,
  so begin_execution can never re-execute a receipted action.
- T5. Attempts never exceeds cap, and increases only on
  begin_execution, by exactly one.
- T6. Committed and aborted are terminal.
- T7. Needs_review with a receipt reaches only verified or stays
  in needs_review; it never returns to the retry pool.
- T8. A terminal state is reachable from every reachable state,
  given a cooperative verify callback and reconcile lookup.
- T9. Executing returns to authorized only via reconcile_absent,
  the action that requires proof the external action did not
  happen. The same holds for unknown-outcome needs_review
  (flagged after beginning execution, or by a failed reconcile
  lookup): flagging must not launder the reconcile requirement,
  so authorize and abort both refuse until reconcile or a
  recorded receipt resolves the outcome. A needs_review entered
  from authorized, including the at-cap escalation after proof of
  absence, is known-outcome and keeps its authorize and abort
  exits; history, not the attempt count, decides which.

`--inject-bug` re-allows authorize from executing and must produce
the T9 counterexample trace
`propose -> authorize -> begin_execution -> authorize`. It does.

## Binding the model to the code

The guards are transcribed from the implementation, so on its own
the proof is about the lifecycle design. The conformance half of
`tests/test_tx_model.py` closes that gap: it drives the real API
into all ten status and receipt setups (needs_review with a
receipt, without one before execution, and without one after a
begun attempt are distinct), tries all eleven public actions
from each, and compares enabled-or-refused plus the landing status
against the model. A refused action must also leave the status
unmoved. Cap-boundary conformance covers the begin_at_cap
escalation, refused re-authorize at cap, and abort staying open.
If code and model drift, CI fails.

## Assumptions and limits

- One transaction, one actor at a time. Two actors racing the same
  transition serialize through the commit protocol, whose
  exactly-one-winner property is verified in
  `docs/spec/protocol-verification.md`; this checker does not
  re-prove it.
- The external system honors the idempotency key and keeps a
  durable receipt record. Without that cooperation there is no
  duplicate protection to verify; WORLD does not claim universal
  exactly-once execution.
- A receipt is evidence an outcome was reported. Verification
  checks the receipt against the intended payload; neither the
  model nor the code proves the reported outcome is true.
- Approval separation (`requires_approval`, distinct approver) and
  RBAC registry checks are policy guards on authorize, abstracted
  away here because they only remove transitions; removing
  transitions cannot violate T1 to T7 or T9, and T8 is stated for
  the cooperative case. They are covered by
  `tests/test_transaction_policy.py`.
- Saga compensation claims and planning are model-checked
  separately in `docs/spec/saga-compensation.md`.
