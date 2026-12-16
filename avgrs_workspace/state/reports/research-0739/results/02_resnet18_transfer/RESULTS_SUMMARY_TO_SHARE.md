# CIFAR-100 ResNet-18 transfer

Seed 0, 50 epochs per task, 500 replay slots. Each candidate shares training across its three readouts.

| Method | Arm | Source | Class-IL % | Task-IL % | BWT pp | Forgetting pp | Acquisition % | Latest task % | Latest predictions % |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| exp_0739 | opposite | new | 39.14 | 76.19 | -43.69 | 43.69 | 78.46 | 77.80 | 25.61 |
| exp_0739 | own | new | 17.01 | 74.37 | -80.62 | 80.62 | 89.57 | 94.50 | 89.52 |
| exp_0739 | fixed | new | 17.00 | 74.42 | -80.63 | 80.63 | 89.57 | 94.50 | 89.56 |
| exp_0849 | conditional | new | 28.22 | 62.69 | -59.30 | 59.30 | 81.59 | 82.10 | 62.16 |
| exp_0849 | marginal | new | 28.55 | 62.07 | -58.73 | 58.73 | 81.41 | 82.10 | 61.37 |
| exp_0849 | shared | new | 28.52 | 61.88 | -58.70 | 58.70 | 81.35 | 81.80 | 61.44 |
| derpp | full | new | 36.45 | 74.66 | -51.56 | 51.56 | 82.85 | 82.40 | 41.82 |
| cls_er | full | Dec 9 | 40.75 | 76.49 | 8.94 | 25.83 | 32.70 |  |  |
| er_ace | full | Dec 9 | 36.85 | 76.78 | -41.67 | 41.67 | 74.35 |  |  |

## Paired differences

- exp_0739 opposite minus own gives +22.13 pp overall and -16.70 pp on the latest task.
- exp_0739 opposite minus fixed gives +22.14 pp overall and -16.70 pp on the latest task.
- exp_0849 conditional minus marginal gives -0.33 pp overall and +0.00 pp on the latest task.
- exp_0849 conditional minus shared gives -0.30 pp overall and +0.30 pp on the latest task.

Completed training groups took 181.3 active minutes combined.
The latest task accounts for 10.0% of test images. Latest predictions shows how often the model selects that task.

0739 uses two encoders. 0849 fits three classifiers on one encoder. Compare arms within groups. The twin model has twice the parameters.
