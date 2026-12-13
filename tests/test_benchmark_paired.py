"""T8 paired arm comparison: same tasks, so compare differences.

Arms run identical tasks, so an unpaired CI-overlap eyeball wastes
the pairing. These tests pin the paired bootstrap difference
interval, the sign-flip permutation p-value (exact at small n),
and compare_arms over a run_simulated report. Simulated only.
"""

import math

import pytest

from world.benchmarks import (
    compare_arms,
    paired_bootstrap_diff,
    run_simulated,
    seed_tasks,
    sign_flip_permutation_p,
)


def test_paired_diff_identical_arms_collapse_to_zero():
    scores = [0.0, 0.5, 1.0, 0.25]
    assert paired_bootstrap_diff(scores, scores, seed=0) == (0.0, 0.0)
    assert sign_flip_permutation_p(scores, scores) == 1.0


def test_paired_diff_constant_gap_collapses_to_gap():
    a = [1.0, 0.75, 0.5]
    b = [0.5, 0.25, 0.0]
    assert paired_bootstrap_diff(a, b, seed=0) == (0.5, 0.5)


def test_paired_diff_is_antisymmetric_and_deterministic():
    a = [1.0, 0.0, 0.75, 0.5, 0.25, 1.0]
    b = [0.5, 0.5, 0.25, 0.5, 0.0, 0.75]
    lo, hi = paired_bootstrap_diff(a, b, seed=3)
    assert (lo, hi) == paired_bootstrap_diff(a, b, seed=3)
    rlo, rhi = paired_bootstrap_diff(b, a, seed=3)
    assert (rlo, rhi) == pytest.approx((-hi, -lo))
    mean_diff = sum(x - y for x, y in zip(a, b, strict=True)) / len(a)
    assert lo <= mean_diff <= hi


def test_paired_diff_tighter_than_unpaired_when_tasks_vary():
    # Task difficulty dominates: both arms track it, world ahead by
    # a near-constant margin. The paired interval must see through
    # the shared variance that swamps unpaired intervals.
    base = [0.05, 0.2, 0.35, 0.5, 0.65, 0.8, 0.1, 0.45, 0.6, 0.75]
    a = [min(1.0, x + 0.1) for x in base]
    lo, hi = paired_bootstrap_diff(a, base, seed=0)
    assert lo > 0.0
    assert hi - lo < 0.1


def test_sign_flip_exact_known_value():
    # diffs [1, 1, 1]: only the all-plus and all-minus sign flips
    # reach |mean| = 1, so two-sided p = 2/8.
    assert sign_flip_permutation_p([1.0, 1.0, 1.0], [0.0, 0.0, 0.0]) == 0.25


def test_sign_flip_exact_symmetric_diffs_give_p_one():
    assert sign_flip_permutation_p([1.0, 0.0], [0.0, 1.0]) == 1.0


def test_sign_flip_strong_effect_small_p_and_monte_carlo_path():
    a = [1.0] * 30
    b = [0.0] * 30
    # n=30 exceeds exact enumeration; seeded Monte Carlo with the
    # plus-one correction can never report p = 0.
    p = sign_flip_permutation_p(a, b, seed=0)
    assert 0.0 < p < 0.001
    assert p == sign_flip_permutation_p(a, b, seed=0)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ([], []),
        ([0.5], [0.5, 0.5]),
        ([math.nan], [0.5]),
        ([1.1], [0.5]),
        ([True], [0.5]),
        ("x", [0.5]),
        ([0.5], None),
    ],
)
def test_paired_stats_reject_bad_inputs(a, b):
    with pytest.raises((TypeError, ValueError)):
        paired_bootstrap_diff(a, b)
    with pytest.raises((TypeError, ValueError)):
        sign_flip_permutation_p(a, b)


def test_compare_arms_over_simulated_report():
    report = run_simulated(seed_tasks())
    result = compare_arms(report, "world", "summary")
    assert result["arm_a"] == "world"
    assert result["arm_b"] == "summary"
    assert result["tasks"] == len(seed_tasks())
    lo, hi = result["mean_diff_ci95"]
    assert lo <= result["mean_diff"] <= hi
    assert 0.0 < result["permutation_p"] <= 1.0
    assert result["simulated"] is True
    # Reversed comparison negates the difference.
    rev = compare_arms(report, "summary", "world")
    assert rev["mean_diff"] == pytest.approx(-result["mean_diff"])
    assert rev["permutation_p"] == result["permutation_p"]


def test_compare_arms_rejects_unknown_or_same_arm():
    report = run_simulated(seed_tasks(), arms=("world", "summary"))
    with pytest.raises(ValueError):
        compare_arms(report, "world", "world")
    with pytest.raises(ValueError):
        compare_arms(report, "world", "mem0")
    with pytest.raises((TypeError, ValueError)):
        compare_arms({"arms": {}}, "world", "summary")
    with pytest.raises((TypeError, ValueError)):
        compare_arms("not a report", "world", "summary")
