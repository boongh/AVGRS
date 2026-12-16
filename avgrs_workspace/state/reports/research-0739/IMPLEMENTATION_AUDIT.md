# What transferred from the hypothesis

The original learner assigns ownership by hashing four-bit encoded inputs, trains two independent sequences of cosine classifiers with sampling-prior adjustments, freezes INT8 modules and uses per-task archives within a byte budget. [Read the patch](source/candidate.diff) before changing the interpretation.

The transfer uses independent ResNet-18 BN encoders, standard cross-entropy over 100 outputs, raw uint8 images, 32 live examples before filtering, up to 16 replay examples per bank, and a global class-balanced archive of 250 per bank. In each class approximately 10% of rows belong to A alone and 10% to B alone. Filter before training and BN. Opposite fits A's coefficients from B's records and vice versa. No calibration gradient reaches training. Inference averages the two probability vectors over seen classes. The task ID is used only for masked metrics.

Batch 02 used a stratified row split. Batch 03 and the memory study first group exact duplicate pixels across the unlabeled **training** split and reserve duplicates for shared live use. This is offline split preparation with access to training pixels across tasks. It does not establish strictly online split construction. Test data never fit a readout. Archive size and logged duplicate exclusions are diagnostics, not independent proof of exposure isolation.

- Four coefficients weight within-task evidence, task membership evidence, normalized age and the newest-task indicator. Initial weights are (1,1,0,0). Fixed is the uncalibrated probability ensemble.
- Seven coefficients weight birth within/membership, mean subsequent within/membership, newest global evidence, normalized age and the no-subsequent indicator. Initial weights are (1,1,0,0,0,0,0). History fixed therefore uses birth evidence, not an ordinary average of all snapshots.
- Class-balanced NLL plus a 0.01 squared-distance penalty is fitted from scratch at each boundary with at most 20 Newton iterations. The seven-feature calculation and solver matched the archived implementation on synthetic logits for 1–10 tasks during batch 03 development.
- Task bias, newest bias, temperature, shuffled labels and swapped fits were current-pair controls. Swapped fit exchanges the fitted vectors after opposite calibration. It does not exchange training ownership.
- Both adaptations retain the original reciprocal calibration idea. Even full FP32 history does not reproduce the compact training algorithm or its byte cap.

The historical competition between classes deserves separate controls. Batch 03 retained no trained weights. Raw result matrices cannot reconstruct alternative logits or recalibrate a new arm.
