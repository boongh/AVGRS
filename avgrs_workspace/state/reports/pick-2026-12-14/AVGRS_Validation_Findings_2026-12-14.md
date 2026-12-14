# AVGRS validation findings · 14 December 2026

## Preliminary scan and historical timing

The default now tests four full methods and six ablations at seed 0 on Split-CIFAR-100. The five-seed matrix is optional. The [scan guide](README.md) maps each comparison to a research question.

The December 9 ZIP attachment ended before its central directory. Reading individual entries and verifying their CRCs recovered 18 non-smoke results totaling 23.87 recorded hours. Eight 50-epoch CIFAR-100 jobs took 13.49 hours combined, with a median of 94.6 minutes. These figures cover the recovered results only. Elapsed calendar time includes pauses and other overhead.

A local CPU check ran the ten scan jobs on two reduced CIFAR-100 tasks with four epochs. It exercised interruption, restoration, timing carryover, result reuse and report generation. The standalone and fused configurations recognized the same cached jobs. The full ten-task scientific scan is pending.

## Recorded performance

These are the existing single-run AVGRS measurements at 2, 3 and 4 epochs per task. The [daily report](../daily-report-2026-12-14.md) and each experiment’s telemetry supply the starting values. The five-seed and extended comparisons are pending.

| Snapshot and telemetry | MNIST | CIFAR-10 | CIFAR-100 | C100 BWT | C100 forgetting | C100 score |
|---|---:|---:|---:|---:|---:|---:|
| [0863](../../artifacts/experiments/exp_0863/telemetry.json) | 96.37% | 64.72% | 39.06% | −12.21 pp | 12.21 pp | 0.366752 |
| [0849](../../artifacts/experiments/exp_0849/telemetry.json) | 96.37% | 63.84% | 39.00% | −12.14 pp | 12.14 pp | 0.366318 |
| [0739](../../artifacts/experiments/exp_0739/telemetry.json) | 97.63% | 52.59% | 28.86% | −5.90 pp | 16.56 pp | 0.264710 |
| [0787](../../artifacts/experiments/exp_0787/telemetry.json) | 86.96% | 45.47% | 25.69% | −15.48 pp | 15.48 pp | 0.237019 |

### Questions for the follow-up runs

- **0863 and 0849** differ by 0.06 percentage points on CIFAR-100 and 0.88 on CIFAR-10. Start with the paired seed differences and check 0863 against its own rival-off arm. Both use the same non-RGB fallback on MNIST.
- **0739** has the least negative backward transfer. Its 16.56-point drop from earlier peaks exceeds the 12.21-point drop for 0863. The discrepancy means some classes improved after their first task boundary before declining. Inspect the matrices and compare opposite-bank calibration with own-bank fitting.
- **0787** trails 0739 by 3.17 points on CIFAR-100. Compare shuffled and matched observations at fixed specialist capacity to see whether cross-layer pairing improves routing.

## Snapshot provenance

The suite embeds the runtime modules from the learner repository at the following commits. Package imports are relative so all four snapshots can coexist in one kernel. Each commit matched the corresponding telemetry.

| Experiment | Commit |
|---|---|
| 0739 | `fca26ee281ce0adb95f6745c0ba5c9eabfeec259` |
| 0863 | `313f2cc2157d3289777a63ef6c7f5e3a83dc3ac8` |
| 0787 | `1e27e533d973583951ee922220f195d78c710b48` |
| 0849 | `e1026fd3bf245926f51e1914cf28f0880ac257c5` |

## Notebook validation

Local CPU tests used real data subsets. The tests checked execution and recovery. The scientific comparison requires full training.

- Constructed all 430 distinct job names and initialized every method and variant for seed zero across the three datasets and schedules.
- Ran all four candidates through ten CIFAR-100 tasks on two-epoch smoke subsets.
- Ran full methods and all 17 candidate controls on reduced CIFAR-10 data in the individual notebooks. A fused rerun recognized all 21 results with training disabled by a test assertion.
- Ran the four baselines, four candidates and four applicable controls on reduced MNIST data.
- Interrupted all eight methods after one complete task and one epoch of the second task on reduced CIFAR-10. A fresh process restored each checkpoint and completed training. All four candidate Class-IL matrices matched uninterrupted runs exactly. The baseline check covered successful continuation only.
- Local checks used filesystem storage. Google Drive mounting, GPU execution and the optional 430-job schedule still require Colab or a compatible runtime.

## Reading completed results

The [fused notebook](05_run_validation_matrix_50ep.ipynb) regenerates `results/RESULTS_SUMMARY_TO_SHARE.md` and `results/summary_table.csv` as jobs finish. Use the completed seed lists when interpreting partial results. The summary includes paired full-minus-control comparisons and a separate 0863-minus-0849 row for each available budget.
