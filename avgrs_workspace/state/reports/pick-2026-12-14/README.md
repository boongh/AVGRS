# AVGRS validation suite · 14 December 2026

Open [05 · Run the validation matrix](05_run_validation_matrix_50ep.ipynb) in Google Colab, choose a GPU runtime and select **Runtime → Run all**. Authorize the Drive mount. The default queue covers all four candidates, controls and reference methods. Each notebook contains its own code and downloads the datasets through torchvision.

To check the setup first, set `QUICK_SMOKE_TEST = True`, `SEEDS = [0]` and `DATASETS = ["seq-cifar100"]`. Smoke runs use two epochs and small subsets. Restore the defaults for the full study. The smoke queue merges identical two-epoch jobs.

## Notebooks

| Notebook | Scope | Default jobs |
|---|---|---:|
| [00 · Baselines and evaluation](00_gold_standard_baselines_and_eval_50ep.ipynb) | ER, DER++, ER-ACE and CLS-ER | 120 |
| [01 · exp_0739](01_exp0739_twin_bank_calibration_50ep.ipynb) | Twin banks and reciprocal calibration | 60 |
| [02 · exp_0863](02_exp0863_rival_covariance_50ep.ipynb) | Rival covariance and auxiliary training | 100 |
| [03 · exp_0787](03_exp0787_cross_layer_routing_50ep.ipynb) | Specialist routing | 60 |
| [04 · exp_0849](04_exp0849_joint_discriminant_50ep.ipynb) | Joint discriminant | 90 |
| [05 · Fused queue](05_run_validation_matrix_50ep.ipynb) | Union of 00–04 | 430 |

[Validation findings](AVGRS_Validation_Findings_2026-12-14.md) cover the initial measurements and local checks. [Novelty and benchmark audit](NOVELTY_AND_BENCHMARK_AUDIT.md) describes the comparisons and their limitations.

## Queue

Each stage loops over seeds 0–4 and then Split-CIFAR-100, Split-CIFAR-10 and Split-MNIST. Edit `RUN_STAGES`, `SEEDS`, `DATASETS` or `METHODS` in the first code cell to select a subset. A later run with wider settings picks up the other jobs.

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
  results/RESULTS_SUMMARY_TO_SHARE.md
  smoke_test/checkpoints/
  smoke_test/results/
```

Files follow `<method>[_<variant>]_<dataset>_<backbone>_M<budget>_seed<N>[_ep<N>]`. The 50-epoch schedule omits the epoch suffix. Mnative identifies each snapshot’s built-in memory policy. M500 identifies a baseline with 500 replay slots.

**After a disconnect, run all cells again** in the same notebook or the fused notebook with the same Drive root, device type, compatible PyTorch environment and job settings. Each epoch and evaluated task ends with a temporary checkpoint and atomic replacement. An interruption can replay the unfinished epoch or evaluation. The checkpoint includes the learner, replay data, optimizer, scheduler, task matrices, random generators and loader position at the epoch boundary. Only load checkpoints from your own trusted folder because PyTorch restores complete Python objects.

The queue verifies the final JSON against the job and matrices, then removes the checkpoint. It skips verified results regardless of queue order. Errors are logged and the queue advances. Rerun to retry unfinished jobs. Use one active writer per root. The latest invocation owns the status file, while individual JSON files and checkpoints determine progress.

Set `RUN_QUEUE = False` in any notebook to rebuild the CSV and Markdown from finished runs. The report shows sample standard deviations and paired differences for shared seeds. The CSV includes timing and memory. Per-job JSON holds both accuracy matrices, configuration and diagnostics. Candidate parameter counts and fixed replay sizes are null where a single static value would misrepresent a growing model.
