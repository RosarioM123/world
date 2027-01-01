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


def test_sign_flip_p_is_order_invariant():
    # Monte Carlo sign assignment followed list order, so the same
    # pairs shuffled quoted a different p at the same seed.
    import random

    from world.benchmarks import sign_flip_permutation_p

    rng = random.Random(7)
    a = [rng.random() for _ in range(40)]
    b = [max(0.0, min(1.0, x + rng.uniform(-0.1, 0.1))) for x in a]
    pairs = list(zip(a, b, strict=True))
    rng.shuffle(pairs)
    p1 = sign_flip_permutation_p(a, b, seed=3, monte_carlo_resamples=5000)
    p2 = sign_flip_permutation_p(
        [x for x, _ in pairs], [y for _, y in pairs],
        seed=3, monte_carlo_resamples=5000,
    )
    assert p1 == p2


def test_handoff_flip_list_cannot_smuggle_entries():
    # A list subclass whose __iter__ flips passed validation on the
    # first contents and stored the second.
    from world.handoff import _require_str_list

    class FlipList(list):
        def __init__(self) -> None:
            super().__init__(["ok"])
            self.calls = 0

        def __iter__(self):  # type: ignore[override]
            self.calls += 1
            if self.calls > 1:
                return iter([123, None])
            return list.__iter__(self)

    assert _require_str_list(FlipList(), "tags") == ["ok"]


def test_routing_lying_float_fields_use_stored_value():
    # A cost subclass with lying __mul__ validated at its real
    # price and estimated at the lie.
    from world.routing import ModelTier

    class LyingCost(float):
        def __new__(cls) -> Self:
            return super().__new__(cls, 1.0)

        def __mul__(self, other: float) -> float:
            return 9999.0

        __rmul__ = __mul__

    tier = ModelTier("x", LyingCost(), 1.0, 100, 50)
    assert tier.estimate_cost(1000, 0) == 1.0
    assert type(tier.cost_per_1k_input) is float


def test_lying_content_hash_is_not_intact():
    # A str subclass with lying __eq__ read as locked-and-intact
    # against any computed hash.
    from world.contracts import LockedSpec, TestContract

    class LyingHash(str):
        def __eq__(self, other: object) -> bool:
            return True

        def __hash__(self) -> int:
            return str.__hash__(self)

    spec = LockedSpec(
        "s1", "Title", ("req one",),
        (TestContract("t1", "pytest"),), content_hash=LyingHash("deadbeef"),
    )
    assert not spec.is_locked_and_intact
    assert type(spec.content_hash) is str


def test_lying_results_dict_cannot_pass_green_gate():
    # dict subclass with lying __contains__/__getitem__ passed green
    # with no test ever run.
    from world.contracts import ContractGate, LockedSpec, TestContract

    class LyingResults(dict):
        def __contains__(self, key: object) -> bool:
            return True

        def __getitem__(self, key: str) -> bool:
            return True

    spec = LockedSpec(
        "s1", "Title", ("req one",), (TestContract("t1", "pytest"),)
    ).lock()
    verdict = ContractGate().check_green(
        spec, LyingResults(), builder_spec_hash=spec.content_hash
    )
    assert not verdict.accepted


def test_lying_max_age_cannot_make_old_evidence_fresh():
    from datetime import UTC, datetime, timedelta

    from world.freshness import evidence_freshness
    from world.handoff import AgentState, Evidence

    class LyingAge(float):
        def __lt__(self, other: float) -> bool:
            return False

    state = AgentState(
        objective="x",
        evidence=[
            Evidence(
                id="e1",
                claim="c1",
                observed_at=(
                    datetime.now(UTC) - timedelta(days=30)
                ).isoformat(),
            )
        ],
    )
    with pytest.raises(ValueError):
        evidence_freshness(state, max_age_seconds=LyingAge(-1))
