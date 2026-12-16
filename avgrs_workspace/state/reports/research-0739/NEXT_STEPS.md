# Next decisions

1. Run stages 1–2. Confirm seven complete groups and fifteen readout JSONs. Check the FP32 latest and full-history anchors against batch 03 seed 0 (40.24% and 50.78%). Investigate large discrepancies before interpreting compression effects. GPU runs may differ numerically.
2. Compare accuracy, prior-task accuracy, latest-task accuracy, test NLL, peak persistent bytes and inference passes. Count active time once per group. Compare INT8 vs FP32 at the same k before comparing different history lengths. Larger replay budgets need the distinct-image counts as well as slot counts.
3. Prioritize enforced 96 and 144 MiB runs. Include 48 MiB if the smallest INT8 screen retains useful accuracy. The 96 MiB policy stores four snapshots per bank and has no exact k=4 match in the default offline grid. Keep the selected policies fixed when adding seeds. Report per-seed differences and variability. Do not pool repeated seed 0 runs as independent evidence.
4. Use the research cache to test task-wise bias, joint temperature and bias, removal of age or newest terms, historical shuffled labels and individual feature ablations. Fit only on calibration data. Predefine alternatives before evaluation. Tuning to observed CIFAR-100 test scores makes a later independent dataset or class order especially important.
5. Before a publication claim, compare equally resourced alternatives and account for forward passes. Consider one held-out calibration bank, smaller backbones, compressed shared layers or the native compact design if large histories are essential. Validate on another dataset or order and refresh the prior-art search. Current evidence establishes neither novelty nor a state-of-the-art result.

## After receiving new artifacts

Keep new exports in separate dated subfolders under results/04_memory_study. Preserve individual JSONs, timings, status, plan and CSVs. Record script revision, selected stages, device, seeds and any edits in the registry. Verify final rows and paired sample counts. Add outcomes and limitations to RESULTS.md and RESEARCH_LOG.md. Keep checkpoints and large binary research caches in Drive.
