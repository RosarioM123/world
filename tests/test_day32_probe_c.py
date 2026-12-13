"""Day 32 probe C regressions: support, handoff, adapters, producers."""

from datetime import UTC, datetime

import pytest

from world.freshness import reverification_triggers
from world.handoff import (
    AgentState,
    Decision,
    Evidence,
    VerificationResult,
)
from world.research import approve_decision, thesis_challenge_report

NOW = datetime(2026, 12, 13, tzinfo=UTC)
FRESH = "2026-12-12T00:00:00+00:00"


def test_failed_verification_on_cited_evidence_is_flagged():
    state = AgentState(
        objective="o",
        decisions=[
            Decision(text="d", id="d1", status="proposed", evidence_ids=["e1"])
        ],
        evidence=[Evidence(claim="c", id="e1", observed_at=FRESH)],
        verifications=[
            VerificationResult(
                subject_id="e1",
                subject_kind="evidence",
                check="content_hash",
                outcome="failed",
                id="v1",
            )
        ],
    )
    unsupported = thesis_challenge_report(state)["unsupported_decisions"]
    assert [(row["decision_id"], row["kind"]) for row in unsupported] == [
        ("d1", "evidence_challenged")
    ]
    assert "v1" in unsupported[0]["detail"]
    triggers = reverification_triggers(state, now=NOW)
    assert triggers
    assert any("failed verification" in t["reason"] for t in triggers)
    with pytest.raises(ValueError, match="failed verification"):
        approve_decision(state, "d1")


@pytest.mark.parametrize(
    "claim_kwargs",
    [
        {"verification": "refuted"},
        {"status": "retracted"},
        {"status": "superseded"},
    ],
)
def test_dead_claim_in_decision_basis_flagged_despite_other_support(claim_kwargs):
    from world.handoff import Claim

    state = AgentState(
        objective="o",
        decisions=[
            Decision(
                text="d",
                id="d1",
                status="accepted",
                evidence_ids=["e2"],
                claim_ids=["c1"],
            )
        ],
        claims=[Claim(text="bad", id="c1", evidence_ids=["e1"], **claim_kwargs)],
        evidence=[
            Evidence(claim="x", id="e1", observed_at=FRESH),
            Evidence(claim="y", id="e2", observed_at=FRESH),
        ],
    )
    unsupported = thesis_challenge_report(state)["unsupported_decisions"]
    assert [row["decision_id"] for row in unsupported] == ["d1"]
    assert "c1" in unsupported[0]["detail"]
    triggers = reverification_triggers(state, now=NOW)
    assert any(t["subject_id"] == "d1" for t in triggers)


def test_packet_rejects_duplicate_entity_ids(tmp_path):
    from world.core import World
    from world.handoff import Artifact, Source, continuation_packet, packet_from_state

    dupes = [
        AgentState(
            objective="o",
            sources=[Source("real.pdf", id="s1"), Source("fake.pdf", id="s1")],
        ),
        AgentState(
            objective="o",
            artifacts=[Artifact("real.xlsx", id="a1"), Artifact("fake.xlsx", id="a1")],
        ),
        AgentState(
            objective="o",
            verifications=[
                VerificationResult("a1", "content_hash", "passed", id="v1",
                                   subject_kind="artifact"),
                VerificationResult("a1", "content_hash", "failed", id="v1",
                                   subject_kind="artifact"),
            ],
        ),
    ]
    for state in dupes:
        with pytest.raises(ValueError, match="duplicate"):
            packet_from_state(state, state_version=1)
    world = World("raw", dir=str(tmp_path))
    world.update({"handoff": dupes[0].to_dict()}, actor="writer", note="raw")
    with pytest.raises(ValueError, match="duplicate source id"):
        continuation_packet(world)
