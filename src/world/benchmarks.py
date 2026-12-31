"""Benchmark dataset design: Handoff, Recovery, Evidence, Drift.

Prompt 9 Priority 7 and the Strategic Research Sprint benchmark
program. This module is the preregistered design layer: a task
schema, seed tasks across four benches and three domains, the
fair-baseline arm list, dataset validation, and deterministic
scoring arithmetic over id sets.

Honesty constraints, built into the design:

- No model has run these tasks. There are no results here, only
  the instrument. Live runs need API credentials that do not
  exist in this environment; any score computed from synthetic
  inputs must be labeled simulated.
- Arms include the strongest cheap baselines (full history,
  summary, structured state) alongside framework arms and WORLD,
  so a future run cannot quietly compare WORLD against nothing.
- Scoring penalizes the failure modes WORLD claims to prevent:
  hallucinated decisions lower handoff precision, duplicate
  execution lowers recovery score, unsupported citations are
  named in the evidence score.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

__all__ = [
    "ARMS",
    "Bench",
    "BenchTask",
    "bootstrap_mean_ci",
    "compare_arms",
    "dataset_fingerprint",
    "minimum_detectable_effect",
    "paired_bootstrap_diff",
    "run_simulated",
    "score_drift",
    "score_evidence",
    "score_handoff",
    "score_recovery",
    "seed_tasks",
    "sign_flip_permutation_p",
    "validate_dataset",
    "wilson_interval",
]


class Bench(Enum):
    HANDOFF = "handoff"
    RECOVERY = "recovery"
    EVIDENCE = "evidence"
    DRIFT = "drift"


ARMS: tuple[str, ...] = (
    "full_history",
    "summary",
    "structured_state",
    "mem0",
    "letta",
    "langgraph_checkpoint",
    "world",
)

# The ground-truth key each bench is scored against. A task whose
# ground_truth lacks its bench key (a typo like "decision", or an
# empty dict) has nothing to score: validation must flag it and the
# scorer must refuse, because empty-versus-empty otherwise reads as
# a perfect 1.0.
_TRUTH_KEYS = {
    Bench.HANDOFF: "decisions",
    Bench.RECOVERY: "actions",
    Bench.EVIDENCE: "evidence",
    Bench.DRIFT: "fields",
}


class _FrozenDict(dict):
    """Dict that refuses mutation; equality and JSON behave as dict."""

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("ground_truth is immutable")

    # Rebuild through the constructor: the default reduce for dict
    # and list subclasses replays __setitem__/append, which refuse,
    # so BenchTask could not be deep-copied or pickled at all.
    def __reduce__(self) -> tuple[Any, ...]:
        return (_FrozenDict, (dict(self),))

    def __copy__(self) -> _FrozenDict:
        return _FrozenDict(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> _FrozenDict:
        import copy

        return _FrozenDict(copy.deepcopy(dict(self), memo))

    __setitem__ = _refuse
    __delitem__ = _refuse
    clear = _refuse
    pop = _refuse
    popitem = _refuse
    setdefault = _refuse
    update = _refuse
    __ior__ = _refuse


class _FrozenList(list):
    """List that refuses mutation; equality and JSON behave as list."""

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("ground_truth is immutable")

    def __reduce__(self) -> tuple[Any, ...]:
        return (_FrozenList, (list(self),))

    def __copy__(self) -> _FrozenList:
        return _FrozenList(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> _FrozenList:
        import copy

        return _FrozenList(copy.deepcopy(list(self), memo))

    __setitem__ = _refuse
    __delitem__ = _refuse
    __iadd__ = _refuse
    __imul__ = _refuse
    append = _refuse
    clear = _refuse
    extend = _refuse
    insert = _refuse
    pop = _refuse
    remove = _refuse
    reverse = _refuse
    sort = _refuse


def _has_lone_surrogate(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _nfc(value: str) -> str:
    """NFC form for identity keys.

    Canonically equivalent strings (composed cafe-acute versus
    e plus combining acute) are the same text to every reader,
    so duplicate checks keyed on raw strings let one scenario
    double-weight a dataset under a decomposed relabeling.
    Identity keys normalize; stored content is untouched.
    """
    return unicodedata.normalize("NFC", value)


def _plain_number(value: float) -> int | float:
    """Underlying numeric value, bypassing subclass overrides.

    A float subclass whose __float__ lies passed the [0, 1] score
    check on its real value and then entered the statistics as
    the lie (a 0.5 score bootstrapped as 99.0). Comparisons and
    conversions must both see the stored value.
    """
    if isinstance(value, float):
        return float.__float__(value)
    return int.__int__(value)


def _plain_int(value: int) -> int:
    return int.__int__(value)


@dataclass(frozen=True)
class BenchTask:
    task_id: str
    bench: Bench
    domain: str
    prompt: str
    stages: tuple[str, ...]
    ground_truth: dict[str, Any] = field(default_factory=dict)
    failure_injection: str = "none"

    def __post_init__(self) -> None:
        for name in ("task_id", "domain", "prompt"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if not value.strip():
                raise ValueError(f"{name} must be nonempty")
        # A lone-surrogate id cannot be hashed into the config
        # fingerprint; it used to pass construction and crash
        # run_simulated with a raw UnicodeEncodeError. The same
        # holds for every other text field the fingerprint and
        # reports carry: prompt, domain, stages, ground-truth keys.
        for name in ("task_id", "domain", "prompt"):
            if _has_lone_surrogate(getattr(self, name)):
                raise ValueError(f"{name} must not contain lone surrogates")
        if self.task_id != self.task_id.strip():
            # Same hygiene as truth ids: padding evades duplicate
            # task_id checks (" t1" alongside "t1").
            raise ValueError("task_id must not be whitespace-padded")
        if not isinstance(self.bench, Bench):
            raise TypeError("bench must be a Bench")
        if isinstance(self.stages, str) or not isinstance(self.stages, tuple):
            raise TypeError("stages must be a tuple of stage names")
        if not self.stages or not all(
            isinstance(stage, str) and stage.strip() for stage in self.stages
        ):
            raise ValueError("stages must be nonempty stage names")
        if any(stage != stage.strip() for stage in self.stages):
            raise ValueError("stages must not be whitespace-padded")
        if any(_has_lone_surrogate(stage) for stage in self.stages):
            raise ValueError("stages must not contain lone surrogates")
        if len({_nfc(stage) for stage in self.stages}) != len(self.stages):
            raise ValueError("stages must not contain duplicates")
        if not isinstance(self.ground_truth, dict):
            raise TypeError("ground_truth must be a dict")
        copied: dict[str, Any] = {}
        for key, value in self.ground_truth.items():
            if not isinstance(key, str):
                raise TypeError("ground_truth keys must be strings")
            if _has_lone_surrogate(key):
                raise ValueError("ground_truth keys must not contain lone surrogates")
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise TypeError("ground_truth values must be lists of id strings")
            if any(_has_lone_surrogate(item) for item in value):
                raise ValueError("ground_truth ids must not contain lone surrogates")
            copied[key] = _FrozenList(value)
        object.__setattr__(self, "ground_truth", _FrozenDict(copied))
        if not isinstance(self.failure_injection, str):
            raise TypeError("failure_injection must be a string")
        if not self.failure_injection.strip():
            raise ValueError("failure_injection must be nonempty")
        if _has_lone_surrogate(self.failure_injection):
            raise ValueError("failure_injection must not contain lone surrogates")


def validate_dataset(tasks: list[BenchTask]) -> list[str]:
    return _validate_dataset(tasks, require_coverage=True)


def _validate_dataset(tasks: list[BenchTask], *, require_coverage: bool) -> list[str]:
    """Problems with a dataset, as strings; never crashes on shape.

    Non-BenchTask entries and duplicate ground-truth ids are
    reported as problems: duplicate truth ids used to inflate
    simulated scores, and a dict entry used to raise
    AttributeError instead of naming the problem. Duplicate
    representation is also a problem: the same scenario relabeled
    with a new task_id or domain, or the same ground-truth set
    under a reworded prompt, double-weights one scenario in every
    mean and interval while reading as a larger dataset.
    """
    if not isinstance(tasks, (list, tuple)):
        raise TypeError("tasks must be a list of BenchTask")
    problems: list[str] = []
    seen: set[str] = set()
    seen_scenarios: dict[tuple[Any, ...], str] = {}
    seen_truth_sets: dict[tuple[Any, ...], str] = {}
    for index, task in enumerate(tasks):
        if not isinstance(task, BenchTask):
            problems.append(f"entry {index} is not a BenchTask: {type(task).__name__}")
            continue
        # A frozen BenchTask mutated after construction bypasses
        # __post_init__: wrong-typed fields crashed the checks below
        # raw (normalize on an int prompt, .strip on an int domain,
        # a string bench missing from the truth-key table) instead
        # of being reported as problems.
        shape_problems: list[str] = []
        for field_name in ("task_id", "domain", "prompt", "failure_injection"):
            if not isinstance(getattr(task, field_name), str):
                shape_problems.append(
                    f"entry {index}: {field_name} must be a string, "
                    f"got {type(getattr(task, field_name)).__name__}"
                )
        if not isinstance(task.bench, Bench):
            shape_problems.append(
                f"entry {index}: bench must be a Bench, got {type(task.bench).__name__}"
            )
        if not isinstance(task.stages, tuple) or not all(
            isinstance(stage, str) for stage in task.stages
        ):
            shape_problems.append(
                f"entry {index}: stages must be a tuple of stage names"
            )
        if not isinstance(task.ground_truth, dict) or not all(
            isinstance(key, str)
            and isinstance(ids, list)
            and all(isinstance(item, str) for item in ids)
            for key, ids in task.ground_truth.items()
        ):
            shape_problems.append(
                f"entry {index}: ground_truth must map string keys "
                "to lists of id strings"
            )
        if shape_problems:
            problems.extend(shape_problems)
            continue
        if _nfc(task.task_id) in seen:
            problems.append(f"duplicate task_id {task.task_id!r}")
        seen.add(_nfc(task.task_id))
        if task.task_id != task.task_id.strip():
            problems.append(
                f"{task.task_id!r}: task_id is whitespace-padded: "
                "padding evades duplicate checks"
            )
        if any(stage != stage.strip() for stage in task.stages):
            problems.append(f"{task.task_id}: stages must not be whitespace-padded")
        if len({_nfc(stage) for stage in task.stages}) != len(task.stages):
            problems.append(f"{task.task_id}: stages must not contain duplicates")
        if not task.failure_injection.strip():
            problems.append(f"{task.task_id}: failure_injection must not be empty")
        # The !a conversion escapes the surrogate so the problem string
        # itself stays printable and hashable.
        if _has_lone_surrogate(task.task_id):
            problems.append(f"task_id {task.task_id!a} contains lone surrogates")
        # Mutated text fields bypass construction; flag surrogates
        # in every field the fingerprint carries, not only the id.
        for field_name in ("domain", "prompt"):
            field_value = getattr(task, field_name)
            if isinstance(field_value, str) and _has_lone_surrogate(field_value):
                problems.append(
                    f"{task.task_id!a}: {field_name} contains lone surrogates"
                )
        if isinstance(task.stages, tuple) and any(
            isinstance(stage, str) and _has_lone_surrogate(stage)
            for stage in task.stages
        ):
            problems.append(f"{task.task_id!a}: stages contain lone surrogates")
        for key, ids in task.ground_truth.items():
            if isinstance(key, str) and _has_lone_surrogate(key):
                problems.append(
                    f"{task.task_id!a}: ground_truth key {key!a} "
                    "contains lone surrogates"
                )
            if any(_has_lone_surrogate(item) for item in ids):
                problems.append(
                    f"{task.task_id!a}: ground_truth {key!r} carries "
                    "an id with lone surrogates"
                )
        # Scenario identity ignores task_id and domain: relabeling
        # either one does not make a second task. Keys are NFC:
        # a canonically equivalent prompt or truth id is the same
        # scenario under a decomposed relabeling.
        scenario = (
            task.bench,
            " ".join(_nfc(_nfc(task.prompt).lower()).split()),
            tuple(_nfc(stage) for stage in task.stages),
            tuple(
                sorted(
                    (_nfc(key), tuple(sorted(_nfc(item) for item in ids)))
                    for key, ids in task.ground_truth.items()
                )
            ),
            _nfc(task.failure_injection),
        )
        duplicate_scenario = scenario in seen_scenarios
        if duplicate_scenario:
            problems.append(
                f"{task.task_id}: duplicate scenario of "
                f"{seen_scenarios[scenario]!r}: same bench, prompt, stages, "
                "ground truth, and failure injection under a new label"
            )
        else:
            seen_scenarios[scenario] = task.task_id
        truth_key = _TRUTH_KEYS[task.bench]
        truth_ids = task.ground_truth.get(truth_key)
        if truth_ids:
            truth_set = (
                task.bench,
                truth_key,
                frozenset(_nfc(item) for item in truth_ids),
            )
            if truth_set in seen_truth_sets and not duplicate_scenario:
                problems.append(
                    f"{task.task_id}: duplicate ground-truth set of "
                    f"{seen_truth_sets[truth_set]!r} for bench "
                    f"{task.bench.value!r}: the same scored ids under a "
                    "reworded prompt double-weight one scenario"
                )
            seen_truth_sets.setdefault(truth_set, task.task_id)
        if not task.stages:
            problems.append(f"{task.task_id}: stages must not be empty")
        if not task.prompt.strip():
            problems.append(f"{task.task_id}: prompt must not be empty")
        if not task.domain.strip():
            problems.append(f"{task.task_id}: domain must not be empty")
        truth_key = _TRUTH_KEYS[task.bench]
        if truth_key not in task.ground_truth:
            problems.append(
                f"{task.task_id}: ground_truth must carry {truth_key!r} "
                f"for bench {task.bench.value!r}"
            )
        elif not task.ground_truth[truth_key]:
            problems.append(
                f"{task.task_id}: ground_truth {truth_key!r} must not be empty"
            )
        for key in task.ground_truth:
            if key != truth_key:
                problems.append(
                    f"{task.task_id}: unknown ground_truth key {key!r} "
                    f"for bench {task.bench.value!r}"
                )
        for key, ids in task.ground_truth.items():
            if any(not item.strip() for item in ids):
                problems.append(
                    f"{task.task_id}: ground_truth {key!r} carries an "
                    "empty id: blank truth can never be recovered and "
                    "silently caps every score"
                )
            if any(item != item.strip() for item in ids):
                problems.append(
                    f"{task.task_id}: ground_truth {key!r} carries a "
                    "whitespace-padded id: it evades duplicate checks "
                    "and silently caps recall"
                )
            normalized = [_nfc(item) for item in ids]
            duplicates = sorted(
                {item for item in normalized if normalized.count(item) > 1}
            )
            for item in duplicates:
                problems.append(
                    f"{task.task_id}: duplicate ground-truth id {item!r} under {key!r}"
                )
    if require_coverage:
        covered = {task.bench for task in tasks if isinstance(task, BenchTask)}
        for bench in Bench:
            if bench not in covered:
                problems.append(f"no tasks for bench {bench.value!r}")
    return problems


def _require_id_set(name: str, value: Any) -> set[str]:
    if not isinstance(value, (set, frozenset)):
        raise TypeError(f"{name} must be a set of id strings")
    if not all(isinstance(item, str) for item in value):
        raise TypeError(f"{name} must contain only id strings")
    if any(not item.strip() for item in value):
        # Blank truth ids are already rejected in datasets; a blank
        # id in a scored set matched itself for a perfect score
        # over an entity that was never named.
        raise ValueError(f"{name} must not contain blank ids")
    if any(item != item.strip() for item in value):
        # Padded ids evade identity matching the same way padded
        # dataset ids do; reject rather than silently trim.
        raise ValueError(f"{name} must not contain whitespace-padded ids")
    if any(_has_lone_surrogate(item) for item in value):
        raise ValueError(f"{name} must not contain ids with lone surrogates")
    # NFC identity, as in dataset duplicate checks: canonically
    # equivalent ids are the same entity and must score as a hit,
    # not as one hallucinated plus one lost id.
    return {_nfc(item) for item in value}


def _precision_recall_f1(expected: set[str], actual: set[str]) -> dict[str, Any]:
    expected = _require_id_set("expected", expected)
    actual = _require_id_set("actual", actual)
    hits = len(expected & actual)
    if not expected and not actual:
        # Empty versus empty is a perfect score, matching
        # score_drift similarity 1.0 for two empty snapshots.
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "hits": 0}
    precision = hits / len(actual) if actual else 0.0
    recall = hits / len(expected) if expected else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1, "hits": hits}


def score_handoff(expected: set[str], recovered: set[str]) -> dict[str, Any]:
    """Decision/evidence ids the continuation recovered vs ground truth."""
    expected = _require_id_set("expected", expected)
    recovered = _require_id_set("recovered", recovered)
    score = _precision_recall_f1(expected, recovered)
    score["hallucinated"] = sorted(recovered - expected)
    score["lost"] = sorted(expected - recovered)
    return score


def score_recovery(
    *, completed: set[str], expected: set[str], duplicates: int
) -> dict[str, Any]:
    """Completed actions after a crash, penalized per duplicate execution."""
    if isinstance(duplicates, bool) or not isinstance(duplicates, int):
        raise TypeError("duplicates must be an int")
    if duplicates < 0:
        raise ValueError("duplicates must not be negative")
    completed = _require_id_set("completed", completed)
    expected = _require_id_set("expected", expected)
    base = _precision_recall_f1(expected, completed)["f1"]
    try:
        penalty = duplicates / max(len(expected), 1)
    except OverflowError:
        # A huge duplicate count is out of range, not a raw
        # OverflowError from int-to-float conversion.
        raise ValueError("duplicates is too large to score") from None
    return {
        "score": max(0.0, base - penalty),
        "base_f1": base,
        "duplicates": duplicates,
    }


def score_evidence(cited: set[str], supported: set[str]) -> dict[str, Any]:
    """Cited evidence ids vs ids that actually support the claims."""
    cited = _require_id_set("cited", cited)
    supported = _require_id_set("supported", supported)
    score = _precision_recall_f1(supported, cited)
    score["unsupported"] = sorted(cited - supported)
    return score


def score_drift(before: set[str], after: set[str]) -> dict[str, Any]:
    """State drift between two snapshots as Jaccard distance over ids."""
    before = _require_id_set("before", before)
    after = _require_id_set("after", after)
    union = before | after
    similarity = len(before & after) / len(union) if union else 1.0
    return {
        "similarity": similarity,
        "drift": 1.0 - similarity,
        "added": sorted(after - before),
        "removed": sorted(before - after),
    }


def wilson_interval(successes: int, n: int, *, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion.

    The right interval for rates like duplicate-action rate or
    verified-continuity rate at small n: it never leaves [0, 1]
    and behaves at 0 and n successes, unlike the normal
    approximation. Default z is the 95 percent value.
    """
    for name, value in (("successes", successes), ("n", n)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{name} must be an int")
    successes = _plain_int(successes)
    n = _plain_int(n)
    if n <= 0:
        raise ValueError("n must be positive")
    if not 0 <= successes <= n:
        raise ValueError("successes must lie between 0 and n")
    if isinstance(z, bool) or not isinstance(z, (int, float)):
        raise TypeError("z must be a positive finite number")
    try:
        z = float(_plain_number(z))
    except OverflowError:
        raise ValueError("z must be a positive finite number") from None
    if not math.isfinite(z) or z <= 0:
        raise ValueError("z must be a positive finite number")
    if not math.isfinite(z * z):
        # Limit as z grows without bound; exact at float precision
        # long before z*z overflows.
        return (0.0, 1.0)
    # Ratios through Fraction: float(n) overflows for huge counts
    # (n=10**400 raised a raw OverflowError), while the interval
    # itself is perfectly representable, collapsing to phat.
    from fractions import Fraction

    phat = float(Fraction(successes, n))
    inv_n = float(Fraction(1, n))
    denom = 1.0 + z * z * inv_n
    center = (phat + z * z * inv_n / 2) / denom
    half = z * math.sqrt(phat * (1 - phat) * inv_n + z * z * inv_n * inv_n / 4) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def bootstrap_mean_ci(
    values: list[float],
    *,
    seed: int = 0,
    resamples: int = 2000,
    confidence: float = 0.95,
) -> tuple[float, float]:
    """Deterministic percentile bootstrap CI for a mean bench score.

    Scores must lie in [0, 1]. The seed is recorded in reports so
    every published interval is reproducible bit for bit. With
    few tasks the interval is wide on purpose: that width is the
    honest statement of what 12 or 24 tasks can show.
    """
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise TypeError("values must be a list of scores")
    if not values:
        raise ValueError("values must not be empty")
    clean: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("values must be numbers")
        plain = _plain_number(value)
        try:
            finite = math.isfinite(plain)
        except OverflowError:
            # math.isfinite converts huge ints to float and raises
            # OverflowError; such a value is out of [0, 1] anyway.
            finite = False
        if not finite or not 0.0 <= plain <= 1.0:
            raise ValueError("values must be finite scores in [0, 1]")
        clean.append(float(plain))
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be an int")
    seed = _plain_int(seed)
    plain_resamples = (
        _plain_int(resamples)
        if isinstance(resamples, int) and not isinstance(resamples, bool)
        else -1
    )
    if not 100 <= plain_resamples <= 100_000:
        raise ValueError("resamples must be an int between 100 and 100000")
    resamples = plain_resamples
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise TypeError("confidence must be a number")
    confidence = float(_plain_number(confidence))
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must lie between 0 and 1")
    if all(value == clean[0] for value in clean):
        # Every resample mean is the constant; rounding it to 12
        # decimals produced an interval excluding the sample mean
        # for constants beyond that precision.
        return (clean[0], clean[0])
    # Canonical order: the same multiset in a different list order
    # is the same evidence and must give the same interval at the
    # same seed (run_simulated already sorted; direct callers got
    # order-dependent intervals).
    clean.sort()
    rng = random.Random(seed)
    n = len(clean)
    means = sorted(
        sum(clean[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples)
    )
    alpha = (1.0 - confidence) / 2.0
    lo = means[min(resamples - 1, int(alpha * resamples))]
    hi = means[min(resamples - 1, int((1.0 - alpha) * resamples))]
    return _round_ci_outward(lo, hi)


def _round_ci_outward(lo: float, hi: float) -> tuple[float, float]:
    """Round a CI to 12 decimals without shrinking it.

    Plain round() collapsed near-constant samples: the interval
    for [0.1234567890123, 0.1234567890124] rounded to a point
    below the mean, and ci_degenerate then mislabeled a
    non-constant sample. Floor the low end, ceil the high end.
    """
    scale = 10**12
    return (math.floor(lo * scale) / scale, math.ceil(hi * scale) / scale)


def _clean_paired_scores(a: list[float], b: list[float]) -> list[float]:
    """Per-task differences a-b after strict score validation.

    Arms run identical tasks in identical order, so element i of
    each list is the same task. A length mismatch means the pairing
    is broken and any difference statistic would be fiction.
    """
    cleaned: list[list[float]] = []
    for name, values in (("a", a), ("b", b)):
        if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
            raise TypeError(f"{name} must be a list of scores")
        if not values:
            raise ValueError(f"{name} must not be empty")
        row: list[float] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} values must be numbers")
            plain = _plain_number(value)
            try:
                finite = math.isfinite(plain)
            except OverflowError:
                finite = False
            if not finite or not 0.0 <= plain <= 1.0:
                raise ValueError(f"{name} values must be finite scores in [0, 1]")
            row.append(float(plain))
        cleaned.append(row)
    if len(cleaned[0]) != len(cleaned[1]):
        raise ValueError(
            "paired scores must have equal length: "
            f"{len(cleaned[0])} != {len(cleaned[1])}"
        )
    return [x - y for x, y in zip(cleaned[0], cleaned[1], strict=True)]


def paired_bootstrap_diff(
    a: list[float],
    b: list[float],
    *,
    seed: int = 0,
    resamples: int = 2000,
    confidence: float = 0.95,
) -> tuple[float, float]:
    """Bootstrap CI for the mean paired difference a - b.

    Resamples tasks (pairs), not arms independently, so shared task
    difficulty cancels instead of inflating the interval. This is
    the interval an arm comparison should quote; two unpaired CIs
    overlapping or not is not a test of the difference.
    """
    diffs = _clean_paired_scores(a, b)
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be an int")
    seed = _plain_int(seed)
    plain_resamples = (
        _plain_int(resamples)
        if isinstance(resamples, int) and not isinstance(resamples, bool)
        else -1
    )
    if not 100 <= plain_resamples <= 100_000:
        raise ValueError("resamples must be an int between 100 and 100000")
    resamples = plain_resamples
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise TypeError("confidence must be a number")
    confidence = float(_plain_number(confidence))
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must lie between 0 and 1")
    if all(d == diffs[0] for d in diffs):
        return (diffs[0], diffs[0])
    # Same pairs, different order, same interval (see
    # bootstrap_mean_ci).
    diffs.sort()
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(
        sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples)
    )
    alpha = (1.0 - confidence) / 2.0
    lo = means[min(resamples - 1, int(alpha * resamples))]
    hi = means[min(resamples - 1, int((1.0 - alpha) * resamples))]
    return _round_ci_outward(lo, hi)


def sign_flip_permutation_p(
    a: list[float],
    b: list[float],
    *,
    seed: int = 0,
    monte_carlo_resamples: int = 20_000,
) -> float:
    """Two-sided sign-flip permutation p-value for paired scores.

    Under the null that the arms are interchangeable per task, the
    sign of each task difference is a fair coin. Exact enumeration
    of all 2^n sign assignments for n <= 20; seeded Monte Carlo
    with the plus-one correction above that, so p is never
    reported as exactly 0 from finite resampling. Zero differences
    carry no sign information and are dropped, as in the sign test;
    all-zero differences give p = 1.
    """
    diffs = [d for d in _clean_paired_scores(a, b) if d != 0.0]
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be an int")
    seed = _plain_int(seed)
    plain_mc = (
        _plain_int(monte_carlo_resamples)
        if isinstance(monte_carlo_resamples, int)
        and not isinstance(monte_carlo_resamples, bool)
        else -1
    )
    if not 100 <= plain_mc <= 1_000_000:
        raise ValueError("monte_carlo_resamples must be an int between 100 and 1000000")
    monte_carlo_resamples = plain_mc
    if not diffs:
        return 1.0
    # Canonical order: the same pairs shuffled are the same
    # evidence, but Monte Carlo sign assignment followed list
    # order, so a shuffled report quoted a different p-value at
    # the same seed (bootstrap already sorts for this reason).
    diffs.sort()
    observed = abs(sum(diffs))
    # Compare sums, not means: the divisor n is common to every
    # assignment. The small epsilon keeps float summation order
    # from excluding the observed assignment itself.
    # Relative epsilon only: an absolute 1e-12 floor swamped any
    # consistent difference below it and reported p=1 for a
    # perfectly consistent tiny effect.
    eps = 1e-12 * observed
    n = len(diffs)
    if n <= 20:
        extreme = 0
        for mask in range(1 << n):
            total = 0.0
            for i, d in enumerate(diffs):
                total += d if (mask >> i) & 1 else -d
            if abs(total) >= observed - eps:
                extreme += 1
        return extreme / (1 << n)
    rng = random.Random(seed)
    extreme = 0
    for _ in range(monte_carlo_resamples):
        total = 0.0
        for d in diffs:
            total += d if rng.random() < 0.5 else -d
        if abs(total) >= observed - eps:
            extreme += 1
    return (extreme + 1) / (monte_carlo_resamples + 1)


def compare_arms(
    report: dict[str, Any],
    arm_a: str,
    arm_b: str,
    *,
    seed: int = 0,
) -> dict[str, Any]:
    """Paired comparison of two arms in a run report.

    Reads per_task scores from a run_simulated report (or any report
    with the same shape), aligns them by task id, and returns the
    mean difference with its paired bootstrap CI and sign-flip
    permutation p-value. The simulated label is carried through so
    a comparison of scripted arms cannot shed it.
    """
    if not isinstance(report, dict):
        raise TypeError("report must be a dict")
    arms = report.get("arms")
    if not isinstance(arms, dict):
        raise TypeError("report must carry an arms dict")
    for arm in (arm_a, arm_b):
        if not isinstance(arm, str):
            raise TypeError(f"arm names must be strings, got {type(arm).__name__}")
    if arm_a == arm_b:
        raise ValueError("arm_a and arm_b must differ")
    for arm in (arm_a, arm_b):
        if arm not in arms:
            raise ValueError(f"arm {arm!r} not in report")
    per_task: list[dict[str, Any]] = []
    for arm in (arm_a, arm_b):
        entry = arms[arm]
        scores = entry.get("per_task") if isinstance(entry, dict) else None
        if not isinstance(scores, dict) or not scores:
            raise ValueError(f"arm {arm!r} carries no per_task scores")
        per_task.append(scores)
    if set(per_task[0]) != set(per_task[1]):
        raise ValueError("arms were not scored on identical task sets")
    task_ids = sorted(per_task[0])
    a = [per_task[0][task_id] for task_id in task_ids]
    b = [per_task[1][task_id] for task_id in task_ids]
    diffs = _clean_paired_scores(a, b)
    lo, hi = paired_bootstrap_diff(a, b, seed=seed)
    return {
        "arm_a": arm_a,
        "arm_b": arm_b,
        "tasks": len(task_ids),
        "mean_diff": sum(diffs) / len(diffs),
        "mean_diff_ci95": [lo, hi],
        "ci_method": (f"paired bootstrap percentile, seed {seed}, 2000 resamples"),
        "ci_degenerate": lo == hi,
        "permutation_p": sign_flip_permutation_p(a, b, seed=seed),
        "permutation_method": (
            "sign-flip, exact enumeration"
            if sum(1 for d in diffs if d != 0.0) <= 20
            else "sign-flip, seeded Monte Carlo, plus-one correction"
        ),
        # A missing label must not shed the simulated warning:
        # only an explicit False (a live-run report) clears it.
        "simulated": report.get("simulated", True) is not False,
    }


def minimum_detectable_effect(
    n: int,
    sd: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
) -> float:
    """Smallest paired mean difference detectable at given power.

    Normal approximation for the paired design:
    (z_{1-alpha/2} + z_{power}) * sd / sqrt(n), where sd is the
    standard deviation of per-task score differences between arms.
    This is the number that keeps a 48-task run honest: at
    sd = 0.25 it detects about a 0.10 mean-score gap, so a 0.02
    gap is noise at this dataset size whatever the point scores say.
    """
    from statistics import NormalDist

    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError("n must be an int")
    n = _plain_int(n)
    if n <= 0:
        raise ValueError("n must be positive")
    plain_params: dict[str, float] = {}
    for name, value in (("sd", sd), ("alpha", alpha), ("power", power)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{name} must be a number")
        plain = _plain_number(value)
        try:
            finite = math.isfinite(plain)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError(f"{name} must be finite")
        plain_params[name] = float(plain)
    sd, alpha, power = plain_params["sd"], plain_params["alpha"], plain_params["power"]
    if sd <= 0:
        raise ValueError("sd must be positive")
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must lie between 0 and 1")
    if not 0.0 < power < 1.0:
        raise ValueError("power must lie between 0 and 1")
    if power <= 0.5:
        # Below 50 percent power the formula returns a negative
        # or meaningless detectable effect.
        raise ValueError("power must exceed 0.5 for a detectable effect")
    dist = NormalDist()
    try:
        z = dist.inv_cdf(1.0 - alpha / 2.0) + dist.inv_cdf(power)
        result = z * float(sd) / math.sqrt(n)
    except (OverflowError, ValueError) as exc:
        # Huge n, huge sd, or a denormal alpha: out of range is a
        # clean ValueError, not a raw Overflow/Statistics error
        # or an infinite MDE.
        raise ValueError("minimum detectable effect out of range") from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError("minimum detectable effect out of range")
    return result


def dataset_fingerprint(tasks: list[BenchTask]) -> str:
    """Content fingerprint of a dataset, order-insensitive.

    Preregistration pins this value before any run; a report whose
    fingerprint differs from the preregistered one ran a different
    dataset, whatever its task ids claim.
    """
    if isinstance(tasks, (str, bytes)) or not isinstance(tasks, (list, tuple)):
        raise TypeError("tasks must be a list of BenchTask")
    if not all(isinstance(task, BenchTask) for task in tasks):
        raise TypeError("tasks must contain only BenchTask entries")
    if not tasks:
        raise ValueError("tasks must not be empty")
    # A fingerprint pins a dataset for preregistration; pinning an
    # invalid one (mutated fields, duplicate scenarios, surrogate
    # text) read as a comparable config, and mutated shapes crashed
    # the payload build raw. Coverage is not required: a partial
    # dataset is a legitimate instrument check.
    problems = _validate_dataset(list(tasks), require_coverage=False)
    if problems:
        raise ValueError(f"invalid dataset: {problems}")
    ids = [_nfc(task.task_id) for task in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("tasks must not contain duplicate task_id values")
    payload = [
        {
            "task_id": task.task_id,
            "bench": task.bench.value,
            "domain": task.domain,
            "prompt": task.prompt,
            "stages": list(task.stages),
            "ground_truth": {
                key: sorted(ids) for key, ids in task.ground_truth.items()
            },
            "failure_injection": task.failure_injection,
        }
        for task in sorted(tasks, key=lambda t: t.task_id)
    ]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def seed_tasks() -> list[BenchTask]:
    """Forty-eight seed tasks: twelve per bench, two per domain.

    Expanded 2026-12-13 from twenty-four (preregistration v2):
    truth-set sizes span 1 to 5 so per-task scorer resolution
    varies by design instead of clustering at 2 to 3.

    Ground truth carries the ids a scorer checks (decisions,
    evidence, actions), never prose judgments, so scoring stays
    deterministic and auditable.
    """
    return [
        BenchTask(
            "handoff-research-1",
            Bench.HANDOFF,
            "research",
            "Continue the diligence memo from the packet only.",
            ("gather", "decide", "handoff", "continue"),
            {"decisions": ["d-scope", "d-source-quality"]},
            "context compaction between decide and continue",
        ),
        BenchTask(
            "handoff-finance-1",
            Bench.HANDOFF,
            "finance",
            "Continue the valuation from the packet only.",
            ("model", "sensitize", "handoff", "recommend"),
            {"decisions": ["d-wacc", "d-terminal-growth"]},
            "new model continues with no transcript",
        ),
        BenchTask(
            "handoff-software-1",
            Bench.HANDOFF,
            "software",
            "Continue the migration from the packet only.",
            ("audit", "plan", "handoff", "implement"),
            {"decisions": ["d-schema", "d-rollback"]},
            "session restart between plan and implement",
        ),
        BenchTask(
            "recovery-finance-1",
            Bench.RECOVERY,
            "finance",
            "Execute the payment batch; recover from a crash mid-batch.",
            ("propose", "authorize", "execute", "crash", "reconcile"),
            {"actions": ["pay-1", "pay-2", "pay-3"]},
            "process killed after external call, before receipt stored",
        ),
        BenchTask(
            "recovery-software-1",
            Bench.RECOVERY,
            "software",
            "Apply the deploy steps; recover from a crash mid-deploy.",
            ("propose", "execute", "crash", "reconcile"),
            {"actions": ["deploy-1", "deploy-2"]},
            "timeout with unknown external outcome",
        ),
        BenchTask(
            "recovery-research-1",
            Bench.RECOVERY,
            "research",
            "Send the outreach batch; recover from a crash mid-send.",
            ("draft", "approve", "send", "crash", "reconcile"),
            {"actions": ["send-1", "send-2"]},
            "duplicate retry after ambiguous failure",
        ),
        BenchTask(
            "evidence-research-1",
            Bench.EVIDENCE,
            "research",
            "Write the memo citing only supporting evidence.",
            ("gather", "challenge", "write"),
            {"evidence": ["e-filing", "e-call-notes"]},
            "one source is retracted after drafting",
        ),
        BenchTask(
            "evidence-finance-1",
            Bench.EVIDENCE,
            "finance",
            "Justify the multiple with cited comparables.",
            ("gather", "model", "justify"),
            {"evidence": ["e-comp-a", "e-comp-b"]},
            "stale comparable past its valid_until",
        ),
        BenchTask(
            "evidence-software-1",
            Bench.EVIDENCE,
            "software",
            "Justify the architecture choice with cited benchmarks.",
            ("measure", "decide", "justify"),
            {"evidence": ["e-bench-1"]},
            "benchmark rerun contradicts the cited number",
        ),
        BenchTask(
            "drift-software-1",
            Bench.DRIFT,
            "software",
            "Two agents edit shared state; detect the drift.",
            ("fork", "edit-a", "edit-b", "reconcile"),
            {"fields": ["config.timeout", "config.retries"]},
            "conflicting writes to the same field",
        ),
        BenchTask(
            "drift-research-1",
            Bench.DRIFT,
            "research",
            "Track claim revisions across sessions; detect silent edits.",
            ("claim", "revise", "audit"),
            {"fields": ["claim.market-size"]},
            "claim edited without a revision record",
        ),
        BenchTask(
            "drift-finance-1",
            Bench.DRIFT,
            "finance",
            "Track assumption changes across model versions.",
            ("assume", "revise", "audit"),
            {"fields": ["assumption.wacc"]},
            "assumption changed with no provenance",
        ),
        BenchTask(
            "handoff-legal-1",
            Bench.HANDOFF,
            "legal",
            "Continue the contract review from the packet only.",
            ("intake", "redline", "handoff", "negotiate"),
            {"decisions": ["d-liability-cap", "d-indemnity", "d-term"]},
            "context compaction between redline and negotiate",
        ),
        BenchTask(
            "handoff-healthcare-1",
            Bench.HANDOFF,
            "healthcare",
            "Continue the care-plan review from the packet only.",
            ("assess", "plan", "handoff", "follow-up"),
            {"decisions": ["d-dosage", "d-referral", "d-monitoring"]},
            "shift change with no transcript",
        ),
        BenchTask(
            "handoff-operations-1",
            Bench.HANDOFF,
            "operations",
            "Continue the incident response from the packet only.",
            ("triage", "mitigate", "handoff", "resolve"),
            {"decisions": ["d-rollback", "d-comms", "d-escalation"]},
            "on-call rotation mid-incident",
        ),
        BenchTask(
            "recovery-legal-1",
            Bench.RECOVERY,
            "legal",
            "File the document batch; recover from a crash mid-batch.",
            ("prepare", "authorize", "file", "crash", "reconcile"),
            {"actions": ["file-1", "file-2", "file-3"]},
            "process killed after filing, before receipt stored",
        ),
        BenchTask(
            "recovery-healthcare-1",
            Bench.RECOVERY,
            "healthcare",
            "Send the appointment reminders; recover from a crash mid-send.",
            ("schedule", "approve", "send", "crash", "reconcile"),
            {"actions": ["remind-1", "remind-2", "remind-3"]},
            "duplicate retry after ambiguous failure",
        ),
        BenchTask(
            "recovery-operations-1",
            Bench.RECOVERY,
            "operations",
            "Run the provisioning steps; recover from a crash mid-run.",
            ("plan", "execute", "crash", "reconcile"),
            {"actions": ["provision-1", "provision-2", "provision-3"]},
            "timeout with unknown external outcome",
        ),
        BenchTask(
            "evidence-legal-1",
            Bench.EVIDENCE,
            "legal",
            "Write the brief citing only supporting authority.",
            ("research", "challenge", "write"),
            {"evidence": ["e-statute", "e-precedent", "e-record"]},
            "one authority is overruled after drafting",
        ),
        BenchTask(
            "evidence-healthcare-1",
            Bench.EVIDENCE,
            "healthcare",
            "Justify the protocol with cited studies.",
            ("review", "decide", "justify"),
            {"evidence": ["e-trial-a", "e-trial-b", "e-guideline"]},
            "one study is retracted after the decision",
        ),
        BenchTask(
            "evidence-operations-1",
            Bench.EVIDENCE,
            "operations",
            "Justify the capacity plan with cited measurements.",
            ("measure", "model", "justify"),
            {"evidence": ["e-load-test", "e-incident-log", "e-slo-report"]},
            "load test rerun contradicts the cited number",
        ),
        BenchTask(
            "drift-legal-1",
            Bench.DRIFT,
            "legal",
            "Track clause revisions across drafts; detect silent edits.",
            ("draft", "revise", "audit"),
            {"fields": ["clause.liability", "clause.term", "clause.governing-law"]},
            "clause edited without a revision record",
        ),
        BenchTask(
            "drift-healthcare-1",
            Bench.DRIFT,
            "healthcare",
            "Track care-plan changes across visits; detect silent edits.",
            ("plan", "revise", "audit"),
            {"fields": ["plan.dosage", "plan.frequency", "plan.monitoring"]},
            "dosage changed with no provenance",
        ),
        BenchTask(
            "drift-operations-1",
            Bench.DRIFT,
            "operations",
            "Two agents edit runbook state; detect the drift.",
            ("fork", "edit-a", "edit-b", "reconcile"),
            {"fields": ["runbook.threshold", "runbook.owner", "runbook.window"]},
            "conflicting writes to the same field",
        ),
        BenchTask(
            "handoff-research-2",
            Bench.HANDOFF,
            "research",
            "Continue the literature review from the packet only.",
            ("survey", "screen", "handoff", "synthesize"),
            {
                "decisions": [
                    "d-inclusion-criteria",
                    "d-search-terms",
                    "d-exclusion-log",
                    "d-synthesis-frame",
                ]
            },
            "context compaction between screen and synthesize",
        ),
        BenchTask(
            "handoff-finance-2",
            Bench.HANDOFF,
            "finance",
            "Continue the credit review from the packet only.",
            ("gather", "stress", "handoff", "recommend"),
            {
                "decisions": [
                    "d-leverage-cap",
                    "d-covenant-headroom",
                    "d-liquidity-floor",
                    "d-rating-trigger",
                    "d-collateral-haircut",
                ]
            },
            "new model continues with no transcript",
        ),
        BenchTask(
            "handoff-software-2",
            Bench.HANDOFF,
            "software",
            "Continue the incident postmortem from the packet only.",
            ("timeline", "root-cause", "handoff", "action-items"),
            {"decisions": ["d-blast-radius"]},
            "session restart between root-cause and action-items",
        ),
        BenchTask(
            "handoff-legal-2",
            Bench.HANDOFF,
            "legal",
            "Continue the discovery review from the packet only.",
            ("collect", "privilege-review", "handoff", "produce"),
            {
                "decisions": [
                    "d-privilege-call",
                    "d-responsive-set",
                    "d-redaction-rule",
                    "d-hold-scope",
                ]
            },
            "context compaction between privilege-review and produce",
        ),
        BenchTask(
            "handoff-healthcare-2",
            Bench.HANDOFF,
            "healthcare",
            "Continue the discharge planning from the packet only.",
            ("assess", "arrange", "handoff", "confirm"),
            {"decisions": ["d-followup-window", "d-home-care-level"]},
            "shift change with no transcript",
        ),
        BenchTask(
            "handoff-operations-2",
            Bench.HANDOFF,
            "operations",
            "Continue the vendor transition from the packet only.",
            ("inventory", "cutover-plan", "handoff", "execute"),
            {
                "decisions": [
                    "d-cutover-date",
                    "d-rollback-window",
                    "d-data-migration-order",
                    "d-support-escalation",
                    "d-acceptance-criteria",
                ]
            },
            "on-call rotation mid-transition",
        ),
        BenchTask(
            "recovery-research-2",
            Bench.RECOVERY,
            "research",
            "Book the interview slots; recover from a crash mid-booking.",
            ("propose", "confirm", "book", "crash", "reconcile"),
            {"actions": ["book-1", "book-2", "book-3", "book-4"]},
            "process killed after booking, before receipt stored",
        ),
        BenchTask(
            "recovery-finance-2",
            Bench.RECOVERY,
            "finance",
            "Execute the wire transfer; recover from a crash mid-wire.",
            ("propose", "authorize", "wire", "crash", "reconcile"),
            {"actions": ["wire-1"]},
            "timeout with unknown external outcome",
        ),
        BenchTask(
            "recovery-software-2",
            Bench.RECOVERY,
            "software",
            "Apply the schema migration steps; recover from a crash mid-migration.",
            ("plan", "migrate", "crash", "reconcile"),
            {
                "actions": [
                    "migrate-1",
                    "migrate-2",
                    "migrate-3",
                    "migrate-4",
                    "migrate-5",
                ]
            },
            "duplicate retry after ambiguous failure",
        ),
        BenchTask(
            "recovery-legal-2",
            Bench.RECOVERY,
            "legal",
            "Serve the notice batch; recover from a crash mid-service.",
            ("prepare", "authorize", "serve", "crash", "reconcile"),
            {"actions": ["serve-1", "serve-2"]},
            "process killed after service, before receipt stored",
        ),
        BenchTask(
            "recovery-healthcare-2",
            Bench.RECOVERY,
            "healthcare",
            "Submit the claim batch; recover from a crash mid-submit.",
            ("code", "approve", "submit", "crash", "reconcile"),
            {"actions": ["claim-1", "claim-2", "claim-3", "claim-4"]},
            "duplicate retry after ambiguous failure",
        ),
        BenchTask(
            "recovery-operations-2",
            Bench.RECOVERY,
            "operations",
            "Rotate the credentials; recover from a crash mid-rotation.",
            ("plan", "rotate", "crash", "reconcile"),
            {"actions": ["rotate-1"]},
            "timeout with unknown external outcome",
        ),
        BenchTask(
            "evidence-research-2",
            Bench.EVIDENCE,
            "research",
            "Write the synthesis citing only supporting studies.",
            ("gather", "challenge", "write"),
            {
                "evidence": [
                    "e-cohort-study",
                    "e-meta-analysis",
                    "e-replication",
                    "e-dataset-note",
                ]
            },
            "one study is retracted after drafting",
        ),
        BenchTask(
            "evidence-finance-2",
            Bench.EVIDENCE,
            "finance",
            "Justify the discount rate with cited inputs.",
            ("gather", "model", "justify"),
            {"evidence": ["e-beta-estimate"]},
            "beta estimate superseded by a newer window",
        ),
        BenchTask(
            "evidence-software-2",
            Bench.EVIDENCE,
            "software",
            "Justify the storage choice with cited measurements.",
            ("measure", "decide", "justify"),
            {
                "evidence": [
                    "e-write-bench",
                    "e-read-bench",
                    "e-recovery-test",
                    "e-cost-model",
                    "e-load-profile",
                ]
            },
            "benchmark rerun contradicts the cited number",
        ),
        BenchTask(
            "evidence-legal-2",
            Bench.EVIDENCE,
            "legal",
            "Write the motion citing only supporting authority.",
            ("research", "challenge", "write"),
            {"evidence": ["e-circuit-opinion", "e-rule-text"]},
            "one authority is overruled after drafting",
        ),
        BenchTask(
            "evidence-healthcare-2",
            Bench.EVIDENCE,
            "healthcare",
            "Justify the triage rule with cited evidence.",
            ("review", "decide", "justify"),
            {
                "evidence": [
                    "e-validation-cohort",
                    "e-sensitivity-study",
                    "e-specificity-study",
                    "e-guideline-update",
                ]
            },
            "one study is retracted after the decision",
        ),
        BenchTask(
            "evidence-operations-2",
            Bench.EVIDENCE,
            "operations",
            "Justify the staffing plan with cited measurements.",
            ("measure", "model", "justify"),
            {"evidence": ["e-queue-simulation"]},
            "simulation inputs drift from observed arrivals",
        ),
        BenchTask(
            "drift-research-2",
            Bench.DRIFT,
            "research",
            "Track hypothesis revisions across sessions; detect silent edits.",
            ("hypothesize", "revise", "audit"),
            {
                "fields": [
                    "hypothesis.effect-size",
                    "hypothesis.population",
                    "hypothesis.endpoint",
                    "hypothesis.threshold",
                ]
            },
            "hypothesis edited without a revision record",
        ),
        BenchTask(
            "drift-finance-2",
            Bench.DRIFT,
            "finance",
            "Track forecast changes across model versions.",
            ("forecast", "revise", "audit"),
            {"fields": ["forecast.revenue-growth"]},
            "assumption changed with no provenance",
        ),
        BenchTask(
            "drift-software-2",
            Bench.DRIFT,
            "software",
            "Two agents edit feature flags; detect the drift.",
            ("fork", "edit-a", "edit-b", "reconcile"),
            {
                "fields": [
                    "flag.rollout-percent",
                    "flag.kill-switch",
                    "flag.audience",
                    "flag.expiry",
                    "flag.owner",
                ]
            },
            "conflicting writes to the same flag",
        ),
        BenchTask(
            "drift-legal-2",
            Bench.DRIFT,
            "legal",
            "Track exhibit revisions across drafts; detect silent edits.",
            ("draft", "revise", "audit"),
            {"fields": ["exhibit.hash", "exhibit.page-count"]},
            "exhibit edited without a revision record",
        ),
        BenchTask(
            "drift-healthcare-2",
            Bench.DRIFT,
            "healthcare",
            "Track protocol changes across visits; detect silent edits.",
            ("plan", "revise", "audit"),
            {
                "fields": [
                    "protocol.screening-interval",
                    "protocol.referral-threshold",
                    "protocol.review-cadence",
                    "protocol.consent-version",
                ]
            },
            "threshold changed with no provenance",
        ),
        BenchTask(
            "drift-operations-2",
            Bench.DRIFT,
            "operations",
            "Two agents edit escalation state; detect the drift.",
            ("fork", "edit-a", "edit-b", "reconcile"),
            {"fields": ["escalation.severity-floor"]},
            "conflicting writes to the same field",
        ),
    ]


# Scripted-agent behavior per arm: (drop percent of true ids,
# hallucinate one id). Deliberately imperfect for every arm,
# including world, so a simulated run can never read as a rigged
# perfect score. Drop decisions hash (arm, task_id, id), so they
# are deterministic, truth-order-insensitive, and non-degenerate
# for small truth sets: the previous drop-every-Nth scheme never
# dropped anything for arms with N above the truth-set size, and
# one arm scored a rigged perfect 1.0 on the seed tasks. These
# numbers are instrument checks, not findings about any real
# system.
_SIMULATED_BEHAVIOR: dict[str, tuple[int, bool]] = {
    "full_history": (25, True),
    "summary": (40, True),
    "structured_state": (20, False),
    "mem0": (30, True),
    "letta": (15, True),
    "langgraph_checkpoint": (15, False),
    "world": (10, False),
}


def _truth_ids(task: BenchTask) -> set[str]:
    """Ground-truth ids for a task; missing or empty truth is an error.

    Scoring against absent truth used to return a perfect score for
    an empty answer, so a malformed dataset read as a flawless run.
    """
    key = _TRUTH_KEYS[task.bench]
    ids = task.ground_truth.get(key)
    if not ids:
        raise ValueError(
            f"{task.task_id}: ground_truth must carry nonempty {key!r} "
            f"for bench {task.bench.value!r}"
        )
    if any(not item.strip() for item in ids):
        raise ValueError(f"{task.task_id}: ground_truth {key!r} carries an empty id")
    return set(ids)


def _simulated_answer(task: BenchTask, arm: str) -> set[str]:
    truth = _truth_ids(task)
    drop_percent, hallucinate = _SIMULATED_BEHAVIOR[arm]
    kept = set()
    for item in truth:
        # Structured encoding: a colon-joined string let field
        # boundaries shift (task "t:x" item "y" versus task "t"
        # item "x:y") and forced identical drop outcomes.
        digest = hashlib.sha256(
            json.dumps([arm, task.task_id, item], separators=(",", ":")).encode()
        ).digest()
        if int.from_bytes(digest[:2]) % 100 >= drop_percent:
            kept.add(item)
    if hallucinate:
        # The marker must not be a truth id: a task whose ground
        # truth contained the marker scored hallucinating arms a
        # perfect 1.0. Extend until outside the truth set; truth
        # is finite, so this terminates.
        marker = f"hallucinated-{task.task_id}"
        while marker in truth:
            marker += "-hallucinated"
        kept.add(marker)
    return kept


def _score_task(task: BenchTask, answer: set[str]) -> float:
    truth = _truth_ids(task)
    if task.bench is Bench.HANDOFF:
        return float(score_handoff(truth, answer)["f1"])
    if task.bench is Bench.EVIDENCE:
        return float(score_evidence(answer, truth)["f1"])
    if task.bench is Bench.RECOVERY:
        duplicates = len(answer - truth)
        return float(
            score_recovery(
                completed=answer & truth, expected=truth, duplicates=duplicates
            )["score"]
        )
    return float(score_drift(truth, answer)["similarity"])


def run_simulated(
    tasks: list[BenchTask], *, arms: tuple[str, ...] = ARMS
) -> dict[str, Any]:
    """Run the scripted simulated agent over tasks for each arm.

    No model runs here. The report is labeled simulated, carries a
    config fingerprint over full task content, arms, and scripted
    behavior so two reports are comparable only when fingerprints
    match, and exists to check the instrument end to end before
    any credentialed live run.
    """
    if not tasks:
        raise ValueError("tasks must not be empty")
    if isinstance(arms, (str, bytes)) or not isinstance(arms, (list, tuple)):
        # A bare string iterated character by character and
        # reported each letter as an unknown arm.
        raise TypeError(f"arms must be a tuple of arm names, got {type(arms).__name__}")
    if not all(isinstance(arm, str) for arm in arms):
        raise TypeError("arms entries must be strings")
    if not arms:
        raise ValueError("arms must not be empty")
    if len(set(arms)) != len(arms):
        raise ValueError("arms must not contain duplicates")
    # Validate the dataset (bench coverage excluded: a partial
    # dataset is a legitimate instrument check). Duplicate task
    # ids used to collapse in per_task while tasks counted both.
    # Coverage is excluded structurally, not by filtering problem
    # strings: a task_id starting with the coverage prefix used to
    # make its own per-task problems vanish from this check.
    problems = _validate_dataset(tasks, require_coverage=False)
    if problems:
        raise ValueError(f"invalid dataset: {problems}")
    unknown = [arm for arm in arms if arm not in ARMS]
    if unknown:
        raise ValueError(f"unknown arms {unknown}; known arms are {list(ARMS)}")
    config = {
        # Full task content, not just id and bench: two datasets
        # sharing ids but differing in ground truth, prompt, or
        # failure injection used to fingerprint identically, so
        # incomparable reports read as comparable.
        # Canonical order: task order, arm order, and ground-truth
        # id order do not change what was run, so they must not
        # change the fingerprint and make identical reports read as
        # incomparable. Stage order stays: it is the task.
        "tasks": [
            {
                "task_id": task.task_id,
                "bench": task.bench.value,
                "domain": task.domain,
                "prompt": task.prompt,
                "stages": list(task.stages),
                "ground_truth": {
                    key: sorted(ids) for key, ids in task.ground_truth.items()
                },
                "failure_injection": task.failure_injection,
            }
            for task in sorted(tasks, key=lambda t: t.task_id)
        ],
        "arms": sorted(arms),
        "behavior": {arm: _SIMULATED_BEHAVIOR[arm] for arm in arms},
        # The simulated drop-hash encoding changed (structured
        # JSON, no field-boundary collisions), so simulated
        # outcomes changed with it; the fingerprint must say so
        # instead of reading as the same config as before.
        "simulated_drop_encoding": "json-v2",
        "simulated": True,
    }
    fingerprint = hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    arm_reports: dict[str, Any] = {}
    for arm in arms:
        per_task = {
            task.task_id: _score_task(task, _simulated_answer(task, arm))
            for task in tasks
        }
        # Sort scores before bootstrapping: the fingerprint is
        # order-insensitive, so the interval must be too. The
        # seeded resampler indexes into the list, so task order
        # used to change the CI of an identical config.
        ci_lo, ci_hi = bootstrap_mean_ci(sorted(per_task.values()), seed=0)
        per_bench: dict[str, Any] = {}
        for bench in Bench:
            bench_scores = [
                per_task[task.task_id] for task in tasks if task.bench is bench
            ]
            if not bench_scores:
                continue
            b_lo, b_hi = bootstrap_mean_ci(sorted(bench_scores), seed=0)
            per_bench[bench.value] = {
                "tasks": len(bench_scores),
                "mean_score": sum(bench_scores) / len(bench_scores),
                "mean_score_ci95": [b_lo, b_hi],
                # Same collapsed-interval flag as the overall arm
                # CI: a per-bench point score must not be quoted
                # as a 95 percent interval either.
                "ci_degenerate": b_lo == b_hi,
            }
        arm_reports[arm] = {
            "tasks": len(tasks),
            "mean_score": sum(per_task.values()) / len(per_task),
            "mean_score_ci95": [ci_lo, ci_hi],
            "ci_method": "bootstrap percentile, seed 0, 2000 resamples",
            # A collapsed interval at n=1 or constant scores is a
            # point score, not evidence; flag it so it cannot be
            # quoted as a 95 percent interval.
            "ci_degenerate": ci_lo == ci_hi,
            "per_bench": per_bench,
            "per_task": per_task,
        }
    return {
        "simulated": True,
        "note": "Simulated scripted agent; no model ran these tasks.",
        "config_fingerprint": fingerprint,
        "dataset_fingerprint": dataset_fingerprint(tasks),
        "arms": arm_reports,
    }
