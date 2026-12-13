"""Benchmark validation and simulated runner (Day 30 16:00 ramp).

Probed: validate_dataset accepts an empty task_id, a string bench,
and stages as one string; scoring functions raise raw TypeErrors
on lists/strings and accept duplicates=True. No runner existed, so
the preregistered design could not produce even a simulated,
config-fingerprinted report.
"""

import pytest

from world.benchmarks import (
    ARMS,
    Bench,
    BenchTask,
    run_simulated,
    score_drift,
    score_evidence,
    score_handoff,
    score_recovery,
    seed_tasks,
    validate_dataset,
)


def _task(**overrides):
    base = {
        "task_id": "t-1",
        "bench": Bench.HANDOFF,
        "domain": "research",
        "prompt": "Continue.",
        "stages": ("gather", "continue"),
        "ground_truth": {"decisions": ["d-1"]},
    }
    base.update(overrides)
    return BenchTask(**base)


@pytest.mark.parametrize(
    "overrides",
    [
        {"task_id": ""},
        {"task_id": "  "},
        {"task_id": 7},
        {"bench": "handoff"},
        {"domain": ""},
        {"prompt": ""},
        {"stages": "gather"},
        {"stages": ()},
        {"stages": ("",)},
        {"stages": (1,)},
        {"ground_truth": []},
        {"ground_truth": {"decisions": "d-1"}},
        {"ground_truth": {"decisions": [1]}},
        {"failure_injection": 3},
    ],
)
def test_bench_task_validates_at_construction(overrides):
    with pytest.raises((TypeError, ValueError)):
        _task(**overrides)


def test_ground_truth_is_copied_not_aliased():
    truth = {"decisions": ["d-1"]}
    task = _task(ground_truth=truth)
    truth["decisions"].append("d-2")
    assert task.ground_truth == {"decisions": ["d-1"]}


def test_validate_dataset_reports_coverage_gaps():
    problems = validate_dataset([_task()])
    assert any("recovery" in p for p in problems)
    assert validate_dataset(seed_tasks()) == []


@pytest.mark.parametrize(
    "call",
    [
        lambda: score_handoff(["a"], {"a"}),
        lambda: score_handoff({"a"}, "a"),
        lambda: score_handoff({1}, {"a"}),
        lambda: score_evidence({"a"}, ["a"]),
        lambda: score_drift({"a"}, "a"),
        lambda: score_recovery(completed={"a"}, expected={"a"}, duplicates=True),
        lambda: score_recovery(completed={"a"}, expected={"a"}, duplicates=1.5),
    ],
)
def test_scoring_rejects_bad_inputs_cleanly(call):
    with pytest.raises((TypeError, ValueError)):
        call()


def test_run_simulated_is_deterministic_and_labeled():
    first = run_simulated(seed_tasks(), arms=("world", "summary"))
    second = run_simulated(seed_tasks(), arms=("world", "summary"))
    assert first == second
    assert first["simulated"] is True
    assert "no model" in first["note"].lower()
    assert first["config_fingerprint"]
    assert set(first["arms"]) == {"world", "summary"}
    for arm in first["arms"].values():
        assert 0.0 <= arm["mean_score"] <= 1.0
        assert arm["tasks"] == 48  # preregistration v2


def test_run_simulated_fingerprint_changes_with_config():
    base = run_simulated(seed_tasks(), arms=("world",))
    other = run_simulated(seed_tasks(), arms=("summary",))
    assert base["config_fingerprint"] != other["config_fingerprint"]


def test_run_simulated_rejects_unknown_arm_and_empty():
    with pytest.raises((TypeError, ValueError)):
        run_simulated(seed_tasks(), arms=("nope",))
    with pytest.raises((TypeError, ValueError)):
        run_simulated([], arms=("world",))
    with pytest.raises((TypeError, ValueError)):
        run_simulated(seed_tasks(), arms=())


def test_all_arms_run_and_world_arm_is_not_rigged_perfect():
    report = run_simulated(seed_tasks(), arms=ARMS)
    assert set(report["arms"]) == set(ARMS)
    # The scripted agent drops and hallucinates ids by construction;
    # a perfect simulated score would mean the instrument is rigged.
    assert report["arms"]["world"]["mean_score"] < 1.0
