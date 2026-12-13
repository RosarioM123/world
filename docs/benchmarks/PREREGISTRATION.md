# Benchmark preregistration (T8, 2026-12-12)

Status: preregistered instrument. No model has run these tasks.
No results exist. Any number produced by the simulated runner is
an instrument check on a scripted agent and must be labeled
simulated wherever it appears.

## Dataset

- 24 seed tasks, six per bench (HandoffBench, RecoveryBench,
  EvidenceBench, DriftBench), six domains (research, finance,
  software, legal, healthcare, operations), defined in
  `src/world/benchmarks.py::seed_tasks`.
- Dataset fingerprint (content hash, order-insensitive):
  `39d3a697d54f6c4dbd97431ba911c1fc36543613823a3ae45f698d3bd8e89f5c`
- A run whose `dataset_fingerprint` differs from the value above
  ran a different dataset, whatever its task ids claim. Expanding
  toward 50 tasks changes the fingerprint and requires a new
  preregistration entry, not a silent edit of this one.

## Arms (fair baselines, fixed in advance)

`full_history`, `summary`, `structured_state`, `mem0`, `letta`,
`langgraph_checkpoint`, `world`. The cheap baselines stay in every
run; WORLD is never compared against nothing. Competitor arms run
only when real credentials and real framework installs exist;
simulated stand-ins are never reported as competitor results.

## Metrics (fixed in advance)

- Per task: the bench scorer in `world.benchmarks` (handoff F1,
  recovery score with duplicate penalty, evidence F1, drift
  similarity). Ground truth is id sets, never prose judgment.
- Per arm: mean score with a 95 percent bootstrap percentile
  confidence interval (seed 0, 2000 resamples, reproducible bit
  for bit via `bootstrap_mean_ci`).
- Rates (duplicate-action rate, verified-continuity rate) use the
  Wilson score interval (`wilson_interval`), which stays inside
  [0, 1] at small n, unlike the normal approximation.
- Point scores without intervals are not reportable. With 24
  tasks the intervals are wide; that width is the honest
  statement of what this dataset size can show.

## Protocol rules

1. Same tasks, same prompts, same failure injections for every arm.
2. Task order and ground-truth id order must not change scores.
3. No arm may be tuned on the seed tasks after seeing scores;
   tuning uses a separate dev set or is disclosed as post hoc.
4. Negative and null results are reported with the same prominence
   as positive ones.
5. Live runs record model, version, temperature, date, and the
   config fingerprint from the run report.

## Reproduce the simulated instrument check

```
python tools/bench_simulated.py
```

Prints the simulated report as JSON, including
`dataset_fingerprint`, `config_fingerprint`, and per-arm
`mean_score_ci95`. Simulated only; no model runs.

Note (2026-12-12): the simulated drop-hash encoding changed from a
colon-joined string to structured JSON after a field-boundary
collision was found. Simulated drop outcomes and the simulated
`config_fingerprint` changed with it (the fingerprint now records
`simulated_drop_encoding: json-v2`); the dataset fingerprint above
is unchanged. Simulated only; no model runs.

## Preregistration v2 (2026-12-13, T8): 48 seed tasks

Supersedes the v1 dataset above for future runs. V1 is preserved
unchanged; a report carrying the v1 fingerprint ran the v1
dataset. No model has run either dataset.

- 48 seed tasks, twelve per bench, two per bench-domain cell
  across the same six domains, defined in
  `src/world/benchmarks.py::seed_tasks`. Truth-set sizes span
  1 to 5 (v1 clustered at 2 to 3, making per-task F1 coarse).
- Dataset fingerprint (content hash, order-insensitive):
  `a61dfdb3fbb731f41206b1e5a48458c1f57b6a15bff97bd4130a6a6813ee1a0a`
- Arms, metrics, and protocol rules are unchanged from v1, with
  one addition: arm comparisons are paired. Arms run identical
  tasks, so a comparison quotes the paired bootstrap CI of the
  mean difference and the sign-flip permutation p-value
  (`compare_arms`), never CI-overlap eyeballing of unpaired
  per-arm intervals.

## Power: what 48 tasks can detect (2026-12-13)

Reproduce with `python tools/bench_power.py` (seed 20261213,
200 simulated datasets per size; simulated draws, no model runs).

| Tasks | Wilson width at p=0.5 | Paired MDE, sd=0.25 | Paired MDE, sd=0.15 | Simulated mean CI width (median) |
|---|---|---|---|---|
| 12 | 0.492 | 0.202 | 0.121 | 0.122 |
| 24 | 0.372 | 0.143 | 0.086 | 0.090 |
| 48 | 0.272 | 0.101 | 0.061 | 0.066 |
| 96 | 0.196 | 0.072 | 0.043 | 0.048 |
| 192 | 0.140 | 0.051 | 0.030 | 0.034 |

Minimum detectable effect is the paired normal approximation at
alpha 0.05, power 0.80 (`minimum_detectable_effect`). The honest
reading: at a plausible paired-difference sd of 0.25, the
48-task dataset detects about a 0.10 mean-score gap between
arms. A 0.02 gap is noise at this size and must not be reported
as a win. Per-bench comparisons (n=12) detect only gaps above
about 0.20 and are descriptive, not confirmatory.
