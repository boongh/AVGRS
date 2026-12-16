# 0739 research log

Last handoff, 16 December 2026. Read [the registry](EXPERIMENT_REGISTRY.md) for provenance and [results](RESULTS.md) for measurements. All percentages refer to final Class-IL unless labelled otherwise. Directory dates identify batches, not necessarily execution dates.

## 12 December • original experiment

AVGRS proposed [exposure-disjoint calibration](ORIGINAL_HYPOTHESIS.md). A retained record trains one bank and calibrates the other. Memorised examples may be overconfident, so a calibrated score learned on the same bank's replay may be biased. The submitted learner stores quantized task modules. The [approved patch](source/candidate.diff), [verification](source/verification.json) and [native writeup](source/writeup.md) are preserved here. The original resource claim belongs to the compact learner.

## 14 December • screening

The initial 430-job proposal was reduced to 10 jobs, one seed, four epochs per task, native architectures. 0739 improved on own calibration by 7.53 pp but final newest-task accuracy fell from 39.6% to 9.7%. 0849 beat marginal by 1.64 pp. 0863 gained 0.34 pp over off and 0787 lost 0.29 pp to shuffled pairing. Advanced 0739 and 0849. See the [selection and prior-art audit](../pick-2026-12-14/NOVELTY_AND_BENCHMARK_AUDIT.md).

## 15 December • transfer

CIFAR-100, ResNet-18 BN, 50 epochs per task. Three training groups on a T4 took 181.3 minutes. 0849 lost its marginal comparison. Dropped from this line of work. A four-feature 0739 adaptation reached 39.14% vs 17.01% for own. A later audit reconstructed one exact-pixel overlap in calibration at boundaries 1 and 2, none at 3–10. Treat the first transfer as exploratory. Seed 0 was repeated under the corrected split and must not be counted twice.

## 15–16 December • mechanism study

Reviewed the original patch after context compaction. Restored the seven historical features on ResNet snapshots, retained the four-feature comparison and prevented exact duplicate groups from entering either exclusive split. Three paired seeds completed. The 50.42% historical result motivates the next study, but stores twenty models. The 40.32% current pair has a +1.93 pp advantage over per-task bias and only +0.01 pp over swapping fitted coefficients. This weakens the argument for model-specific coefficients. Task bias was tested only on the latest pair. The historical advantage cannot yet be attributed solely to the seven features.

## 16 December • memory study prepared

The first three batches contain 53 new readouts. Six earlier baseline files are archived separately. Previous runs removed their snapshots. Start a fresh seed 0 for the memory sweep and keep task snapshots for later offline analyses. No full memory-study outcome has been recorded here. Append the script revision, hardware, complete and failed jobs, assumptions and result paths after each new run.
