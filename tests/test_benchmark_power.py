"""T8 power analysis: what effect sizes can n tasks detect?

A benchmark that cannot state its minimum detectable effect will
over-claim from noise. These tests pin the analytic paired MDE
and the Wilson interval width used in the preregistration table.
"""

import math

import pytest

from world.benchmarks import minimum_detectable_effect, wilson_interval


def test_mde_known_value():
    # (z.975 + z.80) * sd / sqrt(n) = 2.8016 * 0.25 / sqrt(48).
    assert minimum_detectable_effect(48, 0.25) == pytest.approx(
        0.1011, abs=1e-3
    )


def test_mde_shrinks_with_root_n_and_grows_with_sd():
    assert minimum_detectable_effect(96, 0.25) == pytest.approx(
        minimum_detectable_effect(24, 0.25) / 2, rel=1e-9
    )
    assert minimum_detectable_effect(48, 0.5) == pytest.approx(
        2 * minimum_detectable_effect(48, 0.25), rel=1e-9
    )


def test_mde_at_48_tasks_is_about_ten_points():
    # The honest headline for preregistration v2: at a plausible
    # paired-difference sd of 0.25, 48 tasks detect about a
    # 0.10 mean-score gap at 80 percent power, not 0.02.
    assert 0.09 < minimum_detectable_effect(48, 0.25) < 0.11
    assert minimum_detectable_effect(24, 0.25) > 0.14


@pytest.mark.parametrize(
    ("n", "sd"),
    [(0, 0.25), (-1, 0.25), (48, 0.0), (48, -0.1), (True, 0.25), (48, math.inf)],
)
def test_mde_rejects_bad_inputs(n, sd):
    with pytest.raises((TypeError, ValueError)):
        minimum_detectable_effect(n, sd)


def test_wilson_width_at_seed_sizes():
    # Rate intervals (duplicate-action rate) at the dataset sizes
    # this project has actually had: width halves roughly with
    # each quadrupling, and n=12 per bench is very wide.
    widths = {}
    for n in (12, 24, 48, 96):
        lo, hi = wilson_interval(n // 2, n)
        widths[n] = hi - lo
    assert widths[12] > 0.45
    assert widths[48] < 0.30
    assert widths[96] < widths[48] < widths[24] < widths[12]
