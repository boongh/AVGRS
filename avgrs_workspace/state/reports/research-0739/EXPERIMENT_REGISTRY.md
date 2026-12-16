# Experiment registry

| Batch | Runner and revision | Inputs | Evidence |
|---|---|---|---|
| Native AVGRS | [Candidate patch](source/candidate.diff), upstream fca26ee281ce0adb95f6745c0ba5c9eabfeec259 | See [hypothesis](ORIGINAL_HYPOTHESIS.md) | [Writeup](source/writeup.md) |
| 00 prior references | [9 December baseline notebook](source/00_gold_standard_baselines_and_eval_50ep.ipynb), matching preset family. Exact executed notebook revision unknown | Mixed datasets and backbones, M500, seed 0 | [6 JSON files](results/00_prior_baselines/) from fabf665f |
| 01 native scan | [run_validation_matrix.py](../pick-2026-12-14/run_validation_matrix.py), 04261bd | CIFAR-100, 4 epochs, seed 0, native memory | [10 results](results/01_preliminary_scan/RESULTS_SUMMARY_TO_SHARE.md) from e832375c |
| 02 transfer | [run_resnet18_transfer.py](../pick-2026-12-14/run_resnet18_transfer.py), 757a98d | CIFAR-100, 50 epochs, M500, seed 0 | [7 results](results/02_resnet18_transfer/RESULTS_SUMMARY_TO_SHARE.md) from 8c76423d |
| 03 calibration | [run_0739_focus.py](../pick-2026-12-14/run_0739_focus.py), b56b6e8 | CIFAR-100, 50 epochs, M500, seeds 0–2 | [36 results](results/03_reciprocal_calibration/RESULTS_SUMMARY_TO_SHARE.md) from 8302985f |
| 04 memory | [run_0739_memory_study.py](scripts/run_0739_memory_study.py), f3b576a | See [run guide](README.md) | [Pending](results/04_memory_study/) |

The short identifiers in the evidence column are local upload prefixes. Files under results/00 through 03 are unmodified copies. The 02 report embeds two earlier baseline scores. Do not count them again. The older DER++ JSON in 00 covers CIFAR-10. Use the new DER++ result from 02 for CIFAR-100. Neither the earlier truncated multi-run ZIP nor its incomplete entries are used as evidence here.

Use experiment_times.csv for active time, one row per training group. The results share training. Check queue_status.json before aggregating. The local script revision records the runner supplied to the user. Colab-side edits cannot be verified from these logs alone.
