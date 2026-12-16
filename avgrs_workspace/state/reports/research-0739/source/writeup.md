# exp_0739 — Dual rehearsal banks with opposite-bank calibration

**Status — COMPLETED.** The learner passed Split MNIST and Split CIFAR-10, then failed the CIFAR-100 threshold with 28.86% final average accuracy against a 35% requirement. The proposed calibration mechanism remains unresolved because the matched controls were not reported.

- Benchmark run `5d4d0426f08743c5aa8f1e60a9e77e37`
- Commit `fca26ee281ce0adb95f6745c0ba5c9eabfeec259`
- Real-data benchmark, tier 3 reached
- Primary score `0.264710`, composite score `2.264710`

## Hypothesis and implementation

`HYPOTHESIS.md` proposes that replay examples memorized during training exaggerate a classifier's reliability. Maintaining two independently trained banks allows examples rehearsed by one bank to serve as held-out calibration data for the other. Better estimates of classifier reliability should improve competition between old and new classes, reducing forgetting while preserving new-task acquisition and within-task discrimination.

The committed `src/candidate.py` implements the main mechanism described in `candidate.diff`.

- A deterministic hash of four-bit encoded inputs assigns approximately 10% exclusively to each bank and 80% to both. Each bank retains up to 50 class-balanced exclusive records per task.
- Each bank trains a separate compact encoder and cosine classifier, initialized from its own previous frozen module. Training combines eligible live examples with class-balanced replay and adjusts logits for the sampling prior.
- At each boundary, the learner freezes weights in INT8 with per-row scales and stores normalization parameters in FP16. It reconstructs these modules for prediction and calibration.
- A seven-coefficient linear readout combines within-task evidence, task membership evidence, subsequent-module predictions and class age. The default `opposite` mode fits each readout on the other bank's archive. Prediction averages the banks' global class probabilities without using a task identifier.

The implementation closely follows the proposed mechanism. It allocates full classifier heads during training, masks rows through the sampling prior and stores only seen rows when freezing. `set_calibration` implements all three planned readouts, including `own` and `fixed`, so matched comparisons are possible without changing training.

The main departure from the experimental plan concerns evidence collection. Telemetry contains one benchmark trajectory without resolved calibration settings, matched readout results, membership diagnostics or the learner's `memory_report()` output. Opposite-bank calibration is the source default, but the executed setting cannot be independently confirmed from telemetry.

## Benchmark outcome

All three evaluated tiers used real data. The threshold decisions apply to final average accuracy.

| Tier | Dataset | Epochs/task | Threshold | Result | Final accuracy | Forgetting | Backward transfer | Primary score |
|---|---|---:|---:|---|---:|---:|---:|---:|
| 1 | Split MNIST | 2 | 55% | Pass | 97.6278% | 2.2333% | −2.2333% | 0.965376 |
| 2 | Split CIFAR-10 | 3 | 45% | Pass | 52.5900% | 28.9000% | −23.9500% | 0.449907 |
| 3 | CIFAR-100 Hard CL | 4 | 35% | Fail | 28.8600% | 16.5556% | −5.9000% | 0.264710 |

Source — `telemetry.json`, `tiers.tier1` through `tiers.tier3`, fields `avg_accuracy`, `pass_threshold`, `passed_threshold`, `forgetting`, `backward_transfer` and `primary_score`.

The run took 284.42 seconds and reached 46.504 MB peak VRAM. There was no recorded abort reason. The implementation checks its estimated persistent-state budget of 245,760 bytes per completed task, but the actual serialized byte counts were omitted from telemetry. Peak VRAM cannot establish serialized-state compliance.

One supplied run reached all three tiers. Seed identity, repeated-run variability and comparable baseline results were unavailable.

### Acquisition and retention

The following values are derived from `telemetry.json` → `tiers.*.task_accuracy_matrix`, using one-based task numbering. Mean diagonal accuracy measures performance immediately after each task is learned.

| Dataset | Mean diagonal accuracy | Final average accuracy | Change |
|---|---:|---:|---:|
| Split MNIST | 99.41% | 97.63% | −1.79 pp |
| Split CIFAR-10 | 71.75% | 52.59% | −19.16 pp |
| CIFAR-100 | 34.17% | 28.86% | −5.31 pp |

**Split MNIST.** Acquisition remained high throughout training. Every task finished above 96%, consistent with the small recorded forgetting rate.

**Split CIFAR-10.** The proposed feasibility target was exceeded by 7.59 percentage points. Retention was nevertheless uneven. Task 2 fell from 75.65% at acquisition to 44.65% after task 3, 22.50% after task 4 and 12.15% at completion. Task 1 declined from 83.85% to 54.90%. Conversely, task 4 improved from 64.15% to 83.95% after task 5. Aggregate accuracy therefore conceals substantial redistribution of performance between tasks.

**CIFAR-100.** Both weak acquisition and erosion of older-task accuracy contributed to the failed gate.

- Mean acquisition accuracy declined from 41.52% across tasks 1–5 to 26.82% across tasks 6–10. Telemetry records `plasticity_drop_task` as `6`. Tasks 8 and 10 entered at only 18.10% and 16.10%.
- Task 1 declined from 51.80% at acquisition to 31.80% after task 3 and 11.90% at completion. Task 2 peaked at 44.00% after task 3 and finished at 13.90%.
- Eight of the nine tasks with a successor improved immediately after the next task was trained. The mean signed successor change was **+9.88 percentage points**. Task 8, for example, rose from 18.10% to 41.60% after task 9.
- These delayed gains explain why conventional forgetting reached 16.56% while backward transfer was only −5.90%. Comparing final performance with acquisition alone misses losses from later peaks.

The successor pattern is particularly relevant to the hypothesis. A metric focused exclusively on immediate successor loss could look favorable even while longer-term retention and final accuracy remain inadequate.

## Implementation errors and benchmark evidence

`error.log` records an initial Ruff `I001` import-order failure during attempt 1. This was a formatting issue in the verification process. The committed source subsequently completed the real-data benchmark, so the lint failure does not explain the CIFAR-100 result.

No runtime exception, timeout, out-of-memory event or dataset failure is recorded. The failed tier-3 threshold is valid benchmark evidence for the evaluated configuration.

The source checks retained archive assignments at task boundaries. This check provides some protection against invalid exposure assignments, although telemetry lacks the requested exposure counters and a complete training-exposure audit. No implementation defect is established that would invalidate the benchmark.

## Interpretation

**Revise and isolate the calibration mechanism before extending the architecture.** The combined learner demonstrated feasibility on Split CIFAR-10 but missed the CIFAR-100 accuracy requirement by 6.14 percentage points.

The CIFAR-100 matrix challenges the expectation that this configuration can maintain adequate acquisition and retention as the class set expands. Its mean diagonal accuracy was already below the final gate, and substantial delayed improvements complicate the interpretation of forgetting. The observed pattern is compatible with changing competition between task groups, weak initial representations, or both.

The central claim that opposite-bank calibration improves reliability remains unresolved. The supplied evidence cannot distinguish its contribution from those of replay, frozen modules, prior adjustment, quantization or probability averaging. Neither own-bank calibration nor fixed coefficients has a reported result. Task membership accuracy, conditional within-task accuracy, old-to-new prediction errors and matched evaluation negative log likelihood are also missing. The recorded evaluation loss curve alone cannot establish a calibration advantage.

## Next experiment

Run a **matched three-readout CIFAR-100 ablation** using the existing `set_calibration` method. At every completed task boundary, evaluate `opposite`, `own` and `fixed` on exactly the same frozen modules, archives and evaluation examples. Repeat the paired experiment across at least three training seeds with identical data orders across readouts within each seed.

Record final global accuracy, mean diagonal acquisition, signed immediate-successor change, peak-to-final forgetting, task membership accuracy, conditional within-task accuracy, old-class predictions assigned to the newest task and held-out negative log likelihood. Log the resolved calibration mode, serialized bytes and exposure checks for each arm.

The mechanism is supported if opposite-bank calibration consistently improves final accuracy and held-out log likelihood over own-bank calibration, reduces task membership errors and preserves conditional within-task accuracy. Given the observed delayed gains, require improved peak-to-final retention alongside the successor metric. Retain the 35% CIFAR-100 gate as the overall feasibility criterion.

If opposite-bank and own-bank results are indistinguishable across seeds, set aside the exposure-splitting rationale. If all three readouts exhibit similarly weak conditional acquisition, prioritize improving representation learning before investing further in calibration.
