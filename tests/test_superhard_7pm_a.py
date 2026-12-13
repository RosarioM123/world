"""Super hard mode 19:00 session, area A probe fixes."""

import pytest

from world.core import InvariantViolation
from world.invariants import monotonic, type_stable


def test_scoped_type_stable_catches_nested_container_kind_change():
    # Pattern-scoped must be at least as strong as unscoped inside
    # the covered subtree: a.b dict -> list was invisible scoped
    # because only leaves (plus the named container) were targets.
    old = {"a": {"b": {"c": 1}}}
    new = {"a": {"b": [1]}}
    with pytest.raises(InvariantViolation, match=r"a\.b"):
        type_stable("a")(old, new)
    with pytest.raises(InvariantViolation):
        type_stable()(old, new)


def test_scoped_monotonic_catches_number_hidden_under_container():
    old = {"a": {"b": 10}}
    for new in ({"a": {"b": {"c": 0}}}, {"a": {"b": [0]}}):
        with pytest.raises(InvariantViolation, match=r"a\.b"):
            monotonic("a")(old, new)


def test_scoped_invariants_still_allow_growth_inside_subtree():
    type_stable("a")({"a": {"b": {}}}, {"a": {"b": {"c": 1}, "d": [1]}})
    monotonic("a")({"a": {"b": 10}}, {"a": {"b": 10, "c": {"d": 0}}})
    # Outside the covered subtree nothing is judged.
    type_stable("a")({"a": 1, "x": {"y": 1}}, {"a": 2, "x": [1]})
    monotonic("a")({"a": 1, "x": 10}, {"a": 2, "x": {"y": 0}})
