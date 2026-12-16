## Mechanism

Train two independent sequences of frozen task modules, A and B. Give every retained example a permanent exposure assignment. An example available for training in A is excluded from every encoder and classifier update in B, including during its original task. This makes the same small archive usable for rehearsal in one bank and out-of-sample calibration in the other.

The central prediction is that examples already memorized by a module exaggerate the reliability of its replay-trained outputs. Measuring reliability on the opposite bank’s records should improve competition between newly acquired and previously learned classes.

## Implementation from the supplied baseline

Replace the single SGD MLP in `CandidateLearner` while retaining all four `BaseLearner` methods. This is a disconnected root with no parent implementation.

### 1. Assign exposure before any training operation

- Encode each input using per-example affine four-bit quantization, packing two values per byte and storing the minimum and scale in FP16. Handle constant inputs with a unit scale. Use the same encode/decode operation for live training, replay and inference.
- Compute a deterministic seeded hash of the packed input and quantization metadata. Assign 10% of distinct inputs exclusively to A, 10% exclusively to B and the remaining 80% to both. Never use the label or task ID in this hash. Apply the assignment before batch normalization, forward computation and gradient updates. Repeated presentations of the same encoded input retain their assignment.
- Maintain two class-balanced archives per task, each containing up to 50 distinct exclusive records. Use an independent deterministic hash priority within each class, retaining the smallest priorities and redistributing unused quotas. Shared examples never enter either archive. Maintain disjoint exposure through all subsequent tasks.

### 2. Train and freeze two compact modules per task

- For image-shaped inputs, use five bias-free 3×3 convolutions with widths 24, 24, 32, 32 and 48, each followed by batch normalization and ReLU. Apply stride-two pooling after layers two and four, then global average pooling. Use a bias-free cosine classifier with scale 12 and one row for every class seen so far. The continual-learning mechanism requires no image-specific augmentation or preprocessing.
- For vector inputs, use a fixed seeded signed feature-hashing projection to 256 dimensions followed by two 96-unit linear layers with ReLU and a cosine head. Regenerate the projection from its seed. Reduce hidden width if needed to satisfy the same serialized budget.
- At `on_task_start`, create one active module per bank. Initialize each from its own preceding frozen module, copying the encoder and existing classifier rows and initializing incoming rows independently. Start the first task from independent random initializations. Reset optimizer state at each boundary. Never transfer parameters or running statistics between banks.
- Discover current labels from training batches. Mask unobserved rows. In `train_step`, train each bank on its eligible live examples plus class-balanced draws from its own earlier archives, with replay count approximately one-third of its eligible live count and capped at 32. Skip an empty bank batch. Use one SGD update per bank with momentum 0.9, weight decay 0.0005 and an initial learning rate of 0.05 unless overridden by explicit experiment settings. Return the mean detached loss.
- Apply cross-entropy to cosine logits plus the logarithm of the sampling prior. For a batch containing both groups, distribute its live fraction uniformly across observed current classes and its replay fraction uniformly across old classes. Mask groups with zero draws for that update. Use unadjusted logits for inference. This gives old and new outputs a common uniform-prior interpretation.
- At `on_task_end`, quantize convolution and classifier weights to signed INT8 with one FP32 scale per output row. Store normalization affine parameters and running moments in FP16. Freeze the resulting module permanently. Discard optimizer state and floating-point training copies. Use the reconstructed frozen weights for calibration and prediction.

### 3. Estimate classifier reliability through opposite-bank calibration

Let `C_j` denote the labels introduced at boundary `j`, `S_j` the union through that boundary and `b(c)` the introduction boundary of class `c`. For each bank independently, obtain logits `z_j` from every frozen module. Define `LME(z,U) = logsumexp(z[U]) - log(|U|)`.

For every candidate class `c` and every module `j >= b(c)`, compute two quantities.

- Within-task evidence `u_j(c) = z_j(c) - LME(z_j,C_b(c))`.
- Task membership evidence `v_j(c) = LME(z_j,C_b(c)) - LME(z_j,S_j)`.

Construct a seven-dimensional feature vector per class containing birth-module `u` and `v`, mean subsequent-module `u` and `v`, latest-module `u + v`, normalized class age and an indicator that no subsequent module exists. Define empty subsequent means as zero. The first module’s membership evidence is naturally zero.

Fit one shared seven-coefficient linear scoring function per bank using class-balanced multiclass cross-entropy on the **opposite** archive accumulated through the current boundary. Use the same coefficients for all candidate classes. Initialize coefficients to `[1,1,0,0,0,0,0]` and regularize their squared distance from that vector with coefficient 0.01. Fit with at most 20 full-batch iterations on detached feature tensors. Refit from the same initialization at each boundary. If calibration data are absent, use the initial coefficients. Calibration gradients must never enter either bank, and the fitted coefficients must never affect replay selection or later training.

In `predict`, ignore `task_id`. Compute each bank’s global softmax over its calibrated scores, average the two probability vectors, and return their clamped logarithms in a tensor of shape `[batch_size, spec.num_classes]`, masking unseen classes. During an unfinished task, include the active modules and use the most recently available coefficients. Run prediction in evaluation mode without changing normalization statistics.

### 4. Enforce the persistent-state budget

For three-channel 32×32 inputs and 100 classes, the convolution weights total 35,784 values per module and the full classifier adds 4,800. Two INT8 modules consume 81,168 bytes. Their 520 FP32 row scales consume 2,080 bytes and their 1,280 FP16 normalization values consume 2,560 bytes. A packed record uses 1,536 input bytes, four quantization bytes, two label bytes and eight priority bytes. One hundred records consume 155,000 bytes. The subtotal is 240,808 bytes, leaving 4,952 bytes within 245,760 for class ownership, calibration coefficients, counters and other persistent metadata.

Use packed tensors and derive archive membership from fixed array partitions. Count every retained tensor, normalization buffer, scale, seed and index. Compute the actual remaining byte allowance before assigning archive capacity, reducing both banks’ quotas equally when input dimensions or metadata require it. Avoid persistent decoded modules, duplicate archives and calibration feature caches. Report peak training memory separately from serialized persistent state. Batch frozen-module evaluation and discard temporary activations after scoring.

## Matched tests

1. **Opposite-bank calibration** is the proposed configuration.
2. **Own-bank calibration** uses identical training, frozen modules, archive sizes, optimizer settings and calibration iterations. Swap only the archive supplied to each calibrator. Both readouts can be evaluated from the same trained checkpoints.
3. **Fixed coefficients** uses the same modules with the initial coefficient vector throughout. This measures the contribution of learned calibration.

Use identical data orders and seeds across arms. Record final global accuracy, mean diagonal acquisition, immediate-successor loss, conventional forgetting, task membership accuracy, accuracy conditional on correct task membership, and old-class predictions assigned to the newest task. Measure calibration negative log likelihood on evaluation data separately from the fitting archive. Record resolved settings, serialized bytes, wall time and any exposure violations.

The proposed mechanism is supported if opposite-bank calibration improves global accuracy and reduces successor loss while leaving conditional within-task performance approximately unchanged. A negligible difference from own-bank calibration, worse evaluation log loss, or failure to meet the stated accuracy and resource criteria falsifies the corresponding predictions. Run the three-epoch Split CIFAR-10 gate as an earlier feasibility check, targeting at least 45% final accuracy.
