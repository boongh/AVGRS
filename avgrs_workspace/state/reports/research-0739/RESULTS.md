# Results through batch 03

All values are percentages except differences and forgetting in percentage points. Final Class-IL averages the last matrix row. Task-IL masks predictions to the known task. Old averages the first nine entries in the last Class-IL row. SD is the sample standard deviation across three seeds on one class order.

## 01 and 02

The [screen](results/01_preliminary_scan/summary_table.csv) took 47 active minutes. Full vs strongest control was 29.31 vs 21.78 for 0739, 38.32 vs 36.68 for 0849, 38.62 vs 38.28 for 0863 and 24.09 vs 24.38 for 0787.

The [transfer](results/02_resnet18_transfer/summary_table.csv) gave 39.14 / 17.01 / 17.00 for 0739 opposite / own / fixed, 28.22 / 28.55 / 28.52 for 0849 conditional / marginal / shared and 36.45 for DER++. Earlier single-seed BN references were 36.85 for ER-ACE and 40.75 for CLS-ER. Resource budgets differ.

## 03 paired calibration

| Arm | Seed 0 | Seed 1 | Seed 2 | Mean ± SD | Task-IL | Old | Latest | Forgetting |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| history_opposite | 50.78 | 49.65 | 50.84 | 50.42 ± 0.67 | 89.92 | 51.52 | 40.57 | 19.26 |
| opposite | 40.24 | 39.19 | 41.54 | 40.32 ± 1.18 | 76.77 | 36.24 | 77.03 | 42.94 |
| swapped_fit | 40.11 | 39.38 | 41.44 | 40.31 ± 1.04 | 76.75 | 36.22 | 77.13 | 43.04 |
| task_bias | 38.18 | 37.80 | 39.19 | 38.39 ± 0.72 | 75.00 | 33.60 | 81.47 | 47.41 |
| newest_bias | 36.53 | 36.75 | 37.40 | 36.89 ± 0.45 | 74.96 | 31.88 | 82.03 | 50.25 |
| history_fixed | 22.96 | 21.76 | 23.25 | 22.66 ± 0.79 | 89.63 | 15.33 | 88.60 | 69.87 |
| single | 21.65 | 22.38 | 22.91 | 22.31 ± 0.63 | 74.33 | 14.51 | 92.57 | 73.06 |
| history_own | 18.21 | 17.64 | 19.25 | 18.37 ± 0.82 | 89.30 | 9.96 | 94.03 | 79.06 |
| own | 17.33 | 16.16 | 17.98 | 17.16 ± 0.92 | 75.06 | 8.60 | 94.20 | 80.53 |
| fixed | 17.31 | 16.10 | 17.97 | 17.13 ± 0.95 | 75.10 | 8.56 | 94.23 | 80.56 |
| temperature | 17.19 | 16.18 | 17.98 | 17.12 ± 0.90 | 77.51 | 8.55 | 94.23 | 80.71 |
| shuffled_labels | 0.39 | 0.01 | 5.60 | 2.00 ± 3.12 | 42.96 | 1.86 | 3.23 | 32.19 |

History opposite beat current opposite by 10.54, 10.46 and 9.30 pp. It improved all 27 prior-task comparisons across the three seeds. Newest-task masked accuracy averaged 94.23% for both arms, but global newest-task accuracy fell 36.47 pp. The near-zero immediate successor loss must be read alongside lower acquisition. [Per-seed diagnostics](results/03_reciprocal_calibration/summary_table.csv) include task identification, old-to-new errors and test NLL.

The T4 took 331.7 active minutes for six training groups, including evaluation. Mean twin time was 71.34 minutes and mean balanced ER time was 39.24 minutes. Peak allocated CUDA memory was about 1.24 GiB. These are planning estimates. No significance or state-of-the-art claim follows from these three seeds.
