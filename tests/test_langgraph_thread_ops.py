"""Thread operations from the real BaseCheckpointSaver contract.

langgraph-checkpoint 4.3.2 (inspected 2026-12-13): list takes
filter (metadata equality) and before (checkpoint_id bound);
copy_thread, prune, and delete_for_runs are part of the base
contract even though InMemorySaver leaves them NotImplemented.
The duck layer implements them over ledger state so the real
saver subclass inherits working behavior, with the DeltaChannel
prune caveat documented rather than hidden.
"""

import pytest

from world import World
from world.adapters import LangGraphCheckpointer


@pytest.fixture()
def saver(tmp_path):
    return LangGraphCheckpointer(World("ops", dir=tmp_path))


def _cfg(thread="t1", checkpoint_id=None, ns=None):
    configurable = {"thread_id": thread}
    if checkpoint_id:
        configurable["checkpoint_id"] = checkpoint_id
    if ns:
        configurable["checkpoint_ns"] = ns
    return {"configurable": configurable}


def _seed(saver):
    saver.put(_cfg(), {"id": "cp1"}, {"source": "input", "step": 0, "run_id": "r1"})
    saver.put(_cfg(), {"id": "cp2"}, {"source": "loop", "step": 1, "run_id": "r1"})
    saver.put(_cfg(), {"id": "cp3"}, {"source": "loop", "step": 2, "run_id": "r2"})


def test_list_filter_metadata_equality(saver):
    _seed(saver)
    listed = list(saver.list(_cfg(), filter={"source": "loop"}))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp3", "cp2"]
    listed = list(saver.list(_cfg(), filter={"source": "loop", "step": 1}))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp2"]
    assert list(saver.list(_cfg(), filter={"missing": 1})) == []


def test_list_filter_type_strict(saver):
    # 1 and True are distinct metadata values; a filter for one
    # must not match the other.
    saver.put(_cfg(), {"id": "cp1"}, {"flag": 1})
    saver.put(_cfg(), {"id": "cp2"}, {"flag": True})
    listed = list(saver.list(_cfg(), filter={"flag": True}))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp2"]


def test_list_before_checkpoint_bound(saver):
    _seed(saver)
    listed = list(saver.list(_cfg(), before=_cfg(checkpoint_id="cp3")))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp2", "cp1"]
    assert list(saver.list(_cfg(), before=_cfg(checkpoint_id="cp1"))) == []


def test_list_config_checkpoint_id_filters_exact(saver):
    _seed(saver)
    listed = list(saver.list(_cfg(checkpoint_id="cp2")))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp2"]


def test_list_filter_before_limit_compose(saver):
    _seed(saver)
    listed = list(
        saver.list(
            _cfg(),
            filter={"source": "loop"},
            before=_cfg(checkpoint_id="cp3"),
            limit=1,
        )
    )
    assert [i["checkpoint"]["id"] for i in listed] == ["cp2"]


def test_list_rejects_bad_filter_and_before(saver):
    _seed(saver)
    with pytest.raises(TypeError):
        saver.list(_cfg(), filter="source")
    with pytest.raises(TypeError):
        saver.list(_cfg(), before="cp2")
    with pytest.raises((TypeError, ValueError)):
        saver.list(_cfg(), before=_cfg(checkpoint_id=7))


def test_copy_thread_copies_all_namespaces_and_writes(saver):
    _seed(saver)
    saver.put(_cfg(ns="sub"), {"id": "s1"}, {})
    saver.put_writes(_cfg(checkpoint_id="cp2"), [("n", 5)], task_id="task-a")
    saver.copy_thread("t1", "t2")
    assert [i["checkpoint"]["id"] for i in saver.list(_cfg(thread="t2"))] == [
        "cp3",
        "cp2",
        "cp1",
    ]
    assert saver.get_tuple(_cfg(thread="t2", ns="sub"))["checkpoint"]["id"] == "s1"
    copied = saver.get_tuple(_cfg(thread="t2", checkpoint_id="cp2"))
    assert copied["pending_writes"] == [["task-a", "n", 5]]
    # Copy is independent: deleting the source leaves the copy.
    saver.delete_thread("t1")
    assert saver.get_tuple(_cfg(thread="t2")) is not None


def test_copy_thread_refuses_missing_source_existing_target_same(saver):
    _seed(saver)
    saver.put(_cfg(thread="t2"), {"id": "x1"}, {})
    with pytest.raises(ValueError, match="does not exist"):
        saver.copy_thread("ghost", "t3")
    with pytest.raises(ValueError, match="already exists"):
        saver.copy_thread("t1", "t2")
    with pytest.raises(ValueError, match="itself"):
        saver.copy_thread("t1", "t1")


def test_prune_keep_latest_per_namespace(saver):
    _seed(saver)
    saver.put(_cfg(ns="sub"), {"id": "s1"}, {})
    saver.put(_cfg(ns="sub"), {"id": "s2"}, {})
    saver.prune(["t1"], strategy="keep_latest")
    listed = list(saver.list(_cfg()))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp3"]
    # The kept checkpoint parent was pruned; parent_config must
    # not name a deleted checkpoint.
    assert listed[0]["parent_config"] is None
    assert saver.get_tuple(_cfg(ns="sub"))["checkpoint"]["id"] == "s2"
    assert len(list(saver.list(_cfg(ns="sub")))) == 1


def test_prune_delete_strategy_and_unknown_thread(saver):
    _seed(saver)
    saver.prune(["t1", "ghost"], strategy="delete")
    assert saver.get_tuple(_cfg()) is None
    with pytest.raises(ValueError, match="strategy"):
        saver.prune(["t1"], strategy="keep_oldest")


def test_delete_for_runs_removes_matching_and_rewires_child(saver):
    _seed(saver)
    saver.delete_for_runs(["r1"])
    listed = list(saver.list(_cfg()))
    assert [i["checkpoint"]["id"] for i in listed] == ["cp3"]
    assert listed[0]["parent_config"] is None


def test_delete_for_runs_no_match_is_noop(saver, tmp_path):
    _seed(saver)
    before = World("ops", dir=tmp_path).version
    saver.delete_for_runs(["no-such-run"])
    assert World("ops", dir=tmp_path).version == before
    with pytest.raises(TypeError):
        saver.delete_for_runs("r1")


def test_copy_thread_copies_pending_only_namespace(saver):
    # Orphan pending writes for a checkpoint that has not landed
    # are thread state: copy used to drop them silently, and a
    # pending-only thread read as missing.
    saver.put(_cfg(), {"id": "c1"})
    saver.put_writes(
        _cfg(checkpoint_id="cx", ns="sub"), [("ch", "orphan")], task_id="task"
    )
    saver.copy_thread("t1", "t2")
    saver.put(_cfg(thread="t2", ns="sub"), {"id": "cx"})
    copied = saver.get_tuple(_cfg(thread="t2", ns="sub"))
    assert copied["pending_writes"] == [["task", "ch", "orphan"]]


def test_copy_thread_pending_only_source_exists(saver):
    saver.put_writes(_cfg(checkpoint_id="cx"), [("ch", "v")], task_id="task")
    saver.copy_thread("t1", "t2")
    saver.put(_cfg(thread="t2"), {"id": "cx"})
    assert saver.get_tuple(_cfg(thread="t2"))["pending_writes"] == [
        ["task", "ch", "v"]
    ]
