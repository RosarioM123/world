"""Day 32 13:00 probe C: handoff, provenance, impact, freshness, benchmarks."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from world.core import World
from world.handoff import (
    AgentState,
    Claim,
    Decision,
    Evidence,
    Source,
    VerificationResult,
    packet_from_state,
    render_packet_text,
    save_state,
)
from world.provenance import unsupported_conclusions

NOW = datetime(2026, 12, 13, tzinfo=UTC)
FRESH = "2026-12-12T00:00:00+00:00"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    return World("probe-c")


def _failed(subject_id, subject_kind, check="hash"):
    return VerificationResult(
        subject_id=subject_id,
        subject_kind=subject_kind,
        check=check,
        outcome="failed",
        id="v1",
    )


# Bug 1: a failed verification on the claim, decision, or source a
# conclusion rests on was ignored; only evidence subjects counted, so
# unsupported_conclusions read the decision as supported.
@pytest.mark.parametrize(
    "subject_id,subject_kind",
    [("c1", "claim"), ("d1", "decision"), ("s1", "source")],
)
def test_failed_verification_subjects_flag_decision(world, subject_id, subject_kind):
    state = AgentState(
        objective="o",
        sources=[Source(reference="r", id="s1")],
        evidence=[Evidence(claim="sup", id="e1", source_id="s1")],
        claims=[Claim(text="c", id="c1", evidence_ids=["e1"])],
        decisions=[Decision(text="d", id="d1", claim_ids=["c1"])],
        verifications=[_failed(subject_id, subject_kind)],
    )
    save_state(world, state)
    rows = unsupported_conclusions(world)
    assert [r["decision_id"] for r in rows] == ["d1"]
    assert rows[0]["kind"] == "evidence_challenged"
    assert subject_id in rows[0]["detail"]


def test_passed_reverification_clears_failed_claim_check(world):
    state = AgentState(
        objective="o",
        evidence=[Evidence(claim="sup", id="e1")],
        claims=[Claim(text="c", id="c1", evidence_ids=["e1"])],
        decisions=[Decision(text="d", id="d1", claim_ids=["c1"])],
        verifications=[
            _failed("c1", "claim"),
            VerificationResult(
                subject_id="c1",
                subject_kind="claim",
                check="hash",
                outcome="passed",
                id="v2",
            ),
        ],
    )
    save_state(world, state)
    assert unsupported_conclusions(world) == []


# Bug 2: freshness triggers ignored failed checks on claim, decision,
# and source subjects, so fresh support read as settled.
def test_freshness_flags_failed_claim_decision_and_source_checks():
    from world.freshness import reverification_triggers
    from world.handoff import Assumption

    base = {
        "objective": "o",
        "sources": [Source(reference="r", id="s1")],
        "evidence": [Evidence(claim="sup", id="e1", source_id="s1", observed_at=FRESH)],
        "claims": [Claim(text="c", id="c1", evidence_ids=["e1"])],
        "decisions": [Decision(text="d", id="d1", claim_ids=["c1"])],
        "assumptions": [Assumption(text="a", id="a1", validated_by="e1")],
    }
    for subject_id, kind in [("c1", "claim"), ("d1", "decision"), ("s1", "source")]:
        state = AgentState(**base, verifications=[_failed(subject_id, kind)])
        triggers = reverification_triggers(state, now=NOW)
        subjects = {(t["subject_kind"], t["subject_id"]) for t in triggers}
        assert subjects, (subject_id, kind)
        assert any("failed verification" in t["reason"] for t in triggers)
    # The assumption resting on source-failed evidence triggers too.
    state = AgentState(**base, verifications=[_failed("s1", "source")])
    subjects = {
        (t["subject_kind"], t["subject_id"])
        for t in reverification_triggers(state, now=NOW)
    }
    assert ("assumption", "a1") in subjects


# Bug 3: approve_decision blocked only failed evidence checks; a
# failed check on the decision, its claim, or its evidence source
# was approved over.
@pytest.mark.parametrize(
    "subject_id,kind", [("d1", "decision"), ("c1", "claim"), ("s1", "source")]
)
def test_approve_blocks_failed_basis_subjects(subject_id, kind):
    from world.research import approve_decision

    state = AgentState(
        objective="o",
        sources=[Source(reference="r", id="s1")],
        evidence=[Evidence(claim="sup", id="e1", source_id="s1")],
        claims=[Claim(text="c", id="c1", evidence_ids=["e1"])],
        decisions=[Decision(text="d", id="d1", status="proposed", claim_ids=["c1"])],
        verifications=[_failed(subject_id, kind)],
    )
    with pytest.raises(ValueError, match="failed verification"):
        approve_decision(state, "d1")


# Bug 4: validate_state let a verified claim rest on a failed claim
# or source check, and a validated assumption rest on challenged or
# failed-check evidence, while the verified-claim rule already
# rejected challenged or failed evidence support.
def test_validate_verified_claim_rejects_failed_claim_and_source_checks():
    from world.handoff import validate_state

    for subject_id, kind in [("c1", "claim"), ("s1", "source")]:
        state = AgentState(
            objective="o",
            sources=[Source(reference="r", id="s1")],
            evidence=[Evidence(claim="sup", id="e1", source_id="s1")],
            claims=[
                Claim(
                    text="c",
                    id="c1",
                    evidence_ids=["e1"],
                    verification="verified",
                )
            ],
            verifications=[_failed(subject_id, kind)],
        )
        with pytest.raises(ValueError, match="verified"):
            validate_state(state)


def test_validate_validated_assumption_rejects_challenged_or_failed_evidence():
    from world.handoff import Assumption, validate_state

    challenged = AgentState(
        objective="o",
        evidence=[
            Evidence(claim="sup", id="e1"),
            Evidence(claim="no", id="e2", stance="contradicts", challenges="e1"),
        ],
        assumptions=[
            Assumption(text="a", id="a1", status="validated", validated_by="e1")
        ],
    )
    with pytest.raises(ValueError, match="validated"):
        validate_state(challenged)
    for subject_id, kind in [("e1", "evidence"), ("s1", "source")]:
        failed = AgentState(
            objective="o",
            sources=[Source(reference="r", id="s1")],
            evidence=[Evidence(claim="sup", id="e1", source_id="s1")],
            assumptions=[
                Assumption(text="a", id="a1", status="validated", validated_by="e1")
            ],
            verifications=[_failed(subject_id, kind)],
        )
        with pytest.raises(ValueError, match="validated"):
            validate_state(failed)


# Bug 5: provenance flagged a decision for challenged, failed, or
# invalidated-assumption context evidence it cited alongside fresh
# support, while freshness (supporting stance only) read it settled.
def test_context_evidence_does_not_unsettle_supported_decision(world):
    from world.handoff import Assumption

    variants = [
        AgentState(
            objective="o",
            evidence=[
                Evidence(claim="sup", id="e1"),
                Evidence(claim="ctx", id="e2", stance="context"),
                Evidence(claim="no", id="e3", stance="contradicts", challenges="e2"),
            ],
            decisions=[Decision(text="d", id="d1", evidence_ids=["e1", "e2"])],
        ),
        AgentState(
            objective="o",
            evidence=[
                Evidence(claim="sup", id="e1"),
                Evidence(claim="ctx", id="e2", stance="context"),
            ],
            decisions=[Decision(text="d", id="d1", evidence_ids=["e1", "e2"])],
            verifications=[_failed("e2", "evidence")],
        ),
        AgentState(
            objective="o",
            evidence=[
                Evidence(claim="sup", id="e1"),
                Evidence(claim="ctx", id="e2", stance="context"),
            ],
            assumptions=[
                Assumption(text="a", id="a1", status="invalidated", validated_by="e2")
            ],
            decisions=[Decision(text="d", id="d1", evidence_ids=["e1", "e2"])],
        ),
    ]
    for index, state in enumerate(variants):
        save_state(world, state, note=f"variant {index}")
        assert unsupported_conclusions(world) == [], index


# Bug 6: impact omitted anonymous dependents (a claim, decision,
# assumption, task, artifact, or verification with no id resting on
# the queried entity), so the blast radius read as nothing affected.
def test_impact_includes_anonymous_dependents():
    from world.handoff import Artifact, Assumption, Task
    from world.impact import impact_of_claim, impact_of_evidence

    state = AgentState(
        objective="o",
        evidence=[Evidence(claim="sup", id="e1")],
        claims=[Claim(text="anon claim", evidence_ids=["e1"])],
        decisions=[Decision(text="anon decision", evidence_ids=["e1"])],
        assumptions=[Assumption(text="anon assumption", validated_by="e1")],
        verifications=[
            VerificationResult(
                subject_id="e1",
                subject_kind="evidence",
                check="hash",
                outcome="passed",
            )
        ],
    )
    impact = impact_of_evidence(state, "e1")
    assert [c.text for c in impact["claims"]] == ["anon claim"]
    assert [d.text for d in impact["decisions"]] == ["anon decision"]
    assert [a.text for a in impact["assumptions"]] == ["anon assumption"]
    assert [v.check for v in impact["verifications"]] == ["hash"]

    state = AgentState(
        objective="o",
        claims=[Claim(text="c", id="c1")],
        tasks=[
            Task(title="anon task", serves=["c1"]),
            Task(title="named task", id="t1", serves=["c1"]),
        ],
        artifacts=[Artifact(location="anon artifact", produced_by="t1")],
    )
    impact = impact_of_claim(state, "c1")
    assert [t.title for t in impact["tasks"]] == ["anon task", "named task"]
    assert [a.location for a in impact["artifacts"]] == ["anon artifact"]


# Bug 7: validate_dataset promised to never crash on shape, but a
# BenchTask mutated after construction (frozen dataclass, mutated
# via object.__setattr__) crashed it raw; dataset_fingerprint also
# fingerprinted such invalid datasets or crashed raw.
def test_validate_dataset_reports_mutated_shapes_without_crashing():
    from world.benchmarks import Bench, BenchTask, dataset_fingerprint, validate_dataset

    mutations = [
        ("bench", "handoff"),
        ("bench", None),
        ("task_id", 1),
        ("domain", 1),
        ("prompt", 1),
        ("stages", "ab"),
        ("stages", [1, 2]),
        ("stages", ("a", 1)),
        ("ground_truth", []),
        ("ground_truth", {"decisions": [1]}),
        ("ground_truth", {1: ["d1"]}),
        ("failure_injection", 1),
    ]
    for field_name, value in mutations:
        task = BenchTask("t1", Bench.HANDOFF, "d", "p", ("a",), {"decisions": ["d1"]})
        object.__setattr__(task, field_name, value)
        problems = validate_dataset([task])
        assert problems, (field_name, value)
        with pytest.raises((TypeError, ValueError)):
            dataset_fingerprint([task])


# Bug 8: lone surrogates passed packet_from_state, project_state,
# and render_packet_text (validate_state rejects them, the reading
# views did not), then crashed UTF-8 encoding of the packet a
# successor receives; content_hash_for raised a raw
# UnicodeEncodeError instead of a clean ValueError.
def test_surrogate_text_rejected_at_handoff_boundaries():
    from world.handoff import content_hash_for, project_state

    state = AgentState(objective="bad\ud800")
    with pytest.raises(ValueError, match="surrogate"):
        packet_from_state(state, state_version=1)
    with pytest.raises(ValueError, match="surrogate"):
        project_state(state)
    with pytest.raises(ValueError, match="surrogate"):
        render_packet_text({"objective": "bad\ud800"})
    with pytest.raises(ValueError, match="surrogate"):
        packet_from_state(
            AgentState(objective="o"), state_version=1, world_name="w\ud800"
        )
    with pytest.raises(ValueError, match="surrogate"):
        content_hash_for("bad\ud800")


# Bug 9: an assumption marked validated with no validating evidence
# (or only contradicting evidence) triggered nothing in freshness
# and appeared nowhere in the thesis challenge report.
def test_validated_assumption_without_support_is_flagged():
    from world.freshness import reverification_triggers
    from world.handoff import Assumption
    from world.research import thesis_challenge_report

    for evidence, validated_by in [
        ([], None),
        ([Evidence(claim="no", id="e1", stance="contradicts")], "e1"),
        ([Evidence(claim="ctx", id="e1", stance="context")], "e1"),
    ]:
        state = AgentState(
            objective="o",
            evidence=evidence,
            assumptions=[
                Assumption(
                    text="a", id="a1", status="validated", validated_by=validated_by
                )
            ],
        )
        triggers = reverification_triggers(state, now=NOW)
        assert [(t["subject_kind"], t["subject_id"]) for t in triggers] == [
            ("assumption", "a1")
        ]
        report = thesis_challenge_report(state)
        assert report["unsupported_assumptions"] == ["a1"]


# Bug 10: packet known_errors listed every failed verification ever
# recorded, including one a later passed re-verification cleared,
# while provenance and freshness treat it as settled.
def test_packet_known_errors_only_outstanding_failures():
    def state_with(verifications):
        return AgentState(
            objective="o",
            evidence=[Evidence(claim="sup", id="e1")],
            decisions=[Decision(text="d", id="d1", evidence_ids=["e1"])],
            verifications=verifications,
        )

    cleared = state_with(
        [
            _failed("e1", "evidence"),
            VerificationResult(
                subject_id="e1",
                subject_kind="evidence",
                check="hash",
                outcome="passed",
                id="v2",
            ),
        ]
    )
    packet = packet_from_state(cleared, state_version=1)
    assert [
        e for e in packet["known_errors"] if e["kind"] == "failed_verification"
    ] == []
    # A pass on a different check does not clear the failure.
    other_check = state_with(
        [
            _failed("e1", "evidence"),
            VerificationResult(
                subject_id="e1",
                subject_kind="evidence",
                check="linkage",
                outcome="passed",
                id="v2",
            ),
        ]
    )
    packet = packet_from_state(other_check, state_version=1)
    failed = [e for e in packet["known_errors"] if e["kind"] == "failed_verification"]
    assert [e["id"] for e in failed] == ["v1"]


# Bug 11: importing an empty transcript returned success without
# validating the existing bucket, so a corrupt planted bucket read
# as a clean no-op import.
def test_import_empty_transcript_validates_existing_bucket(world):
    from world.producers.transcript import import_transcript

    world.update({"transcript": "corrupt"}, actor="a", note="plant")
    with pytest.raises(TypeError, match="transcript bucket"):
        import_transcript(world, "")
    with pytest.raises(TypeError, match="transcript bucket"):
        import_transcript(world, "   \n  ")


# Bug 12: a whitespace-padded verification check name (" hash ")
# was a different check from "hash", so a padded pass never cleared
# the failure it claimed to re-verify.
def test_verification_check_name_must_not_be_padded():
    with pytest.raises(ValueError, match="check"):
        VerificationResult(
            subject_id="e1",
            subject_kind="evidence",
            check=" hash ",
            outcome="passed",
        )


# Bug 13: rendered reverification triggers dropped the evidence,
# missing-evidence, and decision ids the JSON packet carries, so a
# text successor could not see what to re-verify or what rests on it.
def test_render_triggers_carry_evidence_missing_and_decision_ids():
    packet = {
        "objective": "o",
        "reverification_triggers": [
            {
                "subject_kind": "claim",
                "subject_id": "c1",
                "reason": "supporting evidence missing",
                "evidence_ids": ["e1"],
                "missing_evidence_ids": ["e9"],
                "decision_ids": ["d1", "d2"],
            },
            {
                "subject_kind": "assumption",
                "subject_id": "a1",
                "reason": "validating evidence challenged",
                "evidence_ids": ["e2"],
                "challenged_by": "e3",
                "decision_ids": [],
            },
        ],
    }
    text = render_packet_text(packet)
    assert "(evidence: e1)" in text
    assert "(missing evidence: e9)" in text
    assert "(decisions: d1, d2)" in text
    assert "(challenged by: e3)" in text
    # Malformed id lists in a hand-built packet fail cleanly.
    bad = {
        "objective": "o",
        "reverification_triggers": [
            {
                "subject_kind": "claim",
                "subject_id": "c1",
                "reason": "x",
                "evidence_ids": "e1",
            }
        ],
    }
    with pytest.raises(TypeError, match="evidence_ids"):
        render_packet_text(bad)


# Bug 14: packet next_action named a blank-titled actionable task,
# sending the successor at an empty instruction while real work sat
# behind it (blank next_actions entries were already skipped).
def test_packet_next_action_skips_blank_task_titles():
    from world.handoff import Task

    state = AgentState(
        objective="o",
        tasks=[Task(title="  ", id="t1"), Task(title="real work", id="t2")],
    )
    assert packet_from_state(state, state_version=1)["next_action"] == "real work"
    only_blank = AgentState(objective="o", tasks=[Task(title=" ", id="t1")])
    assert packet_from_state(only_blank, state_version=1)["next_action"] is None


def test_challenge_demotes_validated_assumption_to_stale():
    from world.handoff import Assumption, Evidence
    from world.impact import challenge_evidence

    state = AgentState(
        objective="o",
        evidence=[Evidence("x", id="E1")],
        assumptions=[Assumption("a", id="A1", status="validated", validated_by="E1")],
    )
    out, _impact = challenge_evidence(
        state, "E1", challenge=Evidence("not x", id="E2", stance="contradicts")
    )
    assert out.assumptions[0].status == "stale"
    assert state.assumptions[0].status == "validated"
