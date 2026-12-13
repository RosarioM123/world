"""T8 seed expansion: 24 to 48 tasks, preregistration v2.

Six tasks per bench made per-bench intervals near-uninformative
and truth sets of size 2-3 made per-task F1 coarse. The expanded
set is twelve per bench, two per domain, truth sizes spanning
1 to 5 so scorer resolution varies by design.
"""

from collections import Counter

from world.benchmarks import Bench, seed_tasks, validate_dataset

_TRUTH_KEYS = {
    Bench.HANDOFF: "decisions",
    Bench.RECOVERY: "actions",
    Bench.EVIDENCE: "evidence",
    Bench.DRIFT: "fields",
}


def test_seed_tasks_expanded_to_48_balanced():
    tasks = seed_tasks()
    assert len(tasks) == 48
    per_bench = Counter(task.bench for task in tasks)
    assert per_bench == {bench: 12 for bench in Bench}
    per_domain = Counter(task.domain for task in tasks)
    assert set(per_domain.values()) == {8}
    assert len(per_domain) == 6


def test_seed_tasks_two_per_bench_domain_cell():
    cells = Counter((task.bench, task.domain) for task in seed_tasks())
    assert set(cells.values()) == {2}
    assert len(cells) == 24


def test_seed_truth_sizes_span_one_to_five():
    sizes = {
        len(task.ground_truth[_TRUTH_KEYS[task.bench]])
        for task in seed_tasks()
    }
    assert sizes == {1, 2, 3, 4, 5}


def test_expanded_seed_dataset_validates_clean():
    assert validate_dataset(seed_tasks()) == []
