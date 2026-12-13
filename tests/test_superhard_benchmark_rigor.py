"""T8 benchmark rigor: confidence intervals, dataset fingerprint,
seed expansion. Simulated only; no model ran these tasks."""

import math

import pytest

from world.benchmarks import (
    Bench,
    bootstrap_mean_ci,
    dataset_fingerprint,
    run_simulated,
    seed_tasks,
    validate_dataset,
    wilson_interval,
)


def test_wilson_interval_known_values():
    lo, hi = wilson_interval(50, 100)
    assert lo == pytest.approx(0.4038, abs=1e-3)
    assert hi == pytest.approx(0.5962, abs=1e-3)


def test_wilson_interval_edges_stay_in_unit_interval():
    assert wilson_interval(0, 10)[0] == 0.0
    assert wilson_interval(10, 10)[1] == 1.0
    _lo, hi = wilson_interval(0, 10)
    assert 0.0 < hi < 0.35


@pytest.mark.parametrize(
    "args", [(-1, 10), (11, 10), (1, 0), (1, -5), (True, 10), (1, True)]
)
def test_wilson_interval_rejects_bad_counts(args):
    with pytest.raises((TypeError, ValueError)):
        wilson_interval(*args)


def test_bootstrap_ci_is_deterministic_for_a_seed():
    values = [0.0, 0.5, 1.0, 1.0, 0.25]
    assert bootstrap_mean_ci(values, seed=7) == bootstrap_mean_ci(values, seed=7)


def test_bootstrap_ci_brackets_the_mean_and_shrinks_with_n():
    small = bootstrap_mean_ci([0.0, 1.0] * 5, seed=0)
    large = bootstrap_mean_ci([0.0, 1.0] * 500, seed=0)
    assert small[0] <= 0.5 <= small[1]
    assert (large[1] - large[0]) < (small[1] - small[0]) / 3


def test_bootstrap_ci_constant_values_collapse():
    assert bootstrap_mean_ci([0.8, 0.8, 0.8], seed=0) == (0.8, 0.8)


@pytest.mark.parametrize(
    "values", [[], [math.nan], [math.inf], [-0.1], [1.1], ["x"], [True]]
)
def test_bootstrap_ci_rejects_bad_values(values):
    with pytest.raises((TypeError, ValueError)):
        bootstrap_mean_ci(values, seed=0)


def test_dataset_fingerprint_is_order_insensitive_and_content_sensitive():
    tasks = seed_tasks()
    assert dataset_fingerprint(tasks) == dataset_fingerprint(list(reversed(tasks)))
    changed = seed_tasks()
    first = changed[0]
    from dataclasses import replace

    changed[0] = replace(first, prompt=first.prompt + " Changed.")
    assert dataset_fingerprint(tasks) != dataset_fingerprint(changed)


def test_seed_tasks_expanded_balanced_and_valid():
    tasks = seed_tasks()
    assert len(tasks) >= 24
    for bench in Bench:
        assert sum(1 for t in tasks if t.bench is bench) >= 6
    assert len({t.domain for t in tasks}) >= 5
    assert validate_dataset(tasks) == []


def test_run_simulated_reports_ci_per_arm():
    report = run_simulated(seed_tasks(), arms=("world", "summary"))
    for arm in report["arms"].values():
        lo, hi = arm["mean_score_ci95"]
        assert 0.0 <= lo <= arm["mean_score"] <= hi <= 1.0
        assert arm["ci_method"].startswith("bootstrap")
    assert report["dataset_fingerprint"] == dataset_fingerprint(seed_tasks())


def test_no_simulated_arm_is_rigged_perfect():
    from world.benchmarks import ARMS

    report = run_simulated(seed_tasks(), arms=ARMS)
    for name, arm in report["arms"].items():
        assert arm["mean_score"] < 1.0, name


def test_simulated_answer_is_truth_order_insensitive():
    from dataclasses import replace

    tasks = seed_tasks()
    permuted = [
        replace(
            t,
            ground_truth={k: list(reversed(v)) for k, v in t.ground_truth.items()},
        )
        for t in tasks
    ]
    a = run_simulated(tasks, arms=("world", "summary"))
    b = run_simulated(permuted, arms=("world", "summary"))
    assert a["arms"] == b["arms"]


def test_bootstrap_ci_caps_resamples():
    with pytest.raises(ValueError):
        bootstrap_mean_ci([0.5, 1.0], seed=0, resamples=10**9)


def test_dataset_fingerprint_rejects_duplicate_ids():
    tasks = seed_tasks()
    with pytest.raises(ValueError):
        dataset_fingerprint(tasks + [tasks[0]])


def test_run_simulated_reports_per_bench_breakdown():
    report = run_simulated(seed_tasks(), arms=("world",))
    per_bench = report["arms"]["world"]["per_bench"]
    assert set(per_bench) == {b.value for b in Bench}
    for bench in per_bench.values():
        assert bench["tasks"] == 12  # 48 seed tasks, preregistration v2
        lo, hi = bench["mean_score_ci95"]
        assert 0.0 <= lo <= bench["mean_score"] <= hi <= 1.0


def test_single_task_ci_is_flagged_degenerate():
    report = run_simulated(seed_tasks()[:1], arms=("world",))
    assert report["arms"]["world"]["ci_degenerate"] is True
    full = run_simulated(seed_tasks(), arms=("world",))
    assert full["arms"]["world"]["ci_degenerate"] is False


def test_whitespace_padded_ids_are_flagged():
    from dataclasses import replace

    tasks = seed_tasks()
    padded = replace(tasks[0], ground_truth={"decisions": ["d-1", " d-1"]})
    problems = validate_dataset([padded, *tasks[1:]])
    assert any("whitespace" in p for p in problems)


def test_validate_dataset_flags_relabeled_duplicate_recovery_task():
    from dataclasses import replace

    from world.benchmarks import Bench

    tasks = seed_tasks()
    recovery = next(t for t in tasks if t.bench is Bench.RECOVERY)
    clone = replace(recovery, task_id="recovery-clone-1", domain="other")
    problems = validate_dataset([*tasks, clone])
    assert any("duplicate scenario" in p and "recovery-clone-1" in p for p in problems)
    with pytest.raises(ValueError, match="duplicate scenario"):
        run_simulated([*tasks, clone], arms=("world",))


def test_validate_dataset_flags_duplicate_truth_set_under_new_prompt():
    from dataclasses import replace

    from world.benchmarks import Bench

    tasks = seed_tasks()
    recovery = next(t for t in tasks if t.bench is Bench.RECOVERY)
    clone = replace(
        recovery,
        task_id="recovery-clone-2",
        prompt="A differently worded recovery prompt.",
        stages=("start", "crash", "finish"),
        failure_injection="a different failure story",
    )
    problems = validate_dataset([*tasks, clone])
    assert any(
        "duplicate ground-truth set" in p and "recovery-clone-2" in p for p in problems
    )


def test_same_prompt_distinct_truth_is_not_a_duplicate():
    from world.benchmarks import Bench, BenchTask

    first = BenchTask(
        "h-1", Bench.HANDOFF, "research", "Continue.", ("a",), {"decisions": ["d1"]}
    )
    second = BenchTask(
        "h-2", Bench.HANDOFF, "research", "Continue.", ("a",), {"decisions": ["d2"]}
    )
    problems = validate_dataset([first, second])
    assert not any("duplicate" in p for p in problems)
