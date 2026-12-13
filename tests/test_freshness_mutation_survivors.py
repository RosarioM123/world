"""Tests that kill surviving mutants in src/world/freshness.py.

Mutation run 2026-12-13 (tools/mutation.py, seed 20261213, sample
40 of 105 mutants after excluding annotation mutants, targeted
subset test_freshness.py plus test_adapters_freshness_hardening.py)
scored 22/40 killed before these tests. Each test pins behavior a
surviving mutant changed; see docs/MUTATION_TESTING.md.
"""

from datetime import UTC, datetime, timedelta, tzinfo

import pytest

from world import freshness
from world.handoff import AgentState, Assumption, Claim, Decision, Evidence

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def _ev(eid, *, age_hours=1, stance="supports", valid_days=1):
    return Evidence(
        claim=f"finding {eid}",
        id=eid,
        stance=stance,
        observed_at=(NOW - timedelta(hours=age_hours)).isoformat(),
        valid_until=(NOW + timedelta(days=valid_days)).isoformat(),
    )


def _triggers(state):
    return freshness.reverification_triggers(state, now=NOW)


def test_naive_now_rejected_even_with_tzinfo_shell():
    # Kills `tzinfo is None or utcoffset() is None` -> `and`.
    state = AgentState(objective="x", evidence=[_ev("e1")])
    with pytest.raises(ValueError, match="UTC offset"):
        freshness.evidence_freshness(state, now=datetime(2026, 12, 13))

    class Shell(tzinfo):
        def utcoffset(self, dt):
            return None

        def tzname(self, dt):
            return "shell"

        def dst(self, dt):
            return None

    with pytest.raises(ValueError, match="UTC offset"):
        freshness.evidence_freshness(
            state, now=datetime(2026, 12, 13, tzinfo=Shell())
        )


def test_max_age_zero_and_negative_bounds():
    # Kills max_age `< 0` constant and comparison mutants: zero is
    # a legal policy (everything with age is stale), negative is not.
    state = AgentState(objective="x", evidence=[_ev("e1", age_hours=1)])
    report = freshness.evidence_freshness(state, now=NOW, max_age_seconds=0)
    assert report[0]["status"] == "stale"
    with pytest.raises(ValueError, match="nonnegative"):
        freshness.evidence_freshness(state, now=NOW, max_age_seconds=-1)


def test_unknown_plus_fresh_support_does_not_trigger():
    # Kills `"fresh" not in statuses and "unknown" in statuses`
    # -> `or`: one fresh supporting item settles the claim.
    undated = Evidence(claim="undated", id="e-undated")
    state = AgentState(
        objective="x",
        evidence=[_ev("e1"), undated],
        claims=[Claim(text="c", id="c1", evidence_ids=["e1", "e-undated"])],
    )
    assert _triggers(state) == []
    state.claims[0].evidence_ids = ["e-undated"]
    assert _triggers(state)[0]["reason"] == "supporting evidence age unknown"


def test_dead_claims_do_not_trigger_on_their_own():
    # Kills claim status/verification `or` -> `and`: superseded,
    # retracted, and refuted claims are history.
    for status, verification in [
        ("superseded", "unverified"),
        ("retracted", "unverified"),
        ("asserted", "refuted"),
    ]:
        state = AgentState(
            objective="x",
            claims=[
                Claim(
                    text="c",
                    id="c1",
                    status=status,
                    verification=verification,
                    evidence_ids=["missing"],
                )
            ],
        )
        assert _triggers(state) == [], (status, verification)


def test_decision_with_no_basis_does_not_trigger():
    # Kills `not cited and not decision.claim_ids` mutants: a
    # decision with no recorded basis is owned by support checks.
    state = AgentState(
        objective="x", decisions=[Decision(text="d", id="d1")]
    )
    assert _triggers(state) == []


def test_decision_on_missing_claim_triggers():
    # Kills `cid in claims_by_id` -> `not in` and missing-claim
    # verdict mutants.
    state = AgentState(
        objective="x",
        evidence=[_ev("e1")],
        decisions=[
            Decision(text="d", id="d1", evidence_ids=["e1"], claim_ids=["ghost"])
        ],
    )
    triggers = _triggers(state)
    assert len(triggers) == 1
    assert triggers[0]["reason"] == "cited claim missing"
    assert triggers[0]["missing_claim_ids"] == ["ghost"]


def test_decision_on_dead_claim_with_fresh_direct_support_triggers():
    # Kills dead-claim `or` -> `and` and verdict-None mutants:
    # fresh direct evidence does not erase a refuted claim.
    state = AgentState(
        objective="x",
        evidence=[_ev("e1")],
        claims=[
            Claim(
                text="c",
                id="c1",
                verification="refuted",
                evidence_ids=["e1"],
            )
        ],
        decisions=[
            Decision(text="d", id="d1", evidence_ids=["e1"], claim_ids=["c1"])
        ],
    )
    triggers = _triggers(state)
    assert [t["subject_kind"] for t in triggers] == ["decision"]
    assert triggers[0]["reason"] == "cited claim refuted, retracted, or superseded"
    assert triggers[0]["dead_claim_ids"] == ["c1"]


def test_contradicting_citation_challenges_claim():
    # Kills stance `== "supports"` and contradicts-branch mutants.
    state = AgentState(
        objective="x",
        evidence=[_ev("e1"), _ev("e2", stance="contradicts")],
        claims=[Claim(text="c", id="c1", evidence_ids=["e1", "e2"])],
    )
    triggers = _triggers(state)
    assert triggers[0]["reason"] == "supporting evidence challenged"


def test_context_only_citation_is_no_support():
    state = AgentState(
        objective="x",
        evidence=[_ev("e1", stance="context")],
        claims=[Claim(text="c", id="c1", evidence_ids=["e1"])],
    )
    assert _triggers(state)[0]["reason"] == "no supporting evidence"


def test_assumption_stale_and_invalidated():
    # Kills `assumption.status == "stale"` -> `!=`.
    stale = AgentState(
        objective="x",
        assumptions=[Assumption(text="a", id="a1", status="stale")],
    )
    triggers = _triggers(stale)
    assert triggers[0]["reason"] == "assumption marked stale"
    invalidated = AgentState(
        objective="x",
        assumptions=[Assumption(text="a", id="a1", status="invalidated")],
    )
    assert _triggers(invalidated) == []
    active = AgentState(
        objective="x",
        evidence=[_ev("e1")],
        assumptions=[
            Assumption(text="a", id="a1", status="active", validated_by="e1")
        ],
    )
    assert _triggers(active) == []


def test_now_wrong_type_and_int_max_age():
    # Kills `now is not None` -> `is` (line 53) and max-age
    # `isinstance float and not isfinite` -> `or` (line 61): an
    # int max_age is finite by construction and must pass.
    state = AgentState(objective="x", evidence=[_ev("e1")])
    with pytest.raises(TypeError, match="now must be a datetime"):
        freshness.evidence_freshness(state, now="2026-12-13")  # type: ignore[arg-type]
    report = freshness.evidence_freshness(state, now=NOW, max_age_seconds=86400)
    assert report[0]["status"] == "fresh"
    with pytest.raises(ValueError, match="finite"):
        freshness.evidence_freshness(state, now=NOW, max_age_seconds=float("inf"))


def test_contested_or_disputed_claim_triggers_despite_fresh_support():
    # Kills `contested or disputed` -> `and` (line 211).
    for status, verification in [("contested", "unverified"), ("asserted", "disputed")]:
        state = AgentState(
            objective="x",
            evidence=[_ev("e1")],
            claims=[
                Claim(
                    text="c",
                    id="c1",
                    status=status,
                    verification=verification,
                    evidence_ids=["e1"],
                )
            ],
        )
        triggers = _triggers(state)
        assert triggers[0]["reason"] == "claim contested or disputed", (
            status,
            verification,
        )


def test_decision_trigger_not_duplicated_unless_direct_citation_adds():
    # Kills direct-support mutants (lines 296, 302): the claim
    # trigger alone names the decision; a direct supporting or
    # missing citation is new information and emits a decision
    # trigger as well, while a direct context citation does not.
    stale = _ev("e-stale", age_hours=24 * 30, valid_days=-1)
    undated = Evidence(claim="undated", id="e-undated")
    context = _ev("e-context", stance="context")
    base = AgentState(
        objective="x",
        evidence=[stale, undated, context],
        claims=[Claim(text="c", id="c1", evidence_ids=["e-stale"])],
        decisions=[Decision(text="d", id="d1", claim_ids=["c1"])],
    )
    triggers = _triggers(base)
    assert [t["subject_kind"] for t in triggers] == ["claim"]
    assert triggers[0]["decision_ids"] == ["d1"]

    base.decisions[0].evidence_ids = ["e-context"]
    assert [t["subject_kind"] for t in _triggers(base)] == ["claim"]

    base.decisions[0].evidence_ids = ["e-undated"]
    assert [t["subject_kind"] for t in _triggers(base)] == ["claim", "decision"]

    base.decisions[0].evidence_ids = ["ghost"]
    assert [t["subject_kind"] for t in _triggers(base)] == ["claim", "decision"]


def test_missing_claim_supporting_list_excludes_context():
    # Kills supporting-list mutants at line 296: only supporting
    # evidence is listed on the missing-claim verdict.
    state = AgentState(
        objective="x",
        evidence=[_ev("e1"), _ev("e2", stance="context")],
        decisions=[
            Decision(
                text="d",
                id="d1",
                evidence_ids=["e1", "e2"],
                claim_ids=["ghost"],
            )
        ],
    )
    triggers = _triggers(state)
    assert triggers[0]["evidence_ids"] == ["e1"]


def test_finite_float_max_age_passes():
    # Kills max-age `isinstance float and not isfinite` -> `or`
    # (line 61): the or-form rejects every finite float policy.
    state = AgentState(objective="x", evidence=[_ev("e1")])
    report = freshness.evidence_freshness(state, now=NOW, max_age_seconds=86400.0)
    assert report[0]["status"] == "fresh"
