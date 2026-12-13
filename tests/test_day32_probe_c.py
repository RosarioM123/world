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
