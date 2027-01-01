"""Evidence freshness and re-verification triggers.

Evidence ages. A finding observed a month ago, past its declared
``valid_until``, or with no timestamp at all must not look identical
to a fresh one when a successor decides whether a claim still holds.
Freshness is derived from the evidence timestamps at read time, never
stored, so it cannot go stale itself.

Classification per evidence item:

- ``stale``: ``valid_until`` has passed, or the age exceeds the
  caller's ``max_age_seconds`` policy when one is given.
- ``unknown``: no ``observed_at`` and no ``valid_until``; age cannot
  be determined. Unknown is never reported as fresh.
- ``fresh``: otherwise.

A claim needs re-verification when it has no supporting evidence
(only contradicting or context items, or none at all), when every
supporting item is stale, or when its support's age is unknown.
Stance matters: a fresh contradiction does not refresh stale
support. Decisions trigger on their combined support (direct
citations plus live claim citations), so fresh claim-mediated
support covers a stale direct citation, and a decision resting
only on a dead claim (retracted, superseded, or refuted) triggers
instead of reading as covered by history. Challenged supporting
evidence triggers claims and decisions too, however fresh it is:
freshness never made a contradiction settle. Assumptions validated
by stale or challenged evidence trigger too. Retracted, superseded,
and refuted claims are history and do not trigger on their own. The trigger names the decisions resting on the claim, so
the blast radius is visible before anyone acts on the stale basis.
This is a structural check on timestamps the author declared; it
does not verify the evidence was true when observed.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from .handoff import AgentState, _parse_timestamp


def evidence_freshness(
    state: AgentState,
    *,
    now: datetime | None = None,
    max_age_seconds: float | None = None,
) -> list[dict[str, Any]]:
    """Classify each evidence item fresh, stale, or unknown."""
    if not isinstance(state, AgentState):
        raise TypeError(f"state must be an AgentState, got {type(state).__name__}")
    if now is not None and not isinstance(now, datetime):
        raise TypeError(f"now must be a datetime or None, got {type(now).__name__}")
    if max_age_seconds is not None:
        if isinstance(max_age_seconds, bool) or not isinstance(
            max_age_seconds, (int, float)
        ):
            raise TypeError("max_age_seconds must be a number or None")
        # Stored value only: a float subclass with lying __lt__
        # accepted a negative policy and reported month-old
        # evidence fresh under it.
        plain_age: int | float = (
            float.__float__(max_age_seconds)
            if isinstance(max_age_seconds, float)
            else int.__int__(max_age_seconds)
        )
        if (
            isinstance(plain_age, float) and not math.isfinite(plain_age)
        ) or plain_age < 0:
            raise ValueError("max_age_seconds must be finite and nonnegative")
        max_age_seconds = plain_age
    seen_ids: set[str] = set()
    for item in state.evidence:
        if item.id:
            if item.id != item.id.strip():
                raise ValueError(
                    f"evidence id {item.id!r} has surrounding "
                    "whitespace"
                )
            if item.id in seen_ids:
                raise ValueError(
                    f"duplicate evidence id {item.id!r}: freshness by id "
                    "would flip on list order"
                )
            seen_ids.add(item.id)
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None or moment.utcoffset() is None:
        # A tzinfo whose utcoffset() is None is still naive per
        # the datetime docs; it used to pass this check and crash
        # with a raw TypeError on subtraction.
        raise ValueError("now must carry a UTC offset")
    report: list[dict[str, Any]] = []
    for item in state.evidence:
        observed = _parse_timestamp(item.observed_at, "observed_at")
        valid_until = _parse_timestamp(item.valid_until, "valid_until")
        age = (moment - observed).total_seconds() if observed else None
        if (
            valid_until is not None
            and moment > valid_until
            or (
                max_age_seconds is not None
                and age is not None
                and age > max_age_seconds
            )
        ):
            status = "stale"
        elif observed is None and valid_until is None:
            status = "unknown"
        elif age is not None and age < 0:
            # Future-dated evidence: clock skew or a forged timestamp.
            # Its age cannot be trusted, so it is not fresh.
            status = "unknown"
        else:
            status = "fresh"
        report.append(
            {
                "evidence_id": item.id,
                "status": status,
                "age_seconds": age,
                "observed_at": item.observed_at,
                "valid_until": item.valid_until,
            }
        )
    return report


def reverification_triggers(
    state: AgentState,
    *,
    now: datetime | None = None,
    max_age_seconds: float | None = None,
) -> list[dict[str, Any]]:
    """Live claims, decisions, and assumptions on stale or absent support.

    Each trigger carries ``subject_kind`` and ``subject_id``, the
    reason, and the evidence ids involved. Claim triggers also keep
    ``claim_id`` and ``decision_ids`` (the decisions resting on the
    claim). Only evidence with stance ``"supports"`` counts as
    support.
    """
    freshness = {
        r["evidence_id"]: r["status"]
        for r in evidence_freshness(state, now=now, max_age_seconds=max_age_seconds)
        # Anonymous evidence has no id to cite: keeping its empty
        # id here made a cited empty id read as present instead of
        # missing.
        if r["evidence_id"]
    }
    # Duplicate subject ids emitted duplicate triggers naming the
    # same id twice (and decision_ids lists repeated the id), the
    # same order-dependence duplicate evidence ids already reject.
    for label, items in (
        ("claim", state.claims),
        ("decision", state.decisions),
        ("assumption", state.assumptions),
        ("source", state.sources),
    ):
        seen_subject_ids: set[str] = set()
        for item in items:
            if item.id:
                if item.id in seen_subject_ids:
                    raise ValueError(
                        f"duplicate {label} id {item.id!r}: triggers by id "
                        "would repeat and flip on list order"
                    )
                seen_subject_ids.add(item.id)
    stance = {e.id: e.stance for e in state.evidence if e.id}
    source_of = {e.id: e.source_id for e in state.evidence if e.id}
    source_ids = {src.id for src in state.sources if src.id}
    from .provenance import _challenged_evidence, _failed_verification_subjects

    challenged_map = _challenged_evidence(state)
    failed_subjects = _failed_verification_subjects(state)
    failed_map = {
        subject_id: ids
        for (kind, subject_id), ids in failed_subjects.items()
        if kind == "evidence"
    }
    triggers: list[dict[str, Any]] = []

    def assess(cited: list[str]) -> tuple[str, list[str], list[str]] | None:
        """(reason, supporting, missing) or None when support is fresh."""
        # Deduplicated in citation order: a doubled citation is one
        # piece of support, and trigger rows must not repeat ids.
        unique_cited = list(dict.fromkeys(cited))
        missing = [eid for eid in unique_cited if eid not in freshness]
        supporting = [
            eid
            for eid in unique_cited
            if eid in freshness and stance.get(eid) == "supports"
        ]
        if missing:
            # A citation to evidence that does not exist is the
            # strongest re-verification signal there is.
            return "supporting evidence missing", supporting, missing
        if not supporting:
            return "no supporting evidence", supporting, missing
        statuses = {freshness[eid] for eid in supporting}
        if statuses == {"stale"}:
            return "all supporting evidence stale", supporting, missing
        if "fresh" not in statuses and "unknown" in statuses:
            return "supporting evidence age unknown", supporting, missing
        if any(
            eid in failed_map
            or (source_of.get(eid) and ("source", source_of[eid]) in failed_subjects)
            for eid in supporting
        ):
            # The record's own check failed on this support, or on
            # the source it was drawn from: it needs re-verification
            # however fresh it is.
            return "supporting evidence failed verification", supporting, missing
        if any(
            source_of.get(eid) is not None and source_of[eid] not in source_ids
            for eid in supporting
        ):
            # Support drawn from a source no longer in state:
            # provenance flags source_missing on the same state,
            # and missing evidence/claim already trigger here.
            # A dangling source link must not read as fresh.
            return "supporting evidence source missing", supporting, missing
        if any(eid in challenged_map for eid in supporting):
            # Fresh but contradicted support is not settled support.
            # Age reasons keep priority when both hold, preserving
            # the established reason for stale challenged support.
            return "supporting evidence challenged", supporting, missing
        if any(
            eid in freshness and stance.get(eid) == "contradicts"
            for eid in unique_cited
        ):
            # A contradicting item cited alongside support disputes
            # the conclusion even when no claim links the pair, the
            # same flag provenance raises. Direct citations used to
            # slip past because only claim co-citation and explicit
            # challenges targets fed the challenged map.
            return "supporting evidence challenged", supporting, missing
        return None

    triggered_claim_ids: set[str] = set()
    for claim in state.claims:
        if claim.status in ("superseded", "retracted") or (
            claim.verification == "refuted"
        ):
            continue
        verdict = assess(list(claim.evidence_ids))
        if verdict is None and ("claim", claim.id) in failed_subjects:
            # A failed check on the claim itself unsettles it
            # however fresh its support is.
            verdict = (
                "claim failed verification",
                [
                    eid
                    for eid in dict.fromkeys(claim.evidence_ids)
                    if eid in freshness and stance.get(eid) == "supports"
                ],
                [],
            )
        if verdict is None and (
            claim.status == "contested" or claim.verification == "disputed"
        ):
            # A contested or disputed claim is not settled basis
            # however fresh its support is, the same flag
            # provenance raises on decisions resting on it. The
            # claim trigger names those decisions.
            verdict = (
                "claim contested or disputed",
                [
                    eid
                    for eid in dict.fromkeys(claim.evidence_ids)
                    if eid in freshness and stance.get(eid) == "supports"
                ],
                [],
            )
        if verdict is None:
            continue
        reason, supporting, missing = verdict
        trigger: dict[str, Any] = {
            "subject_kind": "claim",
            "subject_id": claim.id,
            "claim_id": claim.id,
            "reason": reason,
            "evidence_ids": supporting,
            "decision_ids": [
                d.id
                for d in state.decisions
                if claim.id in d.claim_ids and d.status in ("proposed", "accepted")
            ],
        }
        if missing:
            trigger["missing_evidence_ids"] = missing
        triggers.append(trigger)
        triggered_claim_ids.add(claim.id)
    claims_by_id = {c.id: c for c in state.claims if c.id}
    for decision in state.decisions:
        if decision.status not in ("proposed", "accepted"):
            continue
        live_claims = [
            claims_by_id[cid]
            for cid in decision.claim_ids
            if cid in claims_by_id
            and claims_by_id[cid].status in ("asserted", "contested")
            and claims_by_id[cid].verification != "refuted"
        ]
        claim_cited = [eid for claim in live_claims for eid in claim.evidence_ids]
        cited = list(decision.evidence_ids) + claim_cited
        decision_failed = ("decision", decision.id) in failed_subjects
        if not cited and not decision.claim_ids and not decision_failed:
            continue  # no recorded basis at all; support checks own that
        missing_claim_ids = list(
            dict.fromkeys(cid for cid in decision.claim_ids if cid not in claims_by_id)
        )
        dead_claim_ids = list(
            dict.fromkeys(
                cid
                for cid in decision.claim_ids
                if cid in claims_by_id
                and (
                    claims_by_id[cid].status not in ("asserted", "contested")
                    or claims_by_id[cid].verification == "refuted"
                )
            )
        )
        verdict = assess(cited)
        if verdict is None and dead_claim_ids and cited:
            # Other fresh support does not erase a refuted,
            # retracted, or superseded claim from the recorded
            # basis. Dead-only basis reaches assess with no cited
            # evidence and already triggers there.
            supporting = [
                eid
                for eid in dict.fromkeys(cited)
                if eid in freshness and stance.get(eid) == "supports"
            ]
            verdict = (
                "cited claim refuted, retracted, or superseded",
                supporting,
                [],
            )
        if verdict is None and missing_claim_ids:
            # Fresh direct evidence does not cover a cited claim
            # that no longer exists; the basis is partly missing.
            supporting = [
                eid
                for eid in dict.fromkeys(cited)
                if eid in freshness and stance.get(eid) == "supports"
            ]
            verdict = ("cited claim missing", supporting, [])
        if verdict is None and (
            decision_failed
            or any(("claim", claim.id) in failed_subjects for claim in live_claims)
        ):
            # A failed check on the decision or a live claim it
            # rests on unsettles it however fresh the support is.
            supporting = [
                eid
                for eid in dict.fromkeys(cited)
                if eid in freshness and stance.get(eid) == "supports"
            ]
            verdict = ("decision basis failed verification", supporting, [])
        if verdict is None:
            continue
        direct_adds_support = any(
            eid in freshness and stance.get(eid) == "supports"
            for eid in decision.evidence_ids
        )
        direct_missing = any(eid not in freshness for eid in decision.evidence_ids)
        if (
            not decision_failed
            and not missing_claim_ids
            and not dead_claim_ids
            and not direct_adds_support
            and not direct_missing
            and live_claims
            and all(claim.id in triggered_claim_ids for claim in live_claims)
        ):
            # The claim triggers already name this decision; a second
            # decision trigger would only duplicate them. Direct
            # citations that add no support (context or contradicting
            # items) do not change that; a supporting or missing
            # direct citation is new information and does emit. A
            # decision whose claims are all dead reaches here with
            # no claim trigger and does emit.
            continue
        reason, supporting, missing = verdict
        trigger = {
            "subject_kind": "decision",
            "subject_id": decision.id,
            "reason": reason,
            "evidence_ids": supporting,
            "decision_ids": [decision.id],
        }
        if missing:
            trigger["missing_evidence_ids"] = missing
        if missing_claim_ids:
            trigger["missing_claim_ids"] = missing_claim_ids
        if dead_claim_ids:
            trigger["dead_claim_ids"] = dead_claim_ids
        triggers.append(trigger)
    for assumption in state.assumptions:
        if assumption.status == "stale":
            # Same row shape as assess(): a validator that is not
            # in state belongs under missing_evidence_ids, not
            # listed as present evidence.
            stale_trigger: dict[str, Any] = {
                "subject_kind": "assumption",
                "subject_id": assumption.id,
                "reason": "assumption marked stale",
                "evidence_ids": (
                    [assumption.validated_by]
                    if assumption.validated_by in freshness
                    else []
                ),
                "decision_ids": [],
            }
            if assumption.validated_by and assumption.validated_by not in freshness:
                stale_trigger["missing_evidence_ids"] = [assumption.validated_by]
            triggers.append(stale_trigger)
            continue
        if assumption.status == "validated" and not assumption.validated_by:
            # A validated mark naming no validating evidence is a
            # contradiction on the record, not settled support.
            triggers.append(
                {
                    "subject_kind": "assumption",
                    "subject_id": assumption.id,
                    "reason": "validated assumption names no validating evidence",
                    "evidence_ids": [],
                    "decision_ids": [],
                }
            )
            continue
        if assumption.status in ("invalidated",) or not assumption.validated_by:
            continue
        if assumption.validated_by in challenged_map:
            challenger, _route = challenged_map[assumption.validated_by]
            triggers.append(
                {
                    "subject_kind": "assumption",
                    "subject_id": assumption.id,
                    "reason": "validating evidence challenged",
                    "evidence_ids": [assumption.validated_by],
                    "challenged_by": challenger,
                    "decision_ids": [],
                }
            )
            continue
        verdict = assess([assumption.validated_by])
        if verdict is None:
            continue
        reason, supporting, missing = verdict
        trigger = {
            "subject_kind": "assumption",
            "subject_id": assumption.id,
            "reason": reason,
            "evidence_ids": supporting,
            "decision_ids": [],
        }
        if missing:
            trigger["missing_evidence_ids"] = missing
        triggers.append(trigger)
    return triggers
