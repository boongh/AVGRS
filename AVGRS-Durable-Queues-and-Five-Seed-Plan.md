# Implementation plan: durable research handoffs and five-seed benchmarks

**Status:** Proposed plan, 1 December 2026. No implementation in this document should be read as already present.  
**Scope:** The current AVGRS working tree, including its uncommitted files. The objective is to extend durable handoffs through the research cycle and evaluate each candidate with five random seeds. Literature-ingestion parity and GPU-daemon claim/crash-recovery improvements are follow-up TODOs in `README.md`, not implementation deliverables for this plan.

## 1. Intended outcome

1. Research, implementation, verification, benchmark submission, synthesis and cleanup can be handed off through durable jobs. Stopping the batch controller does not lose the next stage. A suitable consumer can later continue ready work.
2. Every normal benchmark ticket runs five independent seeded rounds. Each round continues to the next tier only if that round passed the previous tier. For each tier, the reported score is the arithmetic mean of the valid, completed scores actually produced for that tier; the report always displays the numerator and denominator.
3. Both features work with the common orchestration logic and the existing Codex, Antigravity and OpenRouter entry points. Their different runtimes and availability constraints remain explicit.
4. Preserve the existing verifier gate, pinned Git source, synthetic-data distinction and staged/pipelined scheduling semantics. Do not implement literature-ingestion parity or a new GPU claim/recovery protocol under this plan.

**Terminology:** a *research seed* is a selected parent experiment or literature slot; a *random seed* is an integer controlling one repeated benchmark round. These are unrelated.

## 2. Current implementation and why it needs to change

The common engine in `avgrs_workspace/tools/research_batch.py` selects a full batch, calls researchers, registers accepted proposals, creates worktrees and then runs each experiment's worker, verifier and submission. In pipelined mode, branches proceed independently after registration, but the state machine is still owned by the live invocation. A stopped process does not have a general persisted instruction to resume an unfinished worker or verifier. The dashboard's `state/runs/*.json` is observational, not a queue.

The benchmark submission helper publishes a file ticket and records a `synthesis_jobs` row. The host daemon processes the ticket and writes terminal telemetry; a batch or later consumer can claim ready synthesis jobs using a token and renewable lease. This is a useful existing durable mechanism, but it covers only the benchmark-to-synthesis boundary. Pre-benchmark failures are synthesized directly and lack its retry guarantees. The current `_hook_context.py` binds `worker_session_id` once, so a replacement worker cannot safely take over without explicit re-binding and fencing.

`hidden_benchmark/runner.py` currently runs one candidate through tiers sequentially with a fresh learner per tier. A failed threshold stops the later tiers for that run. `tools/score_evidence.py` assumes one set of tiers and cross-checks it with one score and highest reached tier in the experiment row. `selector.py`, `report.py`, dashboard views and synthesis prompts consume those existing fields. The daemon also validates the old telemetry shape and computes an outer timeout for one pass. Five-seed support must change all of those contracts together.

## 3. Proposed research work-queue architecture

### 3.1 Scope and boundary model

Persist the input and output at **each role boundary**, including before an experiment ID exists:

| Job type | Stable identity / input | Successful handoff | Terminal or exceptional path |
| --- | --- | --- | --- |
| `research` | Batch ID + slot ID; goal, assigned parent(s), relation, literature IDs, selection context and runtime policy | Validated proposal is persisted; create registration/preparation job | Record failure or invalid proposal and close that slot; do not silently invent a replacement |
| `prepare` | Slot/proposal ID; experiment ID once allocated | Register experiment/edges/literature, persist hypothesis, create baseline worktree; enqueue `implement` | Record setup failure and enqueue failure synthesis where possible |
| `implement` | Experiment ID, hypothesis and worktree generation | Worker passes existing Stop gate; publish `IMPL_READY` and enqueue `verify` | Stop-gate exhaustion produces `IMPL_FAILED` and a durable synthesis job |
| `verify` | Experiment ID, exact committed revision, immutable review diff and hypothesis | Persist revision-bound verdict; approved verdict enqueues `submit` | Rejection is `FAILED` and enqueues failure synthesis; transient provider failures are retryable |
| `submit` | Experiment ID, approved commit, existing verification record and stable logical run ID | Enqueue exactly one logical benchmark ticket; create/wake synthesis handoff | Stale/missing daemon is retryable; mismatched approval/commit is a permanent failure requiring review |
| `benchmark` | Existing GPU ticket, immutable commit and run ID | Existing GPU daemon writes terminal telemetry; wake synthesis | Keep the existing single-daemon restriction and current recovery limitations visible |
| `synthesize` | Experiment/run ID, terminal status and available immutable artifacts | Persist writeup and findings; enqueue `cleanup` | Retry transient failures; synthetic results may skip LLM synthesis but still enqueue cleanup |
| `cleanup` | Experiment/worktree generation and saved synthesis marker | Remove worktree and finish job | Retry without redoing successful synthesis; never delete an active generation |

Research, preparation and submission need persisted jobs too: writing only a job after an agent finishes leaves gaps if a process exits before it publishes the next one. The existing `synthesis_jobs` logic can be adapted behind a shared queue API or retained temporarily with a clear bridge. Do not run two independent synthesis consumers against duplicate representations of the same logical job.

### 3.2 Job records and transactional handoff

Add migration-managed SQLite tables for a durable batch and its work, rather than changing observational dashboard files into the source of truth. Suggested fields:

- `research_batches`: stable batch ID, goal, requested and selected slot counts, scheduling mode, creation time and producer state. Store a reproducible selected slot snapshot and the role/runtime policy needed to execute it; never store API credentials.
- `stage_jobs`: job ID, batch ID, slot ID, nullable experiment ID, stage, generation/revision, state (`ready`, `claimed`, `succeeded`, `failed`, `cancelled`), serialized versioned input and output references, created/available times, attempt count/limit, owner identity, unique claim token, fencing generation, lease expiry, last error and completion time.
- Uniqueness rules cover the logical `(batch, slot, stage, generation)` before registration and `(experiment, stage, generation/run)` afterward. A completed job and its successor must be created in the **same SQLite transaction** as the corresponding authoritative lifecycle change. A rollback must leave the prior job claimable or retryable, not a half-created successor.
- Use `BEGIN IMMEDIATE` or an equivalent conditional update to atomically claim a ready or expired job. Renew the lease while processing. All publish/complete transitions check the current claim token and monotonically increasing fencing generation. Expired/stale claimants cannot mark a replacement's job complete or publish newer DB state.
- Define retryable provider/transport/temporary infrastructure errors separately from permanent invalid input, exhausted implementation attempts and verifier rejection. Use bounded attempts/backoff and surface permanent failures for inspection. Record each attempt's error and distinguish a completed negative decision from an infrastructure error.
- Support explicit cancellation of pending work. Cancellation cannot safely undo an already published external operation; expose that state and retain artifacts. Do not add deletion of live experiments as a side effect of cancellation.

These mechanics provide **at-least-once execution with idempotent, fenced publication**, not magical exactly-once model calls. A crash after a paid model request but before persistence can cause another paid call. Avoid promising recovery of the same conversation or bit-for-bit identical output.

### 3.3 Worker takeover, hooks and side effects

The existing session binding and filesystem writes make takeover more than a DB lease change:

1. Associate each worker claim with a generation and session. On takeover, use an atomic compare-and-swap to revoke the previous binding and grant the new session only after the previous lease expires. Extend `_hook_context.py`, `pre_tool_guard.py` and `stop_hook.py` to check the active generation/token before any edit permission, Stop status write, attempt increment or error-log publication.
2. **A database fence cannot stop a model or process that already has direct filesystem access.** Use an attempt-specific worktree/scratch copy or another enforceable isolation boundary so a stale worker cannot modify the replacement's files after lease expiry. Promote validated source only after ownership is checked; never simply let two sessions edit the same shared worktree. Preserve the locked interface/smoke checks and source path restrictions.
3. Give attempts generation-specific artifacts or temporary files; atomically publish only while ownership is current. Make worktree creation, diff export and verification recording idempotent with a durable base/commit identity. A resumed worker starts a new role invocation from persisted hypothesis, current accepted source and gate feedback; it need not resume an ephemeral Codex/OpenRouter conversation.
4. For submission, persist a stable run ID and use an idempotency check so a retried stage does not intentionally create a second logical submission. Since SQLite, filesystem publication and Git refs are different stores, document and test the remaining crash windows; avoid claiming that this resolves the separately deferred GPU crash-recovery TODO.
5. Fence synthesis writes, literature insertion, artifact publication and cleanup by job/attempt identity. Retrying a completed synthesis must not duplicate literature records; cleanup must require the correct experiment generation and saved-result marker. The existing direct pre-benchmark synthesis path should use the same durable jobs.

### 3.4 Consumers, scheduling and entry points

Define a reusable stage executor in the common engine plus a queue service that supports `enqueue`, `claim`, `renew`, `succeed-and-enqueue`, `retry`, `fail`, `cancel`, inspection and one-shot drain. Persist the role policy/model identifiers and nonsecret execution options with each job. A consumer must advertise compatible stage types, harness, role/model capabilities and workspace; do not silently execute an Antigravity-native job under another provider. Any cross-provider handoff must be an explicit, documented policy and preserve inputs and approval rules.

- **Codex:** add one-shot and watch consumer modes to `codex_workflow.py`. Keep ChatGPT OAuth, ephemeral role threads, scoped snapshots and shared concurrency limits. No Codex process can run after its consumer exits; restart the consumer to reclaim expired jobs.
- **OpenRouter:** add equivalent consumer modes to `api_workflow.py`. Preserve key environment filtering and model capability checks. Do not store keys in SQLite or job artifacts. Consumer restarts need credentials and the configured models again.
- **Antigravity:** add a `run_workflow` queue-drain invocation in `batch_workflow.py` using native `agent`/`parallel`, and a separate invocation for resuming work. A standalone Python daemon cannot assume access to Antigravity's injected runtime. A genuinely continuous Antigravity worker requires a supported long-lived host runtime or external scheduler; otherwise explicitly document one-shot drains. Test the actual native hook payloads in the supported runtime before claiming end-to-end support.
- A consumer can process only the job types its runtime can execute. Plain preparation/submission/cleanup work can use a non-LLM helper, but GPU execution stays with the existing host daemon. Separate deployment of each role is optional; durable boundaries, not one process per role, are required.

Preserve **pipelined mode** by allowing each completed job to make its successor ready independently. Preserve **staged mode** using batch-stage barriers in the persisted batch state: the next phase becomes eligible only after every applicable slot in the current phase is terminal or explicitly skipped. A crash/restart must not bypass a barrier. Keep batch size bounded and ensure GPU waiting does not occupy agent-role capacity. Use the existing foreground behavior by default; offer explicit submit-and-return and drain/watch modes rather than changing current CLI flags silently. Publish durable queue state to the dashboard; retain `state/runs` only as optional live observation.

### 3.5 Migration and recovery

- Add a versioned, transactional schema migration; `CREATE TABLE IF NOT EXISTS` alone does not migrate existing installations. Preserve the current SQLite database and all historical artifacts.
- Leave existing `synthesis_jobs` claimable during rollout or migrate them with stable IDs and verification; verify that the old and new consumers cannot both run them. Drain/stop old consumers before switching. Supply a dry-run migration/reconciliation report and a backup/rollback procedure.
- Do not blindly infer work from every `IN_PROGRESS` row. Provide an explicit inspection/recovery command for old incomplete experiments, checking worktree, session, commit, verification record, queued ticket and terminal telemetry before proposing a safe action. Ambiguous state must be reported for operator resolution.
- Do not mark a job succeeded until the durable output and next handoff are recorded. Recovery of worktree/source files must use staged and generation-specific publication, because DB transactionality does not extend to Git or the filesystem.

## 4. Five random seeds and tier averages

### 4.1 Exact scoring semantics

For seed `s` and tier `t`, run the existing tier protocol with an independently initialized learner and the same fixed evaluation policy. Preserve current **per-seed tier progression**: a seed that misses tier 1 does not enter tier 2; a seed that passes tier 1 but misses tier 2 does not enter tier 3. Complete or fail each of the five rounds independently; one seed missing a threshold must not prevent the other seeds from running.

Let `S_t` be the distinct seeds with a successfully completed, provenance-valid finite score at tier `t`. Then:

`tier_t_mean = sum(primary_score[s, t] for s in S_t) / len(S_t)`.

- A completed tier counts even if that tier's score falls below its advancement threshold. “Reached” means it produced a valid completed score, not that it passed.
- A seed that aborts in tier 2 may still contribute its already completed tier 1 score; its incomplete tier 2 contributes nothing. Preserve per-seed error/abort evidence. Infrastructure errors are distinct from threshold failures.
- If `len(S_t) == 0`, the mean is `null` / “not evaluated”, not zero, NaN or division by five. Never count duplicated seed results twice.
- Example: tier 1 scores from 5 seeds have denominator 5. If only three seeds pass tier 1 and complete tier 2 with scores `0.40`, `0.50`, `0.60`, report tier 2 as **0.50 (3/5 seeds)**. If one of those three aborts before producing a complete tier 2 score, report the mean of the remaining two as **2/5** and show the abort separately.
- Mean the already calculated per-seed `primary_score`, not a newly calculated score derived from averaged accuracy and forgetting. For optional averaged metrics, calculate each metric independently over the same explicitly declared valid set; do not average categorical fields such as plasticity-drop task as though they were continuous.

Higher-tier results are **conditional on reaching that tier**. They can favor the stronger surviving seeds, so a tier mean must always be displayed with count, pass/reach counts and failure/abort information. A `1/5` mean is not as reliable as a `5/5` mean. Do not hide this with an unlabeled aggregate or silently change the denominator.

### 4.2 Seed control and repeatability

- Choose and document five fixed, distinct default random seeds (for example `11, 23, 37, 53, 71`) and include them in the immutable ticket and telemetry. All candidates evaluated under the same protocol should receive the same seed list for a fairer comparison. Make a custom list an explicit operator option with validation and its own protocol metadata; the normal/default evaluation remains five seeds.
- Set Python `random`, NumPy and PyTorch CPU/CUDA RNGs before learner initialization and data-loader iteration for each round. Use deterministic, documented derived per-tier seeds or reset per-tier RNG state from the round seed so lower-tier random consumption does not accidentally change later-tier initialization. Make DataLoader shuffling/worker RNG setup explicit. Test that two separate runs with the same seed and environment reproduce intended RNG inputs and that distinct seeds actually change initialization/order.
- Record software/device versions and determinism settings where available. Seeded CUDA runs are not automatically bitwise reproducible: document nondeterministic operations, performance tradeoffs and environment dependence. Do not claim absolute reproducibility without enforcing and testing deterministic kernels.
- Keep the synthetic dataset's role as a non-ranking plumbing test. Clearly distinguish fixed synthetic dataset generation from random learner/training seeds; synthetic runs never become research leaderboard evidence.

### 4.3 Runner and telemetry contract

Recommend **one benchmark ticket and one GPU container per experiment**, running the five seeds sequentially inside that container. This keeps the existing single-daemon queue model and submission/synthesis relationship. It increases total GPU time substantially, up to roughly five times the single-round work; early tier exits reduce actual cost. Record this as an operational capacity change rather than increasing daemon concurrency.

Refactor `runner.py` so the per-seed tier loop catches and records expected failures per round without discarding previously completed tiers or preventing other seeds from running. Preserve validation and guardrails per round/tier, reset timers and throughput state correctly, and avoid CUDA/learner state leaking between rounds. A serious process/container failure may still prevent later seeds; do not fabricate results for rounds that never ran.

Introduce versioned telemetry with at least:

```json
{
  "schema_version": 2,
  "experiment_id": "exp_0001",
  "run_id": "<run-id>",
  "commit_hash": "<commit>",
  "benchmark_mode": "real",
  "protocol": {"seed_count": 5, "seeds": [11, 23, 37, 53, 71]},
  "rounds": [
    {"seed": 11, "status": "COMPLETED", "tier_reached": 2,
     "tiers": {"tier1": {"primary_score": 0.7}, "tier2": {"primary_score": 0.4}}}
  ],
  "tiers": {
    "tier1": {"primary_score": 0.7, "score_count": 5, "seed_count": 5},
    "tier2": {"primary_score": 0.5, "score_count": 3, "seed_count": 5}
  },
  "tier_reached": 2,
  "primary_score": 0.5
}
```

This is a **shape example**, not a complete valid payload: include all five round records, tier provenance, pass thresholds, epoch counts, per-round outcomes, scores, error details, metrics and duration in the real schema. `tier_reached` means highest tier with at least one valid completed score, and top-level `primary_score` is that tier's conditional mean. The DB's existing fields can store those summary values for compatibility, while full evidence and counts remain in telemetry. Verify aggregation from raw rounds before accepting it; do not trust an aggregate merely because it is present. Preserve full precision during aggregation and round only for serialization/display.

### 4.4 Status, failure and ranking policy

- Define the top-level outcome separately from individual round outcomes: `COMPLETED` only when all five rounds have reached a normal terminal point (including stopping at a failed threshold). `ABORTED` or `FAILED` applies if one or more rounds encounter an actual guardrail/infrastructure failure; the telemetry still retains every valid earlier tier result. An all-round process crash reports missing rounds explicitly. Synthetic status handling stays separate.
- Retain partial real tier means for diagnostics on `ABORTED`/`FAILED` runs, but keep current ranking eligibility restricted to normally `COMPLETED` runs until an explicit policy change. Thus an aborted seed does not silently turn a partial diagnostic into ranked research evidence. Distinguish threshold-stopped `COMPLETED` seeds from errored seeds in reports.
- For a normally completed five-seed run, retain current tier-aware selection using the highest tier with a valid score and that tier's mean. Show its sample count everywhere and include it in researcher/synthesizer context. This honors the requested average without treating missing rounds as zero; it also retains selection bias toward higher tiers reached by only a few seeds. Document that limitation and do not quietly introduce a new minimum qualifying count or reliability penalty.
- Isolate older single-seed telemetry from five-seed results in reports and selection: preserve it as labeled historical evidence rather than silently presenting it as `5/5`. Recommended default: separate legacy and five-seed leaderboards; choose five-seed candidates for five-seed research selection when present, and fall back to labeled legacy evidence only if no five-seed candidate is available. The migration must not fabricate old seeds or delete old results.

### 4.5 Timeouts and integration

The daemon's current `_compute_total_timeout` adds tier budgets once. Modify it to allow all five rounds plus startup/teardown while retaining meaningful per-tier and container-level limits. Account for failure/hang during a seed: a single hung call may require process-level isolation or a watchdog, because an in-process timer is only checked when control returns. Specify whether a forced container timeout can preserve checkpointed completed-round data; absent explicit durable checkpoints, report lost later results honestly. Respect actual tier-defined limits and address the current YAML/internal-timeout mismatch as part of this change where needed.

Update `daemon.py` provenance validation and score extraction, `submit_benchmark.py` ticket protocol and seed configuration, `score_evidence.py` schema-aware validation, `selector.py`, `report.py`, `dashboard.py`, synthesis prompts and agent-visible context. Ensure each layer preserves the per-tier denominator, real/synthetic identity, original commit, run ID and failure distinctions. Per-tier leaderboard rows must show mean and `n/5`; never compare tier scores across different datasets as one common raw score.

## 5. Work packages and file map

| Order | Work package | Main files / outcomes |
| --- | --- | --- |
| 1 | Contracts and migration | `db_cli.py`, new queue/migration module: batch/job schema, versioning, stable IDs and compatibility plan |
| 2 | Durable queue primitives | New queue module; adapt `synthesis_queue.py`: claim, fence, retry, atomic successor publication, inspection and migration |
| 3 | Stage extraction and worker takeover | `research_batch.py`, `worktree_cli.py`, `_hook_context.py`, `pre_tool_guard.py`, `stop_hook.py`: generation-isolated worker attempts and durable research/prepare/implement/verify/submit/synthesis/cleanup handoffs |
| 4 | Runtime consumers | `workflow_cli.py`, `codex_workflow.py`, `api_workflow.py`, `batch_workflow.py`, workflow docs: foreground and drain/watch where supported |
| 5 | Five-seed benchmark | `hidden_benchmark/runner.py`, tiers/data loaders, guardrails, `daemon.py`, `submit_benchmark.py`, config: seeded rounds, aggregation, time budget, telemetry |
| 6 | Evidence and display | `score_evidence.py`, `selector.py`, `report.py`, `dashboard.py`, synthesizer/researcher context: validate raw rounds; display means/counts and legacy distinction |
| 7 | Verification and rollout | Existing and new `tests/`; README/workflows; migration/recovery documentation and an opt-in real GPU validation |

The queue and benchmark changes share telemetry and lifecycle contracts but can be implemented in separate commits after the contracts are agreed. Land consumer/data-format changes together or behind an explicit compatibility boundary; do not upgrade just the runner while old provenance validators reject its output.

## 6. Verification and acceptance criteria

### Queue and runtime tests

- Every producer stage persists a job and input before role execution; a crash immediately before or after each transaction never loses the successor or makes two current owners. Two consumers racing for the same job result in one current claim.
- Expired claims can be taken over; a stale claimant's renew, result, Stop status update and cleanup are rejected. A stale worker cannot mutate the new attempt's accepted source even if it continues running. Verify same for Antigravity native tool hooks and Codex/API worker file application.
- Kill/restart between research output and registration, worktree preparation and worker, worker and verification, verification and submission, benchmark completion and synthesis, and synthesis and cleanup. Resume the right stage without duplicate experiment rows, literature links, benchmark tickets or destructive cleanup. Test negative verification, implementation exhaustion, daemon offline, cancellation, stale lease and permanent errors.
- Verify bounded retries, error visibility and no secret persistence. Test staged barriers and pipelined independent progress with multiple experiments, including agent-capacity release during GPU waits. Ensure newly persisted dashboard state and CLI summaries match DB state.
- Exercise Codex and API adapters using deterministic fake transports; cover actual Antigravity runtime with native hook payloads when available. Test one-shot drains and restart/resume, without claiming that an Antigravity script can independently run after its host workflow exits.
- Migration tests use an existing old-schema database with completed, active, synthetic, failed and open synthesis jobs. Verify old data, no duplicate consumers, explicit handling of ambiguous active work, rollback and rerun behavior.

### Benchmark and aggregation tests

- Five distinct seeds are executed; a seeded round which fails tier 1 does not block later rounds, and does not run tier 2. A tier below threshold still contributes its completed tier score.
- Known scores with reach counts `5/5`, `3/5`, `0/5` produce the correct arithmetic means and `null` for zero. Include a round that completes tier 1 and aborts in tier 2; verify the completed tier contributes and the incomplete one does not.
- Check numerical precision, duplicate seed rejection, missing/invalid/nonfinite score rejection, and recomputation of aggregates rather than trusting forged means/counts. Validate `COMPLETED`, `ABORTED`, `FAILED` and synthetic paths, including container failure before all rounds finish.
- Same seeds/environment reproduce the documented RNG behavior; different seeds vary initialization/order. Do not assert universal bitwise GPU identity.
- Verify per-tier mean/count in the DB summary, report, dashboard, selector and synthesis inputs. Test a `1/5` highest tier, legacy single-seed artifacts, corrupt or mismatched provenance, distinct real datasets, and synthetic exclusion. Check the selector's documented legacy fallback.
- Test the five-round outer timeout and per-tier limits, plus interruption behavior. Use small deterministic CPU/mock tiers for routine tests; separately run an opt-in synthetic container smoke test and a real-data GPU test on the intended host before calling the feature operational.

### Definition of done

All supported entry points can produce and later consume durable jobs using their supported runtime; staged/pipelined behavior and verifier gating remain intact; interrupted work is recoverable within the documented fencing limits; every normal candidate benchmark attempts five seeded rounds; tier means divide by the number of valid completed scores for that tier; every display identifies its denominator; and legacy/synthetic/failure evidence is clearly labeled. No claim is made that the deferred GPU daemon multi-consumer and full crash-reconciliation risks have been fixed.

## 7. Deferred follow-ups

The following are intentionally documented in `README.md` and are not part of this plan's implementation: harmonized literature ingestion and source provenance across entry points; exclusive claims for multiple GPU daemons; and comprehensive GPU daemon crash recovery/reconciliation. Until exclusive GPU claiming exists, run one GPU daemon per workspace. Necessary queue-stage idempotency and honest handling of existing crash windows remain in scope; they must not be mislabeled as solving the deferred GPU-daemon problem.
