"""Prompt 9 Priority 2: evidence invalidation and dependency propagation.

When evidence is challenged, the original is preserved, the
challenge is recorded beside it, and everything resting on the
challenged item is identified deterministically: claims citing
it, decisions resting on those claims or citing it directly,
assumptions it validated, and the tasks serving or depending on
any of those. Flagged claims stop reading as settled, and no
decision in the blast radius stays silently verified (the
provenance half of that promise is in test_provenance.py).
"""

import copy

import pytest

from world import (
    AgentState,
    Claim,
    Decision,
    Evidence,
    Task,
    challenge_evidence,
    dependency_graph,
    impact_of_claim,
    impact_of_evidence,
    load_state,
    save_state,
)
from world.handoff import Assumption


def _world_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))


def _state() -> AgentState:
    return AgentState(
        objective="Decide the battery supplier",
        evidence=[
            Evidence(claim="North filing says 10M", id="ev-1", kind="document"),
            Evidence(claim="Unrelated market size", id="ev-2", kind="data"),
        ],
        claims=[
            Claim(
                text="North revenue is about 10M",
                id="c-1",
                verification="verified",
                evidence_ids=["ev-1"],
            ),
            Claim(text="Market is large", id="c-2", evidence_ids=["ev-2"]),
        ],
        decisions=[
            Decision(
                text="Shortlist North",
                id="d-1",
                claim_ids=["c-1"],
            ),
            Decision(text="Trust the filing directly", id="d-2", evidence_ids=["ev-1"]),
            Decision(text="Size the market first", id="d-3", claim_ids=["c-2"]),
        ],
        assumptions=[
            Assumption(text="Filing is current", id="a-1", validated_by="ev-1"),
        ],
        tasks=[
            Task(title="Verify revenue", id="t-1", serves=["c-1"]),
            Task(title="Draft shortlist memo", id="t-2", depends_on=["t-1"]),
            Task(title="Market sizing", id="t-3", serves=["c-2"]),
        ],
    )


def test_dependency_graph_edges():
    graph = dependency_graph(_state())
    assert graph["ev-1"] == ["c-1", "d-2", "a-1"]
    assert graph["c-1"] == ["d-1", "t-1"]
    assert graph["t-1"] == ["t-2"]
    assert graph["ev-2"] == ["c-2"]


def test_impact_of_evidence_reaches_claims_decisions_assumptions_tasks():
    impact = impact_of_evidence(_state(), "ev-1")
    assert [c.id for c in impact["claims"]] == ["c-1"]
    assert [d.id for d in impact["decisions"]] == ["d-1", "d-2"]
    assert [a.id for a in impact["assumptions"]] == ["a-1"]
    assert [t.id for t in impact["tasks"]] == ["t-1", "t-2"]


def test_impact_of_evidence_unknown_id_raises():
    with pytest.raises(KeyError):
        impact_of_evidence(_state(), "ev-missing")


def test_impact_of_claim_reaches_decisions_and_tasks():
    impact = impact_of_claim(_state(), "c-1")
    assert [d.id for d in impact["decisions"]] == ["d-1"]
    assert [t.id for t in impact["tasks"]] == ["t-1", "t-2"]
    with pytest.raises(KeyError):
        impact_of_claim(_state(), "c-missing")


def test_impact_propagates_to_successor_decisions():
    state = _state()
    state.decisions.append(
        Decision(text="Shortlist North, revised", id="d-1b", supersedes="d-1")
    )
    state.decisions[0].status = "superseded"
    impact = impact_of_evidence(state, "ev-1")
    assert [d.id for d in impact["decisions"]] == ["d-1", "d-2", "d-1b"]


def test_challenge_preserves_original_and_flags_claim():
    state = _state()
    before = copy.deepcopy(state)
    challenge = Evidence(
        claim="Auditor says the filing double-counts revenue",
        id="ev-1-challenge",
        kind="document",
        stance="contradicts",
    )
    new_state, impact = challenge_evidence(state, "ev-1", challenge=challenge)

    assert state == before  # input untouched
    original = next(e for e in new_state.evidence if e.id == "ev-1")
    assert original == before.evidence[0]  # preserved byte for byte
    recorded = next(e for e in new_state.evidence if e.id == "ev-1-challenge")
    assert recorded.stance == "contradicts"

    claim = next(c for c in new_state.claims if c.id == "c-1")
    assert claim.evidence_ids == ["ev-1", "ev-1-challenge"]
    assert claim.status == "contested"
    assert claim.verification == "disputed"
    untouched = next(c for c in new_state.claims if c.id == "c-2")
    assert untouched.status == "asserted"
    assert untouched.verification == "unverified"

    # Decisions are flagged through the report, not silently edited.
    decision = next(d for d in new_state.decisions if d.id == "d-1")
    assert decision.status == "accepted"
    assert [d.id for d in impact["decisions"]] == ["d-1", "d-2"]
    assert [t.id for t in impact["tasks"]] == ["t-1", "t-2"]


def test_challenge_keeps_a_refuted_verification():
    state = _state()
    state.claims[0].verification = "refuted"
    new_state, _ = challenge_evidence(
        state,
        "ev-1",
        challenge=Evidence(claim="Contradiction", id="ev-x", stance="contradicts"),
    )
    claim = next(c for c in new_state.claims if c.id == "c-1")
    assert claim.verification == "refuted"
    assert claim.status == "contested"


def test_challenge_rejects_a_non_contradicting_or_idless_item():
    state = _state()
    with pytest.raises(ValueError, match="must contradict"):
        challenge_evidence(state, "ev-1", challenge=Evidence(claim="Agree", id="ev-y"))
    with pytest.raises(ValueError, match="needs its own evidence id"):
        challenge_evidence(
            state,
            "ev-1",
            challenge=Evidence(claim="No id", stance="contradicts"),
        )
    with pytest.raises(ValueError, match="duplicate evidence id"):
        challenge_evidence(
            state,
            "ev-1",
            challenge=Evidence(claim="Dupe", id="ev-1", stance="contradicts"),
        )
    with pytest.raises(KeyError):
        challenge_evidence(
            state,
            "ev-missing",
            challenge=Evidence(claim="x", id="ev-z", stance="contradicts"),
        )


def test_challenged_state_saves_and_loads(tmp_path, monkeypatch):
    _world_dir(tmp_path, monkeypatch)
    new_state, _ = challenge_evidence(
        _state(),
        "ev-1",
        challenge=Evidence(
            claim="Auditor contradicts the filing",
            id="ev-1-challenge",
            stance="contradicts",
        ),
    )
    save_state("job-i1", new_state, actor="agent-b")
    loaded = load_state("job-i1")
    assert loaded == new_state
    claim = next(c for c in loaded.claims if c.id == "c-1")
    assert claim.status == "contested"


def test_impact_excludes_start_on_self_loop_and_cycle():
    # The start entity is not its own dependent, even when an
    # unvalidated state carries a self-loop or a cycle back to it.
    self_loop = AgentState(
        objective="o", claims=[Claim(text="c", id="c1", supersedes="c1")]
    )
    assert impact_of_claim(self_loop, "c1")["claims"] == []
    cycle = AgentState(
        objective="o",
        claims=[
            Claim(text="a", id="c1", supersedes="c2"),
            Claim(text="b", id="c2", supersedes="c1"),
        ],
    )
    assert [c.id for c in impact_of_claim(cycle, "c1")["claims"]] == ["c2"]
    challenged_self = AgentState(
        objective="o",
        evidence=[
            Evidence(claim="x", id="e1", stance="contradicts", challenges="e1")
        ],
    )
    assert impact_of_evidence(challenged_self, "e1")["evidence"] == []
