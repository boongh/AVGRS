# 0739 • reciprocal calibration under a storage budget

The historical ResNet pair reached 50.42 ± 0.67% final Class-IL on Split CIFAR-100 across three seeds with 500 replay images. Its model and replay tensors cost about 858 MiB. The latest pair reached 40.32 ± 1.18% at about 87 MiB. The open question is how much accuracy survives a storage cap and how that compares with scaled replay.

## Handoff

1. [Research log](RESEARCH_LOG.md) and [registry of runners and raw results](EXPERIMENT_REGISTRY.md)
2. [Results through batch 03](RESULTS.md) and [original hypothesis](ORIGINAL_HYPOTHESIS.md)
3. [Implementation audit](IMPLEMENTATION_AUDIT.md) and [memory protocol with exact cap allocations](MEMORY_ANALYSIS.md)
4. [Next experiments](NEXT_STEPS.md) and [pending results](results/04_memory_study/)

Run `sha256sum -c SHA256SUMS` from this folder to verify the archived source and batches 00–03. Keep the raw directories unchanged.

## Launch batch 04

Only [run_0739_memory_study.py](scripts/run_0739_memory_study.py) goes to Colab. From the AVGRS root on the Linux host, use a new session or reuse the already mounted session and run just the final command.

```bash
cd avgrs_workspace/state/reports/research-0739/scripts
colab new -s avgrs --gpu T4
colab drivemount -s avgrs
colab exec -s avgrs -f run_0739_memory_study.py
```

Default settings use 10 tasks, 50 epochs per task, seed 0 and the same ResNet-18 BN architecture as the previous batch. Plan for roughly 6.5–10.5 active T4 hours based on previous training times. The new compression passes, Drive I/O and larger buffers have not been timed on Colab. No GPU job is launched by preparing this repository.

| Stage | Selection | Work |
|---|---|---|
| 1 | Default | One twin training run supplies nine readouts. FP32 uses 1, 2, 3, 5 or 10 snapshots per bank. FP16 uses 10. INT8 uses 2, 5 or 10. |
| 2 | Default | Six separate training runs for DER++, ER-ACE and CLS-ER at 2,000 and 10,000 replay slots. |
| 3 | Optional | Enforce equal persistent storage ceilings on 0739, DER++, ER-ACE, CLS-ER and balanced ER. Seed 0. |
| 4 | Optional | Repeat selected capped budgets on seeds 1 and 2. Defaults to 96 and 144 MiB. |

**Stages 1 and 2 are screening experiments.** The first simulates compressed readouts from FP32 history. Only stages 3 and 4 enforce the storage limit between tasks. No stage limits training VRAM.

For a short capped follow-up, set `STAGES = (3,)` and `CAPS_MIB = (96, 144)` near the top of the same file. Run the exec command again. This selects nine feasible groups. For paired confirmation use `STAGES = (4,)` and set `CONFIRM_CAPS` to the same ceilings. The full stage 3 grid contains 27 unique training groups after reusing identical allocations. The default stage 4 adds 18. For optional fixed-size comparisons, change `SCREEN_SIZES` and `SCREEN_METHODS` in stage 2. Use `("derpp", "er_ace", "cls_er", "balanced_er")` for all four baselines. Keep method implementations and job definitions unchanged within a Drive root.

## Resume and output

Run the same exec command again after an interruption, mounting the same Drive first if the runtime changed. One writer per output root. The runner checkpoints after every epoch and after boundary evaluation. It resumes the last successfully saved state and verifies completed groups before skipping them. A partial epoch can be repeated. Only restore trusted checkpoints. Failed groups retain their checkpoint and traceback. Completed jobs remove temporary recovery files.

Drive output goes to `MyDrive/avgrs_pick_2026_12_16/0739_memory_study/`. The data cache is shared with `MyDrive/avgrs_pick_2026_12_14/data/`. Allow a few GiB free for the permanent snapshots, cached logits, current checkpoint, temporary writes and dataset. Repeated checkpoint writes can add significant Drive traffic.

- Share the **results** folder. It contains one JSON per readout, queue status, the study plan, a summary table, the Markdown report, training times and paired differences by budget. CSV accuracies are fractions. Paired gaps are percentage points, calculated as 0739 minus the baseline. The paired file has only a header until both sides of a cap and seed finish.
- Retain **research_cache** in Drive. Stage 1 saves one FP32 model pair with its archives per task, plus logits for calibration and evaluation. Within each logits file, the zero-based snapshot index maps to banks A and B. Each bank holds a tuple of opposite-archive logits and test logits. Calibration labels are in scoring-bank order. Use test labels only for evaluation. Other stages never read this cache.
- Keep **registered_jobs.json** with the run so reports retain earlier stages. Set `RUN_QUEUE = False` to regenerate reports without training. Only selected jobs run. To smoke-test separately, set `QUICK_SMOKE_TEST = True` for three reduced tasks and two epochs under a separate smoke_test directory.

## Local verification

With torch, torchvision and numpy installed, run `python scripts/test_memory_study.py` from this folder. Tests check budget selection, quantization, retained snapshots, equivalence to the full history features in batch 03, paired reporting, corrupt results and interruption recovery with small CPU models. The test suite depends on the earlier focus runner for comparison. The Colab runner is standalone.
