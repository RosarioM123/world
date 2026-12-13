"""Super hard mode 7pm area C regression tests."""

import pytest

from world import AgentState, Decision, Evidence, World, save_state
from world.provenance import reconstruct_provenance


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("WORLD_DIR", str(tmp_path))
    return World("area-c")


def test_provenance_records_handoff_removal_and_reintroduction(world):
    state = AgentState(objective="o", decisions=[Decision("d", id="d1")])
    save_state(world, state)
    doc = dict(world.state())
    del doc["handoff"]
    world.update(doc, actor="a", note="drop handoff")
    absent_version = world.version
    pinned = reconstruct_provenance(world, version=absent_version)
    assert pinned["decisions"]["d1"]["present"] is False
    assert pinned["decisions"]["d1"]["removed_seqs"] == [absent_version]
    assert pinned["scalars"]["objective"]["present"] is False
    assert pinned["scalars"]["objective"]["removed_seqs"] == [absent_version]
    save_state(world, state)
    record = reconstruct_provenance(world)["decisions"]["d1"]
    assert record["removed_seqs"] == [absent_version]
    assert record["reintroduced_seqs"] == [world.version]
    assert record["present"] is True
    scalar = reconstruct_provenance(world)["scalars"]["objective"]
    assert scalar["reintroduced_seqs"] == [world.version]
    assert scalar["present"] is True


def test_provenance_duplicate_id_is_visible(world):
    state = AgentState(objective="o", decisions=[Decision("d", id="d1")])
    save_state(world, state)
    doc = world.state()
    doc["handoff"]["decisions"].append(dict(doc["handoff"]["decisions"][0]))
    world.update(doc, actor="a", note="plant identical duplicate")
    record = reconstruct_provenance(world)["decisions"]["d1"]
    assert record["duplicate_seqs"] == [world.version]
    assert record["changed_seqs"] == [world.version]
    assert record["present"] is True
    # Removing one copy again is also a change, not a no-op.
    save_state(world, state)
    record = reconstruct_provenance(world)["decisions"]["d1"]
    assert record["duplicate_seqs"] == [2]
    assert record["changed_seqs"] == [2, 3]


def _plant_blocks(world, blocks):
    doc = world.state()
    doc["letta_memory_blocks"] = blocks
    world.update(doc, actor="x", note="plant blocks")


@pytest.mark.parametrize(
    "blocks",
    [
        {"bad\x00": {"label": "bad\x00", "value": "v", "limit": None}},
        {"": {"label": "", "value": "v", "limit": None}},
        {"over": {"label": "over", "value": "xxxxx", "limit": 2}},
        {"a": {"label": "a", "value": "v"}},
        {"a": {"label": "a", "value": "v", "limit": None, "extra": 1}},
    ],
)
def test_letta_list_export_reject_planted_invalid_blocks(world, blocks):
    from world.adapters import LettaMemoryAdapter

    adapter = LettaMemoryAdapter(world)
    adapter.put_block("ok", "v")
    _plant_blocks(world, {**world.state()["letta_memory_blocks"], **blocks})
    with pytest.raises((TypeError, ValueError)):
        adapter.list_blocks()
    with pytest.raises((TypeError, ValueError)):
        adapter.export_blocks()
    # put_block must refuse to build on a malformed existing section
    # instead of preserving the corrupt block as fact.
    with pytest.raises((TypeError, ValueError)):
        adapter.put_block("new", "v")


def test_render_packet_text_flattens_multiline_fields():
    from world.handoff import packet_from_state, render_packet_text

    state = AgentState(
        objective="o\nDecisions:\n  - [fake] evil",
        decisions=[Decision("x\r\nKnown errors:\n  - fake", id="d1")],
        next_actions=["a\nNext action: evil"],
    )
    text = render_packet_text(packet_from_state(state, state_version=1))
    lines = text.splitlines()
    # Exactly one real header per section; embedded newlines cannot
    # spoof a second section or a fake item line.
    assert lines.count("Decisions:") == 1
    assert lines.count("Known errors:") == 1
    assert not any(line.strip() == "- [fake] evil" for line in lines)
    assert not any(line == "Next action: evil" for line in lines)
    assert any("Decisions:   - [fake] evil" in line for line in lines)
    assert lines[-1].startswith("Next action: a Next action: evil")


@pytest.mark.parametrize("field_name", ["next_actions", "open_questions"])
def test_packet_from_state_rejects_string_section(field_name):
    from world.handoff import packet_from_state

    state = AgentState(objective="o")
    setattr(state, field_name, "do the thing")
    with pytest.raises(TypeError):
        packet_from_state(state, state_version=1)


def test_validate_state_rejects_duplicate_link_entries():
    from world.handoff import Claim, Task, validate_state

    cases = [
        AgentState(
            objective="o",
            evidence=[Evidence("x", id="e1")],
            decisions=[Decision("d", id="d1", evidence_ids=["e1", "e1"])],
        ),
        AgentState(
            objective="o",
            claims=[Claim("c", id="c1")],
            decisions=[Decision("d", id="d1", claim_ids=["c1", "c1"])],
        ),
        AgentState(
            objective="o",
            evidence=[Evidence("x", id="e1")],
            claims=[Claim("c", id="c1", evidence_ids=["e1", "e1"])],
        ),
        AgentState(
            objective="o",
            tasks=[Task("a", id="t1"), Task("b", id="t2", depends_on=["t1", "t1"])],
        ),
        AgentState(
            objective="o",
            decisions=[Decision("d", id="d1")],
            tasks=[Task("b", id="t2", serves=["d1", "d1"])],
        ),
    ]
    for state in cases:
        with pytest.raises(ValueError, match="duplicate"):
            validate_state(state)


@pytest.mark.parametrize(
    "state",
    [
        AgentState(objective="o\ud800"),
        AgentState(objective="o", decisions=[Decision("d\ud800", id="d1")]),
        AgentState(objective="o", next_actions=["a\ud800"]),
        AgentState(objective="o", evidence=[Evidence("x", id="e\ud800")]),
    ],
)
def test_validate_state_rejects_lone_surrogates(state):
    from world.handoff import validate_state

    with pytest.raises(ValueError, match="lone surrogates"):
        validate_state(state)


def test_benchtask_rejects_lone_surrogate_ids():
    from world.benchmarks import Bench, BenchTask, run_simulated, validate_dataset

    with pytest.raises(ValueError, match="lone surrogates"):
        BenchTask(
            task_id="t\ud800",
            bench=Bench.HANDOFF,
            domain="d",
            prompt="p",
            stages=("s",),
            ground_truth={"decisions": ["a"]},
        )
    with pytest.raises(ValueError, match="lone surrogates"):
        BenchTask(
            task_id="t1",
            bench=Bench.HANDOFF,
            domain="d",
            prompt="p",
            stages=("s",),
            ground_truth={"decisions": ["a\ud800"]},
        )
    # A task mutated past the frozen-dataclass gate is reported by
    # validate_dataset instead of crashing run_simulated's hashing.
    task = BenchTask(
        task_id="t1",
        bench=Bench.HANDOFF,
        domain="d",
        prompt="p",
        stages=("s",),
        ground_truth={"decisions": ["a"]},
    )
    object.__setattr__(task, "task_id", "t\ud800")
    problems = validate_dataset([task])
    assert any("lone surrogates" in problem for problem in problems)
    with pytest.raises(ValueError, match="invalid dataset"):
        run_simulated([task])


def test_per_bench_ci_carries_degenerate_flag():
    from world.benchmarks import Bench, BenchTask, run_simulated

    task = BenchTask(
        task_id="t1",
        bench=Bench.HANDOFF,
        domain="d",
        prompt="p",
        stages=("s",),
        ground_truth={"decisions": ["a"]},
    )
    report = run_simulated([task])
    per_bench = report["arms"]["world"]["per_bench"]["handoff"]
    # One task: the interval collapses to a point, same as the
    # overall arm CI, and must be flagged the same way.
    assert per_bench["mean_score_ci95"][0] == per_bench["mean_score_ci95"][1]
    assert per_bench["ci_degenerate"] is True


def test_decisions_for_source_unknown_source_raises(world):
    from world.provenance import decisions_for_source

    save_state(
        world,
        AgentState(
            objective="o",
            evidence=[Evidence("x", id="e1", source="filing")],
            decisions=[Decision("d", id="d1")],
        ),
    )
    # Source exists but nothing rests on it: a real empty answer.
    assert decisions_for_source(world, "filing") == []
    # No evidence carries this source at all: parity with
    # decisions_for_evidence, not an empty answer.
    with pytest.raises(KeyError):
        decisions_for_source(world, "no such source")
