"""Investment research pilot: the Prompt 6 workflow over handoff state.

The workflow the sequence plan names, as pure functions over
:class:`~world.handoff.AgentState` plus the shipped save and load
path: start a research project, collect evidence, evaluate
assumptions, challenge the thesis, approve decisions as a human,
resume in a fresh process, and flag everything new evidence
affects. Nothing here calls a model or fetches market data; the
roles in the demo are scripted, and the pilot measures whether the
workflow mechanics hold, not whether any investment conclusion is
right.

Mapping onto the handoff model (``docs/state-model.md``):

- the company and objective become the state objective;
- research questions become ``open_questions`` (strings: the
  Question entity is still proposed-only, Prompt 3 section 8);
- the thesis is one Decision, starting ``"proposed"`` until a human
  approves it;
- bull and bear cases are Assumptions, with the case named in the
  text, because a case is a scenario taken as true without full
  evidence, not a decision;
- valuation artifacts are Evidence with kind ``"valuation"`` whose
  source is a reference to the artifact file: WORLD stores the
  reference, not the artifact (no Artifact entity exists, Prompt 3
  deferred it);
- research tasks are Tasks with owners and ``serves`` links to the
  decisions or assumptions they serve, which is what lets
  :func:`affected_by_evidence` flag tasks.

Human approval is a convention, not a verified identity: approving
a decision means saving a new version with its status moved from
``"proposed"`` to ``"accepted"`` and the actor recorded as
``"human-reviewer"``. Actor is self-asserted everywhere in WORLD,
so no actor string can prove a human approved anything; the
approval is a status change on the record, and the demo says so.
"""

from __future__ import annotations

import unicodedata
from copy import deepcopy
from typing import Any

from .handoff import AgentState, Assumption, Decision, Evidence, Task, validate_state

__all__ = [
    "affected_by_evidence",
    "approve_decision",
    "new_research_project",
    "thesis_challenge_report",
]

#: Actor string the demo records for the human approval step. A
#: convention only: actor is self-asserted, so this string proves
#: nothing about who approved.
HUMAN_REVIEWER_ACTOR = "human-reviewer"


def _require_state(state: Any) -> AgentState:
    if not isinstance(state, AgentState):
        raise TypeError(f"state must be an AgentState, got {type(state).__name__}")
    return state


def _is_blank(value: str) -> bool:
    """True when nothing visible remains.

    ``str.strip`` does not remove format characters (zero-width
    space, BOM) or other controls, so an invisible-only company
    or question passed the must-not-be-empty guard and produced
    a project named after nothing a reader can see.
    """
    visible = "".join(
        ch for ch in value if unicodedata.category(ch) not in ("Cf", "Cc")
    )
    return not visible.strip()


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {type(value).__name__}")
    return value


#: Fixed ids the project builder assigns, so the demo and the tests
#: can name the thesis, the cases, and the valuation without guessing.
THESIS_ID = "thesis"
BULL_CASE_ID = "bull-case"
BEAR_CASE_ID = "bear-case"
VALUATION_ID = "valuation-1"


def new_research_project(
    *,
    company: str,
    objective: str,
    research_questions: list[str] | None = None,
    thesis: str,
    thesis_rationale: str = "",
    bull_case: str,
    bear_case: str,
    valuation: tuple[str, str] | None = None,
    tasks: list[Task] | None = None,
) -> AgentState:
    """Build the starting state of one investment research project.

    The thesis starts ``"proposed"``: it becomes ``"accepted"`` only
    when a human approves it (see :func:`approve_decision`). The
    bull and bear cases are assumptions whose text names the case.
    ``valuation`` is ``(claim, source)`` for the valuation artifact;
    the source is a reference to the file, not the file itself.
    ``tasks`` are deep-copied, so later caller mutation of a task
    cannot rewrite the project state; callers set owners and
    ``serves`` links on them before passing them in.
    """
    _require_str(company, "company")
    _require_str(objective, "objective")
    _require_str(thesis, "thesis")
    _require_str(thesis_rationale, "thesis_rationale")
    _require_str(bull_case, "bull_case")
    _require_str(bear_case, "bear_case")
    for field_name, value in (
        ("company", company),
        ("objective", objective),
        ("thesis", thesis),
        ("bull_case", bull_case),
        ("bear_case", bear_case),
    ):
        if _is_blank(value):
            raise ValueError(f"{field_name} must not be empty")
    if tasks is not None:
        if isinstance(tasks, (str, bytes)) or not isinstance(tasks, (list, tuple)):
            raise TypeError(
                f"tasks must be a list or tuple of Task, got {type(tasks).__name__}"
            )
        for task in tasks:
            if not isinstance(task, Task):
                raise TypeError(
                    f"tasks entries must be Task instances, got {type(task).__name__}"
                )
    if tasks:
        seen_task_ids: set[str] = set()
        for task in tasks:
            if not task.id:
                continue
            if task.id in (THESIS_ID, BULL_CASE_ID, BEAR_CASE_ID, VALUATION_ID):
                raise ValueError(
                    f"task id {task.id!r} collides with a fixed project id"
                )
            if task.id in seen_task_ids:
                raise ValueError(f"duplicate task id {task.id!r}")
            seen_task_ids.add(task.id)
    if research_questions is not None:
        if isinstance(research_questions, (str, bytes)) or not isinstance(
            research_questions, (list, tuple)
        ):
            raise TypeError(
                "research_questions must be a list or tuple of strings, "
                f"got {type(research_questions).__name__}"
            )
        for question in research_questions:
            if not isinstance(question, str):
                raise TypeError(
                    "research_questions entries must be strings, "
                    f"got {type(question).__name__}"
                )
            if _is_blank(question):
                raise ValueError("research_questions entries must not be empty")
    evidence: list[Evidence] = []
    if valuation is not None:
        if isinstance(valuation, (str, bytes)) or not isinstance(
            valuation, (list, tuple)
        ):
            raise TypeError(
                "valuation must be a (claim, source) pair, "
                f"got {type(valuation).__name__}"
            )
        if len(valuation) != 2:
            raise ValueError(
                f"valuation must be a (claim, source) pair, got {len(valuation)} items"
            )
        claim, source = valuation
        _require_str(claim, "valuation claim")
        _require_str(source, "valuation source")
        if _is_blank(claim) or _is_blank(source):
            raise ValueError("valuation claim and source must not be empty")
        evidence.append(
            Evidence(claim=claim, source=source, id=VALUATION_ID, kind="valuation")
        )
    state = AgentState(
        objective=f"Research {company}: {objective}",
        decisions=[
            Decision(
                text=thesis,
                rationale=thesis_rationale,
                id=THESIS_ID,
                status="proposed",
                # The valuation is the thesis basis: unlinked, it
                # reached no decision, so support checks read the
                # thesis as citing nothing and evidence impact
                # missed it entirely.
                evidence_ids=[VALUATION_ID] if evidence else [],
            )
        ],
        evidence=evidence,
        open_questions=list(research_questions or []),
        next_actions=[],
        assumptions=[
            Assumption(text=f"Bull case: {bull_case}", id=BULL_CASE_ID),
            Assumption(text=f"Bear case: {bear_case}", id=BEAR_CASE_ID),
        ],
        tasks=deepcopy(list(tasks or [])),
    )
    # The builder must not hand back a state save_state would
    # reject: a task serving or depending on an unknown id (or in
    # a parent cycle) used to build fine and fail only at save.
    validate_state(state)
    return state


def approve_decision(state: AgentState, decision_id: str) -> AgentState:
    """Approve one decision: ``"proposed"`` to ``"accepted"``.

    Pure function; the input is not mutated. The caller saves the
    returned state with actor :data:`HUMAN_REVIEWER_ACTOR` for the
    approval to enter the version log. Raises KeyError for an
    unknown id and ValueError when the decision is not proposed:
    only a proposed decision can be approved, so an already
    accepted, superseded, or reversed decision is never silently
    re-approved. An empty id raises KeyError (it would otherwise
    match an anonymous decision), and a proposed decision with an
    already accepted revision anywhere in its supersession chain
    (predecessor, ancestor, successor, or sibling branch) cannot be
    approved into a second accepted revision.
    """
    _require_state(state)
    _require_str(decision_id, "decision_id")
    if not decision_id:
        raise KeyError("no decision with an empty id can be approved")
    out = deepcopy(state)
    matches = [d for d in out.decisions if d.id == decision_id]
    if len(matches) > 1:
        raise ValueError(
            f"duplicate decision id {decision_id!r}: approval would "
            "silently pick the first of several decisions"
        )
    match = matches[0] if matches else None
    if match is None:
        raise KeyError(f"no decision with id {decision_id!r} in this state")
    if match.status != "proposed":
        raise ValueError(
            f"decision {decision_id!r} is {match.status!r}, not proposed: "
            "only a proposed decision can be approved"
        )
    # The predecessor chain must be a real chain: approving a
    # self-superseding decision, one in a supersession cycle, or
    # one whose predecessor is missing would mint an accepted
    # revision validate_state rejects outright.
    by_id = {d.id: d for d in out.decisions if d.id}
    seen_chain = {decision_id}
    cursor = match.supersedes
    while cursor is not None:
        if cursor in seen_chain:
            raise ValueError(
                f"decision {decision_id!r} is in a supersession cycle "
                f"through {cursor!r}: a cycle has no current revision "
                "to approve"
            )
        seen_chain.add(cursor)
        predecessor = by_id.get(cursor)
        if predecessor is None:
            raise ValueError(
                f"decision {decision_id!r} supersedes unknown decision "
                f"id {cursor!r}: the missing predecessor must be "
                "recorded before approval"
            )
        cursor = predecessor.supersedes
    # The whole revision chain, in both directions: an accepted
    # predecessor (or ancestor behind a superseded middle revision,
    # or a sibling branch) is still a second accepted revision in
    # this chain, not just an accepted successor. Walk the
    # supersession links as an undirected component so no direction
    # or branch escapes the check.
    neighbours: dict[str, set[str]] = {}
    for d in out.decisions:
        if d.id and d.supersedes:
            neighbours.setdefault(d.id, set()).add(d.supersedes)
            neighbours.setdefault(d.supersedes, set()).add(d.id)
    chain: set[str] = set()
    frontier = [decision_id]
    while frontier:
        current = frontier.pop()
        if current in chain:
            continue
        chain.add(current)
        frontier.extend(neighbours.get(current, ()))
    accepted_other = next(
        (
            d
            for d in out.decisions
            if d.id in chain and d.id != decision_id and d.status == "accepted"
        ),
        None,
    )
    if accepted_other is not None:
        raise ValueError(
            f"decision {decision_id!r} shares a revision chain with "
            f"accepted decision {accepted_other.id!r}: approving it "
            "would leave two accepted decisions in one revision chain; "
            "retire the accepted revision first"
        )
    # A failed verification on the decision's cited evidence
    # (directly or through a live claim) blocks approval: minting
    # an accepted decision on a basis whose own check failed
    # would bury the failure under the approval. Re-verify (a
    # later passed result for the same check clears it) or
    # replace the citation first.
    from .provenance import _failed_verification_subjects

    failed_subjects = _failed_verification_subjects(out)
    claims_by_id = {c.id: c for c in out.claims if c.id}
    evidence_by_id = {e.id: e for e in out.evidence if e.id}
    basis = list(match.evidence_ids)
    live_claim_ids: list[str] = []
    for claim_id in match.claim_ids:
        claim = claims_by_id.get(claim_id)
        if (
            claim is not None
            and claim.status in ("asserted", "contested")
            and claim.verification != "refuted"
        ):
            live_claim_ids.append(claim_id)
            basis.extend(claim.evidence_ids)
    # The decision itself, its live claims, and the sources behind
    # its cited evidence are basis subjects too: a failed check on
    # any of them buries under the approval exactly as a failed
    # evidence check does.
    subjects: list[tuple[str, str]] = [
        ("decision", decision_id),
        *(("claim", cid) for cid in live_claim_ids),
        *(("evidence", eid) for eid in dict.fromkeys(basis)),
        *(
            ("source", source_id)
            for eid in dict.fromkeys(basis)
            if eid in evidence_by_id
            and (source_id := evidence_by_id[eid].source_id) is not None
        ),
    ]
    failed_basis = list(
        dict.fromkeys(
            f"{kind} {subject_id} ({', '.join(ids)})"
            for kind, subject_id in subjects
            if (ids := failed_subjects.get((kind, subject_id))) is not None
        )
    )
    if failed_basis:
        raise ValueError(
            f"decision {decision_id!r} rests on a basis with a "
            "failed verification: "
            + ", ".join(failed_basis)
            + "; re-verify or replace the citation before approval"
        )
    match.status = "accepted"
    # Never mint an invalid accepted revision: a proposed
    # predecessor (or any other chain defect) makes the output
    # fail validate_state, so the documented next step, saving
    # it, was guaranteed to fail. Refuse here instead.
    validate_state(out)
    return out


def _support_status(state: AgentState, decision: Decision) -> tuple[str, str]:
    """Support status of one live decision in a state.

    Delegates to :func:`world.provenance._support_status`, the single
    source of truth behind ``unsupported_conclusions``, so the
    research report and the provenance query cannot diverge. (They
    did: this module once carried its own copy that ignored claim
    status, verification, and stance.)
    """
    from .provenance import _support_status as _provenance_support_status

    return _provenance_support_status(state, decision)


def thesis_challenge_report(state: AgentState) -> dict[str, Any]:
    """What a challenger should attack in this research state.

    A structured view for the role the prompt calls the third agent:
    unsupported live decisions (same rules as
    :func:`world.provenance.unsupported_conclusions`), decisions
    still ``"proposed"`` and therefore unapproved, low-confidence
    active assumptions, invalidated assumptions, assumptions
    whose validating evidence is challenged (a ``"validated"``
    assumption resting on contradicted evidence is not settled,
    even when no decision cites that evidence directly), open
    questions, and blocked tasks. An empty report means the state has no
    flagged weakness under these rules, not that the thesis is
    right: the report lists what is undefended, it does not judge
    whether the defended parts are true.
    """
    _require_state(state)
    from .provenance import _by_unique_id, _challenged_evidence

    challenged = _challenged_evidence(state)
    evidence_by_id = _by_unique_id(state.evidence, "evidence")
    # Duplicate ids in any reported collection repeated the same id
    # as separate rows, so a reader could not tell one weak item
    # from two. Reject, as the provenance queries do.
    _by_unique_id(state.decisions, "decision")
    _by_unique_id(state.assumptions, "assumption")
    _by_unique_id(state.tasks, "task")
    # Sources/claims/verifications/artifacts were exempt: duplicate
    # source or claim ids produced a clean-looking empty report.
    _by_unique_id(state.sources, "source")
    _by_unique_id(state.claims, "claim")
    _by_unique_id(state.verifications, "verification")
    _by_unique_id(state.artifacts, "artifact")
    return {
        "unsupported_decisions": [
            {
                "decision_id": d.id,
                "text": d.text,
                "kind": kind,
                "detail": detail,
            }
            for d in state.decisions
            if d.status in ("accepted", "proposed")
            for kind, detail in [_support_status(state, d)]
            if kind != "supported"
        ],
        "proposed_decisions": [d.id for d in state.decisions if d.status == "proposed"],
        "low_confidence_assumptions": [
            a.id
            for a in state.assumptions
            if a.confidence == "low" and a.status == "active"
        ],
        "invalidated_assumptions": [
            a.id for a in state.assumptions if a.status == "invalidated"
        ],
        "stale_assumptions": [a.id for a in state.assumptions if a.status == "stale"],
        "challenged_assumptions": [
            a.id
            for a in state.assumptions
            if a.status != "invalidated"
            and a.validated_by is not None
            and a.validated_by in challenged
        ],
        # A validated mark with no validating evidence, a missing
        # one, or a non-supporting one is undefended by definition;
        # it used to appear nowhere in this report. An active
        # assumption that names a validator gets the same flag when
        # that validator is missing or non-supporting: naming one
        # is a claim of support, and freshness already triggers on
        # exactly this shape. Active with no validator named is
        # ordinary undefended work, not a false claim, so it stays
        # unflagged here.
        "unsupported_assumptions": [
            a.id
            for a in state.assumptions
            if (
                a.status == "validated"
                and (
                    not a.validated_by
                    or a.validated_by not in evidence_by_id
                    or evidence_by_id[a.validated_by].stance != "supports"
                )
            )
            or (
                a.status == "active"
                and a.validated_by
                and (
                    a.validated_by not in evidence_by_id
                    or evidence_by_id[a.validated_by].stance != "supports"
                )
            )
        ],
        "open_questions": list(state.open_questions),
        "blocked_tasks": [t.id for t in state.tasks if t.status == "blocked"],
    }


def affected_by_evidence(state: AgentState, evidence_id: str) -> dict[str, list[Any]]:
    """Everything one new evidence item affects, in this state.

    Delegates to :func:`world.impact.impact_of_evidence`, the
    generalized blast-radius query, and returns its decisions,
    assumptions, and tasks. The pilot version walked only direct
    citations and missed every claim-mediated effect: a decision
    resting on a claim that cites the evidence, and tasks serving
    that claim, read as unaffected. Each list is in state order,
    with no duplicates. Raises KeyError when no evidence item in
    the state carries the id (an empty id included): flagging an
    unknown item would silently report nothing affected.

    The caller decides what to do with the flag: this function
    reports the blast radius, it does not change any status.
    """
    from .impact import impact_of_evidence

    impact = impact_of_evidence(state, evidence_id)
    return {
        "decisions": impact["decisions"],
        "assumptions": impact["assumptions"],
        "tasks": impact["tasks"],
    }
