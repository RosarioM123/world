"""Tests for the shipped invariant helpers (world.invariants)."""

import pytest

from world import InvariantViolation
from world.core import World
from world.invariants import (
    _resolve,
    _walk_leaves,
    finite_numbers,
    immutable_fields,
    monotonic,
    no_negative,
    require_keys,
    respect_locks,
    type_stable,
)


def test_no_negative_ok_and_violation():
    no_negative("a")({}, {"a": 5})
    no_negative("a")({}, {"a": 0})
    with pytest.raises(InvariantViolation, match="no_negative: a = -1"):
        no_negative("a")({}, {"a": -1})


def test_no_negative_wildcard_and_nested():
    inv = no_negative("totals.*")
    with pytest.raises(InvariantViolation):
        inv({}, {"totals": {"q1": 10, "q2": -3}})
    inv({}, {"totals": {"q1": 10, "q2": 0}})  # ok


def test_no_negative_ignores_missing_non_numbers_and_bools():
    no_negative("missing")({}, {"a": 1})
    no_negative("a")({}, {"a": "x"})
    no_negative("a")({}, {"a": True})  # bools are not quantities
    no_negative("a")({}, {"a": None})


def test_no_negative_no_paths_checks_all_leaves():
    with pytest.raises(InvariantViolation, match="a.b"):
        no_negative()({}, {"a": {"b": -2}})
    no_negative()({}, {"a": {"b": 2}, "c": [1, 2]})


def test_no_negative_list_index():
    inv = no_negative("items.0.qty")
    with pytest.raises(InvariantViolation):
        inv({}, {"items": [{"qty": -1}]})
    inv({}, {"items": [{"qty": 3}]})


def test_finite_numbers():
    finite_numbers("x")({}, {"x": 1.5})
    with pytest.raises(InvariantViolation, match="finite_numbers"):
        finite_numbers("x")({}, {"x": float("inf")})
    with pytest.raises(InvariantViolation):
        finite_numbers()({}, {"x": float("-inf")})


def test_require_keys():
    require_keys("a", "b.c")({}, {"a": 1, "b": {"c": 2}})
    with pytest.raises(InvariantViolation, match="require_keys: missing b.c"):
        require_keys("a", "b.c")({}, {"a": 1, "b": {}})
    with pytest.raises(InvariantViolation, match="require_keys: missing a"):
        require_keys("a")({}, {})


def test_respect_locks_blocks_change_and_removal():
    inv = respect_locks()
    old = {"budget": 100, "_locks": ["budget"]}
    with pytest.raises(InvariantViolation, match="respect_locks: budget changed"):
        inv(old, {"budget": 90, "_locks": ["budget"]})
    with pytest.raises(InvariantViolation, match="removed while locked"):
        inv(old, {"_locks": ["budget"]})


def test_respect_locks_allows_unlocked_changes():
    inv = respect_locks()
    inv(
        {"budget": 100, "_locks": ["budget"]},
        {"budget": 100, "note": "hi", "_locks": ["budget"]},
    )


def test_respect_locks_unlock_is_a_versioned_update():
    inv = respect_locks()
    locked = {"budget": 100, "_locks": ["budget"]}
    unlocked = {"budget": 100, "_locks": []}
    inv(locked, unlocked)  # unlocking itself passes
    inv(unlocked, {"budget": 90, "_locks": []})  # then edits pass


def test_respect_locks_ignores_missing_key_and_rejects_non_list():
    respect_locks()({}, {"a": 1})
    # Pin updated Day 31 10am: a present but malformed lock list was
    # silently ignored, which unlocked every field it meant to lock.
    with pytest.raises(InvariantViolation):
        respect_locks()({"_locks": "budget"}, {"budget": 2})


def test_monotonic_allows_increase_and_equal():
    inv = monotonic("counter")
    inv({}, {"counter": 1})  # first write always passes
    inv({"counter": 1}, {"counter": 1})
    inv({"counter": 1}, {"counter": 2})


def test_monotonic_rejects_decrease():
    with pytest.raises(InvariantViolation, match="monotonic: counter"):
        monotonic("counter")({"counter": 5}, {"counter": 4})


def test_monotonic_strict_rejects_equal():
    with pytest.raises(InvariantViolation):
        monotonic("seq", strict=True)({"seq": 3}, {"seq": 3})
    monotonic("seq", strict=True)({"seq": 3}, {"seq": 4})


def test_monotonic_ignores_missing_new_and_non_numbers():
    monotonic("counter")({"counter": 5}, {"other": 1})  # removed: ignored
    # Pin updated Day 31 10am: number to string used to be ignored,
    # which let 5 -> "high" -> 0 bridge a decrease in two steps.
    with pytest.raises(InvariantViolation):
        monotonic("counter")({"counter": 5}, {"counter": "high"})
    monotonic()({"a": 1}, {"a": 2, "b": 0})  # no paths: all leaves


def test_monotonic_nested_and_wildcard():
    inv = monotonic("totals.*")
    inv({"totals": {"q1": 10}}, {"totals": {"q1": 12}})
    with pytest.raises(InvariantViolation):
        inv({"totals": {"q1": 10}}, {"totals": {"q1": 9}})


def test_immutable_fields_set_once_then_frozen():
    inv = immutable_fields("id")
    inv({}, {"id": "a1"})  # first set passes
    inv({"id": "a1"}, {"id": "a1", "x": 1})  # unchanged passes
    with pytest.raises(InvariantViolation, match="immutable_fields: id changed"):
        inv({"id": "a1"}, {"id": "b2"})
    with pytest.raises(InvariantViolation, match="immutable_fields: id removed"):
        inv({"id": "a1"}, {"x": 1})


def test_immutable_fields_wildcard_and_nested():
    inv = immutable_fields("meta.*")
    inv({"meta": {"v": 1}}, {"meta": {"v": 1, "w": 2}})
    with pytest.raises(InvariantViolation):
        inv({"meta": {"v": 1}}, {"meta": {"v": 2}})


def test_type_stable_rejects_type_changes():
    inv = type_stable("count")
    inv({}, {"count": 1})  # first write fixes the type
    inv({"count": 1}, {"count": 2.5})  # int -> float: same JSON kind
    with pytest.raises(InvariantViolation, match="type_stable: count changed"):
        inv({"count": 1}, {"count": "many"})
    with pytest.raises(InvariantViolation, match="type_stable"):
        type_stable("flag")({"flag": True}, {"flag": 1})  # bool != number


def test_type_stable_ignores_removed_and_unset():
    inv = type_stable("a")
    inv({"a": 1}, {"b": 2})  # removed: ignored (see immutable_fields)
    inv({"a": [1]}, {"a": [1, 2]})  # same kind passes
    with pytest.raises(InvariantViolation):
        inv({"a": [1]}, {"a": {"0": 1}})


def test_type_stable_no_paths_checks_all_leaves():
    with pytest.raises(InvariantViolation):
        type_stable()({"x": {"y": 1}}, {"x": {"y": "one"}})


# Day 28: invariant judgment must not recurse per document level.
# A state nested past the interpreter recursion limit (about 1000
# frames) is still storable and parseable (json handles about 5000
# levels on 3.12), so the judgment walk has to be iterative: a raw
# RecursionError out of World.update is a crash, not a verdict.
#
# Test-design note: a raw RecursionError from a 1000-frame-deep
# generator chain must never escape a test body. pytest's
# recursionindex() compares every traceback frame's f_locals against
# all earlier ones, and each locals dict here holds a 5000-deep
# document, so formatting that traceback spins for minutes. Every
# deep test below therefore catches RecursionError, records a flag,
# and fails with a short message outside the except block, so the
# failure traceback stays one frame deep.


def _deep_dict(depth: int, leaf: object = 1) -> dict:
    doc: dict = {"leaf": leaf}
    for _ in range(depth):
        doc = {"a": doc}
    return doc


def _run_without_raw_recursion(fn):
    """Run fn(); return (result, None), or (None, "recursed")."""
    try:
        return fn(), None
    except RecursionError:
        return None, "recursed"


def test_walk_leaves_deep_state_no_recursion():
    doc = _deep_dict(5000)
    # Paths are tuples of actual keys now, not dotted strings: a
    # literal "a.b" key must not collide with nested a -> b.
    path = tuple(["a"] * 5000 + ["leaf"])
    result, problem = _run_without_raw_recursion(lambda: list(_walk_leaves(doc)))
    assert problem is None, "judgment walk raised a raw RecursionError"
    assert result == [(path, 1)]


def test_walk_leaves_order_preserved():
    doc = {"b": [1, {"c": 2}], "a": 3, "d": {"e": [True, None]}}
    assert list(_walk_leaves(doc)) == [
        (("b", 0), 1),
        (("b", 1, "c"), 2),
        (("a",), 3),
        (("d", "e", 0), True),
        (("d", "e", 1), None),
    ]
    assert list(_walk_leaves({})) == []
    assert list(_walk_leaves(7)) == [((), 7)]


def test_resolve_deep_pattern_no_recursion():
    doc = _deep_dict(5000)
    parts = ["a"] * 5000 + ["leaf"]
    result, problem = _run_without_raw_recursion(lambda: list(_resolve(doc, parts)))
    assert problem is None, "pattern resolution raised a raw RecursionError"
    assert result == [(tuple(parts), 1)]


def test_resolve_order_preserved():
    doc = {"totals": {"q1": 10, "q2": -3}, "other": 1}
    assert list(_resolve(doc, ["totals", "*"])) == [
        (("totals", "q1"), 10),
        (("totals", "q2"), -3),
    ]
    assert list(_resolve(doc, ["totals", "q2"])) == [(("totals", "q2"), -3)]
    assert list(_resolve(doc, ["missing"])) == []
    assert list(_resolve({"items": [{"qty": 4}]}, ["items", "0", "qty"])) == [
        (("items", 0, "qty"), 4)
    ]


def test_no_negative_deep_state_judged_not_crashed():
    _, problem = _run_without_raw_recursion(lambda: no_negative()({}, _deep_dict(5000)))
    assert problem is None, "no_negative raised a raw RecursionError"
    with pytest.raises(InvariantViolation, match="no_negative"):
        no_negative()({}, _deep_dict(5000, leaf=-1))


def test_finite_numbers_deep_state_judged_not_crashed():
    _, problem = _run_without_raw_recursion(
        lambda: finite_numbers()({}, _deep_dict(5000))
    )
    assert problem is None, "finite_numbers raised a raw RecursionError"
    with pytest.raises(InvariantViolation, match="finite_numbers"):
        finite_numbers()({}, _deep_dict(5000, leaf=float("inf")))


def test_update_deep_state_never_raw_recursion_error(tmp_path):
    # End to end through World.update. Version-tolerant on purpose:
    # on 3.11 _canonical trips first (below 1500 levels), so the
    # update is a clean ValueError there; on 3.12 it commits. What
    # must never happen on any version is a raw RecursionError.
    w = World("deep", dir=str(tmp_path), invariants=[no_negative()])
    outcome = None
    try:
        seq = w.update(_deep_dict(1200))
    except ValueError as e:
        assert "too deeply" in str(e)
    except RecursionError:
        outcome = "recursed"
    else:
        assert seq == 1
        assert w.version == 1
    assert outcome is None, "raw RecursionError escaped World.update"


def test_update_deep_negative_leaf_rejected_cleanly(tmp_path):
    w = World("deep-neg", dir=str(tmp_path), invariants=[no_negative()])
    outcome = None
    try:
        w.update(_deep_dict(1200, leaf=-1))
    except InvariantViolation as e:
        assert "no_negative" in e.reason
        assert e.seq is not None  # the rejection is recorded
    except ValueError as e:
        assert "too deeply" in str(e)  # 3.11: _canonical trips first
    except RecursionError:
        outcome = "recursed"
    else:
        outcome = "committed"
    assert outcome is None, f"deep negative leaf was not rejected ({outcome})"


def test_update_many_deep_states_never_raw_recursion_error(tmp_path):
    w = World("deep-many", dir=str(tmp_path), invariants=[no_negative()])
    outcome = None
    try:
        seqs = w.update_many([_deep_dict(1200), _deep_dict(1200)])
    except ValueError as e:
        assert "too deeply" in str(e)
    except RecursionError:
        outcome = "recursed"
    else:
        assert seqs == [1, 2]
    assert outcome is None, "raw RecursionError escaped World.update_many"
