"""Bounded exhaustive model checker for saga compensation (T1).

This is a mechanized verification of ``src/world/sagas.py`` at the
level where its guarantees live: the derived ``saga_status``
overall claim and the ``plan_compensation`` plan. Two explorations:

1. Configuration enumeration. Every abstract configuration of a
   two-step saga (and a reduced three-step space) is enumerated:
   each step carries a transaction status, receipt presence,
   begun and was-failed history flags, a recovered-after-
   compensation flag, whether a compensation was declared, and a
   compensation equivalence class (none, aborted, live, duplicate
   live, needs_review, committed, committed plus live, marker
   squat, and combinations). Manual compensations and squats are
   included because the real API admits them: anyone may propose a
   transaction carrying the saga markers. The safety properties
   S1 to S9 are asserted on every configuration.

2. Reachability BFS. A two-step saga evolves under step lifecycle
   moves, manual compensation proposals, compensation lifecycle
   moves, and ``begin_compensation``. S1 to S9 are asserted on
   every reachable state, plus S10: begin_compensation is
   idempotent (a second begin proposes nothing) and never proposes
   a compensation for a step that already has a non-aborted one.

Properties:

- S1 compensated is strict: some step executed, every executed
  step that did not recover after compensation has a declared,
  committed compensation, no compensation is live or in review
  anywhere, no executed step is uncompensatable, and no review or
  committed compensation exists for a step that never executed.
- S2 completed means every step committed and no compensation is
  live, in review, or committed.
- S3 active and failed hide nothing: no live, review, or
  committed compensation exists in either claim.
- S4 the plan only ever targets executed steps with a declared
  compensation and no non-aborted compensation, in reverse step
  order, each step at most once.
- S5 a nonempty plan requires a failed step or compensation
  already under way, no executing step (its outcome is unknown),
  and no unsettled proposed or authorized step: either could
  still execute after earlier steps are undone, so compensating
  around it could undo in the wrong order and miss it if it
  lands. Unsettled steps are named blocked instead.
- S6 compensated and completed sagas have an empty plan.
- S7 needs_compensation is actionable: the plan is nonempty or
  an executed step is named uncompensatable.
- S8 every executed step without a declared compensation (and
  not recovered) is named uncompensatable whenever the status
  names any, and in the plan whenever compensation is in scope.
- S9 a duplicate live compensation, or a compensation in
  needs_review for an executed step, is never silently
  compensated and is named blocked in the plan when in scope.
- S10 begin_compensation idempotence and no duplicate proposal
  (BFS edges only).

Inject-bug modes reintroduce historical or plausible defects and
must each produce a counterexample, proving the checker has
teeth: ``executed_ignores_review_receipt`` (a needs_review step
carrying a receipt treated as merely failed, the pre-fix bug),
``plan_while_executing``, ``plan_while_unsettled``,
``compensated_ignores_live_dup``,
``completed_ignores_compensation``, and
``status_hides_compensation`` (the active/failed hiding fixed
2026-12-13).

What this does not prove: the overall and plan functions below
are transcriptions of the implementation, so the proof is about
the compensation design. ``tests/test_saga_model.py`` binds the
transcription to the code by constructing real sagas across the
configuration space and comparing overall, plan, blocked, and
uncompensatable against the model. Record-shape validation,
marker matching, and payload equality are covered by the saga
hardening tests, not here. Timing is abstracted to the recovered
flag; equal-timestamp recovery ordering is a documented limit.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from itertools import product

PROPOSED = "proposed"
AUTHORIZED = "authorized"
EXECUTING = "executing"
OBSERVED = "observed"
VERIFIED = "verified"
COMMITTED = "committed"
ABORTED = "aborted"
NEEDS_REVIEW = "needs_review"

FAILED = frozenset({ABORTED, NEEDS_REVIEW})
COMPLETED = frozenset({OBSERVED, VERIFIED, COMMITTED})

BUGS = (
    "executed_ignores_review_receipt",
    "plan_while_executing",
    "plan_while_unsettled",
    "compensated_ignores_live_dup",
    "completed_ignores_compensation",
    "status_hides_compensation",
)


@dataclass(frozen=True)
class Step:
    status: str
    receipt: bool = False
    begun: bool = False
    was_failed: bool = False
    recovered: bool = False
    declared: bool = True
    live: int = 0  # progressing compensations (proposed..verified)
    review: int = 0  # needs_review compensations
    committed_c: int = 0
    aborted_c: int = 0
    squat: bool = False


Saga = tuple[Step, ...]


def executed(step: Step, bug: str | None = None) -> bool:
    if step.status in COMPLETED:
        return True
    if bug == "executed_ignores_review_receipt":
        return False
    return step.status == NEEDS_REVIEW and step.receipt


def unknown(step: Step) -> bool:
    """Begun attempt flagged for review with no receipt."""
    return step.status == NEEDS_REVIEW and not step.receipt and step.begun


def _anomalous(saga: Saga, bug: str | None = None) -> bool:
    return any(
        not executed(step, bug) and (step.review > 0 or step.committed_c > 0)
        for step in saga
    )


def _blocked(saga: Saga, bug: str | None = None) -> bool:
    if _anomalous(saga, bug):
        return True
    if any(s.committed_c > 1 for s in saga):
        return True
    if any(unknown(s) for s in saga):
        return True
    return any(
        executed(step, bug)
        and not step.recovered
        and (not step.declared or step.review > 0)
        for step in saga
    )


def _done(saga: Saga, bug: str | None = None) -> bool:
    if _anomalous(saga, bug):
        return False
    if any(s.committed_c > 1 for s in saga):
        return False
    if any(unknown(s) for s in saga):
        return False
    if bug != "compensated_ignores_live_dup" and any(s.live or s.review for s in saga):
        # A live compensation anywhere, including one for a step
        # that never executed, may still execute.
        return False
    saw_executed = False
    for step in saga:
        if not executed(step, bug):
            continue
        saw_executed = True
        if step.recovered:
            continue
        if not step.declared:
            return False
        if step.committed_c == 0:
            return False
    return saw_executed


def overall(saga: Saga, bug: str | None = None) -> str:
    completed = [s for s in saga if s.status == COMMITTED]
    failed = [s for s in saga if s.status in FAILED]
    needs_undo = any(executed(s, bug) for s in saga)
    inflight = any(s.live or s.review for s in saga)
    committed_comp = any(s.committed_c for s in saga)
    progressing = any(s.live for s in saga)
    blocked = _blocked(saga, bug)
    done = _done(saga, bug)
    if len(completed) == len(saga):
        if bug == "completed_ignores_compensation":
            return "completed"
        if inflight and blocked:
            # A compensation stuck in needs_review cannot
            # progress without a human verdict; status and plan
            # agree it is blocked (Day 32 13:00 probe).
            return "compensation_blocked"
        if inflight:
            return "compensating"
        if committed_comp and done:
            return "compensated"
        if committed_comp and blocked:
            return "compensation_blocked"
        if committed_comp:
            return "needs_compensation"
        return "completed"
    if (
        failed
        and needs_undo
        and done
        and any(
            s.status not in (COMMITTED, *FAILED) and not executed(s, bug) for s in saga
        )
    ):
        return "compensating"
    if failed and needs_undo and done:
        return "compensated"
    if failed and needs_undo and progressing:
        return "compensating"
    if failed and needs_undo and blocked:
        return "compensation_blocked"
    if failed and needs_undo and (inflight or committed_comp):
        return "compensating"
    if failed and needs_undo:
        return "needs_compensation"
    if bug == "status_hides_compensation":
        return "failed" if failed else "active"
    if any(unknown(s) for s in saga):
        return "compensation_blocked"
    if inflight:
        return "compensating"
    if committed_comp and not needs_undo:
        return "compensation_blocked"
    if committed_comp and done:
        return "compensating"
    if committed_comp and blocked:
        return "compensation_blocked"
    if committed_comp:
        return "needs_compensation"
    if failed:
        return "failed"
    return "active"


def uncompensatable(saga: Saga, bug: str | None = None) -> list[int]:
    failed = any(s.status in FAILED for s in saga)
    inflight = any(s.live or s.review for s in saga)
    committed_comp = any(s.committed_c for s in saga)
    if not (failed or inflight or committed_comp):
        return []
    return [
        i
        for i, s in enumerate(saga)
        if executed(s, bug) and not s.declared and not s.recovered
    ]


def plan(saga: Saga, bug: str | None = None) -> tuple[list[int], list[int], list[int]]:
    """(plan step indexes in order, uncompensatable, blocked)."""
    failed = any(s.status in FAILED for s in saga)
    under_way = any(s.live or s.review or s.committed_c for s in saga)
    if not failed and not under_way:
        return [], [], []
    executing = [i for i, s in enumerate(saga) if s.status == EXECUTING or unknown(s)]
    if executing and bug != "plan_while_executing":
        return (
            [],
            [
                i
                for i, s in enumerate(saga)
                if executed(s, bug) and not s.declared and not s.recovered
            ],
            executing,
        )
    unsettled = [i for i, s in enumerate(saga) if s.status in (PROPOSED, AUTHORIZED)]
    if unsettled and bug != "plan_while_unsettled":
        return (
            [],
            [
                i
                for i, s in enumerate(saga)
                if executed(s, bug) and not s.declared and not s.recovered
            ],
            unsettled,
        )
    planned: list[int] = []
    uncomp: list[int] = []
    blocked: list[int] = []
    for i in reversed(range(len(saga))):
        step = saga[i]
        if not executed(step, bug) or step.recovered:
            continue
        if not step.declared:
            uncomp.append(i)
            continue
        live_total = step.live + step.review
        if step.committed_c > 1:
            blocked.append(i)
            continue
        if step.committed_c and not live_total:
            continue
        if (
            step.squat
            or step.review
            or live_total > 1
            or (step.committed_c and live_total)
        ):
            blocked.append(i)
        if live_total or step.committed_c:
            continue
        planned.append(i)
    return planned, uncomp, blocked


def _fail(prop: str, detail: str, saga: Saga) -> None:
    raise AssertionError(f"{prop} violated: {detail}; saga={saga}")


def check_configuration(saga: Saga, bug: str | None = None) -> None:
    claim = overall(saga, bug)
    planned, plan_uncomp, plan_blocked = plan(saga, bug)
    status_uncomp = uncompensatable(saga, bug)
    failed = any(s.status in FAILED for s in saga)
    under_way = any(s.live or s.review or s.committed_c for s in saga)
    any_comp = any(s.live or s.review or s.committed_c for s in saga)

    if claim == "compensated":
        if not any(executed(s) for s in saga):
            _fail("S1", "compensated with nothing executed", saga)
        for s in saga:
            if (
                executed(s)
                and not s.recovered
                and (not s.declared or s.committed_c == 0)
            ):
                _fail("S1", "compensated with an executed step not undone", saga)
            if s.live or s.review:
                _fail("S1", "compensated with a live or review compensation", saga)
            if s.committed_c > 1:
                _fail(
                    "S1", "compensated hiding a duplicate committed compensation", saga
                )
            if unknown(s):
                _fail("S1", "compensated with an unknown-outcome step", saga)
            if not executed(s) and (s.review or s.committed_c):
                _fail("S1", "compensated hiding an anomalous compensation", saga)
        if status_uncomp:
            _fail("S1", "compensated naming uncompensatable steps", saga)
    if claim == "completed":
        if not all(s.status == COMMITTED for s in saga):
            _fail("S2", "completed with an uncommitted step", saga)
        if any_comp:
            _fail("S2", "completed hiding compensation activity", saga)
    if claim in ("active", "failed") and any_comp:
        _fail("S3", f"{claim} hiding compensation activity", saga)
    if planned != sorted(planned, reverse=True) or len(set(planned)) != len(planned):
        _fail("S4", "plan not reverse order or duplicated", saga)
    for i in planned:
        step = saga[i]
        if not executed(step) or step.recovered or not step.declared:
            _fail("S4", "plan targets a step that must not be undone", saga)
        if step.live or step.review or step.committed_c:
            _fail("S4", "plan duplicates an existing compensation", saga)
    if planned:
        if not failed and not under_way:
            _fail("S5", "plan with no failure and nothing under way", saga)
        if any(s.status == EXECUTING or unknown(s) for s in saga):
            _fail("S5", "plan while a step outcome is unknown", saga)
        if any(s.status in (PROPOSED, AUTHORIZED) for s in saga):
            _fail("S5", "plan while a step is unsettled", saga)
    if claim in ("compensated", "completed") and planned:
        _fail("S6", f"{claim} with a nonempty plan", saga)
    if (
        claim == "needs_compensation"
        and not planned
        and not status_uncomp
        and not plan_blocked
    ):
        # plan_blocked covers the executing-step wait: the plan
        # names the blocker and begin_compensation refuses until
        # reconciliation, which is actionable information.
        _fail("S7", "needs_compensation with nothing actionable", saga)
    # S8: status naming mirrors the plan gate.
    if status_uncomp != [
        i
        for i, s in enumerate(saga)
        if executed(s) and not s.declared and not s.recovered
    ] and (failed or any_comp):
        _fail("S8", "status uncompensatable list incomplete", saga)
    if (failed or under_way) and not any(
        s.status in (EXECUTING, PROPOSED, AUTHORIZED) or unknown(s) for s in saga
    ):
        for i, s in enumerate(saga):
            if (
                executed(s)
                and not s.declared
                and not s.recovered
                and i not in plan_uncomp
            ):
                _fail("S8", "plan omits an uncompensatable step", saga)
    for i, s in enumerate(saga):
        if not executed(s) or s.recovered or not s.declared:
            continue
        if s.live + s.review > 1 or s.review:
            if claim == "compensated":
                _fail("S9", "duplicate or review compensation compensated", saga)
            if (
                (failed or under_way)
                and not any(
                    t.status in (EXECUTING, PROPOSED, AUTHORIZED) or unknown(t)
                    for t in saga
                )
                and not (s.committed_c and not (s.live + s.review))
                and i not in plan_blocked
            ):
                _fail("S9", "duplicate or review comp not named blocked", saga)


# Compensation equivalence classes: (live, review, committed, aborted, squat)
_COMP_CLASSES = [
    (0, 0, 0, 0, False),
    (0, 0, 0, 1, False),
    (1, 0, 0, 0, False),
    (2, 0, 0, 0, False),
    (0, 1, 0, 0, False),
    (0, 2, 0, 0, False),
    (1, 1, 0, 0, False),
    (0, 0, 1, 0, False),
    (1, 0, 1, 0, False),
    (0, 1, 1, 0, False),
    (0, 0, 0, 0, True),
    (0, 0, 0, 1, True),
    (1, 0, 0, 0, True),
    (0, 0, 1, 0, True),
    (0, 0, 2, 0, False),
    (1, 0, 2, 0, False),
]

# (status, receipt, begun) shapes a step record can legitimately hold.
_STEP_SHAPES = [
    (PROPOSED, False, False),
    (AUTHORIZED, False, False),
    (AUTHORIZED, False, True),
    (EXECUTING, False, True),
    (OBSERVED, True, True),
    (VERIFIED, True, True),
    (COMMITTED, True, True),
    (ABORTED, False, False),
    (ABORTED, False, True),
    (NEEDS_REVIEW, False, False),
    (NEEDS_REVIEW, False, True),
    (NEEDS_REVIEW, True, True),
]


def _step_variants(reduced: bool = False) -> list[Step]:
    shapes = _STEP_SHAPES
    classes = _COMP_CLASSES
    if reduced:
        shapes = [
            (PROPOSED, False, False),
            (EXECUTING, False, True),
            (OBSERVED, True, True),
            (COMMITTED, True, True),
            (ABORTED, False, True),
            (NEEDS_REVIEW, True, True),
        ]
        classes = [
            (0, 0, 0, 0, False),
            (1, 0, 0, 0, False),
            (0, 1, 0, 0, False),
            (0, 0, 1, 0, False),
            (1, 0, 1, 0, False),
            (0, 0, 0, 0, True),
        ]
    variants: list[Step] = []
    for status, receipt, begun in shapes:
        for was_failed in (False, True):
            if status in FAILED and not was_failed:
                continue
            for recovered in (False, True):
                if recovered and not (status == COMMITTED and was_failed):
                    continue
                variants.append(
                    Step(status, receipt, begun, was_failed, recovered, False)
                )
                for live, review, committed_c, aborted_c, squat in classes:
                    variants.append(
                        Step(
                            status,
                            receipt,
                            begun,
                            was_failed,
                            recovered,
                            True,
                            live,
                            review,
                            committed_c,
                            aborted_c,
                            squat,
                        )
                    )
    return variants


def enumerate_configurations(
    bug: str | None = None, *, three_step: bool = True
) -> dict[str, int]:
    """Check S1 to S9 on every abstract two-step configuration,
    plus a reduced three-step space."""
    count = 0
    variants = _step_variants()
    for saga in product(variants, repeat=2):
        if not _consistent(saga):
            continue
        check_configuration(saga, bug)
        count += 1
    if not three_step:
        return {"two_step": count, "three_step_reduced": 0}
    reduced = _step_variants(reduced=True)
    three = 0
    for saga in product(reduced, repeat=3):
        if not _consistent(saga):
            continue
        check_configuration(saga, bug)
        three += 1
    return {"two_step": count, "three_step_reduced": three}


def _consistent(saga: Saga) -> bool:
    """Recovered means committed after another step's compensation
    committed, and committed compensations never disappear, so a
    recovered step implies another step still has one."""
    return all(
        not step.recovered
        or any(saga[j].committed_c for j in range(len(saga)) if j != i)
        for i, step in enumerate(saga)
    )


def _step_moves(saga: Saga, i: int) -> list[Saga]:
    step = saga[i]
    out: list[Step] = []

    def move(**changes: object) -> None:
        out.append(replace(step, **changes))  # type: ignore[arg-type]

    status = step.status
    if status == PROPOSED:
        move(status=AUTHORIZED)
        move(status=ABORTED, was_failed=True)
    elif status == AUTHORIZED:
        move(status=EXECUTING, begun=True)
        move(status=ABORTED, was_failed=True)
        move(status=NEEDS_REVIEW, was_failed=True)
    elif status == EXECUTING:
        move(status=OBSERVED, receipt=True)
        move(status=AUTHORIZED)
        move(status=NEEDS_REVIEW, was_failed=True)
    elif status == OBSERVED:
        move(status=VERIFIED)
        move(status=NEEDS_REVIEW, was_failed=True)
    elif status == VERIFIED:
        recovered = step.was_failed and any(
            saga[j].committed_c for j in range(len(saga)) if j != i
        )
        move(status=COMMITTED, recovered=recovered)
        move(status=NEEDS_REVIEW, was_failed=True)
    elif status == NEEDS_REVIEW:
        if step.receipt:
            move(status=VERIFIED)
        else:
            move(status=AUTHORIZED)
            move(status=ABORTED, was_failed=True)
            if step.begun:
                move(status=OBSERVED, receipt=True)
    return [saga[:i] + (new,) + saga[i + 1 :] for new in out]


def _comp_moves(saga: Saga, i: int) -> list[Saga]:
    step = saga[i]
    out: list[Step] = []
    if step.declared and step.live + step.review + step.committed_c < 2:
        # Manual compensation proposal: the API admits it anytime.
        out.append(replace(step, live=min(2, step.live + 1)))
    if step.live:
        out.append(replace(step, live=step.live - 1, committed_c=step.committed_c + 1))
        out.append(replace(step, live=step.live - 1, review=step.review + 1))
        # aborted_c saturates at 2: the logic only distinguishes
        # zero from nonzero, and saturation keeps the space finite
        # under propose-abort-repropose cycles.
        out.append(
            replace(step, live=step.live - 1, aborted_c=min(2, step.aborted_c + 1))
        )
    if step.review:
        # Re-verification can land a review compensation.
        out.append(
            replace(step, review=step.review - 1, committed_c=step.committed_c + 1)
        )
    return [saga[:i] + (new,) + saga[i + 1 :] for new in out]


def _begin(saga: Saga, bug: str | None = None) -> Saga:
    planned, _, _ = plan(saga, bug)
    steps = list(saga)
    for i in planned:
        steps[i] = replace(steps[i], live=steps[i].live + 1)
    return tuple(steps)


def explore_reachable(
    declared: tuple[bool, bool], bug: str | None = None
) -> dict[str, int]:
    """BFS over reachable two-step sagas; S1 to S10 on every state."""
    initial: Saga = tuple(Step(PROPOSED, declared=d) for d in declared)
    seen = {initial}
    queue: deque[Saga] = deque([initial])
    edges = 0
    while queue:
        saga = queue.popleft()
        check_configuration(saga, bug)
        successors: list[Saga] = []
        for i in range(len(saga)):
            successors += _step_moves(saga, i)
            successors += _comp_moves(saga, i)
        begun = _begin(saga, bug)
        if begun != saga:
            # S10: a second begin proposes nothing new.
            if _begin(begun, bug) != begun:
                _fail("S10", "begin_compensation is not idempotent", saga)
            successors.append(begun)
        for nxt in successors:
            edges += 1
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return {"states": len(seen), "edges": edges}


def check(bug: str | None = None) -> dict[str, int]:
    stats = enumerate_configurations(bug)
    for declared in ((True, True), (True, False), (False, False)):
        reach = explore_reachable(declared, bug)
        stats[f"reachable_{declared}"] = reach["states"]
    return stats


if __name__ == "__main__":
    import sys

    bug = None
    for arg in sys.argv[1:]:
        if arg.startswith("--inject-bug="):
            bug = arg.split("=", 1)[1]
    stats = check(bug)
    for key, value in stats.items():
        print(f"{key}: {value}")
    print("S1-S10 hold" if bug is None else f"bug {bug} not detected")
