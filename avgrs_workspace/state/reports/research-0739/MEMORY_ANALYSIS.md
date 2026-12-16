# Storage accounting and evaluation protocol

The target is the learner state required to predict and continue learning across a task boundary. Measure the maximum across all ten boundaries in binary MiB. Peak training allocation, host RAM, inference passes, wall time, checkpoint container size and research backups are separate costs. A 48 MiB experiment can need much more than 48 MiB of GPU memory while training.

## Reference points

Approximate previous model and replay payloads before the new 64 KiB reserve follow. These are tensor costs for our implementations. Accuracy mixes earlier single seeds and the three-seed focus study, so use this table to plan experiments only.

| Prior implementation | Model copies | Slot format | MiB at 500 | Final Class-IL % |
|---|---:|---|---:|---:|
| Balanced ER | 1 | uint8 | 44.31 | 22.31 |
| ER-ACE | 1 | FP32 | 48.70 | 36.85 |
| DER++ | 1 | FP32 plus logits | 48.89 | 36.45 |
| Current pair | 2 | uint8 | 87.15 | 40.32 |
| CLS-ER | 3 | FP32 | 134.38 | 40.75 |
| Historical pair | 20 | uint8 | 858.23 | 50.42 |

One full ResNet-18 BN state has 44,919,088 bytes including normalization buffers. The 50,000 raw training images alone occupy 146.48 MiB. This explains why giving baselines a ceiling equal to the full historical model will exhaust a useful CIFAR-100 replay sweep well before the ceiling.

## New study

- Count model tensors including BN running statistics, classifier, teacher copies and quantization scales. FP16 rounds floating tensors only. INT8 uses symmetric per-output-row quantization of dense and convolution weights, one FP32 scale per row. Vectors and BN state keep their original formats. Inference decodes to FP32.
- Count replay using 3,072 bytes of uint8 pixels and eight bytes for the label. DER++ adds 400 bytes for 100 FP32 logits. Reservoir methods charge allocated capacity. Balanced ER and 0739 charge live archive tensors. The 0739 replay budget stays at 250 records per bank. Count the two fitted readout vectors explicitly. Reserve 65,536 bytes per learner for small state such as counters, RNG, scaler, seen-class mask and retained indices. This fixed allowance is a model of storage, not a serialized file measurement.
- Training uses shuffled batches of 32, augmentation, AMP on CUDA, 50 epochs per task and a factor of ten LR reduction at epochs 35 and 45 (zero-based). Zero momentum and weight decay. Fixed M500 hyperparameters isolate capacity. DER++ keeps alpha 0.1 and beta 0.5 even where the older notebook's preset would switch alpha to 0.2. ER-ACE uses the archived implementation's present-class live loss and seen-class replay loss. CLS-ER evaluates the stable teacher and pays for all three networks.
- Replay reservoirs process each training presentation including repeated epochs, exactly as in the earlier runner. Duplicate entries can occur. The report counts distinct raw pixel arrays. A 50,000-slot reservoir need not contain every example. Balanced ER stores each selected training row once at the task boundary. The sweep stops at 50,000 slots and shares identical jobs across larger caps.
- 0739 masks duplicate rows during offline training split preparation as in batch 03. The encoder sees only eligible live records and its own replay. Calibration uses opposite records. At capacity k per bank, reserve k−1 anchors evenly spaced from the first task toward the last, plus the rolling current model. For k=3, the final task IDs are 1, 5 and 10 under Python's ties-to-even rounding. No earlier discarded state becomes available later. The first retained snapshot containing a class replaces missing birth evidence. Later evidence averages the subsequent retained snapshots. Age uses the actual class introduction time. The last flag indicates no retained successor. k=1 uses the four-feature current readout. k=10 reproduces the seven-feature calculation.
- Stage 1 measures storage and predictions after compressing each boundary of a shared FP32 training trajectory. Training continues from FP32. Every capped 0739 job in stages 3–4 instead packs and restores the active pair before the next task, so any quantization error propagates. Only scheduled anchors survive. In-flight training, decoded inference tensors, intermediate epoch recovery files and duplicate copies in the checkpoint transport are excluded from the logical boundary budget. Capped jobs use a separate checkpoint namespace and never read the stage 1 cache.

## Full-size plan for optional stages

The policy maximizes the number of retained models fitting the cap and then chooses the highest precision on ties. This prespecified rule need not yield the best accuracy. The learner is checked against its planned upper bound at every boundary. Infeasible comparisons are recorded in the plan. Values below are calculated allocations, not measurements of predictive performance.

| Cap MiB | 0739 per bank | 0739 MiB | DER++ slots | ER-ACE / balanced ER slots | CLS-ER slots |
|---:|---|---:|---:|---:|---:|
| 48 | 2 INT8 | 44.67 | 1,536 | 1,736 | infeasible |
| 64 | 2 INT8 | 44.67 | 6,357 | 7,183 | infeasible |
| 96 | 4 INT8 | 87.80 | 15,999 | 18,077 | infeasible |
| 144 | 6 INT8 | 130.93 | 30,462 | 34,418 | 5,250 |
| 192 | 8 INT8 | 174.07 | 44,925 | 50,000 | 21,592 |
| 256 | 10 INT8 | 217.20 | 50,000 | 50,000 | 43,380 |
| 512 | 10 FP16 | 429.91 | 50,000 | 50,000 | 50,000 |
| 896 | 10 FP32 | 858.29 | 50,000 | 50,000 | 50,000 |

These ceilings align retained bytes. Compute and inference remain unequal. The final historical readout can use twenty forward passes per image. A standard single model or CLS-ER's stable teacher uses one.
