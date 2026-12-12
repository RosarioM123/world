"""Day 31 10:00 ramp probe C regressions: evidence area.

Each test pins one confirmed failure mode: approval leaving two
accepted revisions, projection dropping a challenger, freshness
ignoring challenged support, a combined parent and dependency
cycle, transcript reimport after deletion reading as done,
malformed packet dependencies and unknown error kinds rendering
misleadingly, rendered transactions losing payload receipt and
key, a blocked task named next action, unlinked valuation
evidence, impact omitting verifications and artifacts, empty
benchmark truth ids, order-sensitive benchmark fingerprints,
unknown evidence ids reading as no decisions, and revision
history coercing malformed snapshots.
"""

from datetime import UTC, datetime, timedelta

import pytest

from world import World
from world.benchmarks import Bench, BenchTask, run_simulated, validate_dataset
from world.freshness import reverification_triggers
from world.handoff import (
    AgentState,
    Artifact,
    Claim,
    Decision,
    Evidence,
    Task,
    VerificationResult,
    packet_from_state,
    project_state,
    render_packet_text,
    revision_chain,
    save_state,
    validate_state,
)
from world.impact import impact_of_evidence
from world.producers.transcript import import_transcript
from world.provenance import decisions_for_evidence
from world.research import approve_decision, new_research_project

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
FRESH = (NOW - timedelta(hours=1)).isoformat()


@pytest.fixture()
def world(tmp_path):
    return World("day31-10am-evidence", dir=tmp_path)


def test_approve_decision_refuses_second_accepted_revision_in_chain():
    # Accepted predecessor: approving its proposed successor would
    # leave both revisions accepted in one chain.
    state = AgentState(
        objective="o",
        decisions=[
            Decision("old", id="d1", status="accepted"),
            Decision("new", id="d2", status="proposed", supersedes="d1"),
        ],
    )
    with pytest.raises(ValueError, match="accepted"):
        approve_decision(state, "d2")
    # Accepted ancestor behind a superseded middle revision counts too.
    state = AgentState(
        objective="o",
        decisions=[
            Decision("v1", id="d1", status="accepted"),
            Decision("v2", id="d2", status="superseded", supersedes="d1"),
            Decision("v3", id="d3", status="proposed", supersedes="d2"),
        ],
    )
    with pytest.raises(ValueError, match="accepted"):
        approve_decision(state, "d3")


def test_project_state_keeps_challenger_of_kept_evidence():
    state = AgentState(
        objective="o",
        decisions=[Decision("go", id="d1", status="accepted", evidence_ids=["e1"])],
        evidence=[
            Evidence("support", id="e1", observed_at=FRESH),
            Evidence(
                "contradiction",
                id="e2",
                stance="contradicts",
                challenges="e1",
                observed_at=FRESH,
            ),
        ],
    )
    projected = project_state(state)
    assert [e.id for e in projected.evidence] == ["e1", "e2"]
    assert projected.evidence[1].challenges == "e1"


def test_freshness_triggers_on_challenged_claim_and_decision_support():
    state = AgentState(
        objective="o",
        claims=[Claim("c", id="c1", evidence_ids=["e1"])],
        decisions=[
            Decision("via claim", id="d1", status="accepted", claim_ids=["c1"]),
            Decision("direct", id="d2", status="accepted", evidence_ids=["e1"]),
        ],
        evidence=[
            Evidence("support", id="e1", observed_at=FRESH),
            Evidence(
                "contradiction",
                id="e2",
                stance="contradicts",
                challenges="e1",
                observed_at=FRESH,
            ),
        ],
    )
    triggers = reverification_triggers(state, now=NOW)
    by_subject = {(t["subject_kind"], t["subject_id"]): t for t in triggers}
    assert by_subject[("claim", "c1")]["reason"] == "supporting evidence challenged"
    assert by_subject[("decision", "d2")]["reason"] == (
        "supporting evidence challenged"
    )


def test_validate_state_rejects_combined_parent_dependency_cycle():
    state = AgentState(
        objective="o",
        tasks=[
            Task("parent", id="t1", depends_on=["t2"]),
            Task("child", id="t2", parent_id="t1"),
        ],
    )
    with pytest.raises(ValueError, match="cycle"):
        validate_state(state)


def test_transcript_reimport_after_deletion_restores_items(world):
    text = "Agent A: Decision: we will use sqlite for storage.\n"
    first = import_transcript(world, text)
    assert import_transcript(world, text) == first
    doc = world.state()
    del doc["transcript"]
    world.update(doc)
    restored = import_transcript(world, text)
    assert restored > first
    assert world.state()["transcript"]["decisions"]
    # And the restored import is idempotent again.
    assert import_transcript(world, text) == restored


def test_render_packet_text_rejects_malformed_dependencies():
    for dependencies in (
        "oops",
        {"tasks": ["t1"]},
        {"tasks": {"t1": "oops"}},
        {"tasks": {"t1": {"depends_on": "t2"}}},
        {"task_serves": {"t1": "d1"}},
        {"decisions": {"d1": "oops"}},
    ):
        with pytest.raises(TypeError, match="dependencies"):
            render_packet_text({"dependencies": dependencies})


def test_render_packet_text_unknown_error_kind_not_mislabeled():
    text = render_packet_text(
        {"known_errors": [{"kind": "disk_full", "id": "x1", "text": "no space left"}]}
    )
    assert "disk_full" in text
    assert "no space left" in text
    assert "rejected proposal" not in text


def test_rendered_packet_keeps_transaction_payload_receipt_and_key():
    packet = packet_from_state(
        AgentState(objective="o"),
        state_version=1,
        transactions=[
            {
                "tx_id": "tx1",
                "kind": "pay",
                "status": "observed",
                "payload": {"amount": 42, "to": "vendor"},
                "idempotency_key": "pay-42",
                "receipt": {"receipt_id": "rcpt-9"},
            }
        ],
    )
    text = render_packet_text(packet)
    assert "42" in text
    assert "vendor" in text
    assert "pay-42" in text
    assert "rcpt-9" in text


def test_next_action_skips_blocked_task():
    state = AgentState(
        objective="o",
        tasks=[
            Task("blocked work", id="t1", status="blocked"),
            Task("ready work", id="t2", status="proposed"),
        ],
    )
    packet = packet_from_state(state, state_version=1)
    assert packet["next_action"] == "ready work"
    only_blocked = AgentState(
        objective="o", tasks=[Task("blocked work", id="t1", status="blocked")]
    )
    assert packet_from_state(only_blocked, state_version=1)["next_action"] is None


def test_research_valuation_evidence_is_linked_to_thesis():
    state = new_research_project(
        company="Acme",
        objective="value it",
        thesis="buy",
        bull_case="up",
        bear_case="down",
        valuation=("worth 10", "valuation.pdf"),
    )
    thesis = state.decisions[0]
    assert thesis.evidence_ids == ["valuation-1"]


def test_impact_includes_verifications_and_artifacts():
    state = AgentState(
        objective="o",
        evidence=[Evidence("support", id="e1")],
        claims=[Claim("c", id="c1", evidence_ids=["e1"])],
        decisions=[Decision("go", id="d1", claim_ids=["c1"])],
        tasks=[Task("build", id="t1", serves=["d1"])],
        artifacts=[Artifact("out.pdf", id="a1", produced_by="t1")],
        verifications=[
            VerificationResult(
                subject_id="e1",
                subject_kind="evidence",
                check="linkage",
                outcome="passed",
                id="v1",
            ),
            VerificationResult(
                subject_id="a1",
                subject_kind="artifact",
                check="hash",
                outcome="passed",
                id="v2",
            ),
            VerificationResult(
                subject_id="d1",
                subject_kind="decision",
                check="support",
                outcome="failed",
                id="v3",
            ),
        ],
    )
    impact = impact_of_evidence(state, "e1")
    assert [a.id for a in impact["artifacts"]] == ["a1"]
    assert [v.id for v in impact["verifications"]] == ["v1", "v2", "v3"]


def _bench_task(task_id, truth):
    return BenchTask(
        task_id=task_id,
        bench=Bench.HANDOFF,
        domain="research",
        prompt="recover",
        stages=("handoff",),
        ground_truth={"decisions": truth},
    )


def test_benchmark_empty_string_truth_ids_are_invalid():
    task = _bench_task("t1", ["d1", ""])
    problems = validate_dataset([task])
    assert any("empty" in problem for problem in problems)
    with pytest.raises(ValueError, match="empty"):
        run_simulated([task], arms=("world",))
    blank = _bench_task("t2", ["  "])
    assert any("empty" in problem for problem in validate_dataset([blank]))


def test_benchmark_fingerprint_ignores_ordering():
    first = _bench_task("t1", ["d1", "d2"])
    second = _bench_task("t2", ["d3"])
    reordered_first = _bench_task("t1", ["d2", "d1"])
    base = run_simulated([first, second], arms=("world", "summary"))
    shuffled = run_simulated([second, reordered_first], arms=("summary", "world"))
    assert base["config_fingerprint"] == shuffled["config_fingerprint"]


def test_decisions_for_evidence_unknown_id_raises(world):
    save_state(
        world,
        AgentState(
            objective="o",
            decisions=[Decision("go", id="d1", evidence_ids=["e1"])],
            evidence=[Evidence("support", id="e1")],
        ),
    )
    assert [d["id"] for d in decisions_for_evidence(world, "e1")] == ["d1"]
    with pytest.raises(KeyError):
        decisions_for_evidence(world, "e9")
    with pytest.raises(KeyError):
        decisions_for_evidence(world, "")


def test_revision_chain_rejects_malformed_snapshot_fields(world):
    world.update(
        {
            "handoff": {
                "objective": "o",
                "decisions": [
                    {
                        "id": "d1",
                        "text": 42,
                        "status": "accepted",
                        "evidence_ids": [7],
                    }
                ],
            }
        }
    )
    with pytest.raises((TypeError, ValueError), match="malformed|decisions"):
        revision_chain(world, "d1")


def test_revision_chain_rejects_malformed_decisions_section(world):
    world.update({"handoff": {"objective": "o", "decisions": "oops"}})
    with pytest.raises((TypeError, ValueError), match="malformed|decisions"):
        revision_chain(world, "d1")
