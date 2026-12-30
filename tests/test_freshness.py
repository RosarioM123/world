"""Tests for evidence freshness (build order item 2).

Evidence ages: a price quote from last month and one from a minute
ago must not look identical to a successor. Evidence gains optional
``observed_at`` and ``valid_until`` timestamps; freshness is derived,
never stored, and unknown age is reported as unknown, not fresh.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from world import freshness
from world.handoff import AgentState, Claim, Decision, Evidence

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _iso(dt):
    return dt.isoformat()


def _state():
    return AgentState(
        objective="diligence",
        evidence=[
            Evidence(
                claim="price is 10",
                id="ev-fresh",
                observed_at=_iso(NOW - timedelta(hours=1)),
                valid_until=_iso(NOW + timedelta(days=1)),
            ),
            Evidence(
                claim="price was 9",
                id="ev-stale",
                observed_at=_iso(NOW - timedelta(days=30)),
                valid_until=_iso(NOW - timedelta(days=1)),
            ),
            Evidence(claim="undated finding", id="ev-undated"),
        ],
        claims=[
            Claim(text="valuation holds", id="c1", evidence_ids=["ev-stale"]),
            Claim(text="recent quote", id="c2", evidence_ids=["ev-fresh"]),
            Claim(text="undated basis", id="c3", evidence_ids=["ev-undated"]),
        ],
        decisions=[
            Decision(text="proceed", id="d1", claim_ids=["c1"]),
            Decision(text="wait", id="d2", claim_ids=["c2"]),
        ],
    )


def test_evidence_timestamps_roundtrip_and_old_states_load():
    ev = Evidence(claim="x", id="e1", observed_at=_iso(NOW), valid_until=_iso(NOW))
    assert Evidence.from_dict(ev.to_dict()) == ev
    old = Evidence.from_dict({"claim": "x", "id": "e1"})
    assert old.observed_at == "" and old.valid_until == ""


def test_evidence_rejects_unparseable_or_naive_timestamps():
    with pytest.raises(ValueError):
        Evidence(claim="x", observed_at="last Tuesday")
    with pytest.raises(ValueError):
        Evidence(claim="x", valid_until="2026-12-11T12:00:00")  # no offset
    with pytest.raises(ValueError):
        Evidence(
            claim="x",
            observed_at=_iso(NOW),
            valid_until=_iso(NOW - timedelta(days=1)),
        )


def test_freshness_classification():
    report = freshness.evidence_freshness(_state(), now=NOW)
    by_id = {r["evidence_id"]: r for r in report}
    assert by_id["ev-fresh"]["status"] == "fresh"
    assert by_id["ev-stale"]["status"] == "stale"
    assert by_id["ev-undated"]["status"] == "unknown"
    assert by_id["ev-fresh"]["age_seconds"] == pytest.approx(3600)


def test_max_age_policy_marks_old_evidence_stale_without_valid_until():
    state = AgentState(
        objective="x",
        evidence=[
            Evidence(
                claim="old measurement",
                id="ev-old",
                observed_at=_iso(NOW - timedelta(days=90)),
            )
        ],
    )
    report = freshness.evidence_freshness(
        state, now=NOW, max_age_seconds=30 * 24 * 3600
    )
    assert report[0]["status"] == "stale"
    report = freshness.evidence_freshness(state, now=NOW)
    assert report[0]["status"] == "fresh"


def test_reverification_triggers_name_claims_and_decisions():
    triggers = freshness.reverification_triggers(_state(), now=NOW)
    assert [t["claim_id"] for t in triggers] == ["c1", "c3"]
    stale_trigger = triggers[0]
    assert stale_trigger["reason"] == "all supporting evidence stale"
    assert stale_trigger["decision_ids"] == ["d1"]
    assert triggers[1]["reason"] == "supporting evidence age unknown"


def test_future_dated_evidence_is_unknown_not_fresh():
    state = AgentState(
        objective="x",
        evidence=[
            Evidence(
                claim="from tomorrow",
                id="ev-future",
                observed_at=_iso(NOW + timedelta(days=1)),
            )
        ],
    )
    report = freshness.evidence_freshness(state, now=NOW)
    assert report[0]["status"] == "unknown"


def test_packet_surfaces_stale_evidence_and_triggers():
    from world.handoff import packet_from_state

    packet = packet_from_state(_state(), state_version=1, now=NOW)
    assert packet["stale_evidence"] == ["ev-stale"]
    assert [t["claim_id"] for t in packet["reverification_triggers"]] == ["c1", "c3"]


def test_stale_assumption_missing_validator_row_shape():
    from world.handoff import Assumption

    state = AgentState(
        objective="o",
        assumptions=[
            Assumption(text="a", id="a1", status="stale", validated_by="gone")
        ],
    )
    triggers = freshness.reverification_triggers(state, now=NOW)
    assert len(triggers) == 1
    assert triggers[0]["evidence_ids"] == []
    assert triggers[0]["missing_evidence_ids"] == ["gone"]
