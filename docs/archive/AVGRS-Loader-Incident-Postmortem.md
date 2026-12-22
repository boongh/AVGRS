# AVGRS benchmark loader incident

13 December 2026 · All times UTC · Recovery in progress

## Impact

The GPU benchmark bypassed the package initializer that installed the intended learner. An experiment could pass review and CPU smoke tests, then receive a score for a different implementation. The first confirmed case was experiment 116. We invalidated 276 runs across multiple research branches. We preserved the implementations and their original evidence.

| Historical tickets at migration | Count |
| --- | ---: |
| Total audited | 633 |
| Affected completed runs | 275 |
| Affected failed runs | 1 |
| Other completed runs | 349 |
| Other failures and aborts | 8 |

The 357 unaffected tickets include eight unsuccessful runs. The remaining 349 completed runs still have to pass the usual real-data evidence checks to qualify for ranking. The audit covers this specific registration bug. It does not certify that every other experiment exercised every intended feature.

## Timeline and evidence

- **9 December, 19:06** — Experiment 111 used the same learner in both paths.
- **9 December, 19:28** — Experiment 116, commit `fa263397168c897eaff8cae07cf7fe03347c59c2`, added 188 lines to `src/__init__.py` and left the rest of the parent source unchanged. Its [package registration](../../avgrs_workspace/state/artifacts/experiments/exp_0116/candidate.diff#L192) replaced both the spatial branch and learner. The old benchmark reported a primary score of 0.294747 for the inherited implementation.
- **10–12 December** — Experiment 246 changed the implementation inside `candidate.py`. The six sampled snapshots (246, 534, 676, 733, 792 and 831) shared identical entry and interface files. In 831 the loader imported only 687 of 20,983 source lines across two of 74 files. This measures the size of imported modules, not executed line coverage.
- **13 December** — Reproduced the mismatch using pinned Git snapshots. Audited the complete done queue, rehearsed recovery against a copy of the live state, stopped the original daemon, archived the evidence, reset affected rows and started the version 2 daemon at 02:46 with experiment 116.
- **13 December, 02:49** — [Experiment 116](../../avgrs_workspace/state/artifacts/experiments/exp_0116/telemetry.json) completed three real tiers in 189 seconds. The runner selected `src.CandidateLearner` from `src/__init__.py`. All three file hashes matched the pinned Git blobs. The ranking check accepted the corrected primary score of 0.298918. One run cannot establish an improvement. The daemon advanced to 121, leaving 274 more waiting.

## What happened

The smoke test imported `src` as a Python package. The runner instead registered an empty module named `src`, loaded `src.interface`, and executed the candidate file directly. This allowed relative imports while bypassing `src/__init__.py`. The inherited class was concrete and could train, so ordinary performance and validity checks passed. The verifier checked a pinned diff. Telemetry identified the commit and datasets but did not identify the class actually used.

A higher score on this path cannot establish that a proposed mechanism improved the learner. The old telemetry cannot explain all score variation. Invalid scores also influenced parent selection and written conclusions. Replaying a pinned snapshot measures that implementation, but cannot reconstruct which descendants would have been proposed under corrected selection.

## Corrections

1. [The runner](../../hidden_benchmark/runner.py) imports the staged tree as a package once, reuses an entry imported during initialization, and prefers the concrete exported learner including aliases. It clears prior candidate modules between loads.
2. [The daemon](../../hidden_benchmark/daemon.py) checks the loader version, entry, learner identity and SHA-256 hashes against the staged files before accepting scored results. A replay for this incident must activate a replacement outside the original entry. The hashes identify imported source files. They cannot prove which branches executed.
3. [The migration](../../hidden_benchmark/recover_loader.py) matched the historical top-level assignment to `candidate.CandidateLearner` in the pinned initializer. It excluded plain docstrings and re-exports, including 660 and 692. It checked approval, pinned ref, run, commit and real telemetry against the database. Experiment 212 was the affected failure.
4. The migration retired stale synthesis work and reset scores, tiers, timing, VRAM and live telemetry paths in one SQLite transaction. Every replay keeps its original commit, entry, hyperparameters and tier limit and receives a new run ID and synthesis job. A marker identifies superseded evidence. Corrected results can qualify immediately after successful validation.
5. Research tools exclude pending results, and agent instructions flag historical conclusions as provisional. Previously generated static reports, literature and external notes can still contain invalid claims. Recheck comparisons against current telemetry before reusing them.

## Recovery operations

The migration saved the pre-change SQLite backup under `state/reports/before-loader-recovery-20261213T024553Z.db`. Each affected experiment retains its old ticket, row, telemetry, available writeup and replay request under `state/artifacts/experiments/<id>/runs/<original_run_id>/loader_semantics_v1/`. These paths are relative to the agent workspace. Do not restore the old database over ongoing research.

The daemon finishes its current job, rescans both queues and chooses normal jobs before low-priority replays. Each priority uses submission order. Replays were submitted in experiment-number order. There is no preemption or quota. Sustained normal traffic can delay recovery indefinitely. Only a real-data daemon consumes the recovery directory. Recovery synthesis has no new batch owner and can be processed by the existing synthesis worker.

From the repository root, run `python -m hidden_benchmark.recover_loader` for a read-only audit of remaining unmarked v1 results. If publication was interrupted, repeat with `--apply` to restore missing recovery tickets for open jobs. A zero audit count after migration means all identified runs have been handled by the migration. Use the dashboard or the recovery queue and active job to track actual GPU progress.

## Validation and follow-up

The corrected loader matched smoke-test class identity on 111, 116, 246, 534, 676, 733, 792 and 831. Synthetic CPU checks covered the first two tiers on those snapshots. Regression tests cover package registration, aliases, isolation, mismatched hashes, interrupted publication, stale evidence, queue ordering and new submissions during recovery. The live migration verified all 276 archives and queued rows. The selector returned five research slots without choosing a pending parent.

Review failures separately, including implementations that were never previously trained on the GPU. Recompute branch comparisons from corrected evidence. Revisit old recommendations and dead-end claims before treating them as established. Future experiments should export their final learner explicitly and verify the effective imported class during review.
