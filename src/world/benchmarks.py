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
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

__all__ = [
    "ARMS",
    "Bench",
    "BenchTask",
    "run_simulated",
    "score_drift",
    "score_evidence",
    "score_handoff",
    "score_recovery",
    "seed_tasks",
    "validate_dataset",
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
        if not isinstance(self.bench, Bench):
            raise TypeError("bench must be a Bench")
        if isinstance(self.stages, str) or not isinstance(self.stages, tuple):
            raise TypeError("stages must be a tuple of stage names")
        if not self.stages or not all(
            isinstance(stage, str) and stage.strip() for stage in self.stages
        ):
            raise ValueError("stages must be nonempty stage names")
        if not isinstance(self.ground_truth, dict):
            raise TypeError("ground_truth must be a dict")
        copied: dict[str, Any] = {}
        for key, value in self.ground_truth.items():
            if not isinstance(key, str):
                raise TypeError("ground_truth keys must be strings")
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise TypeError("ground_truth values must be lists of id strings")
            copied[key] = _FrozenList(value)
        object.__setattr__(self, "ground_truth", _FrozenDict(copied))
        if not isinstance(self.failure_injection, str):
            raise TypeError("failure_injection must be a string")


def validate_dataset(tasks: list[BenchTask]) -> list[str]:
    """Problems with a dataset, as strings; never crashes on shape.

    Non-BenchTask entries and duplicate ground-truth ids are
    reported as problems: duplicate truth ids used to inflate
    simulated scores, and a dict entry used to raise
    AttributeError instead of naming the problem.
    """
    if not isinstance(tasks, (list, tuple)):
        raise TypeError("tasks must be a list of BenchTask")
    problems: list[str] = []
    seen: set[str] = set()
    for index, task in enumerate(tasks):
        if not isinstance(task, BenchTask):
            problems.append(f"entry {index} is not a BenchTask: {type(task).__name__}")
            continue
        if task.task_id in seen:
            problems.append(f"duplicate task_id {task.task_id!r}")
        seen.add(task.task_id)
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
            duplicates = sorted({item for item in ids if ids.count(item) > 1})
            for item in duplicates:
                problems.append(
                    f"{task.task_id}: duplicate ground-truth id {item!r} under {key!r}"
                )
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
    return set(value)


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
    penalty = duplicates / max(len(expected), 1)
    return {
        "score": max(0.0, base - penalty),
        "base_f1": base,
        "duplicates": duplicates,
    }


def score_evidence(cited: set[str], supported: set[str]) -> dict[str, Any]:
    """Cited evidence ids vs ids that actually support the claims."""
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


def seed_tasks() -> list[BenchTask]:
    """Twelve seed tasks: three per bench, rotating domains.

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
    ]


# Scripted-agent behavior per arm: (drop every Nth true id,
# hallucinate one id). Deliberately imperfect for every arm,
# including world, so a simulated run can never read as a rigged
# perfect score. These numbers are instrument checks, not
# findings about any real system.
_SIMULATED_BEHAVIOR: dict[str, tuple[int, bool]] = {
    "full_history": (3, True),
    "summary": (2, True),
    "structured_state": (3, False),
    "mem0": (3, True),
    "letta": (4, True),
    "langgraph_checkpoint": (4, False),
    "world": (2, False),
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
    truth = sorted(_truth_ids(task))
    drop_every, hallucinate = _SIMULATED_BEHAVIOR[arm]
    kept = {
        item for index, item in enumerate(truth, start=1) if index % drop_every != 0
    }
    if hallucinate:
        kept.add(f"hallucinated-{task.task_id}")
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
    problems = [
        problem
        for problem in validate_dataset(tasks)
        if not problem.startswith("no tasks for bench")
    ]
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
        arm_reports[arm] = {
            "tasks": len(tasks),
            "mean_score": sum(per_task.values()) / len(per_task),
            "per_task": per_task,
        }
    return {
        "simulated": True,
        "note": "Simulated scripted agent; no model ran these tasks.",
        "config_fingerprint": fingerprint,
        "arms": arm_reports,
    }
