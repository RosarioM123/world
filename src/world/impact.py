"""Evidence invalidation and dependency propagation (Prompt 9 P2).

When evidence is challenged, three things must happen, all of
them deterministic: the original evidence is preserved exactly as
recorded, the challenge is recorded next to it, and everything
that rests on the challenged evidence is identified and flagged
for reassessment. Nothing downstream may remain silently
verified: a claim whose evidence is contradicted stops reading as
settled here, and :func:`world.provenance.unsupported_conclusions`
reports every live decision the challenge reaches.

The dependency structure is a graph over the links the handoff
state already records (see :func:`dependency_graph`): evidence is
cited by claims and decisions and validates assumptions; claims
are rested on by decisions; claims, decisions, and assumptions
are served by tasks; tasks depend on and contain other tasks;
tasks produce artifacts; verifications check claims, evidence,
sources, artifacts, and decisions; superseded entities propagate
to their successors. Propagation is
a transitive closure over that graph, in state order, with no
model in the loop.

:func:`world.research.affected_by_evidence` is the Prompt 6 pilot
version of the blast-radius query: it predates the Claim entity,
so it cannot see claim-mediated effects. This module generalizes
it; the pilot function is kept for the pilot's own API.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .handoff import AgentState, Evidence, validate_state

__all__ = [
    "challenge_evidence",
    "dependency_graph",
    "impact_of_claim",
    "impact_of_evidence",
    "impact_of_source",
]


def _require_state(state: Any) -> AgentState:
    if not isinstance(state, AgentState):
        raise TypeError(f"state must be an AgentState, got {type(state).__name__}")
    return state


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {type(value).__name__}")
    return value


def _require_unique_ids(state: AgentState) -> None:
    """Reject duplicate ids within a section.

    Impact is keyed by (section, id), so two claims sharing c1
    merged into one node: the claim citing only e2 was reported
    in e1's blast radius. validate_state rejects duplicates, but
    impact queries accept unvalidated states, so they refuse the
    ambiguous shape themselves, like packet_from_state and the
    provenance lookups. Anonymous (empty id) entries cannot be
    linked and stay allowed.
    """
    for label, section in (
        ("source", state.sources),
        ("evidence", state.evidence),
        ("claim", state.claims),
        ("decision", state.decisions),
        ("assumption", state.assumptions),
        ("task", state.tasks),
        ("artifact", state.artifacts),
        ("verification", state.verifications),
    ):
        seen: set[str] = set()
        for item in section:
            if not item.id:
                continue
            if item.id in seen:
                raise ValueError(
                    f"duplicate {label} id {item.id!r}: impact by id "
                    "would merge distinct entities"
                )
            seen.add(item.id)


def dependency_graph(state: AgentState) -> dict[str, list[str]]:
    """Who depends on whom, as an adjacency map over entity ids.

    Keys are the ids of sources, evidence, claims, decisions,
    assumptions, and tasks; each value lists the ids that directly
    depend on the key, in state order, deduplicated. The edges are
    exactly the links the state records:

    - an evidence item depends on its ``source_id`` source;
    - a claim depends on each evidence item it cites;
    - a decision depends on each evidence item and claim it cites;
    - an assumption depends on the evidence that validated it;
    - a task depends on the claims, decisions, and assumptions it
      serves, on the tasks in its ``depends_on``, and on its
      parent task;
    - a successor decision or claim depends on the entity it
      supersedes, so an effect on an old revision reaches the
      current one;
    - an artifact depends on the task that produced it, and a
      verification depends on the entity it checked.

    Entities without ids cannot be linked and do not appear.
    Duplicate ids within a section raise ValueError, as does the
    same id in two sections: keys are untyped, so an evidence item
    and a claim both named x1 would merge into one node and read
    as one entity's blast radius. (The typed impact_of_* queries
    remain usable on such states.)
    """
    _require_state(state)
    _require_unique_ids(state)
    owner: dict[str, str] = {}
    for label, section in (
        ("source", state.sources),
        ("evidence", state.evidence),
        ("claim", state.claims),
        ("decision", state.decisions),
        ("assumption", state.assumptions),
        ("task", state.tasks),
        ("artifact", state.artifacts),
        ("verification", state.verifications),
    ):
        for item in section:
            if not item.id:
                continue
            if item.id in owner:
                raise ValueError(
                    f"id {item.id!r} is both a {owner[item.id]} and "
                    f"a {label}: untyped graph keys would merge them"
                )
            owner[item.id] = label
    dependents: dict[str, list[str]] = {}
    # Seen sets beside the ordered buckets: dedupe by linear
    # scan made hub graphs quadratic (one evidence item cited
    # by 5000 claims scanned a 5000-entry bucket per claim).
    seen: dict[str, set[str]] = {}

    def add(dependency: str | None, dependent: str) -> None:
        if dependency and dependent:
            bucket_seen = seen.setdefault(dependency, set())
            if dependent not in bucket_seen:
                bucket_seen.add(dependent)
                dependents.setdefault(dependency, []).append(dependent)

    for e in state.evidence:
        add(e.source_id, e.id)
        add(e.id, e.challenges or "")
    for c in state.claims:
        for eid in c.evidence_ids:
            add(eid, c.id)
        add(c.supersedes, c.id)
    for d in state.decisions:
        for eid in d.evidence_ids:
            add(eid, d.id)
        for cid in d.claim_ids:
            add(cid, d.id)
        add(d.supersedes, d.id)
    for a in state.assumptions:
        add(a.validated_by, a.id)
    for t in state.tasks:
        for served in t.serves:
            add(served, t.id)
        for dep in t.depends_on:
            add(dep, t.id)
        add(t.parent_id, t.id)
    for art in state.artifacts:
        add(art.produced_by, art.id)
    for v in state.verifications:
        add(v.subject_id, v.id)
    return dependents


def _node(section: str, item: Any, index: int) -> tuple[str, str | int]:
    """Graph node for one entity: its id, or its position when anonymous.

    An anonymous dependent (a claim, decision, task, artifact, or
    verification with no id resting on a named entity) still belongs
    in the blast radius; keying nodes by id alone dropped it, so the
    report read as nothing affected. Position cannot collide with a
    real id, which is always a string.
    """
    return (section, item.id if item.id else index)


def _typed_graph(
    state: AgentState,
) -> dict[tuple[str, str | int], list[tuple[str, str | int]]]:
    """Dependency edges keyed by (section, id-or-position).

    Ids are only unique within a section, so a bare-id graph merges
    an evidence item and a claim that share an id into one node and
    reports the claim's dependents as the evidence item's. Impact
    queries walk this typed graph; ``dependency_graph`` stays the
    bare-id adjacency view for display.
    """
    _require_unique_ids(state)
    dependents: dict[tuple[str, str | int], list[tuple[str, str | int]]] = {}
    seen: dict[tuple[str, str | int], set[tuple[str, str | int]]] = {}

    def add(
        dependency: tuple[str, str | None], dependent: tuple[str, str | int]
    ) -> None:
        if dependency[1]:
            key = (dependency[0], dependency[1])
            bucket_seen = seen.setdefault(key, set())
            if dependent not in bucket_seen:
                bucket_seen.add(dependent)
                dependents.setdefault(key, []).append(dependent)

    for index, e in enumerate(state.evidence):
        add(("source", e.source_id), _node("evidence", e, index))
        # A challenger puts everything resting on the challenged
        # item in its blast radius, not just the item itself. The
        # challenged item is named by id, so it is a named node.
        if e.challenges:
            add(("evidence", e.id), ("evidence", e.challenges))
    for index, c in enumerate(state.claims):
        for eid in c.evidence_ids:
            add(("evidence", eid), _node("claim", c, index))
        add(("claim", c.supersedes), _node("claim", c, index))
    for index, d in enumerate(state.decisions):
        for eid in d.evidence_ids:
            add(("evidence", eid), _node("decision", d, index))
        for cid in d.claim_ids:
            add(("claim", cid), _node("decision", d, index))
        add(("decision", d.supersedes), _node("decision", d, index))
    for index, a in enumerate(state.assumptions):
        add(("evidence", a.validated_by), _node("assumption", a, index))
    # Precomputed id sets: resolving each served id by scanning
    # three sections made task-heavy states quadratic.
    serves_ids = {
        "claim": {item.id for item in state.claims},
        "decision": {item.id for item in state.decisions},
        "assumption": {item.id for item in state.assumptions},
    }
    for index, task in enumerate(state.tasks):
        # serves names claims, decisions, and assumptions; the
        # section is resolved by which section actually holds the
        # id. validate_state rejects a served id held by more than
        # one section as ambiguous; on an unvalidated state, link
        # every holder rather than silently resolving to the first.
        for served in task.serves:
            for section, ids in serves_ids.items():
                if served in ids:
                    add((section, served), _node("task", task, index))
        for dep in task.depends_on:
            add(("task", dep), _node("task", task, index))
        add(("task", task.parent_id), _node("task", task, index))
    for index, art in enumerate(state.artifacts):
        add(("task", art.produced_by), _node("artifact", art, index))
    for index, v in enumerate(state.verifications):
        # subject_kind names the section, so a verification of an
        # evidence item is not confused with a same-id claim.
        add((v.subject_kind, v.subject_id), _node("verification", v, index))
    return dependents


def _impact_from(state: AgentState, start: tuple[str, str]) -> dict[str, list[Any]]:
    """Transitive dependents of one entity, partitioned by section."""
    graph = _typed_graph(state)
    reached: set[tuple[str, str | int]] = set()
    stack: list[tuple[str, str | int]] = [start]
    while stack:
        current = stack.pop()
        for dependent in graph.get(current, []):
            if dependent not in reached:
                reached.add(dependent)
                stack.append(dependent)
    # The start entity is not its own dependent. A self-loop or a
    # cycle back to the start (possible on an unvalidated state,
    # which this module accepts) used to list the start in its own
    # blast radius; its other dependents are still reached above.
    reached.discard(start)
    # Copies, not aliases: mutating a report entity must not
    # rewrite the state the report was derived from.
    return {
        "evidence": [
            deepcopy(e)
            for index, e in enumerate(state.evidence)
            if _node("evidence", e, index) in reached
        ],
        "claims": [
            deepcopy(c)
            for index, c in enumerate(state.claims)
            if _node("claim", c, index) in reached
        ],
        "decisions": [
            deepcopy(d)
            for index, d in enumerate(state.decisions)
            if _node("decision", d, index) in reached
        ],
        "assumptions": [
            deepcopy(a)
            for index, a in enumerate(state.assumptions)
            if _node("assumption", a, index) in reached
        ],
        "tasks": [
            deepcopy(task)
            for index, task in enumerate(state.tasks)
            if _node("task", task, index) in reached
        ],
        "artifacts": [
            deepcopy(a)
            for index, a in enumerate(state.artifacts)
            if _node("artifact", a, index) in reached
        ],
        "verifications": [
            deepcopy(v)
            for index, v in enumerate(state.verifications)
            if _node("verification", v, index) in reached
        ],
    }


def impact_of_evidence(state: AgentState, evidence_id: str) -> dict[str, list[Any]]:
    """Everything that rests on one evidence item, transitively.

    The blast radius of the item being challenged or superseded:
    the claims citing it, the decisions citing it directly or
    resting on an affected claim (or superseding an affected
    decision), the assumptions it validated, the tasks serving
    or depending on any of those, the artifacts those tasks
    produced, and the verifications of any reached entity. Each
    list is in state order.
    Raises KeyError when no evidence item carries the id: an
    impact report for an unknown item would silently read as
    "nothing affected".
    """
    _require_state(state)
    evidence_id = _require_str(evidence_id, "evidence_id")
    if not evidence_id or not any(e.id == evidence_id for e in state.evidence):
        raise KeyError(f"no evidence with id {evidence_id!r} in this state")
    return _impact_from(state, ("evidence", evidence_id))


def impact_of_claim(state: AgentState, claim_id: str) -> dict[str, list[Any]]:
    """Everything that rests on one claim, transitively.

    The decisions resting on the claim (and their successors) and
    the tasks serving or depending on any of those. Raises
    KeyError for an unknown claim id, for the same reason
    :func:`impact_of_evidence` does.
    """
    _require_state(state)
    claim_id = _require_str(claim_id, "claim_id")
    if not claim_id or not any(c.id == claim_id for c in state.claims):
        raise KeyError(f"no claim with id {claim_id!r} in this state")
    return _impact_from(state, ("claim", claim_id))


def impact_of_source(state: AgentState, source_id: str) -> dict[str, list[Any]]:
    """Everything that rests on one source, transitively.

    The blast radius of a source being retracted: the evidence
    items drawn from it, then everything resting on those. Raises
    KeyError for an unknown source id, so an empty report cannot
    silently read as "nothing affected".
    """
    _require_state(state)
    source_id = _require_str(source_id, "source_id")
    if not source_id or not any(s.id == source_id for s in state.sources):
        raise KeyError(f"no source with id {source_id!r} in this state")
    return _impact_from(state, ("source", source_id))


def challenge_evidence(
    state: AgentState, evidence_id: str, *, challenge: Evidence
) -> tuple[AgentState, dict[str, list[Any]]]:
    """Record a contradiction against one evidence item.

    Pure function; the input is not mutated. Returns the new state
    and the impact report for the challenged item in that state.

    The original evidence item is preserved byte for byte: a
    challenge never edits or removes what was recorded. The
    ``challenge`` item (which must have stance ``"contradicts"``
    and its own id) is appended to the evidence section with its
    ``challenges`` field naming the disputed item, and linked
    into every claim that cited the challenged item, so the
    contradiction sits next to the support it disputes. Each such
    claim that is still live (``"asserted"`` or ``"contested"``)
    is flagged: status becomes ``"contested"`` and verification
    becomes ``"disputed"`` (a ``"refuted"`` verification is a
    stronger recorded outcome and is kept). Historical claims
    (``"superseded"``, ``"retracted"``) are left as recorded.
    A ``"validated"`` assumption resting on the challenged item
    is demoted to ``"stale"``.

    Decisions are deliberately NOT status-changed here: a decision
    status change is a deliberate recorded act (see
    ``world.research.approve_decision``), not a side effect. The
    flagging for decisions is the returned impact report plus
    :func:`world.provenance.unsupported_conclusions`, which
    reports every live decision citing challenged evidence as
    ``evidence_challenged`` from the moment the challenge is
    saved. No affected conclusion stays silently verified.

    Raises KeyError for an unknown ``evidence_id`` and ValueError
    when the challenge does not contradict, has no id, or reuses
    an existing evidence id. The resulting state is validated
    before it is returned, so a challenge can never produce an
    invalid graph.
    """
    _require_state(state)
    evidence_id = _require_str(evidence_id, "evidence_id")
    if not isinstance(challenge, Evidence):
        raise TypeError(
            f"challenge must be an Evidence, got {type(challenge).__name__}"
        )
    if not evidence_id or not any(e.id == evidence_id for e in state.evidence):
        raise KeyError(f"no evidence with id {evidence_id!r} in this state")
    if challenge.challenges is not None and challenge.challenges != evidence_id:
        raise ValueError(
            f"challenge already names {challenge.challenges!r} as its "
            f"target, not {evidence_id!r}: refusing to silently retarget it"
        )
    if challenge.stance != "contradicts":
        raise ValueError(
            f"a challenge must contradict, got stance {challenge.stance!r}"
        )
    if not challenge.id:
        raise ValueError("a challenge needs its own evidence id")
    if any(e.id == challenge.id for e in state.evidence):
        raise ValueError(f"duplicate evidence id {challenge.id!r}")

    out = deepcopy(state)
    # By position, not id: anonymous claims share the empty id, so
    # an id set flagged every anonymous claim when one cited the
    # challenged item.
    affected_claim_indexes = {
        index
        for index, c in enumerate(out.claims)
        if evidence_id in c.evidence_ids and c.status in ("asserted", "contested")
    }
    recorded = deepcopy(challenge)
    # Record the target on the challenge itself: when no claim
    # links the two items (a decision or assumption cites the
    # challenged evidence directly), claim linkage alone left the
    # challenge orphaned and downstream support read as settled.
    recorded.challenges = evidence_id
    out.evidence.append(recorded)
    for index, claim in enumerate(out.claims):
        if index not in affected_claim_indexes:
            continue
        if challenge.id not in claim.evidence_ids:
            claim.evidence_ids.append(challenge.id)
        if claim.status in ("asserted", "contested"):
            claim.status = "contested"
            if claim.verification != "refuted":
                claim.verification = "disputed"
    for assumption in out.assumptions:
        # A validated assumption resting on the challenged item
        # no longer reads as validated: demote to stale, the
        # same flagging claims get, so the challenge stays
        # recordable instead of making the state unsavable
        # under validate_state's challenged-basis rule.
        if assumption.status == "validated" and assumption.validated_by == evidence_id:
            assumption.status = "stale"
    validate_state(out)
    return out, impact_of_evidence(out, evidence_id)
