"""Real-package conformance: LangGraph 1.3.3 against WORLD.

Skipped unless langgraph is installed (optional extra
world[conformance]); the recorded run against langgraph 1.3.3 /
langgraph-checkpoint 4.3.2 lives in
docs/FRAMEWORK_CONFORMANCE.md. Before this module existed, a
real StateGraph compile rejected the duck-typed checkpointer:
ensure_valid_checkpointer requires a BaseCheckpointSaver
instance. These tests run actual graphs, interrupts, and async
execution against the subclass, not shape lookalikes.
"""

import asyncio

import pytest

pytest.importorskip("langgraph")

from typing import TypedDict  # noqa: E402

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

from world import World  # noqa: E402
from world.langgraph_saver import WorldCheckpointSaver  # noqa: E402


class State(TypedDict):
    n: int
    log: list


def _inc(state):
    return {"n": state["n"] + 1, "log": state["log"] + ["inc"]}


def _graph(saver):
    graph = StateGraph(State)
    graph.add_node("inc", _inc)
    graph.add_edge(START, "inc")
    graph.add_edge("inc", END)
    return graph.compile(checkpointer=saver)


@pytest.fixture()
def saver(tmp_path):
    return WorldCheckpointSaver(World("conformance", dir=tmp_path))


def test_saver_is_real_base_checkpoint_saver(saver):
    assert isinstance(saver, BaseCheckpointSaver)


def test_real_graph_invoke_and_resume_thread(saver):
    app = _graph(saver)
    config = {"configurable": {"thread_id": "t1"}}
    assert app.invoke({"n": 1, "log": []}, config) == {"n": 2, "log": ["inc"]}
    assert app.invoke({"n": 10, "log": []}, config) == {"n": 11, "log": ["inc"]}
    snapshot = app.get_state(config)
    assert snapshot.values == {"n": 11, "log": ["inc"]}
    history = list(app.get_state_history(config))
    assert len(history) >= 4
    assert history[0].values == {"n": 11, "log": ["inc"]}


def test_real_graph_state_survives_reopen(tmp_path):
    config = {"configurable": {"thread_id": "t1"}}
    app = _graph(WorldCheckpointSaver(World("conformance", dir=tmp_path)))
    app.invoke({"n": 41, "log": []}, config)
    reopened = _graph(WorldCheckpointSaver(World("conformance", dir=tmp_path)))
    assert reopened.get_state(config).values == {"n": 42, "log": ["inc"]}


def test_get_tuple_returns_checkpoint_tuple_type(saver):
    app = _graph(saver)
    config = {"configurable": {"thread_id": "t1"}}
    app.invoke({"n": 1, "log": []}, config)
    got = saver.get_tuple(config)
    assert isinstance(got, CheckpointTuple)
    assert got.checkpoint["channel_values"]["n"] == 2
    assert got.metadata["source"] in ("input", "loop")
    listed = list(saver.list(config, limit=2))
    assert all(isinstance(item, CheckpointTuple) for item in listed)


def test_interrupt_and_resume_round_trip(saver):
    class AskState(TypedDict):
        answer: str

    def ask(state):
        value = interrupt("approve?")
        return {"answer": value}

    graph = StateGraph(AskState)
    graph.add_node("ask", ask)
    graph.add_edge(START, "ask")
    graph.add_edge("ask", END)
    app = graph.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "ask-1"}}
    first = app.invoke({"answer": ""}, config)
    assert "__interrupt__" in first
    resumed = app.invoke(Command(resume="approved"), config)
    assert resumed == {"answer": "approved"}


def test_non_json_channel_values_round_trip_via_serde(saver):
    # Tuples and message objects are not strict JSON; the saver
    # encodes them through LangGraph serde instead of rejecting
    # or silently coercing them.
    from langchain_core.messages import HumanMessage

    config = {"configurable": {"thread_id": "serde"}}
    checkpoint = {
        "v": 1,
        "id": "cp-serde",
        "ts": "2026-12-13T00:00:00+00:00",
        "channel_values": {
            "pair": b"raw-bytes",
            "messages": [HumanMessage(content="hello")],
            "plain": 3,
        },
        "channel_versions": {"pair": 1, "messages": 1, "plain": 1},
        "versions_seen": {},
        "updated_channels": ["pair"],
    }
    saver.put(config, checkpoint, {"source": "loop", "step": 1, "parents": {}}, {})
    got = saver.get_tuple(config)
    # LangGraph serde itself turns tuples into lists; bytes and
    # message objects round-trip exactly.
    assert got.checkpoint["channel_values"]["pair"] == b"raw-bytes"
    assert got.checkpoint["channel_values"]["messages"][0].content == "hello"
    assert got.checkpoint["channel_values"]["plain"] == 3


def test_put_writes_pending_through_real_saver(saver):
    config = {"configurable": {"thread_id": "w", "checkpoint_id": "cp1"}}
    saver.put(
        {"configurable": {"thread_id": "w"}},
        {
            "v": 1,
            "id": "cp1",
            "ts": "2026-12-13T00:00:00+00:00",
            "channel_values": {},
            "channel_versions": {},
            "versions_seen": {},
            "updated_channels": None,
        },
        {"source": "loop", "step": 0, "parents": {}},
        {},
    )
    saver.put_writes(config, [("n", {2, 3})], task_id="task-a")
    got = saver.get_tuple(config)
    assert got.pending_writes == [("task-a", "n", {2, 3})]


def test_async_graph_execution(saver):
    app = _graph(saver)
    config = {"configurable": {"thread_id": "async-t"}}

    async def run():
        result = await app.ainvoke({"n": 5, "log": []}, config)
        snapshot = await app.aget_state(config)
        history = [item async for item in app.aget_state_history(config)]
        return result, snapshot, history

    result, snapshot, history = asyncio.run(run())
    assert result == {"n": 6, "log": ["inc"]}
    assert snapshot.values == {"n": 6, "log": ["inc"]}
    assert history


def test_delete_thread_through_real_saver(saver):
    app = _graph(saver)
    config = {"configurable": {"thread_id": "gone"}}
    app.invoke({"n": 1, "log": []}, config)
    saver.delete_thread("gone")
    assert saver.get_tuple(config) is None
