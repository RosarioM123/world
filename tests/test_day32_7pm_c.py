"""Day 32 19:00 probe C regressions (adapters/saver/handoff)."""

import pytest

from world import World


def _saver(tmp_path):
    pytest.importorskip("langgraph")
    from world.langgraph_saver import WorldCheckpointSaver

    return WorldCheckpointSaver(World("saver", dir=tmp_path))


def _cfg(thread="abc", checkpoint_id="cp1"):
    return {"configurable": {"thread_id": thread, "checkpoint_id": checkpoint_id}}


def test_saver_prune_rejects_bare_string(tmp_path):
    saver = _saver(tmp_path)
    with pytest.raises(TypeError):
        saver.prune("abc")
    with pytest.raises(TypeError):
        saver.delete_for_runs("abc")


def test_saver_put_writes_rejects_dict_and_string_writes(tmp_path):
    saver = _saver(tmp_path)
    saver.put(_cfg(), {"id": "cp1", "channel_values": {}}, {}, {})
    with pytest.raises(TypeError):
        saver.put_writes(_cfg(), [{"chanA": 1, "chanB": 2}], "task1")
    with pytest.raises(TypeError):
        saver.put_writes(_cfg(), ["xy"], "task1")
    with pytest.raises(TypeError):
        saver.put_writes(_cfg(), "xy", "task1")


def test_saver_list_validates_eagerly(tmp_path):
    saver = _saver(tmp_path)
    with pytest.raises((TypeError, ValueError)):
        saver.list(None, limit=-1)


def test_saver_put_rejects_non_dict_metadata_and_checkpoint(tmp_path):
    saver = _saver(tmp_path)
    with pytest.raises(TypeError):
        saver.put(_cfg(), {"id": "cp1"}, [("source", "input")], {})
    with pytest.raises(TypeError):
        saver.put(_cfg(), [("id", "cp1")], {}, {})


def test_bootstrap_ci_rounding_never_excludes_mean():
    from world.benchmarks import bootstrap_mean_ci, paired_bootstrap_diff

    values = [0.1234567890123, 0.1234567890124]
    lo, hi = bootstrap_mean_ci(values)
    mean = sum(values) / len(values)
    assert lo <= mean <= hi
    assert lo < hi
    lo, hi = bootstrap_mean_ci([0.0, 1e-13])
    assert hi > 0.0
    lo, hi = paired_bootstrap_diff([0.5, 0.5 + 1e-13], [0.5, 0.5])
    assert hi >= 5e-14


def test_freshness_dangling_source_triggers():
    from datetime import UTC, datetime

    from world.freshness import reverification_triggers
    from world.handoff import AgentState, Claim, Evidence

    state = AgentState(
        objective="diligence",
        claims=[Claim(text="x", id="c1", evidence_ids=["e1"])],
        evidence=[
            Evidence(
                claim="filing",
                id="e1",
                stance="supports",
                source_id="ghost",
                observed_at="2026-12-13T00:00:00+00:00",
            )
        ],
    )
    triggers = reverification_triggers(
        state, now=datetime(2026, 12, 13, 1, tzinfo=UTC)
    )
    assert triggers and "source" in triggers[0]["reason"]
