"""Tests that kill surviving mutants in src/world/invariants.py.

Mutation run 2026-12-13 (tools/mutation.py, seed 20261213, sample
60 of 114 mutants, targeted subset test_world_invariants.py plus
test_world_invariants_types.py) scored 42/60 killed. Each test
below pins the behavior one surviving mutant changed; see
docs/MUTATION_TESTING.md for the survivor table.
"""

import pytest

from world import InvariantViolation
from world.invariants import (
    finite_numbers,
    immutable_fields,
    monotonic,
    no_negative,
    respect_locks,
    type_stable,
)


def test_no_negative_scoped_ignores_unscoped_fields():
    # Kills _targets `if not paths` -> `if paths` (line 165): a
    # scoped invariant must not judge fields outside its paths.
    no_negative("a")({}, {"a": 1, "b": -100})
    with pytest.raises(InvariantViolation):
        no_negative()({}, {"b": -100})


def test_no_negative_non_number_values_are_not_compared():
    # Kills `_is_number(value) and value < 0` -> `or` (line 389):
    # the or-form evaluates value < 0 for strings and raises
    # TypeError instead of ignoring non-numbers.
    no_negative("a")({}, {"a": "text"})
    no_negative("a")({}, {"a": None})
    no_negative("a")({}, {"a": True})


def test_finite_numbers_non_float_values_are_not_checked():
    # Kills `isinstance(value, float) and not isfinite` -> `or`
    # (line 522): the or-form rejects every finite int and string.
    finite_numbers("a")({}, {"a": 5})
    finite_numbers("a")({}, {"a": "text"})
    finite_numbers("a")({}, {"a": 1.5})
    with pytest.raises(InvariantViolation):
        finite_numbers("a")({}, {"a": float("inf")})


def test_immutable_fields_distinguishes_bool_int_float():
    # Kills _canon_equal `type(left) is not type(right)` -> `is`
    # (line 339) and the True/False constant mutants (lines 343,
    # 356): 1, True, and 1.0 are distinct JSON values.
    immutable_fields("a")({"a": 1}, {"a": 1})
    for old, new in [(1, True), (True, 1), (1, 1.0), (0, False), (0.0, -0.0)]:
        with pytest.raises(InvariantViolation):
            immutable_fields("a")({"a": old}, {"a": new})


def test_respect_locks_unchanged_locked_field_passes():
    # Kills `path not in new_vals` -> `in` (line 582): an unchanged
    # locked field is present in new_vals and must not read as
    # removed; a removed locked field must raise.
    respect_locks()({"_locks": ["a"], "a": 1}, {"_locks": ["a"], "a": 1})
    with pytest.raises(InvariantViolation, match="removed while locked"):
        respect_locks()({"_locks": ["a"], "a": 1}, {"_locks": ["a"]})
    with pytest.raises(InvariantViolation, match="changed while locked"):
        respect_locks()({"_locks": ["a"], "a": 1}, {"_locks": ["a"], "a": 2})


def test_shadow_negative_below_restructured_parent_rejected():
    # Kills _pattern_matches mutants at lines 198 (start index),
    # 211, 216 (head in node), 224: a negative hidden one list
    # level below the scoped path is a shadow target.
    with pytest.raises(InvariantViolation, match="shadowed"):
        no_negative("a.b")({}, {"a": [{"b": -5}]})
    no_negative("a.b")({}, {"a": [{"b": 5}]})
    no_negative("a.b")({}, {"a": {"b": 5}})


def test_wildcard_over_list_and_dict_both_judged():
    # Kills _walk path-construction mutants (lines 122, 130):
    # wildcard targets carry real tuple paths for both containers.
    with pytest.raises(InvariantViolation, match=r"totals\.1"):
        no_negative("totals.*")({}, {"totals": [3, -2]})
    with pytest.raises(InvariantViolation, match=r"totals\.x"):
        no_negative("totals.*")({}, {"totals": {"x": -2}})


def test_list_index_path_bounds():
    # Kills `int(head) < len(node)` -> `<=` (line 81) and the
    # _lookup bounds `or` -> `and` (line 317): index equal to the
    # length is absent, not a target, and must not crash.
    no_negative("a.2")({}, {"a": [1, 2]})
    with pytest.raises(InvariantViolation):
        no_negative("a.1")({}, {"a": [1, -2]})
    immutable_fields("a.5")({"a": [1]}, {"a": [1, 2, 3, 4, 5, 6]})


def test_unicode_digit_part_is_dict_key_not_index():
    # Kills _is_index_part `and` -> `or` (line 52): superscript two
    # is a dict key, never list index 2.
    no_negative("a.\u00b2")({}, {"a": {"\u00b2": 5}})
    with pytest.raises(InvariantViolation):
        no_negative("a.\u00b2")({}, {"a": {"\u00b2": -5}})
    # Over a list the part is not an index; the negative element
    # is still caught as a shadow target, never silently ignored.
    with pytest.raises(InvariantViolation, match="shadowed"):
        no_negative("a.\u00b2")({}, {"a": [1, 2, -3]})


def test_monotonic_and_type_stable_shadow_targets():
    # Shadow coverage for the remaining _pattern_matches survivors:
    # decreases and kind changes below a restructured parent.
    with pytest.raises(InvariantViolation):
        monotonic("a.b")({"a": {"b": 10}}, {"a": [{"b": 3}]})
    with pytest.raises(InvariantViolation):
        type_stable("a.b")({"a": {"b": 10}}, {"a": [{"b": "text"}]})
    # Even an increase is rejected: the field must stay at its
    # structural location, shadowed matches never pass judgment.
    with pytest.raises(InvariantViolation, match="shadowed"):
        monotonic("a.b")({"a": {"b": 10}}, {"a": [{"b": 12}]})


def test_shadow_zero_and_finite_shadow_values_pass():
    # Kills shadow-branch mutants: no_negative `value < 0` -> `<=`
    # (line 392) and finite_numbers `not isfinite` negation drop
    # (line 522). Shadow zero and shadow finite floats are legal;
    # shadow inf is not.
    no_negative("a.b")({}, {"a": [{"b": 0}]})
    finite_numbers("a.b")({}, {"a": [{"b": 1.5}]})
    with pytest.raises(InvariantViolation, match="shadowed"):
        finite_numbers("a.b")({}, {"a": [{"b": float("inf")}]})


def test_immutable_container_shape_changes_rejected():
    # Kills _canon_equal mutants: dict key-set and list-length
    # comparisons (lines 342, 346, 347).
    immutable_fields("a")({"a": {"x": 1}}, {"a": {"x": 1}})
    with pytest.raises(InvariantViolation):
        immutable_fields("a")({"a": {"x": 1}}, {"a": {"y": 1}})
    with pytest.raises(InvariantViolation):
        immutable_fields("a")({"a": [1, 2]}, {"a": [1]})
    with pytest.raises(InvariantViolation):
        immutable_fields("a")({"a": [1]}, {"a": [1, 2]})


def test_respect_locks_malformed_patterns_rejected():
    # Kills `not isinstance(pattern, str) or not pattern` -> `and`
    # (line 574): each malformed shape alone must reject.
    for bad in ["", 123, None, ["a"]]:
        with pytest.raises(InvariantViolation, match="lock patterns"):
            respect_locks()({"_locks": [bad], "a": 1}, {"_locks": [bad], "a": 1})


def test_all_of_rejects_non_callable():
    # Kills `not callable(inv)` negation drop (line 610).
    from world.invariants import all_of

    with pytest.raises(TypeError, match="callable"):
        all_of("not-a-function")  # type: ignore[arg-type]
    all_of(no_negative("a"))({}, {"a": 1})


def test_index_part_length_boundary():
    # Kills _is_index_part length mutants (line 52): an 18-digit
    # part is an index (absent from a short list, no shadow), a
    # 19-digit part is a named field and shadows over a list.
    no_negative("a." + "1" * 18)({}, {"a": [1, -2]})
    with pytest.raises(InvariantViolation, match="shadowed"):
        no_negative("a." + "1" * 19)({}, {"a": [{"1" * 19: -2}]})


def test_restructured_parent_vanished_field_rejected():
    # Kills `new_node is _MISSING` -> `is not` (line 281) and the
    # _lookup int-part mutant (line 306): a set scoped field whose
    # parent changed kind and vanished cannot bridge judgment,
    # while plain removal under an unchanged parent is ignored.
    with pytest.raises(InvariantViolation, match="changed dict -> list"):
        monotonic("a.b")({"a": {"b": 10}}, {"a": []})
    monotonic("a.b")({"a": {"b": 10}}, {"a": {}})
    monotonic("a.0")({"a": {"0": 10}}, {"a": {"0": 12}})
    with pytest.raises(InvariantViolation):
        monotonic("a.0")({"a": {"0": 10}}, {"a": {"0": 3}})


def test_unscoped_walk_descends_into_lists():
    # Kills _walk_descendants list path mutant (line 133): nested
    # list leaves carry real paths in unscoped judgment.
    with pytest.raises(InvariantViolation, match=r"a\.0\.1"):
        no_negative()({}, {"a": [[1, -2]]})
    with pytest.raises(InvariantViolation, match=r"a\.0\.b"):
        finite_numbers()({}, {"a": [{"b": float("inf")}]})


def test_scoped_container_descendants_carry_list_paths():
    # Kills _walk_descendants `path + (i,)` -> `-` (line 133):
    # scoped container targets expand into list descendants.
    with pytest.raises(InvariantViolation, match=r"a\.0\.0"):
        no_negative("a")({}, {"a": [[-2]]})
    no_negative("a")({}, {"a": [[2]]})


def test_lookup_int_part_missing_string_key_is_missing_not_keyerror():
    # Kills _lookup `isinstance(part, int) and str(part) in cur`
    # -> `or` (line 306): the or-form indexes cur[str(part)]
    # unconditionally for int parts and raises KeyError when the
    # string key is absent instead of reporting the field missing.
    with pytest.raises(InvariantViolation, match="changed list -> dict"):
        monotonic("a.0")({"a": [10]}, {"a": {}})
