"""Dec 31 kernel hardening: routing/contracts/memory/kernel/local."""

from __future__ import annotations

import pytest

from world.routing import ModelTier, Router, TaskProfile


def test_tier_rejects_bool_numbers_and_normalizes_name():
    with pytest.raises(ValueError, match="capability"):
        ModelTier("x", 0, 0, 0, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cost_per_1k_input"):
        ModelTier("x", True, 0, 0, 50)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tier name"):
        ModelTier(123, 0, 0, 0, 50)  # type: ignore[arg-type]
    assert ModelTier("  free-small  ", 0, 0, 0, 50).name == "free-small"
    with pytest.raises(ValueError, match="unique"):
        Router((
            ModelTier(" a", 0, 0, 0, 1),
            ModelTier("a ", 0, 0, 0, 2),
        ))


def test_task_profile_rejects_bool_numbers():
    for kwargs in (
        {"min_capability": True},
        {"latency_weight": True},
        {"max_cost": True},
        {"max_latency_ms": False},
    ):
        with pytest.raises(ValueError):
            TaskProfile(**kwargs)  # type: ignore[arg-type]


def test_spec_canonicalizes_identity_fields():
    from world.contracts import LockedSpec, TestContract

    spec = LockedSpec(
        " s1 ", " Title ", (" req ",),
        (TestContract(" a ", " check "),),
    )
    assert spec.spec_id == "s1"
    assert spec.title == "Title"
    assert spec.requirements == ("req",)
    assert spec.acceptance_tests[0].name == "a"
    with pytest.raises(ValueError, match="unique"):
        LockedSpec(
            "s", "t", ("r",),
            (TestContract(" a", "c1"), TestContract("a ", "c2")),
        )
    with pytest.raises(ValueError, match="unique"):
        LockedSpec("s", "t", (" r", "r "), (TestContract("a", "c"),))
