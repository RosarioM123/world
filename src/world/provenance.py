"""Provenance and verification queries over committed handoff state.

Derived views only. Every answer is computed from the committed
snapshots and the verdict log (``World.history`` plus
``World.state(version=)``), so nothing here is a second source of
truth and no stored format changes. In particular this module does
NOT add per-entity provenance fields to the stored entities: Prompt
3 deferred those (docs/DATA_MODEL_PROPOSAL.md section 8.5) and they
still wait for Rosario's review.

Two limits are load-bearing and are stated in the answers, not
hidden:

- ``actor`` is self-asserted everywhere in WORLD, so an
  introduced-by answer names the actor string that recorded the
  change, never a verified human. Human approval is therefore
  reported as unknown (``human_approved`` is None with a reason),
  never inferred from an actor string.
- Evidence ``kind`` is a free-text field (the enum question in
  proposal section 8.4 is still open), so
  :func:`classify_evidence` is a documented heuristic over that
  string, with an ``unclassified`` bucket for anything outside its
  mapping table. It classifies; it does not enforce.

The five Prompt 5 queries map to functions:

- why is this decision in the project: :func:`explain_decision`
- what evidence supports this assumption: :func:`evidence_for_assumption`
- what changed since a previous version: :func:`state_diff`
- which decisions depend on this source or evidence item:
  :func:`decisions_for_evidence`, :func:`decisions_for_source`
- which conclusions are no longer supported:
  :func:`unsupported_conclusions`

:func:`reconstruct_provenance` is the shared derivation underneath:
per entity id, the version, actor, timestamp, and note that first
introduced it, plus every later version where its content changed.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .core import World
from .handoff import (
    AgentState,
    Decision,
    Evidence,
    load_state,
)

__all__ = [
    "classify_evidence",
    "decisions_for_evidence",
    "decisions_for_source",
    "evidence_for_assumption",
    "explain_decision",
    "reconstruct_provenance",
    "state_diff",
    "unsupported_conclusions",
]

#: Evidence kinds treated as records of the world rather than
#: readings of it. Lowercased, spaces and hyphens normalized to
#: underscores before lookup; see :func:`classify_evidence`.
SOURCE_FACT_KINDS = frozenset(
    {
        "data",
        "dataset",
        "document",
        "filing",
        "measurement",
        "observation",
        "quote",
        "record",
        "source",
        "transcript",
    }
)

#: Evidence kinds treated as a model or analyst reading rather than
#: a record of the world. Same normalization as above.
MODEL_INTERPRETATION_KINDS = frozenset(
    {
        "analysis",
        "estimate",
        "hypothesis",
        "inference",
        "interpretation",
        "judgment",
        "model_output",
        "opinion",
        "summary",
    }
)

#: Decision statuses that count as live conclusions for support checks.
_LIVE_DECISION_STATUSES = ("accepted", "proposed")

_HUMAN_APPROVAL_NOTE = (
    "not recorded: WORLD stores no approval marker, and actor is "
    "self-asserted, so no actor string can prove a human approved "
    "this decision"
)


def _require_str_arg(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {type(value).__name__}")
    return value


def _require_version_arg(value: Any, name: str = "version") -> int | None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise TypeError(f"{name} must be an int or None, got {type(value).__name__}")
    return value


def _coerce_world(world: World | str) -> World:
    return world if isinstance(world, World) else World(world)


def _by_unique_id(items: list[Any], label: str) -> dict[str, Any]:
    """Id map that refuses duplicates instead of last-wins.

    A duplicated evidence or claim id made every verdict depend
    on list order: the supports copy or the contradicts copy won
    by position. Sibling guards (duplicate decision in
    explain_decision, duplicate ids in freshness and
    validate_state) already reject this shape.
    """
    out: dict[str, Any] = {}
    for item in items:
        if not item.id:
            continue
        if item.id in out:
            raise ValueError(
                f"duplicate {label} id {item.id!r}: lookup by id "
                "would flip on list order"
            )
        out[item.id] = item
    return out


def _snapshots(
    w: World, *, version: int | None = None
) -> list[tuple[int, dict[str, Any], AgentState | None]]:
    """Committed snapshots oldest to newest, up to ``version``.

    Each entry is ``(seq, history row, state)``. A snapshot without
    a handoff dict yields ``state`` None instead of being skipped:
    skipping it hid the removal of every handoff entity at that
    version, so a deleted handoff read as still present and its
    later identical re-add read as a no-op. REJECTED rows never
    entered the timeline and are skipped.
    """
    out: list[tuple[int, dict[str, Any], AgentState | None]] = []
    for row in w.history():
        if row["status"] != "COMMITTED":
            continue
        seq = int(row["seq"])
        if version is not None and seq > version:
            continue
        doc = w.state(version=seq)
        if "handoff" not in doc:
            # Absent key: the handoff was removed at this version.
            out.append((seq, row, None))
        else:
            # Present but not a dict is corruption, not removal:
            # reading it as removal fabricated removed/reintroduced
            # seqs. from_dict raises the same TypeError load_state
            # raises for that version.
            out.append((seq, row, AgentState.from_dict(doc["handoff"])))
    return out


def _entities_by_section(
    state: AgentState,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Entity dicts per section, keyed by id; id-less entities skipped.

    Each id maps to every copy carrying it, in listed order: an
    id-keyed last-wins dict hid an identical duplicate entirely,
    so planting a second copy diffed as no change at all.
    """

    def grouped(items: list[Any]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            if item.id:
                out.setdefault(item.id, []).append(item.to_dict())
        return out

    return {
        "decisions": grouped(state.decisions),
        "assumptions": grouped(state.assumptions),
        "evidence": grouped(state.evidence),
        "tasks": grouped(state.tasks),
        "sources": grouped(state.sources),
        "claims": grouped(state.claims),
        "artifacts": grouped(state.artifacts),
        "verifications": grouped(state.verifications),
    }


def reconstruct_provenance(
    world: World | str, *, version: int | None = None
) -> dict[str, dict[str, dict[str, Any]]]:
    """Derive per-entity provenance from the committed snapshots.

    Returns one mapping per section (``decisions``, ``assumptions``,
    ``evidence``, ``tasks``, ``sources``, ``claims``,
    ``artifacts``, ``verifications``). Each entity id maps to a
    record with ``introduced_seq``, ``introduced_by`` (actor string),
    ``introduced_at`` (timestamp), ``introduced_note``,
    ``changed_seqs`` (the later committed versions where the
    entity's content differed from its last recorded content),
    ``removed_seqs`` and ``reintroduced_seqs`` (removal and
    reappearance are recorded, never silent: an identical re-add
    after removal is a reintroduction, not a no-op, and a snapshot
    whose handoff section is absent altogether removes every
    entity), ``duplicate_seqs`` (versions where more than one
    entity in the section carried the id), and
    ``present`` (whether the entity is in the latest snapshot
    considered). Entities
    without an id cannot be tracked across snapshots and are absent.
    A ``scalars`` mapping carries the same record shape for the
    non-entity sections (``objective``, ``open_questions``,
    ``next_actions``), which used to change invisibly. With
    ``version=``, the derivation stops at that committed version, so
    a pinned version reproduces its own provenance.
    """
    _require_version_arg(version)
    w = _coerce_world(world)
    if version is not None:
        committed = {
            int(row["seq"]) for row in w.history() if row["status"] == "COMMITTED"
        }
        if version not in committed:
            # Pinning to a version that never committed used to
            # return empty provenance (past) or latest provenance
            # (future), both reading as a real answer for a version
            # that does not exist. load_state raises KeyError here.
            raise KeyError(f"unknown version: {version}")
    sections = (
        "decisions",
        "assumptions",
        "evidence",
        "tasks",
        "sources",
        "claims",
        "artifacts",
        "verifications",
    )
    provenance: dict[str, Any] = {name: {} for name in sections}
    provenance["scalars"] = {}
    previous: dict[str, dict[str, list[dict[str, Any]]]] = {
        name: {} for name in sections
    }
    last_content: dict[str, dict[str, list[dict[str, Any]]]] = {
        name: {} for name in sections
    }
    previous_scalars: dict[str, Any] = {}
    last_scalars: dict[str, Any] = {}
    for seq, row, state in _snapshots(w, version=version):
        current = (
            _entities_by_section(state)
            if state is not None
            else {name: {} for name in sections}
        )
        for section, entities in current.items():
            for entity_id, copies in entities.items():
                record = provenance[section].get(entity_id)
                if record is None:
                    provenance[section][entity_id] = {
                        "introduced_seq": seq,
                        "introduced_by": row["actor"],
                        "introduced_at": row["timestamp"],
                        "introduced_note": row["note"],
                        "changed_seqs": [],
                        "removed_seqs": [],
                        "reintroduced_seqs": [],
                        "duplicate_seqs": [seq] if len(copies) > 1 else [],
                        "present": True,
                    }
                else:
                    if entity_id not in previous[section]:
                        record["reintroduced_seqs"].append(seq)
                    # Compare the whole multiset of copies, order
                    # aside: one copy becoming two identical ones
                    # is a change, and so is two becoming one.
                    if sorted(
                        json.dumps(c, sort_keys=True)
                        for c in last_content[section].get(entity_id, [])
                    ) != sorted(json.dumps(c, sort_keys=True) for c in copies):
                        record["changed_seqs"].append(seq)
                    if len(copies) > 1:
                        record["duplicate_seqs"].append(seq)
                    record["present"] = True
                last_content[section][entity_id] = copies
            for entity_id in previous[section]:
                if entity_id not in entities:
                    record = provenance[section][entity_id]
                    record["removed_seqs"].append(seq)
                    record["present"] = False
        previous = current
        scalars: dict[str, Any] = (
            {
                "objective": state.objective,
                "open_questions": list(state.open_questions),
                "next_actions": list(state.next_actions),
            }
            if state is not None
            else {}
        )
        for name, value in scalars.items():
            record = provenance["scalars"].get(name)
            if record is None:
                provenance["scalars"][name] = {
                    "introduced_seq": seq,
                    "introduced_by": row["actor"],
                    "introduced_at": row["timestamp"],
                    "introduced_note": row["note"],
                    "changed_seqs": [],
                    "removed_seqs": [],
                    "reintroduced_seqs": [],
                    "duplicate_seqs": [],
                    "present": True,
                }
            else:
                if name not in previous_scalars:
                    record["reintroduced_seqs"].append(seq)
                if last_scalars.get(name) != value:
                    record["changed_seqs"].append(seq)
                record["present"] = True
            last_scalars[name] = value
        for name in previous_scalars:
            if name not in scalars:
                record = provenance["scalars"][name]
                record["removed_seqs"].append(seq)
                record["present"] = False
        previous_scalars = scalars
    return provenance


def classify_evidence(evidence: Evidence) -> str:
    """Classify one evidence item as source fact or interpretation.

    A heuristic over the free-text ``kind`` string, normalized to
    lowercase with whitespace runs and hyphens as underscores. Kinds in
    ``SOURCE_FACT_KINDS`` return ``"source_fact"``; kinds in
    ``MODEL_INTERPRETATION_KINDS`` return ``"model_interpretation"``;
    anything else, including an empty kind, returns
    ``"unclassified"``. This classifies what is recorded; it does
    not enforce a kind enum, which is Rosario's open decision
    (proposal section 8.4).
    """
    if not isinstance(evidence, Evidence):
        raise TypeError(f"evidence must be an Evidence, got {type(evidence).__name__}")
    if not isinstance(evidence.kind, str):
        raise TypeError(
            f"evidence kind must be a string, got {type(evidence.kind).__name__}"
        )
    # Collapse separator runs in one pass: "model  output", a tab
    # separator, "model__output", "model - output", and unicode
    # dashes (en/em dash from pasted text) used to miss the table
    # that "model output" hits. Leading/trailing separators strip.
    kind = re.sub(
        r"[\s\-_‐-―]+", "_", evidence.kind.strip().lower()
    ).strip("_")
    if kind in SOURCE_FACT_KINDS:
        return "source_fact"
    if kind in MODEL_INTERPRETATION_KINDS:
        return "model_interpretation"
    return "unclassified"


def _challenged_evidence(state: AgentState) -> dict[str, tuple[str, str]]:
    """Evidence items contradicted on a claim they bear on.

    Maps each challenged evidence id to ``(challenger id, claim
    id)``: an item is challenged when a contradicts-stance item
    names it in ``challenges``, or when a claim citing it also
    cites an item whose stance is ``"contradicts"``. Deterministic and
    purely structural: it reads the recorded stances, it does not
    judge which side is right.
    """
    by_id = _by_unique_id(state.evidence, "evidence")
    challenged: dict[str, tuple[str, str]] = {}
    for claim in state.claims:
        # Dead claims are history: co-citation on a retracted,
        # superseded, or refuted claim does not challenge evidence
        # a live conclusion rests on.
        if claim.status not in ("asserted", "contested") or (
            claim.verification == "refuted"
        ):
            continue
        contradictors = [
            eid
            for eid in claim.evidence_ids
            if (item := by_id.get(eid)) is not None and item.stance == "contradicts"
        ]
        if not contradictors:
            continue
        for eid in claim.evidence_ids:
            item = by_id.get(eid)
            if item is not None and item.stance != "contradicts":
                challenged.setdefault(eid, (contradictors[0], claim.id))
    for item in state.evidence:
        # Explicit target recorded by challenge_evidence: reaches
        # decisions and assumptions citing the item directly, with
        # no claim linking the pair. Claim id slot names the route.
        if (
            item.challenges
            and item.challenges != item.id
            and item.stance == "contradicts"
            and item.challenges in by_id
        ):
            # An id-less challenger is rejected by validate_state,
            # but on an unvalidated state it must still count: a
            # recorded contradiction never reads as settled support.
            challenged.setdefault(
                item.challenges, (item.id or "(anonymous)", "direct challenge")
            )
    return challenged


def _failed_verification_subjects(
    state: AgentState,
) -> dict[tuple[str, str], list[str]]:
    """(subject_kind, subject_id) pairs with an outstanding failed check.

    Maps each subject to the verification ids that failed. A later
    passed result for the same subject and check clears the
    failure (list order is record order): re-verification that
    passes must settle the flag, or the trigger could never clear.
    A pass on a different check does not clear a failure. Every
    subject kind counts: a failed check on the claim, decision, or
    source a conclusion rests on unsettles it exactly as a failed
    check on its evidence does, and only counting evidence subjects
    let those conclusions read as supported.
    """
    outstanding: dict[tuple[str, str, str], list[str]] = {}
    for result in state.verifications:
        if not result.subject_id:
            continue
        key = (result.subject_kind, result.subject_id, result.check)
        if result.outcome == "failed":
            outstanding.setdefault(key, []).append(result.id or "(anonymous)")
        elif result.outcome == "passed":
            outstanding.pop(key, None)
    failed: dict[tuple[str, str], list[str]] = {}
    for (kind, subject_id, _check), verification_ids in outstanding.items():
        failed.setdefault((kind, subject_id), []).extend(verification_ids)
    return failed


def _failed_verification_evidence(
    state: AgentState,
) -> dict[str, list[str]]:
    """Evidence ids whose latest recorded check outcome is failed."""
    return {
        subject_id: verification_ids
        for (kind, subject_id), verification_ids in (
            _failed_verification_subjects(state).items()
        )
        if kind == "evidence"
    }


def _support_status(state: AgentState, decision: Decision) -> tuple[str, str]:
    """Support status of one decision in a state.

    Returns ``(status, detail)`` where status is one of
    ``"supported"``, ``"no_evidence"``, ``"evidence_missing"``,
    ``"claim_missing"``, ``"evidence_challenged"``,
    ``"weakened_by_invalidated_assumption"``. The evidence a
    decision rests on is its direct ``evidence_ids`` plus the
    evidence cited by the claims in its ``claim_ids``. A decision
    is challenged when any of that evidence is contradicted on a
    shared claim (Prompt 9 Priority 2): the conclusion may still
    be right, but it no longer reads as settled. A decision is
    weakened when evidence it cites validated an assumption that
    is now invalidated: the evidence has not changed, but the
    conclusion built on it has lost its backing. Non-live
    decisions (superseded, reversed) are not judged here; callers
    skip them.
    """
    claims_by_id = _by_unique_id(state.claims, "claim")
    # Deduped, like missing evidence below: citing one missing
    # claim twice read as two missing claims in the detail.
    missing_claims = [
        cid for cid in dict.fromkeys(decision.claim_ids) if cid not in claims_by_id
    ]
    if missing_claims:
        return (
            "claim_missing",
            "cited claim no longer in state: " + ", ".join(missing_claims),
        )
    # Only live claims carry support: a retracted, superseded, or
    # refuted claim is history, and resting a decision on it alone
    # used to read as supported.
    live_claims = [
        claims_by_id[cid]
        for cid in decision.claim_ids
        if cid in claims_by_id
        and claims_by_id[cid].status in ("asserted", "contested")
        and claims_by_id[cid].verification != "refuted"
    ]
    cited: list[str] = list(decision.evidence_ids)
    for claim in live_claims:
        cited.extend(claim.evidence_ids)
    if not cited:
        if decision.claim_ids and not live_claims and not decision.evidence_ids:
            return (
                "no_evidence",
                "decision rests only on retracted, superseded, or refuted claims",
            )
        return "no_evidence", "accepted decision cites no evidence"
    evidence_by_id = _by_unique_id(state.evidence, "evidence")
    missing: list[str] = []
    for eid in cited:
        if eid not in evidence_by_id and eid not in missing:
            missing.append(eid)
    if missing:
        return (
            "evidence_missing",
            "cited evidence no longer in state: " + ", ".join(missing),
        )
    # Evidence citing a Source that is not in state is a
    # provenance gap symmetric with missing evidence: it read as
    # fully supported everywhere before.
    source_ids = set(_by_unique_id(state.sources, "source"))
    dangling = sorted(
        {
            evidence_by_id[eid].source_id
            for eid in cited
            if evidence_by_id[eid].source_id is not None
            and evidence_by_id[eid].source_id not in source_ids
        }
    )
    if dangling:
        return (
            "source_missing",
            "cited evidence references source no longer in state: "
            + ", ".join(dangling),
        )
    # A dead claim in the basis is not erased by other support:
    # the decision still records resting on a refuted, retracted,
    # or superseded claim, the same flag a contested claim earns.
    # (Dead-only basis already returned no_evidence above.)
    dead_claims = [
        f"{cid} ({'refuted' if claims_by_id[cid].verification == 'refuted' else claims_by_id[cid].status})"
        for cid in dict.fromkeys(decision.claim_ids)
        if cid in claims_by_id
        and (
            claims_by_id[cid].status not in ("asserted", "contested")
            or claims_by_id[cid].verification == "refuted"
        )
    ]
    if dead_claims:
        return (
            "evidence_challenged",
            "decision rests on refuted, retracted, or superseded "
            "claim(s): " + ", ".join(dead_claims),
        )
    # A failed verification on cited evidence is not settled
    # support: the record's own check failed, so the decision
    # reads challenged however fresh or uncontradicted it is.
    # The same holds for a failed check on the decision itself,
    # on a live claim it rests on, or on the source its cited
    # evidence was drawn from.
    # Only supporting cited evidence can unsettle support: a
    # challenged, check-failed, or invalidated context item cited
    # alongside support is not support, matching freshness.
    supporting_cited = [
        eid for eid in dict.fromkeys(cited) if evidence_by_id[eid].stance == "supports"
    ]
    failed_subjects = _failed_verification_subjects(state)
    failed = [
        f"{eid} (failed verification {', '.join(ids)})"
        for eid in supporting_cited
        if (ids := failed_subjects.get(("evidence", eid))) is not None
    ]
    if failed:
        return (
            "evidence_challenged",
            "cited evidence failed verification: " + "; ".join(failed),
        )
    failed_basis = [
        f"{kind} {subject_id} (failed verification {', '.join(ids)})"
        for kind, subject_id in [
            ("decision", decision.id),
            *(("claim", claim.id) for claim in live_claims),
            *(
                ("source", evidence_by_id[eid].source_id)
                for eid in supporting_cited
                if evidence_by_id[eid].source_id
            ),
        ]
        if subject_id and (ids := failed_subjects.get((kind, subject_id))) is not None
    ]
    # Deduplicate repeated subjects (one source behind two items).
    failed_basis = list(dict.fromkeys(failed_basis))
    if failed_basis:
        return (
            "evidence_challenged",
            "decision basis failed verification: " + "; ".join(failed_basis),
        )
    challenged_map = _challenged_evidence(state)
    challenged = [
        f"{eid} (contradicted by {challenger} on claim {claim_id})"
        for eid in supporting_cited
        if (hit := challenged_map.get(eid)) is not None
        for challenger, claim_id in [hit]
    ]
    if challenged:
        return (
            "evidence_challenged",
            "cited evidence is contradicted: " + "; ".join(challenged),
        )
    # A contradicting item cited alongside support disputes the
    # conclusion even when no claim links the pair and no challenges
    # target is recorded: citing both sides is not settled support.
    contradictors = [
        eid
        for eid in dict.fromkeys(cited)
        if evidence_by_id[eid].stance == "contradicts"
    ]
    if contradictors and supporting_cited:
        return (
            "evidence_challenged",
            "cited evidence includes contradicting item(s): "
            + ", ".join(contradictors),
        )
    # A contested or disputed claim is not settled basis, even when
    # its supporting evidence is itself unchallenged.
    unsettled = [
        claim.id
        for claim in live_claims
        if claim.status == "contested" or claim.verification == "disputed"
    ]
    if unsettled:
        return (
            "evidence_challenged",
            "decision rests on contested or disputed claim(s): " + ", ".join(unsettled),
        )
    invalidated = {
        a.validated_by
        for a in state.assumptions
        if a.status == "invalidated" and a.validated_by
    }
    weakened = [eid for eid in supporting_cited if eid in invalidated]
    if weakened:
        return (
            "weakened_by_invalidated_assumption",
            "cited evidence validated an assumption now invalidated: "
            + ", ".join(weakened),
        )
    supporting = [eid for eid in cited if evidence_by_id[eid].stance == "supports"]
    if not supporting:
        return (
            "no_evidence",
            "cited evidence does not support the decision (contradicts or context only)",
        )
    return "supported", "backed by evidence present in the current state"


def explain_decision(
    world: World | str, decision_id: str, *, version: int | None = None
) -> dict[str, Any]:
    """Why is this decision in the project, and is it still supported?

    Returns the decision's current fields at ``version`` (default:
    latest committed), the provenance record that introduced it, how
    many revisions it has had, the decisions it supersedes and the
    one that supersedes it, the claims it rests on (``claims``, with
    status and verification; a cited claim absent from the state is
    marked ``missing`` rather than misread as retracted), its backing
    evidence (direct citations plus evidence reached through live
    claims only), and its support status.
    ``human_approved`` is always None: WORLD records no approval
    marker, and the note says so. Raises KeyError for an unknown
    decision id.
    """
    _require_str_arg(decision_id, "decision_id")
    _require_version_arg(version)
    if not decision_id:
        raise KeyError("no decision with an empty id can be explained")
    w = _coerce_world(world)
    state = load_state(w, version=version)
    matches = [d for d in state.decisions if d.id == decision_id]
    if len(matches) > 1:
        raise ValueError(
            f"duplicate decision id {decision_id!r}: explanation would "
            "silently pick the first of several decisions"
        )
    decision = matches[0] if matches else None
    if decision is None:
        raise KeyError(f"no decision with id {decision_id!r} in world {w.name!r}")
    provenance = reconstruct_provenance(w, version=version)
    introduced = provenance["decisions"].get(decision_id)
    if introduced is None:
        raise KeyError(f"no provenance for decision id {decision_id!r}")
    by_id = _by_unique_id(state.evidence, "evidence")
    claims_by_id = _by_unique_id(state.claims, "claim")
    evidence: list[dict[str, Any]] = []
    seen_evidence: set[str] = set()
    claims_out: list[dict[str, Any]] = []
    # One row per cited claim: a duplicated citation repeated the
    # same claim (or the same missing marker) as separate rows.
    for cid in dict.fromkeys(decision.claim_ids):
        claim = claims_by_id.get(cid)
        if claim is None:
            claims_out.append({"id": cid, "missing": True})
        else:
            claims_out.append(
                {
                    "id": claim.id,
                    "text": claim.text,
                    "status": claim.status,
                    "verification": claim.verification,
                    "confidence": claim.confidence,
                    "evidence_ids": list(claim.evidence_ids),
                    "missing": False,
                }
            )
    cited_via: list[tuple[str, str | None]] = [
        (eid, None) for eid in decision.evidence_ids
    ]
    for cid in decision.claim_ids:
        claim = claims_by_id.get(cid)
        # Only live claims carry backing evidence; evidence reached
        # solely through a retracted, superseded, or refuted claim
        # is history, not support, and listing it as backing hid
        # exactly that.
        if (
            claim is not None
            and claim.status in ("asserted", "contested")
            and claim.verification != "refuted"
        ):
            cited_via.extend((eid, cid) for eid in claim.evidence_ids)
    for eid, via_claim_id in cited_via:
        e = by_id.get(eid)
        if e is None or eid in seen_evidence:
            continue
        seen_evidence.add(eid)
        evidence.append(
            {
                "id": e.id,
                "claim": e.claim,
                "source": e.source,
                "kind": e.kind,
                "classification": classify_evidence(e),
                "stance": e.stance,
                "via_claim_id": via_claim_id,
            }
        )
    predecessors: list[str] = []
    cur = decision.supersedes
    seen: set[str] = {decision_id}
    while cur is not None:
        if cur == decision_id and not predecessors:
            raise ValueError(f"decision {decision_id!r} supersedes itself")
        if cur in seen:
            # A cycle (including back to the explained decision)
            # used to return a chain containing the decision
            # itself as its own predecessor.
            raise ValueError(f"supersession cycle through decision id {cur!r}")
        seen.add(cur)
        predecessors.append(cur)
        matches = [d for d in state.decisions if d.id == cur]
        if len(matches) > 1:
            raise ValueError(
                f"duplicate decision id {cur!r}: supersession chain "
                "would silently pick the first"
            )
        cur = matches[0].supersedes if matches else None
    successor = None
    for node_id in [decision_id, *predecessors]:
        successors = [d.id for d in state.decisions if d.supersedes == node_id]
        if len(successors) > 1:
            # Picking the first successor hid the branch; the
            # current revision is ambiguous, as validate_state
            # already holds for saved state.
            raise ValueError(
                f"decision {node_id!r} has {len(successors)} successors "
                f"{successors}: supersession is a chain, not a branch"
            )
        if node_id == decision_id and successors:
            successor = successors[0]
    status, detail = _support_status(state, decision)
    return {
        "id": decision.id,
        "text": decision.text,
        "rationale": decision.rationale,
        "status": decision.status,
        "supersedes": decision.supersedes,
        "evidence_ids": list(decision.evidence_ids),
        "claim_ids": list(decision.claim_ids),
        "claims": claims_out,
        "evidence": evidence,
        "introduced": dict(introduced),
        "revision_count": 1 + len(introduced["changed_seqs"]),
        "supersession_chain": predecessors,
        "superseded_by": successor,
        "support_status": status,
        "support_detail": detail,
        "human_approved": None,
        "human_approval_note": _HUMAN_APPROVAL_NOTE,
    }


def evidence_for_assumption(
    world: World | str, assumption_id: str, *, version: int | None = None
) -> dict[str, Any]:
    """What evidence supports this assumption, and when was it recorded?

    Returns the assumption, its validating evidence (or None when
    the assumption names none), and the provenance record of the
    version where the assumption first carried that validation link.
    Raises KeyError for an unknown assumption id.
    """
    _require_str_arg(assumption_id, "assumption_id")
    _require_version_arg(version)
    if not assumption_id:
        raise KeyError("no assumption with an empty id can be explained")
    w = _coerce_world(world)
    state = load_state(w, version=version)
    matches = [a for a in state.assumptions if a.id == assumption_id]
    if len(matches) > 1:
        raise ValueError(
            f"duplicate assumption id {assumption_id!r}: explanation would "
            "silently pick the first of several assumptions"
        )
    assumption = matches[0] if matches else None
    if assumption is None:
        raise KeyError(f"no assumption with id {assumption_id!r} in world {w.name!r}")
    evidence: dict[str, Any] | None = None
    validated_at: dict[str, Any] | None = None
    if assumption.validated_by:
        by_id = _by_unique_id(state.evidence, "evidence")
        found = by_id.get(assumption.validated_by)
        if found is not None:
            evidence = {
                "id": found.id,
                "claim": found.claim,
                "source": found.source,
                "kind": found.kind,
                "classification": classify_evidence(found),
                # Without stance, a contradicting item named in
                # validated_by read exactly like supporting
                # validation in this answer.
                "stance": found.stance,
                "source_id": found.source_id,
            }
        # Date the current link, not the first time it ever held:
        # if validation moved to another item and back, the link
        # in force began at the latest contiguous run of snapshots
        # carrying it.
        run_start: tuple[int, dict[str, Any]] | None = None
        for seq, row, snap in _snapshots(w, version=version):
            match = (
                next((a for a in snap.assumptions if a.id == assumption_id), None)
                if snap is not None
                else None
            )
            if match is not None and match.validated_by == assumption.validated_by:
                if run_start is None:
                    run_start = (seq, row)
            else:
                run_start = None
        if run_start is not None:
            seq, row = run_start
            validated_at = {
                "introduced_seq": seq,
                "introduced_by": row["actor"],
                "introduced_at": row["timestamp"],
                "introduced_note": row["note"],
                "changed_seqs": [],
            }
    return {
        "assumption": assumption.to_dict(),
        "evidence": evidence,
        "validated_at": validated_at,
    }


def decisions_for_evidence(
    world: World | str, evidence_id: str, *, version: int | None = None
) -> list[dict[str, Any]]:
    """Which decisions rest on this evidence item, at ``version``.

    Direct citations plus claim-mediated ones through live claims:
    a decision resting on a live claim that cites the item depends
    on it just as surely, and the direct-only index used to report
    that nothing did. A dead (retracted, superseded, or refuted)
    claim is history and carries no route.
    Decisions are returned in listed order, each once. Raises
    KeyError for an unknown or empty evidence id: reporting no
    decisions for evidence that does not exist reads exactly like
    evidence nothing rests on.
    """
    _require_str_arg(evidence_id, "evidence_id")
    _require_version_arg(version)
    if not evidence_id:
        raise KeyError("no decision rests on an empty evidence id")
    w = _coerce_world(world)
    state = load_state(w, version=version)
    _by_unique_id(state.evidence, "evidence")
    _by_unique_id(state.claims, "claim")
    # Duplicate decision ids returned both copies as separate rows
    # for one id; explain_decision already rejects this shape.
    _by_unique_id(state.decisions, "decision")
    if not any(e.id == evidence_id for e in state.evidence):
        raise KeyError(f"no evidence with id {evidence_id!r} in world {w.name!r}")
    claim_ids = {
        c.id
        for c in state.claims
        if evidence_id in c.evidence_ids
        and c.status in ("asserted", "contested")
        and c.verification != "refuted"
    }
    return [
        d.to_dict()
        for d in state.decisions
        if evidence_id in d.evidence_ids or claim_ids & set(d.claim_ids)
    ]


def decisions_for_source(
    world: World | str, source: str, *, version: int | None = None
) -> list[dict[str, Any]]:
    """Which decisions depend on evidence from this source string.

    A decision depends on a source when any evidence item it cites
    has exactly that ``source`` string. Matching is exact, not
    substring: two sources that merely mention each other are
    different sources. Raises KeyError when no evidence item
    carries that source string, for parity with
    :func:`decisions_for_evidence`: reporting no decisions for a
    source that does not exist reads exactly like a source
    nothing rests on.
    """
    _require_str_arg(source, "source")
    _require_version_arg(version)
    if not source:
        # An empty source is no source: matching it would report
        # every decision citing sourceless evidence as depending
        # on one shared origin that was never recorded.
        raise KeyError("no decision rests on an empty source")
    w = _coerce_world(world)
    state = load_state(w, version=version)
    _by_unique_id(state.evidence, "evidence")
    _by_unique_id(state.claims, "claim")
    _by_unique_id(state.decisions, "decision")
    _by_unique_id(state.sources, "source")
    # Evidence also links first-class via source_id -> Source.id;
    # matching only the free-text source made modern evidence
    # invisible by both id and reference (impact_of_source
    # already resolves the link).
    source_ids = {
        src.id
        for src in state.sources
        if src.id and (src.id == source or src.reference == source)
    }

    def _from_source(e: Any) -> bool:
        return e.source == source or (
            bool(e.source_id) and e.source_id in source_ids
        )

    if not any(_from_source(e) for e in state.evidence):
        raise KeyError(f"no evidence from source {source!r} in world {w.name!r}")
    linked = {e.id for e in state.evidence if e.id and _from_source(e)}
    claim_ids = {
        c.id
        for c in state.claims
        if linked & set(c.evidence_ids)
        and c.status in ("asserted", "contested")
        and c.verification != "refuted"
    }
    return [
        d.to_dict()
        for d in state.decisions
        if any(eid in linked for eid in d.evidence_ids) or claim_ids & set(d.claim_ids)
    ]


def state_diff(
    world: World | str, from_version: int, to_version: int
) -> dict[str, Any]:
    """What changed in the handoff state between two committed versions.

    Returns, per section (``decisions``, ``assumptions``,
    ``evidence``, ``tasks``, ``sources``, ``claims``,
    ``artifacts``, ``verifications``), the entities added, removed,
    and changed between the two versions, keyed by id, a
    ``scalars`` mapping for ``objective``, ``open_questions``, and
    ``next_actions`` (before, after, changed), plus the
    committed versions in between with their actor, timestamp, and
    note. A changed entry carries the before and after dicts.
    Id-less entities are compared by content. A version whose
    document carries no handoff section diffs as the empty
    state, so removing (or first adding) the whole handoff
    reports every entity removed (or added) and the scalars
    cleared (or set), matching reconstruct_provenance; a
    present but malformed handoff still raises. Raises
    ValueError when ``from_version`` is after ``to_version``,
    and KeyError for an unknown or non-committed version.
    """
    _require_version_arg(from_version, "from_version")
    _require_version_arg(to_version, "to_version")
    if from_version is None or to_version is None:
        raise TypeError("state_diff versions must be ints, got None")
    if from_version > to_version:
        raise ValueError(
            f"from_version {from_version} is after to_version {to_version}"
        )
    w = _coerce_world(world)

    def state_at(version: int) -> AgentState:
        # w.state raises KeyError for an unknown version, which
        # must not be read as an absent handoff.
        doc = w.state(version=version)
        if "handoff" not in doc:
            return AgentState(objective="")
        return AgentState.from_dict(doc["handoff"])

    before = state_at(from_version)
    after = state_at(to_version)
    versions = [
        {
            "seq": int(row["seq"]),
            "actor": row["actor"],
            "timestamp": row["timestamp"],
            "note": row["note"],
        }
        for row in w.history()
        if row["status"] == "COMMITTED" and from_version < int(row["seq"]) <= to_version
    ]
    diff: dict[str, Any] = {
        "from_version": from_version,
        "to_version": to_version,
        "versions": versions,
    }
    sections = (
        ("decisions", before.decisions, after.decisions),
        ("assumptions", before.assumptions, after.assumptions),
        ("evidence", before.evidence, after.evidence),
        ("tasks", before.tasks, after.tasks),
        ("sources", before.sources, after.sources),
        ("claims", before.claims, after.claims),
        ("artifacts", before.artifacts, after.artifacts),
        ("verifications", before.verifications, after.verifications),
    )
    for name, before_items, after_items in sections:
        from collections import Counter

        def grouped(items: list[Any]) -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for item in items:
                if item.id:
                    out.setdefault(item.id, []).append(item.to_dict())
            return out

        before_groups = grouped(before_items)
        after_groups = grouped(after_items)
        added: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        changed: list[dict[str, Any]] = []
        for entity_id, after_group in after_groups.items():
            before_group = before_groups.get(entity_id)
            if before_group is None:
                added.extend(after_group)
            elif len(before_group) == 1 and len(after_group) == 1:
                if before_group[0] != after_group[0]:
                    changed.append(
                        {
                            "id": entity_id,
                            "before": before_group[0],
                            "after": after_group[0],
                        }
                    )
            else:
                # Duplicate ids in a section: a plain id dict kept
                # only the last copy, so removing one of two
                # same-id entities diffed as no change at all.
                # Compare the group as a multiset, like anonymous
                # entities below.
                before_counter = Counter(
                    json.dumps(d, sort_keys=True) for d in before_group
                )
                after_counter = Counter(
                    json.dumps(d, sort_keys=True) for d in after_group
                )
                for content in sorted((after_counter - before_counter).elements()):
                    added.append(json.loads(content))
                for content in sorted((before_counter - after_counter).elements()):
                    removed.append(json.loads(content))
        for entity_id, before_group in before_groups.items():
            if entity_id not in after_groups:
                removed.extend(before_group)
        # Anonymous entities compare as a multiset: one anonymous
        # item becoming two identical ones is an addition, which a
        # membership test cannot see.

        before_anon = Counter(
            json.dumps(i.to_dict(), sort_keys=True) for i in before_items if not i.id
        )
        after_anon = Counter(
            json.dumps(i.to_dict(), sort_keys=True) for i in after_items if not i.id
        )
        for content in sorted((after_anon - before_anon).elements()):
            added.append(json.loads(content))
        for content in sorted((before_anon - after_anon).elements()):
            removed.append(json.loads(content))
        diff[name] = {"added": added, "removed": removed, "changed": changed}
    diff["scalars"] = {
        name: {
            "before": before_value,
            "after": after_value,
            "changed": before_value != after_value,
        }
        for name, before_value, after_value in (
            ("objective", before.objective, after.objective),
            (
                "open_questions",
                list(before.open_questions),
                list(after.open_questions),
            ),
            ("next_actions", list(before.next_actions), list(after.next_actions)),
        )
    }
    return diff


def unsupported_conclusions(
    world: World | str, *, version: int | None = None
) -> list[dict[str, Any]]:
    """Which live conclusions are no longer supported, at ``version``.

    One row per accepted or proposed decision whose support fails:
    ``no_evidence`` (it cites nothing, or only dead claims),
    ``evidence_missing`` (a cited evidence id is not in the current
    state), ``claim_missing`` (a cited claim id is not in the
    current state), ``evidence_challenged`` (cited evidence is
    contradicted, a contradicting item is cited alongside support,
    or the decision rests on a contested or disputed claim), or
    ``weakened_by_invalidated_assumption`` (cited evidence validated
    an assumption that is now invalidated). Superseded and reversed
    decisions are not live conclusions and are skipped. An empty
    list means every live decision is backed by evidence present in
    the state and nowhere contradicted.
    """
    _require_version_arg(version)
    w = _coerce_world(world)
    state = load_state(w, version=version)
    _by_unique_id(state.decisions, "decision")
    out: list[dict[str, Any]] = []
    for d in state.decisions:
        if d.status not in _LIVE_DECISION_STATUSES:
            continue
        status, detail = _support_status(state, d)
        if status != "supported":
            out.append(
                {
                    "decision_id": d.id,
                    "text": d.text,
                    "kind": status,
                    "detail": detail,
                }
            )
    return out
