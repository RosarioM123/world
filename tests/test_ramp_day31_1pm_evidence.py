"""Day 31 13:00 ramp area C: adversarial probes over evidence modules.

Each test pins a confirmed bug found by probing handoff, provenance,
research, freshness, benchmarks, and the transcript producer with
graph edge cases, blank ids, duplicate ids, and rendering completeness.
"""

from datetime import UTC, datetime

import pytest

from world.benchmarks import run_simulated, score_evidence, score_handoff, seed_tasks
from world.core import World
from world.freshness import reverification_triggers
from world.handoff import (
    AgentState,
    Artifact,
    Assumption,
    Claim,
    Decision,
    Evidence,
    Source,
    Task,
    VerificationResult,
    packet_from_state,
    render_packet_text,
    save_state,
)
from world.producers.transcript import import_transcript
from world.provenance import (
    classify_evidence,
    decisions_for_source,
    evidence_for_assumption,
    explain_decision,
    reconstruct_provenance,
    state_diff,
)
from world.research import approve_decision, new_research_project


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    return World("ramp-1pm-c")


def _direct(world, state):
    """Commit a state bypassing save_state validation (raw snapshot)."""
    return world.update({"handoff": state.to_dict()}, actor="a", note="n")


# --- handoff packet next_action ---


def test_packet_next_action_skips_blank_entries():
    state = AgentState(objective="o", next_actions=["", "  ", "real step"])
    assert packet_from_state(state, state_version=1)["next_action"] == "real step"


def test_packet_next_action_all_blank_falls_through_to_task():
    state = AgentState(
        objective="o",
        next_actions=[" "],
        tasks=[Task("do it", id="t1")],
    )
    assert packet_from_state(state, state_version=1)["next_action"] == "do it"


def test_packet_next_action_child_waits_for_parent():
    state = AgentState(
        objective="o",
        tasks=[
            Task("child", id="c", parent_id="p"),
            Task("parent", id="p"),
        ],
    )
    assert packet_from_state(state, state_version=1)["next_action"] == "parent"


def test_packet_next_action_child_of_blocked_parent_not_named():
    state = AgentState(
        objective="o",
        tasks=[
            Task("child", id="c", parent_id="p"),
            Task("parent", id="p", status="blocked"),
            Task("other", id="x"),
        ],
    )
    assert packet_from_state(state, state_version=1)["next_action"] == "other"


# --- packet rendering completeness ---


def test_render_packet_omits_none_supersedes_lines():
    packet = {
        "dependencies": {
            "decisions": {"d1": {"supersedes": None}},
            "claim_supersession": {"c1": None},
        }
    }
    text = render_packet_text(packet)
    assert "supersedes None" not in text


def test_render_packet_carries_source_link_and_artifact_provenance():
    state = AgentState(
        objective="o",
        sources=[Source("ref", id="s1", title="Filing")],
        evidence=[Evidence("c", id="e1", source="free", source_id="s1")],
        artifacts=[Artifact("loc", id="a1", title="Model", produced_by="t1")],
        tasks=[Task("t", id="t1", status="done")],
    )
    text = render_packet_text(packet_from_state(state, state_version=1))
    assert "source_id: s1" in text
    assert "Filing" in text
    assert "Model" in text
    assert "produced by: t1" in text


def test_packet_known_errors_include_failed_verifications():
    state = AgentState(
        objective="o",
        evidence=[Evidence("c", id="e1")],
        verifications=[
            VerificationResult(
                "e1", "content_hash", "failed", id="v1", subject_kind="evidence"
            ),
            VerificationResult(
                "e1", "linkage", "passed", id="v2", subject_kind="evidence"
            ),
        ],
    )
    packet = packet_from_state(state, state_version=1)
    failed = [e for e in packet["known_errors"] if e["kind"] == "failed_verification"]
    assert len(failed) == 1
    assert failed[0]["id"] == "v1"
    assert failed[0]["subject_id"] == "e1"
    assert "failed verification" in render_packet_text(packet)


# --- provenance duplicates and empty source ---


def test_explain_decision_rejects_duplicate_ids(world):
    _direct(
        world,
        AgentState(
            "o",
            decisions=[Decision("first", id="d1"), Decision("second", id="d1")],
        ),
    )
    with pytest.raises(ValueError, match="duplicate decision id"):
        explain_decision(world, "d1")


def test_evidence_for_assumption_rejects_duplicate_ids(world):
    _direct(
        world,
        AgentState(
            "o",
            assumptions=[Assumption("a", id="a1"), Assumption("b", id="a1")],
        ),
    )
    with pytest.raises(ValueError, match="duplicate assumption id"):
        evidence_for_assumption(world, "a1")


def test_decisions_for_source_rejects_empty_source(world):
    _direct(
        world,
        AgentState(
            "o",
            decisions=[Decision("d", id="d1", evidence_ids=["e1"])],
            evidence=[Evidence("x", id="e1", source="")],
        ),
    )
    with pytest.raises(KeyError):
        decisions_for_source(world, "")


def test_state_diff_sees_duplicate_id_removal(world):
    _direct(
        world,
        AgentState(
            "o",
            decisions=[Decision("first", id="d1"), Decision("second", id="d1")],
        ),
    )
    _direct(world, AgentState("o", decisions=[Decision("second", id="d1")]))
    diff = state_diff(world, 1, 2)["decisions"]
    assert [d["text"] for d in diff["removed"]] == ["first"]
    assert diff["added"] == []
    assert diff["changed"] == []


def test_reconstruct_provenance_rejects_unknown_version(world):
    save_state(world, AgentState("o", decisions=[Decision("d", id="d1")]))
    for bad in (0, -1, 999):
        with pytest.raises(KeyError, match="unknown version"):
            reconstruct_provenance(world, version=bad)
    assert "d1" in reconstruct_provenance(world, version=1)["decisions"]


def test_evidence_for_assumption_reports_stance(world):
    _direct(
        world,
        AgentState(
            "o",
            assumptions=[Assumption("a", id="a1", validated_by="e1")],
            evidence=[Evidence("x", id="e1", stance="contradicts")],
        ),
    )
    result = evidence_for_assumption(world, "a1")
    assert result["evidence"]["stance"] == "contradicts"


def test_classify_evidence_rejects_non_string_kind():
    item = Evidence("x", id="e1")
    item.kind = 123  # post-construction mutation
    with pytest.raises(TypeError, match="kind"):
        classify_evidence(item)


# --- research approval graph and builder validation ---


def test_approve_decision_rejects_self_supersession():
    state = AgentState(
        "o", decisions=[Decision("x", id="d1", status="proposed", supersedes="d1")]
    )
    with pytest.raises(ValueError, match="cycle|itself"):
        approve_decision(state, "d1")


def test_approve_decision_rejects_supersession_cycle():
    state = AgentState(
        "o",
        decisions=[
            Decision("x", id="d1", status="proposed", supersedes="d2"),
            Decision("y", id="d2", status="superseded", supersedes="d1"),
        ],
    )
    with pytest.raises(ValueError, match="cycle"):
        approve_decision(state, "d1")


def test_approve_decision_rejects_missing_predecessor():
    state = AgentState(
        "o", decisions=[Decision("x", id="d1", status="proposed", supersedes="ghost")]
    )
    with pytest.raises(ValueError, match="unknown|missing"):
        approve_decision(state, "d1")


def _project(**overrides):
    kwargs = {
        "company": "Acme",
        "objective": "Decide",
        "thesis": "Buy",
        "bull_case": "up",
        "bear_case": "down",
    }
    kwargs.update(overrides)
    return new_research_project(**kwargs)


def test_new_research_project_rejects_blank_questions():
    with pytest.raises(ValueError, match="research_questions"):
        _project(research_questions=["real?", "  "])


def test_new_research_project_rejects_tasks_with_dangling_links():
    with pytest.raises(ValueError, match="ghost"):
        _project(tasks=[Task("t", id="t1", serves=["ghost"])])
    with pytest.raises(ValueError, match="ghost"):
        _project(tasks=[Task("t", id="t1", depends_on=["ghost"])])


# --- benchmarks blank ids and arms type ---


def test_benchmark_scoring_rejects_blank_ids():
    with pytest.raises(ValueError, match="blank"):
        score_handoff({" "}, {" "})
    with pytest.raises(ValueError, match="blank"):
        score_evidence({""}, {""})


def test_run_simulated_rejects_string_arms():
    with pytest.raises(TypeError, match="arms"):
        run_simulated(seed_tasks()[:1], arms="world")


# --- freshness duplicate subjects ---


def test_reverification_triggers_reject_duplicate_subject_ids():
    now = datetime(2026, 6, 1, tzinfo=UTC)
    dup_claims = AgentState("o", claims=[Claim("a", id="c1"), Claim("b", id="c1")])
    with pytest.raises(ValueError, match="duplicate claim id"):
        reverification_triggers(dup_claims, now=now)
    dup_assumptions = AgentState(
        "o",
        assumptions=[
            Assumption("a", id="a1", status="stale"),
            Assumption("b", id="a1", status="stale"),
        ],
    )
    with pytest.raises(ValueError, match="duplicate assumption id"):
        reverification_triggers(dup_assumptions, now=now)


# --- transcript producer validation ---


def test_import_transcript_validates_actor_even_with_no_items(world):
    with pytest.raises(TypeError, match="actor"):
        import_transcript(world, "", actor=123)


def test_import_transcript_rejects_malformed_bucket_entries(world):
    world.update(
        {"transcript": {"decisions": [{"speaker": 1, "text": 2}]}},
        actor="a",
        note="seed",
    )
    with pytest.raises((TypeError, ValueError), match="transcript"):
        import_transcript(world, "Agent A: Decision: we will ship it.")
