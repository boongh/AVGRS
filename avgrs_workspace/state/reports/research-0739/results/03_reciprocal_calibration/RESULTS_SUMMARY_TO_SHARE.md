# 0739 on Split CIFAR-100
10 tasks, 50 epochs per task, M=500. Completed groups only.
Each seed shares twin training across all readouts except single. History retains one pair per task.
NLL uses the test set. Old to new measures the fraction of old images assigned to the latest task.

| Arm | Seeds | Class-IL % | Sample SD (pp) | Task-IL % | Old to new % | Successor loss (pp) | Test NLL |
|---|---|---:|---:|---:|---:|---:|---:|
| opposite | 0,1,2 | 40.32 | 1.18 | 76.77 | 17.92 | 21.74 | 2.461 |
| own | 0,1,2 | 17.16 | 0.92 | 75.06 | 88.60 | 60.20 | 7.669 |
| fixed | 0,1,2 | 17.13 | 0.95 | 75.10 | 88.66 | 60.19 | 7.524 |
| temperature | 0,1,2 | 17.12 | 0.90 | 77.51 | 89.11 | 60.11 | 3.250 |
| newest_bias | 0,1,2 | 36.89 | 0.45 | 74.96 | 23.47 | 19.92 | 3.593 |
| task_bias | 0,1,2 | 38.39 | 0.72 | 75.00 | 22.83 | 24.95 | 3.280 |
| swapped_fit | 0,1,2 | 40.31 | 1.04 | 76.75 | 17.93 | 21.80 | 2.461 |
| shuffled_labels | 0,1,2 | 2.00 | 3.12 | 42.96 | 17.68 | 6.37 | 4.657 |
| history_opposite | 0,1,2 | 50.42 | 0.67 | 89.92 | 6.18 | -0.03 | 1.851 |
| history_own | 0,1,2 | 18.37 | 0.82 | 89.30 | 86.50 | 54.19 | 4.740 |
| history_fixed | 0,1,2 | 22.66 | 0.79 | 89.63 | 47.69 | 26.80 | 2.709 |
| single | 0,1,2 | 22.31 | 0.63 | 74.33 | 79.40 | 51.52 | 7.919 |

## Paired Class-IL differences in percentage points

- opposite minus own averaged +23.17 (seed 0 +22.91, seed 1 +23.03, seed 2 +23.56).
- opposite minus fixed averaged +23.20 (seed 0 +22.93, seed 1 +23.09, seed 2 +23.57).
- opposite minus temperature averaged +23.21 (seed 0 +23.05, seed 1 +23.01, seed 2 +23.56).
- opposite minus newest_bias averaged +3.43 (seed 0 +3.71, seed 1 +2.44, seed 2 +4.14).
- opposite minus task_bias averaged +1.93 (seed 0 +2.06, seed 1 +1.39, seed 2 +2.35).
- opposite minus swapped_fit averaged +0.01 (seed 0 +0.13, seed 1 -0.19, seed 2 +0.10).
- opposite minus shuffled_labels averaged +38.32 (seed 0 +39.85, seed 1 +39.18, seed 2 +35.94).
- opposite minus single averaged +18.01 (seed 0 +18.59, seed 1 +16.81, seed 2 +18.63).
- history_opposite minus history_own averaged +32.06 (seed 0 +32.57, seed 1 +32.01, seed 2 +31.59).
- history_opposite minus history_fixed averaged +27.77 (seed 0 +27.82, seed 1 +27.89, seed 2 +27.59).
- history_opposite minus opposite averaged +10.10 (seed 0 +10.54, seed 1 +10.46, seed 2 +9.30).

Recorded active minutes across training groups with evaluation included 331.7.
