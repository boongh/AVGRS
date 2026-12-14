# AVGRS validation suite · 14 December 2026

Open [05 · Run the validation matrix](05_run_validation_matrix_50ep.ipynb) in Google Colab, choose a GPU runtime and select **Runtime → Run all**. Authorize the Drive mount. The default runs **10 jobs** on Split-CIFAR-100 with seed 0 and four epochs per task. All four candidates run first, followed by six targeted ablations. Each notebook contains its own code and downloads the datasets through torchvision.

Keep `PRELIMINARY_SCAN = True`. Set `QUICK_SMOKE_TEST = True` only for an isolated two-epoch setup check on small subsets.

## How to select a follow-up

Open `results/RESULTS_SUMMARY_TO_SHARE.md` after the scan. Look for a positive accuracy gap over the strongest control and check whether forgetting increased. A high absolute accuracy with a negligible gap gives weak evidence for the proposed mechanism. A single seed helps prioritize a follow-up. Replication and prior-art checks are still needed for a publication claim.

| Candidate | Control runs | Question |
|---|---|---|
| 0739 | `own` | Does opposite-bank calibration improve on fitting to the bank’s own records? |
| 0863 | `off`, `random` | Does feedback help, and does the choice of nearby rivals matter? |
| 0787 | `confidence_and_means`, `shuffled_pairing` | Does matching observations across layers add information beyond confidence and means? |
| 0849 | `marginal` | Does conditioning the regression improve on the marginal correction? |

The paired table also compares 0863 with 0849 at no extra training cost. Notebook 00 is an independent baseline check. The fused preliminary scan skips those baselines.

## Notebooks

| Notebook | Scope | Default jobs |
|---|---|---:|
| [00 · Baselines and evaluation](00_gold_standard_baselines_and_eval_50ep.ipynb) | ER, DER++, ER-ACE and CLS-ER | 4 |
| [01 · exp_0739](01_exp0739_twin_bank_calibration_50ep.ipynb) | Twin banks and reciprocal calibration | 2 |
| [02 · exp_0863](02_exp0863_rival_covariance_50ep.ipynb) | Rival covariance and auxiliary training | 3 |
| [03 · exp_0787](03_exp0787_cross_layer_routing_50ep.ipynb) | Specialist routing | 3 |
| [04 · exp_0849](04_exp0849_joint_discriminant_50ep.ipynb) | Joint discriminant | 2 |
| [05 · Fused queue](05_run_validation_matrix_50ep.ipynb) | Preliminary scan of 01–04 | 10 |

[Validation findings](AVGRS_Validation_Findings_2026-12-14.md) cover the initial measurements and local checks. [Novelty and benchmark audit](NOVELTY_AND_BENCHMARK_AUDIT.md) describes the comparisons and their limitations.

## Optional extended queue

Setting `PRELIMINARY_SCAN = False` in 05 enables all 430 jobs unless you narrow the extended settings. Each stage loops over seeds 0–4 and then Split-CIFAR-100, Split-CIFAR-10 and Split-MNIST. Edit `RUN_STAGES`, `SEEDS`, `DATASETS` or `METHODS` in the first code cell to select a subset. A later run with wider settings picks up the other jobs.

| Stage | Epochs per task | Jobs |
|---|---|---:|
| `native` | 4 / 3 / 2 for all eight methods | 120 |
| `controls` | Same short schedule, 17 variants on each CIFAR dataset and four on MNIST | 190 |
| `50ep` | 50 for each full method on all three datasets | 120 |

The RGB controls are omitted on MNIST because those learners take a different execution path. Each control is paired with the native full method by seed. Select both stages to see paired estimates.

## Storage and recovery

The Colab root is `/content/drive/MyDrive/avgrs_pick_2026_12_14/`. Outside Colab the default is `./avgrs_pick_2026_12_14/`. A failed Colab mount stops execution so the queue can resume on persistent storage.

```text
avgrs_pick_2026_12_14/
  data/
  checkpoints/<job>.pt
  results/<job>.json
  results/queue_status.json
  results/summary_table.csv
  results/experiment_times.csv
  results/RESULTS_SUMMARY_TO_SHARE.md
  smoke_test/checkpoints/
  smoke_test/results/
```

Files follow `<method>[_<variant>]_<dataset>_<backbone>_M<budget>_seed<N>[_ep<N>]`. The 50-epoch schedule omits the epoch suffix. Mnative identifies each snapshot’s built-in memory policy. M500 identifies a baseline with 500 replay slots.

**After a disconnect, run all cells again** in the same notebook or the fused notebook with the same Drive root, device type, compatible PyTorch environment and job settings. Each epoch and evaluated task ends with a temporary checkpoint and atomic replacement. An interruption can replay the unfinished epoch or evaluation. The checkpoint includes the learner, replay data, optimizer, scheduler, task matrices, random generators and loader position at the epoch boundary. Only load checkpoints from your own trusted folder because PyTorch restores complete Python objects.

The queue verifies the final JSON against the job and matrices, then removes the checkpoint. It skips verified results regardless of queue order. Errors are logged and the queue advances. Rerun to retry unfinished jobs. Use one active writer per root. The latest invocation owns the status file, while individual JSON files and checkpoints determine progress.

Set `RUN_QUEUE = False` in any notebook to rebuild the CSV and Markdown from finished runs. The report shows sample standard deviations and paired differences for shared seeds. The CSV includes timing and memory. Per-job JSON holds both accuracy matrices, configuration and diagnostics. Candidate parameter counts and fixed replay sizes are null where a single static value would misrepresent a growing model.

## Runtime planning

`experiment_times.csv` contains one row per completed job, including method, variant, seed, schedule, seconds, minutes and device. The `planning_seconds` field in each new JSON accumulates active session time through checkpoint recovery, data setup, training, evaluation and checkpoint writes. It excludes downtime between sessions. An interrupted interval after the last saved checkpoint can be lost. Existing results use their recorded `wall_clock_sec` and carry the label `legacy_training`. The older summary CSV keeps its training-time definition.

The ten corresponding native runs would total about 22 minutes using local full-candidate timings as proxies for their controls. Colab hardware, dataset setup and Drive writes can change that substantially. Use the new timing file to budget the next batch.
