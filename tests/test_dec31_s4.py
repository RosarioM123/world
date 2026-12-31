"""Dec 31 session 4: benchmarks plainification, order invariance, hardening."""

from __future__ import annotations

from typing import Self

import pytest


class LyingFloat(float):
    """Real stored value differs from what __float__ reports."""

    def __new__(cls, real: float, lie: float) -> Self:
        obj = super().__new__(cls, real)
        obj.lie = lie
        return obj

    def __float__(self) -> float:
        return self.lie


def test_lying_float_score_cannot_escape_unit_interval():
    # A 0.5 score whose __float__ reported 99 passed the [0, 1]
    # check and bootstrapped as 99.0.
    from world.benchmarks import bootstrap_mean_ci, paired_bootstrap_diff

    lo, hi = bootstrap_mean_ci([LyingFloat(0.5, 99.0), 0.5, 0.6])
    assert 0.0 <= lo <= hi <= 1.0
    lo, hi = paired_bootstrap_diff([LyingFloat(0.5, 99.0), 0.5], [0.4, 0.4])
    assert -1.0 <= lo <= hi <= 1.0
    # And the reverse lie cannot smuggle an out-of-range score in.
    with pytest.raises(ValueError):
        bootstrap_mean_ci([LyingFloat(2.0, 0.5), 0.5])


def test_lying_confidence_and_z_use_stored_value():
    # confidence with a lying __rsub__ crashed bootstrap with a raw
    # IndexError; a lying z silently shrank the Wilson interval.
    from world.benchmarks import bootstrap_mean_ci, wilson_interval

    class LyingConf(float):
        def __new__(cls) -> Self:
            return super().__new__(cls, 0.95)

        def __rsub__(self, other: float) -> float:
            return 5.0

    lo, hi = bootstrap_mean_ci([0.1, 0.9, 0.5], confidence=LyingConf())
    assert 0.0 <= lo <= hi <= 1.0
    assert wilson_interval(5, 10, z=LyingFloat(1.96, 0.001)) == wilson_interval(
        5, 10, z=1.96
    )
