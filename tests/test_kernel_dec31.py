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
