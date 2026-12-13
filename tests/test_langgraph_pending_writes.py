"""Pending writes: the put_writes half of the checkpointer contract.

Real LangGraph (1.3.3, inspected 2026-12-13) stores intermediate
task writes against a checkpoint via put_writes and serves them
back as CheckpointTuple.pending_writes in writes_sort_key order
(task_path, task_id, idx), with special channels mapped to
negative indices (WRITES_IDX_MAP) and first-write-wins for
ordinary channels. The duck-typed adapter had no put_writes at
all, so a resumed graph would lose its pending task writes.
These tests pin the storage semantics in the duck layer; the
real-package conformance tests live in
tests/test_langgraph_conformance.py.
"""

import pytest

from world import World
from world.adapters import LangGraphCheckpointer


@pytest.fixture()
def saver(tmp_path):
    return LangGraphCheckpointer(World("pending", dir=tmp_path))


def _cfg(checkpoint_id=None, thread="t1"):
    configurable = {"thread_id": thread}
    if checkpoint_id:
        configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


def test_put_writes_served_as_pending_writes(saver):
    saver.put(_cfg(), {"id": "cp1"}, {})
    saver.put_writes(_cfg("cp1"), [("n", 2), ("log", ["x"])], task_id="task-a")
    got = saver.get_tuple(_cfg("cp1"))
    assert got["pending_writes"] == [["task-a", "n", 2], ["task-a", "log", ["x"]]]


def test_pending_writes_default_empty_and_listed(saver):
    saver.put(_cfg(), {"id": "cp1"}, {})
    assert saver.get_tuple(_cfg())["pending_writes"] == []
    saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="t")
    listed = list(saver.list(_cfg()))
    assert listed[0]["pending_writes"] == [["t", "n", 1]]


def test_pending_writes_sort_by_task_path_then_task_then_idx(saver):
    saver.put(_cfg(), {"id": "cp1"}, {})
    saver.put_writes(_cfg("cp1"), [("b", 1)], task_id="task-b", task_path="p2")
    saver.put_writes(
        _cfg("cp1"), [("a", 1), ("a2", 2)], task_id="task-a", task_path="p1"
    )
    saver.put_writes(_cfg("cp1"), [("c", 1)], task_id="task-c", task_path="p1")
    got = saver.get_tuple(_cfg("cp1"))["pending_writes"]
    assert [(w[0], w[1]) for w in got] == [
        ("task-a", "a"),
        ("task-a", "a2"),
        ("task-c", "c"),
        ("task-b", "b"),
    ]


def test_first_write_wins_for_ordinary_channel_retry(saver):
    # InMemorySaver: a retried task write at the same idx is kept
    # first-write-wins, so a duplicate execution cannot overwrite
    # the write the first attempt recorded.
    saver.put(_cfg(), {"id": "cp1"}, {})
    saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="task-a")
    saver.put_writes(_cfg("cp1"), [("n", 999)], task_id="task-a")
    assert saver.get_tuple(_cfg("cp1"))["pending_writes"] == [["task-a", "n", 1]]


def test_special_channel_write_can_be_overwritten(saver):
    # WRITES_IDX_MAP channels (negative idx) always overwrite:
    # a later __interrupt__ replaces the earlier one.
    saver.put(_cfg(), {"id": "cp1"}, {})
    saver.put_writes(_cfg("cp1"), [("__interrupt__", "first")], task_id="task-a")
    saver.put_writes(_cfg("cp1"), [("__interrupt__", "second")], task_id="task-a")
    assert saver.get_tuple(_cfg("cp1"))["pending_writes"] == [
        ["task-a", "__interrupt__", "second"]
    ]


def test_put_writes_before_checkpoint_lands_are_held(saver):
    # Real LangGraph saves checkpoints on a background executor:
    # put_writes for a checkpoint can arrive before its put
    # lands (observed against langgraph 1.3.3). InMemorySaver
    # holds such writes separately; refusing them breaks real
    # graph execution. Held writes serve once the checkpoint
    # exists and stay invisible before that.
    saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="task-a")
    assert saver.get_tuple(_cfg()) is None
    saver.put(_cfg(), {"id": "cp1"}, {})
    assert saver.get_tuple(_cfg("cp1"))["pending_writes"] == [["task-a", "n", 1]]


def test_put_writes_requires_checkpoint_id(saver):
    saver.put(_cfg(), {"id": "cp1"}, {})
    with pytest.raises(ValueError, match="checkpoint_id"):
        saver.put_writes(_cfg(), [("n", 1)], task_id="task-a")


def test_put_writes_validates_shape(saver):
    saver.put(_cfg(), {"id": "cp1"}, {})
    with pytest.raises(TypeError):
        saver.put_writes(_cfg("cp1"), "not-a-list", task_id="task-a")
    with pytest.raises(TypeError):
        saver.put_writes(_cfg("cp1"), [("only-one",)], task_id="task-a")
    with pytest.raises(TypeError):
        saver.put_writes(_cfg("cp1"), [(1, "x")], task_id="task-a")
    with pytest.raises(TypeError):
        saver.put_writes(_cfg("cp1"), [("n", object())], task_id="task-a")
    with pytest.raises((TypeError, ValueError)):
        saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="")
    with pytest.raises(TypeError):
        saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="t", task_path=3)


def test_put_writes_empty_is_noop_no_ledger_version(saver, tmp_path):
    saver.put(_cfg(), {"id": "cp1"}, {})
    world = World("pending", dir=tmp_path)
    before = world.version
    saver.put_writes(_cfg("cp1"), [], task_id="task-a")
    assert World("pending", dir=tmp_path).version == before


def test_reput_checkpoint_preserves_pending_writes(saver):
    saver.put(_cfg(), {"id": "cp1", "v": 1}, {})
    saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="task-a")
    saver.put(_cfg(), {"id": "cp1", "v": 2}, {})
    got = saver.get_tuple(_cfg("cp1"))
    assert got["checkpoint"]["v"] == 2
    assert got["pending_writes"] == [["task-a", "n", 1]]


def test_delete_thread_clears_pending_writes(saver):
    saver.put(_cfg(), {"id": "cp1"}, {})
    saver.put_writes(_cfg("cp1"), [("n", 1)], task_id="task-a")
    saver.delete_thread("t1")
    assert saver.get_tuple(_cfg()) is None
    saver.put(_cfg(), {"id": "cp1"}, {})
    assert saver.get_tuple(_cfg())["pending_writes"] == []


def test_planted_malformed_pending_writes_rejected(saver, tmp_path):
    world = World("pending", dir=tmp_path)
    doc, version = world.read()
    doc["langgraph_checkpoints"] = {
        "t1": [
            {
                "checkpoint": {"id": "cp1"},
                "metadata": {},
                "pending_writes": [{"task_id": 7, "channel": "n", "value": 1}],
            }
        ]
    }
    world.update(doc, actor="planter", note="plant", expected_version=version)
    with pytest.raises(TypeError, match="malformed"):
        saver.get_tuple(_cfg())
