# AVGRS validation results

## Preliminary scan

Compare each full method with its strongest completed control. Positive gaps favor the full method.
Wait for every control in a row before selecting a follow-up.

| Method | Full accuracy | Best control | Gap pp | Jobs | Minutes |
|---|---:|---|---:|---:|---:|
| exp_0739 | 29.31% | own | +7.53 | 2/2 | 19.9 |
| exp_0863 | 38.62% | off | +0.34 | 3/3 | 16.0 |
| exp_0787 | 24.09% | shuffled_pairing | -0.29 | 3/3 | 2.1 |
| exp_0849 | 38.32% | marginal | +1.64 | 2/2 | 9.0 |

Completed scan jobs took approximately 47.0 active minutes.

## All saved results

Accuracy and sample SD across completed seeds.

| Dataset | Epochs | Method | Variant | n | Accuracy % | BWT pp | Forgetting pp | Score |
|---|---:|---|---|---:|---:|---:|---:|---:|
| seq-cifar100 | 4 | exp_0739 | full | 1 | 29.31 | -4.76 | 14.37 | 0.272046 |
| seq-cifar100 | 4 | exp_0739 | own | 1 | 21.78 | -31.23 | 31.23 | 0.183787 |
| seq-cifar100 | 4 | exp_0787 | confidence_and_means | 1 | 23.50 | -17.79 | 17.79 | 0.214098 |
| seq-cifar100 | 4 | exp_0787 | full | 1 | 24.09 | -17.37 | 17.37 | 0.219982 |
| seq-cifar100 | 4 | exp_0787 | shuffled_pairing | 1 | 24.38 | -17.01 | 17.01 | 0.223063 |
| seq-cifar100 | 4 | exp_0849 | full | 1 | 38.32 | -12.82 | 12.82 | 0.358633 |
| seq-cifar100 | 4 | exp_0849 | marginal | 1 | 36.68 | -12.96 | 12.96 | 0.343040 |
| seq-cifar100 | 4 | exp_0863 | full | 1 | 38.62 | -12.27 | 12.27 | 0.362513 |
| seq-cifar100 | 4 | exp_0863 | off | 1 | 38.28 | -12.68 | 12.68 | 0.358535 |
| seq-cifar100 | 4 | exp_0863 | random | 1 | 38.22 | -12.54 | 12.54 | 0.358228 |

## Paired Class-IL accuracy differences

Only seeds completed for both arms contribute. Positive values favor the first arm.

| Dataset | Epochs | First arm | Comparator | Seeds | Mean Δ pp | SD pp |
|---|---:|---|---|---|---:|---:|
| seq-cifar100 | 4 | exp_0739 | own | [0] | +7.53 | — |
| seq-cifar100 | 4 | exp_0787 | confidence_and_means | [0] | +0.59 | — |
| seq-cifar100 | 4 | exp_0787 | shuffled_pairing | [0] | -0.29 | — |
| seq-cifar100 | 4 | exp_0849 | marginal | [0] | +1.64 | — |
| seq-cifar100 | 4 | exp_0863 | exp_0849 | [0] | +0.30 | — |
| seq-cifar100 | 4 | exp_0863 | off | [0] | +0.34 | — |
| seq-cifar100 | 4 | exp_0863 | random | [0] | +0.40 | — |
