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
        decisions=[Decision(text="d", id="d1", status="proposed", evidence_ids=["e1"])],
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
                VerificationResult(
                    "a1", "content_hash", "passed", id="v1", subject_kind="artifact"
                ),
                VerificationResult(
                    "a1", "content_hash", "failed", id="v1", subject_kind="artifact"
                ),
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


def test_render_escapes_invisible_format_characters():
    from world.handoff import Claim, packet_from_state, render_packet_text

    state = AgentState(
        objective="o",
        evidence=[
            Evidence("audited", id="e1", source="audit", observed_at=FRESH),
            Evidence("unaudited", id="e1\u200b", source="blog", observed_at=FRESH),
            Evidence("joined", id="e2\u2060", source="blog", observed_at=FRESH),
            Evidence("bom", id="e3\ufeff", source="blog", observed_at=FRESH),
        ],
        claims=[Claim("x", id="c1", evidence_ids=["e1\u200b"])],
    )
    text = render_packet_text(packet_from_state(state, state_version=1, now=NOW))
    for raw in ("\u200b", "\u2060", "\ufeff"):
        assert raw not in text
    assert "e1\\u200b" in text
    assert "e2\\u2060" in text
    assert "e3\\ufeff" in text


def test_render_free_text_cannot_spoof_evidence_link():
    from world.handoff import packet_from_state, render_packet_text

    real = AgentState(
        objective="o",
        evidence=[Evidence("x", id="e1", observed_at=FRESH)],
        decisions=[
            Decision(
                "ship",
                id="d1",
                status="proposed",
                rationale="because",
                evidence_ids=["e1"],
            )
        ],
    )
    fake = AgentState(
        objective="o",
        evidence=[Evidence("x", id="e1", observed_at=FRESH)],
        decisions=[
            Decision(
                "ship", id="d1", status="proposed", rationale="because (evidence: e1)"
            )
        ],
    )
    real_text = render_packet_text(packet_from_state(real, state_version=1, now=NOW))
    fake_text = render_packet_text(packet_from_state(fake, state_version=1, now=NOW))
    assert real_text != fake_text
    assert "(evidence: e1)" in real_text
    assert "(evidence: e1)" not in fake_text


def test_projected_packet_is_marked_with_manifest(tmp_path):
    from world.core import World
    from world.handoff import continuation_packet, render_packet_text, save_state

    rich = AgentState(
        objective="o",
        evidence=[Evidence("old basis", id="e-old")],
        decisions=[
            Decision(
                "old",
                id="d1",
                status="superseded",
                rationale="secret reason",
                evidence_ids=["e-old"],
            ),
            Decision("new", id="d2", supersedes="d1"),
        ],
        verifications=[
            VerificationResult(
                "e-old",
                "content_hash",
                "failed",
                id="v1",
                subject_kind="evidence",
                detail="hash mismatch",
            )
        ],
    )
    plain = AgentState(
        objective="o",
        decisions=[
            Decision("old", id="d1", status="superseded"),
            Decision("new", id="d2", supersedes="d1"),
        ],
    )
    w_rich = World("rich", dir=str(tmp_path / "rich"))
    w_plain = World("rich", dir=str(tmp_path / "plain"))
    save_state(w_rich, rich)
    save_state(w_plain, plain)
    full = continuation_packet(w_rich)
    projected = continuation_packet(w_rich, projected=True)
    plain_packet = continuation_packet(w_plain)
    assert full["projected"] is False
    assert full["projection"] is None
    assert projected["projected"] is True
    assert projected != plain_packet
    manifest = projected["projection"]
    assert manifest["compacted"]["decisions"] == ["d1"]
    assert manifest["dropped_evidence_ids"] == ["e-old"]
    assert [v["id"] for v in manifest["dropped_failed_verifications"]] == ["v1"]
    # The failed verification must not vanish from known errors.
    assert any(
        e["kind"] == "failed_verification" and e["id"] == "v1"
        for e in projected["known_errors"]
    )
    text = render_packet_text(projected)
    assert "projected" in text
    assert "v1" in text
    assert "full state" in render_packet_text(full)


def test_render_carries_provenance_hashes_dates_attribution():
    from world.handoff import (
        Artifact,
        Claim,
        Source,
        content_hash_for,
        packet_from_state,
        render_packet_text,
    )

    source_hash = content_hash_for("abc")
    artifact_hash = content_hash_for("model")
    state = AgentState(
        objective="o",
        sources=[
            Source(
                "ref",
                id="s1",
                content_hash=source_hash,
                retrieved_by="alice",
                retrieved_at="2026-01-02T03:04:05+00:00",
            )
        ],
        evidence=[
            Evidence(
                "x",
                id="e1",
                source="ref",
                source_id="s1",
                observed_at="2020-01-01T00:00:00+00:00",
                valid_until="2020-06-01T00:00:00+00:00",
            )
        ],
        claims=[
            Claim(
                "x",
                id="c1",
                evidence_ids=["e1"],
                asserted_by="bob",
                asserted_at="2026-02-03T04:05:06+00:00",
            )
        ],
        artifacts=[Artifact("model.xlsx", id="a1", content_hash=artifact_hash)],
        verifications=[
            VerificationResult(
                "c1",
                "linkage",
                "passed",
                id="v1",
                verified_by="carol",
                verified_at="2026-03-04T05:06:07+00:00",
            )
        ],
    )
    text = render_packet_text(packet_from_state(state, state_version=1, now=NOW))
    for needle in (
        source_hash,
        artifact_hash,
        "alice",
        "bob",
        "carol",
        "2026-01-02",
        "2020-01-01",
        "2020-06-01",
        "2026-02-03",
        "2026-03-04",
    ):
        assert needle in text, needle


def test_thesis_report_flags_validated_assumption_on_challenged_evidence():
    from world.handoff import Assumption

    state = AgentState(
        objective="o",
        decisions=[Decision(text="d", id="d1", status="accepted", evidence_ids=["e2"])],
        evidence=[
            Evidence(claim="x", id="e1", observed_at=FRESH),
            Evidence(claim="y", id="e2", observed_at=FRESH),
            Evidence(
                claim="no",
                id="e3",
                stance="contradicts",
                challenges="e1",
                observed_at=FRESH,
            ),
        ],
        assumptions=[
            Assumption(
                text="a",
                id="a1",
                confidence="high",
                status="validated",
                validated_by="e1",
            )
        ],
    )
    report = thesis_challenge_report(state)
    assert report["challenged_assumptions"] == ["a1"]


def test_state_diff_diffs_handoff_removal_and_addition(tmp_path):
    from world.core import World
    from world.handoff import save_state
    from world.provenance import state_diff

    world = World("w1", dir=str(tmp_path))
    world.update({"other": 0}, actor="a", note="no handoff yet")
    v0 = world.version
    save_state(
        world,
        AgentState(objective="o", decisions=[Decision(text="d", id="d1")]),
        actor="a",
        note="save",
    )
    v1 = world.version
    world.update({"other": 1}, actor="a", note="remove handoff")
    v2 = world.version
    removed = state_diff(world, v1, v2)
    assert [d["id"] for d in removed["decisions"]["removed"]] == ["d1"]
    assert removed["scalars"]["objective"] == {
        "before": "o",
        "after": "",
        "changed": True,
    }
    added = state_diff(world, v0, v1)
    assert [d["id"] for d in added["decisions"]["added"]] == ["d1"]
    assert added["scalars"]["objective"]["before"] == ""
    with pytest.raises(KeyError):
        state_diff(world, v1, 99)


def test_impact_rejects_duplicate_claim_ids():
    from world.handoff import Claim
    from world.impact import dependency_graph, impact_of_evidence

    state = AgentState(
        objective="o",
        evidence=[Evidence(claim="x", id="e1"), Evidence(claim="y", id="e2")],
        claims=[
            Claim(text="cites e1", id="c1", evidence_ids=["e1"]),
            Claim(text="cites e2 only", id="c1", evidence_ids=["e2"]),
        ],
    )
    with pytest.raises(ValueError, match="duplicate claim id"):
        impact_of_evidence(state, "e1")
    with pytest.raises(ValueError, match="duplicate claim id"):
        dependency_graph(state)


def _legacy_checkpoint_world(tmp_path, name):
    from world.core import World

    world = World(name, dir=str(tmp_path / name))
    world.update(
        {
            "langgraph_checkpoints": {
                "t": [
                    {"checkpoint": {"id": "a", "v": 1}, "metadata": {}},
                    {"checkpoint": {"id": "b", "v": 2}, "metadata": {}},
                ]
            }
        },
        actor="planter",
        note="legacy",
    )
    return world


def _checkpoint_config(checkpoint_id=None):
    configurable = {"thread_id": "t"}
    if checkpoint_id:
        configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


def test_legacy_checkpoint_parent_survives_identical_reput(tmp_path):
    from world.adapters import LangGraphCheckpointer

    world = _legacy_checkpoint_world(tmp_path, "legacy-reput")
    checkpointer = LangGraphCheckpointer(world)
    parent = checkpointer.get_tuple(_checkpoint_config("b"))["parent_config"]
    assert parent["configurable"]["checkpoint_id"] == "a"
    version = world.version
    checkpointer.put(_checkpoint_config(), {"id": "b", "v": 2})
    assert world.version == version
    parent = checkpointer.get_tuple(_checkpoint_config("b"))["parent_config"]
    assert parent["configurable"]["checkpoint_id"] == "a"


def test_legacy_checkpoint_parent_blocks_cycle_reput(tmp_path):
    from world.adapters import LangGraphCheckpointer

    world = _legacy_checkpoint_world(tmp_path, "legacy-cycle")
    checkpointer = LangGraphCheckpointer(world)
    version = world.version
    with pytest.raises(ValueError, match="cycle"):
        checkpointer.put(_checkpoint_config("b"), {"id": "a", "v": 1})
    assert world.version == version
    assert checkpointer.get_tuple(_checkpoint_config())["checkpoint"]["id"] == "b"


def test_checkpoint_list_is_a_consistent_snapshot(tmp_path):
    from world.adapters import LangGraphCheckpointer
    from world.core import World

    world = World("w", dir=str(tmp_path))
    checkpointer = LangGraphCheckpointer(world)
    checkpointer.put(_checkpoint_config(), {"id": "a"})
    listed_thread = checkpointer.list(_checkpoint_config())
    listed_all = checkpointer.list(None)
    checkpointer.put(_checkpoint_config(), {"id": "b"})
    checkpointer.put({"configurable": {"thread_id": "new"}}, {"id": "z"})
    assert [x["checkpoint"]["id"] for x in listed_thread] == ["a"]
    assert [
        (x["config"]["configurable"]["thread_id"], x["checkpoint"]["id"])
        for x in listed_all
    ] == [("t", "a")]


def test_transcript_restore_order_with_duplicate_line(tmp_path):
    from world.core import World
    from world.producers.transcript import import_transcript

    world = World("w", dir=str(tmp_path))
    text = (
        "Alice: Decision: we will ship it.\n"
        "Alice: Decision: we will hire two engineers.\n"
        "Alice: Decision: we will ship it.\n"
    )
    import_transcript(world, text, actor="imp")
    state = world.state()
    state["transcript"]["decisions"].pop(0)
    world.update(state, actor="editor", note="delete first")
    import_transcript(world, text, actor="imp")
    assert [e["text"] for e in world.state()["transcript"]["decisions"]] == [
        "we will ship it.",
        "we will hire two engineers.",
        "we will ship it.",
    ]


def test_transcript_presence_is_per_transcript_and_note_counts_added(tmp_path):
    from world.core import World
    from world.producers.transcript import import_transcript

    world = World("w", dir=str(tmp_path))
    import_transcript(world, "Alice: Decision: we will ship it.\n", actor="imp1")
    import_transcript(
        world,
        "Alice: Decision: we will ship it.\nBob: Note: budget approved.\n",
        actor="imp2",
    )
    state = world.state()["transcript"]
    # The same line in a different transcript is a distinct
    # recorded occurrence, not already present.
    assert len(state["decisions"]) == 2
    assert len(state["notes"]) == 1
    assert [h["note"] for h in world.history()] == [
        "transcript import: 1 items",
        "transcript import: 2 items",
    ]
    # Re-importing the same transcript stays a no-op.
    version = world.version
    import_transcript(
        world,
        "Alice: Decision: we will ship it.\nBob: Note: budget approved.\n",
        actor="imp2",
    )
    assert world.version == version
    # A partial restore notes only the items actually added.
    doc = world.state()
    doc["transcript"]["notes"].pop(0)
    world.update(doc, actor="editor", note="delete note")
    import_transcript(
        world,
        "Alice: Decision: we will ship it.\nBob: Note: budget approved.\n",
        actor="imp2",
    )
    assert world.history()[-1]["note"] == "transcript import: 1 items"
    assert len(world.state()["transcript"]["notes"]) == 1
    assert len(world.state()["transcript"]["decisions"]) == 2


def test_benchmark_duplicate_scenario_unicode_canonical_equivalence():
    from world.benchmarks import Bench, BenchTask, run_simulated, validate_dataset

    composed, decomposed = "caf\u00e9", "cafe\u0301"
    t1 = BenchTask(
        "t1",
        Bench.HANDOFF,
        "research",
        f"Continue {composed} memo.",
        ("gather", "handoff"),
        {"decisions": [f"d-{composed}"]},
        "none",
    )
    t2 = BenchTask(
        "t2",
        Bench.HANDOFF,
        "finance",
        f"Continue {decomposed} memo.",
        ("gather", "handoff"),
        {"decisions": [f"d-{decomposed}"]},
        "none",
    )
    problems = validate_dataset([t1, t2])
    assert any("duplicate scenario" in p for p in problems), problems
    with pytest.raises(ValueError, match="duplicate scenario"):
        run_simulated([t1, t2], arms=("world",))
