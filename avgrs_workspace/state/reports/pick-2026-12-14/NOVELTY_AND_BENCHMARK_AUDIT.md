# Novelty and benchmark audit · 14 December 2026

The [preliminary scan](README.md) selects six controls for the first pass. The remaining comparisons below belong to the optional extended queue.

## Research questions

The search found precedents for individual components. Exact equivalence of the complete algorithms remains unresolved. The following comparisons isolate narrower claims that can be tested with the saved snapshots.

### exp_0739 · Reciprocal calibration

The two banks share most live training examples. Each reserves a different hash bucket for exclusive replay and excludes the other bank’s bucket from its training. The default calibrates each bank using the opposite archive. Out-of-sample combination and incremental calibration both have precedents. [Stacked generalization](https://www.sciencedirect.com/science/article/abs/pii/S0893608005800231) · [BiC, CVPR 2019](https://openaccess.thecvf.com/content_CVPR_2019/papers/Wu_Large_Scale_Incremental_Learning_CVPR_2019_paper.pdf)

Compare full with `own` and `fixed`. Check exposure violations in the learner diagnostics. A gain over own-bank fitting would support reciprocal calibration under this partition. All three arms keep two banks and the same partition, so the study cannot attribute improvements to isolation or doubling capacity alone.

### exp_0863 · Rival covariance during acquisition

Streaming discriminants and class-dependent higher-order calibration have published precedents. The narrower question is whether training with prequential nearest-rival covariance offsets helps acquire the next specialist. [Streaming regularized discriminant analysis, ICCVW 2023](https://openaccess.thecvf.com/content/ICCV2023W/VCL/papers/Khawand_Continual_Learning_with_Deep_Streaming_Regularized_Discriminant_Analysis_ICCVW_2023_paper.pdf) · [Higher-order calibration, CVPRW 2024](https://openaccess.thecvf.com/content/CVPR2024W/CLVISION/papers/Goswami_Calibrating_Higher-Order_Statistics_for_Few-Shot_Class-Incremental_Learning_with_Pre-trained_Vision_CVPRW_2024_paper.pdf)

Compare full with `off` for the effect of rival feedback and `random` for the effect of selecting nearby rivals. The `blind` and `ridge` arms change the support fit. Inspect successful auxiliary batches and rival counts before interpreting a tie. Comparing full 0863 with full 0849 measures the combined change.

### exp_0787 · Specialist routing

Expert selection by prediction or reconstruction error has prior art. The question here concerns bidirectional early-to-late and late-to-early prediction contrasts. [Expert Gate, CVPR 2017](https://openaccess.thecvf.com/content_cvpr_2017/papers/Aljundi_Expert_Gate_Lifelong_CVPR_2017_paper.pdf) · [TAME, CVPRW 2024](https://openaccess.thecvf.com/content/CVPR2024W/CLVISION/papers/Zhu_TAME_Task_Agnostic_Continual_Learning_using_Multiple_Experts_CVPRW_2024_paper.pdf)

Compare full with `confidence_and_means` and `shuffled_pairing`. A gain over both supports using matched cross-layer observations. Compare the gap between masked and unmasked accuracy to assess cross-task confusion.

### exp_0849 · Sketched joint readout

The strongest overlap concerns efficient class-dependent Gaussian discriminants. The low-rank RGDA preprint warrants a mathematical comparison of the covariance assumptions, sketch, inverse and storage complexity before claiming a new classifier. [Low-rank factorized RGDA, 2026 preprint](https://arxiv.org/abs/2602.00144)

Compare full conditional regression with `parent` for the inherited readout, `shared` for the shared discriminant and `marginal` for the marginal correction. The parent switch runs inside the same snapshot. The original historical parent was a separate run.

Both RGB candidates also include the snapshot’s two-by-two feature experiment. Full uses shifts and correlation. The other combinations are `identity_mean`, `shift_mean` and `identity_correlation`. These test dependence on spatial shifts and correlation features. All four retain the color, edge and texture descriptors.

## Benchmark interpretation

| Dataset | Tasks × classes | Native epochs per task | Extended epochs per task |
|---|---:|---:|---:|
| Split-CIFAR-100 | 10 × 10 | 4 | 50 |
| Split-CIFAR-10 | 5 × 2 | 3 | 50 |
| Split-MNIST | 5 × 2 | 2 | 50 |

The comparison uses contiguous classes and a fixed task order. Seeds vary model initialization and the order of examples. Candidate learners receive normalized images in batches of 32. The baseline implementations come from the [December 9 suite](../pick-2026-12-09/04_run_validation_matrix_50ep.ipynb). They use a BatchNorm ResNet-18 with crop and flip on CIFAR, an MLP on MNIST and 500 replay slots. The extended MNIST comparison explicitly uses 50 epochs for every method.

The primary endpoint is final average Class-IL accuracy on Split-CIFAR-100. The learner receives no task identity at inference. Task-IL is computed by restricting the same logits to the true task classes. BWT averages final minus initial accuracy on earlier tasks. Forgetting measures the average positive drop from each earlier task’s previous peak. The AVGRS score multiplies final accuracy by one minus half the forgetting fraction.

Read the paired table by dataset and epoch budget. Positive differences favor the full method. The sample SD describes variability across shared seeds. A single seed cannot estimate variability. Inspect the per-task matrices for acquisition and retention differences before interpreting an average.

The candidate memory policies, augmentations and architectures vary. These comparisons measure whole systems at common epoch budgets. Baselines are local implementations, and publication-level replication would also require matching the original training and memory protocols. CPU smoke runs serve as execution checks only.
