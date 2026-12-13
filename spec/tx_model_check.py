"""Bounded exhaustive model checker for the transaction lifecycle.

This is a mechanized verification of ``src/world/transactions.py``:
every reachable abstract state of one transaction is explored by
breadth-first search over every public action, and the safety
properties T1..T9 are asserted on each state and each edge. A
violation raises with a full counterexample trace.

The abstract state is ``(status, has_receipt, attempts, cap,
ever_verified)`` where ``cap`` is the payload ``max_attempts``
(None for uncapped) and ``attempts`` saturates at ``cap + 1`` when
capped and at a small bound when uncapped, so the space is finite.
Each action mirrors one public function and its guards:

- ``authorize``: proposed or needs_review, no receipt, not
  (needs_review with attempts at cap), and not unknown-outcome
  (needs_review entered from executing with no receipt: flagging
  must not launder the reconcile requirement) -> authorized.
- ``abort``: proposed, authorized, or needs_review, no receipt,
  and not unknown-outcome -> aborted.
- ``begin_execution``: authorized, no receipt, attempts below cap
  -> executing with attempts + 1. At cap the implementation
  escalates to needs_review and raises; the model has the same
  state move (``begin_at_cap``) because the escalation is a real
  transition a caller observes.
- ``record_observation``: executing -> observed, receipt set;
  also needs_review with no receipt and a begun attempt
  (attempts >= 1) -> observed, so a receipt found after a flag
  lands instead of leaving re-authorization open to a duplicate.
  Needs_review with a receipt cannot re-record: that would erase
  a failed verification.
- ``verify_pass`` / ``verify_fail``: observed or needs_review with
  a receipt -> verified / needs_review.
- ``commit``: verified with a receipt -> committed.
- ``flag_for_review``: authorized, executing, observed, verified,
  or needs_review -> needs_review.
- ``reconcile_found``: executing or unknown-outcome needs_review
  -> observed, receipt set.
- ``reconcile_absent``: executing or unknown-outcome needs_review,
  no receipt -> authorized.
- ``reconcile_unknown``: executing or unknown-outcome needs_review
  -> needs_review, receipt kept.

Properties:

- T1 committed implies a receipt and a prior passing verification.
- T2 aborted implies no receipt was ever recorded.
- T3 a receipt, once present, is never removed, and observed,
  verified, and committed always carry one.
- T4 proposed, authorized, and executing never carry a receipt,
  so begin_execution can never re-execute a receipted action.
- T5 attempts never exceeds cap when a cap is set, and attempts
  increases only on begin_execution, by exactly one.
- T6 committed and aborted are terminal: no action is enabled.
- T7 needs_review with a receipt can only reach verified or stay
  in needs_review; it can never return to the retry pool.
- T8 a terminal state is reachable from every reachable state
  (given a cooperative verify callback and reconcile lookup).
- T9 executing returns to authorized only via reconcile_absent,
  the action that requires proof the external action did not
  happen; the same holds for unknown-outcome needs_review, which
  also cannot abort. ``--inject-bug`` re-allows authorize from
  executing and must produce a T9 counterexample, proving the
  checker has teeth.

What this does not prove: the guards above are transcribed from
the implementation, so the proof is about the lifecycle design.
``tests/test_tx_model.py`` binds the transcription to the code by
driving the real API from every status and comparing which actions
are enabled and where they land. Concurrency between two actors
is the commit protocol's job (spec/model_check.py); this checker
covers the single-transaction lifecycle each actor observes.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

PROPOSED = "proposed"
AUTHORIZED = "authorized"
EXECUTING = "executing"
OBSERVED = "observed"
VERIFIED = "verified"
COMMITTED = "committed"
ABORTED = "aborted"
NEEDS_REVIEW = "needs_review"

TERMINAL = frozenset({COMMITTED, ABORTED})

# Uncapped attempts saturate here. The cap logic only compares
# attempts against cap, so saturation above every cap in the
# configuration preserves every guard outcome.
ATTEMPT_SATURATION = 4


@dataclass(frozen=True)
class State:
    status: str
    has_receipt: bool
    attempts: int
    cap: int | None
    ever_verified: bool
    # needs_review entered from executing with no receipt: the
    # outcome is unknown until reconcile or a receipt resolves it.
    unknown: bool = False

    def replace(self, **changes: object) -> State:
        values = {
            "status": self.status,
            "has_receipt": self.has_receipt,
            "attempts": self.attempts,
            "cap": self.cap,
            "ever_verified": self.ever_verified,
            "unknown": self.unknown,
        }
        values.update(changes)
        return State(**values)  # type: ignore[arg-type]


def _at_cap(state: State) -> bool:
    return state.cap is not None and state.attempts >= state.cap


def actions(state: State, *, inject_bug: bool = False) -> list[tuple[str, State]]:
    """Every enabled (action name, successor) pair from ``state``."""
    out: list[tuple[str, State]] = []
    status = state.status

    authorize_from = {PROPOSED, NEEDS_REVIEW}
    if inject_bug:
        # The pre-fix behavior: authorize also accepted executing.
        authorize_from.add(EXECUTING)
    if (
        status in authorize_from
        and not state.has_receipt
        and not state.unknown
        and not (status == NEEDS_REVIEW and _at_cap(state))
    ):
        out.append(("authorize", state.replace(status=AUTHORIZED)))

    if (
        status in {PROPOSED, AUTHORIZED, NEEDS_REVIEW}
        and not state.has_receipt
        and not state.unknown
    ):
        out.append(("abort", state.replace(status=ABORTED)))

    if status == AUTHORIZED and not state.has_receipt:
        if _at_cap(state):
            out.append(("begin_at_cap", state.replace(status=NEEDS_REVIEW)))
        else:
            attempts = min(state.attempts + 1, ATTEMPT_SATURATION)
            out.append(
                ("begin_execution", state.replace(status=EXECUTING, attempts=attempts))
            )

    if status == NEEDS_REVIEW and not state.has_receipt and state.attempts >= 1:
        out.append(
            (
                "record_observation",
                state.replace(status=OBSERVED, has_receipt=True, unknown=False),
            )
        )
    if status == EXECUTING or state.unknown:
        if status == EXECUTING:
            out.append(
                (
                    "record_observation",
                    state.replace(status=OBSERVED, has_receipt=True),
                )
            )
        out.append(
            (
                "reconcile_found",
                state.replace(status=OBSERVED, has_receipt=True, unknown=False),
            )
        )
        if not state.has_receipt:
            out.append(
                (
                    "reconcile_absent",
                    state.replace(status=AUTHORIZED, unknown=False),
                )
            )
        out.append(
            (
                "reconcile_unknown",
                state.replace(status=NEEDS_REVIEW, unknown=True),
            )
        )

    if status in {OBSERVED, NEEDS_REVIEW} and state.has_receipt:
        out.append(("verify_pass", state.replace(status=VERIFIED, ever_verified=True)))
        out.append(("verify_fail", state.replace(status=NEEDS_REVIEW)))

    if status == VERIFIED and state.has_receipt:
        out.append(("commit", state.replace(status=COMMITTED)))

    if status in {AUTHORIZED, EXECUTING, OBSERVED, VERIFIED, NEEDS_REVIEW}:
        out.append(
            (
                "flag_for_review",
                state.replace(
                    status=NEEDS_REVIEW,
                    unknown=state.unknown or status == EXECUTING,
                ),
            )
        )

    return out


def _check_state(state: State, trace: list[str]) -> None:
    def fail(prop: str, detail: str) -> None:
        raise AssertionError(
            f"{prop} violated: {detail}; state={state}; trace={' -> '.join(trace)}"
        )

    if state.status == COMMITTED and not (state.has_receipt and state.ever_verified):
        fail("T1", "committed without receipt and prior verification")
    if state.status == ABORTED and state.has_receipt:
        fail("T2", "aborted with a receipt on record")
    if state.status in {OBSERVED, VERIFIED, COMMITTED} and not state.has_receipt:
        fail("T3", f"{state.status} without a receipt")
    if state.status in {PROPOSED, AUTHORIZED, EXECUTING} and state.has_receipt:
        fail("T4", f"{state.status} carries a receipt")
    if state.cap is not None and state.attempts > state.cap:
        fail("T5", "attempts exceeds cap")
    if state.status in TERMINAL and actions(state):
        fail("T6", "terminal state has enabled actions")


def _check_edge(before: State, action: str, after: State, trace: list[str]) -> None:
    def fail(prop: str, detail: str) -> None:
        raise AssertionError(
            f"{prop} violated: {detail}; edge {before} -{action}-> {after}; "
            f"trace={' -> '.join(trace)}"
        )

    if before.has_receipt and not after.has_receipt:
        fail("T3", "receipt removed")
    if action == "begin_execution":
        if before.has_receipt:
            fail("T4", "re-execution of a receipted action")
        expected = min(before.attempts + 1, ATTEMPT_SATURATION)
        if after.attempts != expected:
            fail("T5", "attempts did not increase by exactly one")
    elif after.attempts != before.attempts:
        fail("T5", "attempts changed outside begin_execution")
    if (
        before.status == NEEDS_REVIEW
        and before.has_receipt
        and after.status not in {VERIFIED, NEEDS_REVIEW}
    ):
        fail("T7", "receipted review state returned to the retry pool")
    if (
        before.status == EXECUTING
        and after.status == AUTHORIZED
        and action != "reconcile_absent"
    ):
        fail("T9", "executing returned to authorized without proof of absence")
    if before.unknown and after.status == AUTHORIZED and action != "reconcile_absent":
        fail("T9", "unknown outcome returned to authorized without proof")
    if before.unknown and after.status == ABORTED:
        fail("T9", "unknown outcome aborted as never-happened")


def check(cap: int | None, *, inject_bug: bool = False) -> dict[str, int]:
    """Explore every reachable state for one cap configuration."""
    initial = State(PROPOSED, False, 0, cap, False)
    seen: dict[State, list[str]] = {initial: ["propose"]}
    edges: dict[State, list[State]] = {}
    queue: deque[State] = deque([initial])
    edge_count = 0
    while queue:
        state = queue.popleft()
        trace = seen[state]
        _check_state(state, trace)
        successors = actions(state, inject_bug=inject_bug)
        edges[state] = [after for _, after in successors]
        for action, after in successors:
            edge_count += 1
            _check_edge(state, action, after, [*trace, action])
            if after not in seen:
                seen[after] = [*trace, action]
                queue.append(after)

    # T8: reverse reachability from terminal states.
    can_finish = {s for s in seen if s.status in TERMINAL}
    reverse: dict[State, list[State]] = {s: [] for s in seen}
    for source, targets in edges.items():
        for target in targets:
            reverse[target].append(source)
    stack = list(can_finish)
    while stack:
        state = stack.pop()
        for predecessor in reverse[state]:
            if predecessor not in can_finish:
                can_finish.add(predecessor)
                stack.append(predecessor)
    stuck = [s for s in seen if s not in can_finish]
    if stuck:
        raise AssertionError(
            f"T8 violated: no terminal reachable from {stuck[0]}; "
            f"trace={' -> '.join(seen[stuck[0]])}"
        )
    return {"states": len(seen), "edges": edge_count}


if __name__ == "__main__":
    import sys

    inject = "--inject-bug" in sys.argv
    for cap in (None, 1, 2, 3):
        stats = check(cap, inject_bug=inject)
        print(
            f"cap={cap}: {stats['states']} states, {stats['edges']} edges, T1-T9 hold"
        )
