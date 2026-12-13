"""Day 32 10am C: verified-claim gate, actor/id hygiene, depth caps."""

from __future__ import annotations

import pytest

from world.adapters import LangGraphCheckpointer, LettaMemoryAdapter
from world.benchmarks import (
    Bench,
    BenchTask,
    bootstrap_mean_ci,
    score_evidence,
    score_handoff,
    score_recovery,
    validate_dataset,
)
from world.core import World
from world.handoff import (
    AgentState,
    Claim,
    Decision,
    Evidence,
    VerificationResult,
    packet_from_state,
    project_state,
    save_state,
    validate_state,
)
from world.producers.transcript import import_transcript


def _verified_state(**overrides):
    base = {
        "objective": "o",
        "evidence": [Evidence(claim="sup", id="e1")],
        "claims": [
            Claim(
                text="c",
                id="c1",
                status="asserted",
                verification="verified",
                evidence_ids=["e1"],
            )
        ],
    }
    base.update(overrides)
    return AgentState(**base)


# Bug 1: verified claim with challenged or failed-verification support.
def test_verified_claim_rejects_directly_challenged_support():
    state = _verified_state(
        evidence=[
            Evidence(claim="sup", id="e1"),
            Evidence(claim="con", id="e2", stance="contradicts", challenges="e1"),
        ]
    )
    with pytest.raises(ValueError, match="verified"):
        validate_state(state)


def test_verified_claim_rejects_failed_verification_support():
    state = _verified_state(
        verifications=[
            VerificationResult(
                subject_id="e1",
                subject_kind="evidence",
                check="hash",
                outcome="failed",
                id="v1",
            )
        ]
    )
    with pytest.raises(ValueError, match="verified"):
        validate_state(state)


def test_verified_claim_allows_cleared_failure_and_plain_contradictor():
    # A later pass on the same check clears the failure, and a
    # contradicts item cited alongside support (no challenges target)
    # does not by itself invalidate the mark.
    state = _verified_state(
        evidence=[
            Evidence(claim="sup", id="e1"),
            Evidence(claim="con", id="e2", stance="contradicts"),
        ],
        claims=[
            Claim(
                text="c",
                id="c1",
                verification="verified",
                evidence_ids=["e1", "e2"],
            )
        ],
        verifications=[
            VerificationResult(
                subject_id="e1", subject_kind="evidence", check="hash",
                outcome="failed", id="v1",
            ),
            VerificationResult(
                subject_id="e1", subject_kind="evidence", check="hash",
                outcome="passed", id="v2",
            ),
        ],
    )
    validate_state(state)


# Bug 2: empty or blank verification check name.
@pytest.mark.parametrize("check", ["", " ", "\t\n"])
def test_verification_result_rejects_blank_check(check):
    with pytest.raises(ValueError, match="check"):
        VerificationResult(
            subject_id="e1", subject_kind="evidence", check=check, outcome="failed"
        )


def test_validate_state_rejects_mutated_blank_check():
    state = AgentState(
        objective="o",
        evidence=[Evidence(claim="x", id="e1")],
        verifications=[
            VerificationResult(
                subject_id="e1", subject_kind="evidence", check="hash",
                outcome="failed", id="v1",
            )
        ],
    )
    state.verifications[0].check = ""
    with pytest.raises(ValueError, match="check"):
        validate_state(state)


# Bug 3: project_state must not erase an anonymous challenger target.
def test_project_state_preserves_anonymous_challenger_closure():
    state = AgentState(
        objective="o",
        evidence=[
            Evidence(claim="sup", id="e1"),
            Evidence(claim="con", id="", stance="contradicts", challenges="e1"),
        ],
    )
    projected = project_state(state)
    by_id = {e.id: e for e in projected.evidence}
    assert "e1" in by_id
    challengers = [e for e in projected.evidence if e.stance == "contradicts"]
    assert len(challengers) == 1
    assert challengers[0].challenges == "e1"


# Bug 4: Letta delete_block refuses to build on a corrupt section.
def test_letta_delete_block_validates_section(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    world = World("letta-delete-corrupt")
    adapter = LettaMemoryAdapter(world)
    adapter.put_block("good", "v")
    doc, version = world.read()
    doc["letta_memory_blocks"]["bad"] = {
        "label": "bad",
        "value": "toolong",
        "limit": 1,
    }
    world.update(doc, actor="x", note="plant", expected_version=version)
    with pytest.raises((TypeError, ValueError), match="malformed"):
        adapter.delete_block("good")
    assert "good" in world.state()["letta_memory_blocks"]


# Bug 5: deeply nested checkpoint payload is a clean ValueError.
def test_checkpointer_deep_payload_clean_value_error(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    checkpointer = LangGraphCheckpointer(World("deep-checkpoint"))
    payload = {"id": "c1"}
    cursor = payload
    for _ in range(3000):
        cursor["x"] = {}
        cursor = cursor["x"]
    with pytest.raises(ValueError, match="deep"):
        checkpointer.put({"configurable": {"thread_id": "t"}}, payload)


# Bug 6: huge ints in benchmark statistics are clean ValueErrors.
def test_bootstrap_huge_int_value_clean_value_error():
    with pytest.raises(ValueError):
        bootstrap_mean_ci([10**400, 0.5])


def test_score_recovery_huge_duplicates_clean_value_error():
    with pytest.raises(ValueError):
        score_recovery(completed={"a"}, expected={"a"}, duplicates=10**400)


# Bug 7: scoring id sets reject padded/surrogate, NFC identity matches.
@pytest.mark.parametrize("bad", [" d1 ", "bad\ud800"])
def test_score_handoff_rejects_padded_or_surrogate_ids(bad):
    with pytest.raises(ValueError):
        score_handoff({bad}, {bad})


def test_score_handoff_nfc_equivalents_match():
    score = score_handoff({"caf\u00e9"}, {"cafe\u0301"})
    assert score["f1"] == 1.0
    assert score["hallucinated"] == []
    assert score["lost"] == []


def test_score_evidence_nfc_equivalents_match():
    score = score_evidence({"cafe\u0301"}, {"caf\u00e9"})
    assert score["f1"] == 1.0
    assert score["unsupported"] == []


# Bug 8: BenchTask surrogate checks cover prompt/domain/stages/gt keys.
@pytest.mark.parametrize(
    "overrides",
    [
        {"prompt": "bad\ud800"},
        {"domain": "bad\ud800"},
        {"stages": ("bad\ud800",)},
        {"ground_truth": {"decisions": ["d1"], "bad\ud800": ["x"]}},
    ],
)
def test_benchtask_rejects_surrogate_text_fields(overrides):
    base = {
        "task_id": "t1",
        "bench": Bench.HANDOFF,
        "domain": "d",
        "prompt": "p",
        "stages": ("s",),
        "ground_truth": {"decisions": ["d1"]},
    }
    base.update(overrides)
    with pytest.raises(ValueError, match="surrogate"):
        BenchTask(**base)


def test_validate_dataset_flags_mutated_surrogate_prompt():
    task = BenchTask(
        task_id="t1",
        bench=Bench.HANDOFF,
        domain="d",
        prompt="p",
        stages=("s",),
        ground_truth={"decisions": ["d1"]},
    )
    object.__setattr__(task, "prompt", "bad\ud800")
    problems = validate_dataset([task])
    assert any("surrogate" in problem for problem in problems)


# Bug 9: actor validation gaps.
@pytest.mark.parametrize("actor", ["", " ", "\x00", "a\x00b"])
def test_import_transcript_rejects_bad_actor(tmp_path, monkeypatch, actor):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    world = World("transcript-actor")
    with pytest.raises(ValueError, match="actor"):
        import_transcript(world, "Alice: Decision: ship it.\n", actor=actor)


@pytest.mark.parametrize("actor", ["", " ", "\x00", "a\x00b"])
def test_adapter_rejects_bad_actor(tmp_path, monkeypatch, actor):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="actor"):
        LangGraphCheckpointer(World("adapter-actor"), actor=actor)
    with pytest.raises(ValueError, match="actor"):
        LettaMemoryAdapter(World("adapter-actor-2"), actor=actor)


@pytest.mark.parametrize("actor", ["", " ", "\x00", "a\x00b"])
def test_save_state_rejects_bad_actor(tmp_path, monkeypatch, actor):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    world = World("save-actor")
    with pytest.raises(ValueError, match="actor"):
        save_state(world, AgentState(objective="o"), actor=actor)


# Bug 10: packet_from_state validates mutated scalar fields.
def test_packet_rejects_mutated_objective_type():
    state = AgentState(objective="o")
    state.objective = 456  # type: ignore[assignment]
    with pytest.raises(TypeError):
        packet_from_state(state, state_version=1)


def test_packet_rejects_mutated_decision_text_type():
    state = AgentState(objective="o", decisions=[Decision(text="d", id="d1")])
    state.decisions[0].text = 123  # type: ignore[assignment]
    with pytest.raises(TypeError):
        packet_from_state(state, state_version=1)


def test_packet_rejects_mutated_evidence_stance():
    state = AgentState(objective="o", evidence=[Evidence(claim="x", id="e1")])
    state.evidence[0].stance = "bogus"
    with pytest.raises(ValueError, match="stance"):
        packet_from_state(state, state_version=1)
