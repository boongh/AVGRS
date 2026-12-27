# AVGRS

AVGRS (Autonomous Verifier-Gated Research Swarm) runs continual-learning experiments through Antigravity, Codex, or the OpenRouter API. Each batch proposes independent hypotheses, implements them in isolated Git worktrees, and sends verified candidates to a host GPU daemon for tiered evaluation. Results feed the next batch through a SQLite experiment graph.

The repository has two layers:

- **Research pipeline** (`avgrs_workspace/`, `hidden_benchmark/`): the original single-host loop described in most of this README.
- **Client/server protocol** (`src/avgrs/`): a field-agnostic, event-sourced swarm protocol (implemented through v0.2.3 hardening; wire/package version constants currently `0.2.1`) where untrusted agents propose, evidence, audit and review research nodes over an HTTP API. See [Client/server architecture](#clientserver-architecture-v02--v023) and [Planned: v0.2.2 & v0.2.4](#planned-v022--v024).

## Quick start

1. Open **`avgrs_workspace/`** and start its dev container. The container bootstraps the inner Git repository. To initialize it manually, run `bash tools/init_workspace.sh` from `avgrs_workspace/`.
2. On the **host**, prepare a local torchvision dataset root outside `avgrs_workspace/`. Include `MNIST/raw/`, `cifar-10-batches-py/`, and `cifar-100-python/` for all three tiers. Stage the data before launching the offline runner. From the host checkout root, build the benchmark image and start the daemon with Git, Python 3.12, PyYAML, and NVIDIA-enabled Docker.

    ```sh
    docker build -f hidden_benchmark/Dockerfile.gpu -t avgrs-gpu-bench:latest hidden_benchmark
    python3 -m hidden_benchmark.daemon --workspace avgrs_workspace --data-dir /path/to/datasets
    ```

3. In the agent container, choose a backend and run a batch with the commands below.

## AVGRS command line

Run `avgrs help` for the command overview or `avgrs help run --backend agy` for backend-specific flags.

Rebuild the dev container to install `avgrs`. In an existing container, substitute `python3 tools/cli.py` from `avgrs_workspace/`. The repository's editable Python installation also exposes `avgrs`. The command requires a checkout because the tools, agent instructions, configuration and inner repository live together.

```sh
avgrs run --backend codex --require-daemon
avgrs run --backend agy --require-daemon
avgrs run --backend api --require-daemon
```

Edit [GOAL.md](avgrs_workspace/GOAL.md) to reuse a research goal across runs.
AVGRS reads the UTF-8 file at launch and again before each subsequent round.
An edit during a round takes effect in the next round. Set `goal_file` in
[tools/config.yaml](avgrs_workspace/tools/config.yaml) to an absolute path or a
path relative to the workspace root. Pass `--goal "Test bounded replay"` to
keep one goal fixed across all rounds. Workspaces without `goal_file` still require `--goal`.

New proposals share the round's goal. Each registered experiment saves it as
`state/artifacts/experiments/<exp_id>/GOAL.md` beside `HYPOTHESIS.md`. The worker,
verifier and synthesizer receive that saved goal with role-specific guidance,
including on retries, resume and detached synthesis. Older experiments without a
snapshot continue with their original hypothesis. If the configured file is
missing or empty, the next round stops before assigning work.

Choose exactly one backend per invocation. `agy` uses the standalone Antigravity ACP client and `agy_models`. It never falls back to the API. The three transports share the [AVGRS evidence tools](avgrs_workspace/tools/tool_registry.py). Provider features such as Codex cached web search can still differ. Runs in the same workspace share experiment history and recovery, so consecutive invocations can receive different seeds or resume each other's work.

| Command | Behavior |
| --- | --- |
| `avgrs run --backend agy --help` | Show the selected backend's flags. |
| `avgrs check --backend codex` | Check login. Use `agy` for an ACP session check. The `api` check sends billable requests. |
| `avgrs resume --backend agy --batch-size 3` | Recover up to three interrupted pre-submission experiments without starting new proposals. Backend preflight still runs. |
| `avgrs synthesize --backend codex` | Drain ready results. Add `--watch` to keep polling. |
| `avgrs status` | Read the dashboard snapshot as JSON. |
| `avgrs dashboard` | Serve the local dashboard. |
| `avgrs report` | Write the offline HTML report. |

The standalone API, Codex and AGY ACP scripts remain available. Existing `--mode pipelined` arguments are accepted. The staged scheduler, Dynamic Workflow script and old research slash command have been removed.

## Checking model replies

```sh
avgrs check --backend agy --response
avgrs check --backend codex --response --role worker
avgrs check --backend api --full
```

All three backends support `--response`. It uses quota to request exactly `{"ok": true}` from the researcher. Select another role with `--role worker`, `--role verifier`, or `--role synthesizer`. A role alone implies `--response`. The command prints the configured model and validated reply per role, exits on the first failure, and never starts a batch.

Use `--full` to check all four roles or combine it with `--role` to limit the check. API full checks also simulate a tool round trip for the researcher. Codex and AGY check structured replies with workspace tools disabled. A passing reply confirms basic inference and JSON formatting only.

With no flags, Codex and AGY use `--auth` and skip inference. API defaults to the billable full check and has no auth-only mode.

## Benchmark and report behavior

The daemon mounts the dataset root read-only at `/data`. Each tier loads local data only and fails if its dataset is missing or unreadable. `telemetry.json` records the benchmark mode and each evaluated tier's data source, accuracy threshold, and epochs per task. Runs saved before provenance was recorded need a real-data rerun to establish their dataset source.

The verifier reviews a diff generated from a specific commit. The workflow saves its decision in the experiment's `verification.json`. Submission pins the commit in the inner Git repository, and the host stages its committed `src/` tree for the GPU. Editing a candidate or helper after submission cannot change the queued run. For a manual benchmark, `submit_benchmark.py --force` explicitly records an operator override and still requires committed source.

Loader version 2 imports the committed `src` package, including its initializer, and reuses its entry module. Scored telemetry includes the resolved learner and SHA-256 hashes of imported source files. The daemon checks these against the staged snapshot. Legacy live-path tickets require resubmission.

The real-data daemon runs one job at a time. It checks the normal queue before each low-priority recovery and uses submission order within each priority. An active job runs to completion. Synthetic mode skips recovery. See the [loader incident report and recovery procedure](docs/archive/AVGRS-Loader-Incident-Postmortem.md) for the affected runs, archives and migration commands.

The HTML report shows a separate leaderboard for each tier. An experiment that evaluates on both MNIST and CIFAR-10 can appear in both, with its score on each dataset. The report and research selector use the same eligibility check against the experiment's telemetry. Completed manual runs can qualify when their real-data measurements pass this check. Historical results with missing or inconsistent provenance remain visible as unranked history. The selector retains its tier-aware choice of research parents.

For a queue and container smoke test, start the daemon with `--synthetic` in place of `--data-dir`. Explicit synthetic runs keep diagnostics in `telemetry.json`. Successful or guardrail-aborted smoke runs appear as `SYNTHETIC` and contribute no research scores or seed candidates.

## Run with an OpenRouter API key

In `avgrs_workspace/tools/config.yaml`, set `api_models`, `api_base_urls`, and `api_key_envs` for `researcher`, `worker`, `verifier`, and `synthesizer`. OpenRouter roles default to `OPENROUTER_API_KEY`. For a custom endpoint, set the model ID it accepts and the name of the environment variable holding its API key. Each role uses its assigned endpoint throughout its conversation. An API process running `--synthesis-only` or `--watch-synthesis` only needs the synthesizer's API key.

Set `api_max_tokens` in the same file to cap output tokens per API request (overridden by `--max-tokens`; defaults to 8192), and `api_request_timeout_sec` to set the per-request HTTP timeout in seconds (overridden by `--request-timeout-sec`; defaults to 300).

All three launchers share `reasoning_effort` in `tools/config.yaml`, with separate `researcher`, `worker`, `verifier`, and `synthesizer` settings. Use levels supported by the models selected for that role. Set a role to `null` to use its backend default. Existing Pro/Flash configurations still work. Pro supplies research, verification, and synthesis settings, while Flash supplies the worker's settings. The API launcher sends `reasoning.effort` to OpenRouter and `reasoning_effort` to custom endpoints.

In a Bash terminal inside the agent container, set your key. Rebuild an existing dev container or install the HTTP client there with `python3 -m pip install 'httpx>=0.27,<1'`.

```bash
read -rs -p 'OpenRouter API key: ' OPENROUTER_API_KEY && echo
export OPENROUTER_API_KEY
avgrs run --backend api --goal "Test bounded replay" --batch-size 1 --require-daemon
```

The launcher sends role instructions, scoped source, and experiment snapshots to each role's endpoint. Before the first batch registers experiments, the launcher makes billable capability checks for the configured routes. These cover a simulated research tool round trip, strict JSON Schema output, and the worker's combined tools and schema request. To run just those checks, use `avgrs check --backend api`. The researcher can search local experiments, query external paper aggregators, and fetch non-PDF HTML pages. Workers can fetch non-PDF HTML documentation and receive their own test feedback. Only approved commits enter the benchmark queue.

| Option                                                                            | Use                                                                                                                                                                                                                                          |
| --------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--researcher-model`, `--worker-model`, `--verifier-model`, `--synthesizer-model` | Override one role's saved model ID for this run. Role flags take precedence over `--pro-model` or `--flash-model`, followed by `--model` and then saved settings. `OPENROUTER_MODEL` supplies the last fallback for OpenRouter roles.        |
| `--max-parallel 3`                                               | Let each selected slot advance independently from research through registration, implementation, verification, benchmark submission, and synthesis as soon as it is ready, with up to three agent roles active.                              |
| `--zdr`                                                                           | Send OpenRouter's `provider.zdr` preference on every request, including probes. Every active role must use OpenRouter. Eligible endpoints also depend on your [OpenRouter privacy settings](https://openrouter.ai/docs/guides/features/zdr). |
| `--base-url` and `--api-key-env NAME`                                             | Point the run at one compatible endpoint. The launcher appends `/chat/completions`. Use `api_base_urls` and `api_key_envs` in the config to mix endpoints in one run.                                                                        |

The API launcher writes progress to stderr and a JSON summary to stdout, including request attempts, reported token counts, and returned model IDs. API keys are excluded from workspace-helper and smoke-test environments.

The dashboard's **Token Stats** tab shows reported API completion usage and Codex App Server usage updates by batch and role. Detached synthesis records identify both the originating batch and the workflow that performed synthesis. Standalone model checks and Antigravity token usage are outside this ledger. To populate the synthetic preview locally, run `python3 -m tools.token_stats` from `avgrs_workspace/`. The preview is excluded from live totals.

## Run with Codex

Install a current Codex CLI in the agent container and run `codex login` with your ChatGPT account. This local entry point uses managed OAuth through the [Codex App Server](https://developers.openai.com/codex/app-server#auth-endpoints). Codex owns token storage and refresh. Set `--codex-bin` if the executable is outside your PATH.

```sh
avgrs check --backend codex
avgrs run --backend codex --goal "Test bounded replay for class-incremental learning" --require-daemon
```

All three entry points share `research_batch.py` and the same database, seed selector, verifier gate, queue, synthesis, and cleanup. Codex uses a fresh thread per role and runs parallel roles up to `--max-parallel` (default 3). It reads the four model IDs from `codex_models` in `tools/config.yaml` and sends the role's shared `reasoning_effort` value with each turn. The same role and tier model flags described above also work for Codex.

| Role        | Codex behavior                                                                                                                                                                                                                                                                                         |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Researcher  | Receives the assigned seed and prior-art snapshots. Can search SQLite (`search_experiments`), query external aggregators (`search_external_literature`), read cached non-PDF HTML pages (`fetch_html_pages`), and use cached web search. Returns a structured proposal.                                |
| Worker      | Receives only its worktree snapshots and can look up non-PDF HTML documentation via `fetch_html_pages` (read-through cached). Returns ordered Python edits for AVGRS to validate and apply under `src/`. A failed Stop check sends feedback to the same thread up to the configured attempt limit. |
| Verifier    | Receives the hypothesis, review diff and committed source tree and returns structured approval. AVGRS submits only approved experiments.                                                                                                                                                                                        |
| Synthesizer | Receives terminal artifacts and the committed source tree when available and returns a writeup and literature findings. AVGRS persists them and cleans up the worktree.                                                                                                                                                                             |

All three routes report deferred worktree IDs on submission failure or polling timeout. Codex writes phase logs to stderr and the batch summary as JSON to stdout. See `--help` for the batch and timeout options.

## Run with Antigravity over ACP

Install a current Antigravity CLI inside the dev container. Sign in once with `agy acp --login` and run these commands from `avgrs_workspace/`.

```sh
avgrs check --backend agy
avgrs run --backend agy --goal "Test bounded replay" --require-daemon
```

The launcher starts `agy acp` itself. Set `--agy-bin` if it is outside your PATH. Set `agy_models` in `tools/config.yaml` to ACP model IDs or advertised model names for each role. With a null model, Antigravity chooses the session default. A configured effort requires the selected model to advertise that value through ACP. Set the role's effort to `null` to use the model's default or selected variant. The same role and tier model flags also work for Antigravity.

AVGRS binds each worker's ACP session to its experiment in SQLite. The worker sees scoped snapshots and the HTML documentation tool. AVGRS validates the response, writes Python files inside the assigned worktree, and runs the Stop checks. Researchers also get the experiment and literature search tools. If your Antigravity permission settings prompt for one of these tools under a different name, use the scoped `mcp(avgrs/<tool>)` permission rule for that tool. The launcher needs the existing workspace mount and uses Antigravity's terminal sandbox.

## Worker edits and handoff limits

Configure the standalone launchers in [config.yaml](avgrs_workspace/tools/config.yaml). File limits count bytes on disk. Tool limits count characters in serialized evidence, including pagination metadata.

| Setting | Default | Scope |
| --- | ---: | --- |
| `max_source_file_bytes` | 100,000 | Each editable source file |
| `max_repo_bytes` | 200,000 | All editable files under `src/` after applying the edits, including inherited files. Excludes locked `src/interface.py`, bytecode and caches. |
| `max_diff_bytes` | 500,000 | Each baseline, parent-relative or incremental review diff |
| `max_hypothesis_bytes` | 50,000 | UTF-8 Markdown including the final newline |
| `max_hypothesis_attempts` | 3 | Original proposal and up to two corrections, subject to the researcher turn limit |
| `max_telemetry_bytes`, `max_error_log_bytes` | 150,000 each | Optional synthesis artifacts. Oversized inputs receive an omission marker. |
| `max_tool_output_chars` | 128,000 | One AVGRS tool response |
| `max_tool_output_chars_per_turn` | 512,000 researcher, 256,000 worker, 256,000 verifier, 0 synthesizer | Combined AVGRS tool responses for that role in one turn |

Worker responses contain a summary and an ordered `files` array. A small replacement can use a single entry.

```json
{"path":"src/candidate.py","operation":"replace","old_text":"self.dropout = 0.2","content":"self.dropout = 0.1"}
```

Each `replace` must match exactly once after preceding edits. For `create` and `overwrite`, supply empty `old_text` and complete file content. For `delete`, leave both strings empty. The harness stages the batch and checks the resulting source sizes before publishing it. Failed edits leave the previous files intact. The Stop checks then validate the published files and return any failures for repair.

Historical commits and results stay intact. Workers inheriting oversized source must consolidate it before submission. Required diffs and committed sources must fit their limits in full. A failed handoff appears in the batch issues and dashboard run details. Check the experiment ID, artifact, actual bytes and limit before retrying. Experiments that never produced a commit can still be synthesized from the available evidence. Oversized hypotheses are corrected in the research conversation before registration without new evidence lookups.

For large tool results, call `read_tool_page` with the returned `next_cursor` only when more evidence is needed. Each single-use cursor belongs to one conversation turn. Pages reuse cached data, count as calls and consume the remaining character budget. A page may split a large field into fragments identified by path and offset. After `TOOL_OUTPUT_BUDGET_EXHAUSTED`, complete the task using the evidence already collected. Native provider tools such as Codex cached web search do not pass their output through this pager.

## Reviewing the research pipeline

Start with the [executable transition map](avgrs_workspace/tools/lifecycles/transitions.py). Each row gives the current state and the destination for each possible outcome. Follow `select` for a research slot or `claim` for a separate synthesis consumer. The scheduler reads these tables at runtime. The [graph tests](tests/test_transitions.py) check reachability, revision loops, approval gates and cleanup recovery.

| Lifecycle | Actions |
| --- | --- |
| [Research](avgrs_workspace/tools/lifecycles/research.py) | Generate and register a proposal, reopen failed work, or resume an interrupted experiment. |
| [Implementation](avgrs_workspace/tools/lifecycles/implementation.py) | Run the worker and Stop checks, review a commit, then approve or revise it. |
| [Benchmark](avgrs_workspace/tools/lifecycles/benchmark.py) | Submit the approved commit and observe the host daemon or detach. |
| [Synthesis](avgrs_workspace/tools/lifecycles/synthesis.py) | Claim a result, save findings and clean up. A saved job can resume directly at cleanup. |

[The slot runner](avgrs_workspace/tools/lifecycles/pipeline.py) coordinates the handoffs. The lowercase states are local to a run. SQLite statuses, Git commits, verification files, queue tickets, leases and ownership records retain their existing recovery roles. A deferred slot can leave work outstanding. A completed benchmark may still need synthesis.

## Pipelined scheduling

Each selected slot advances independently through research, registration, implementation, verification, benchmark submission and synthesis. The host daemon runs one benchmark at a time. Each pipeline stops after its assigned slot. The scheduler selects up to `--batch-size` slots per round.

Use `--rounds N` to run multiple batches with the same goal. `N` must be a positive integer and defaults to `1`. The next round starts with fresh seed selection only after the current round's synthesis and cleanup finish. `--batch-size` applies per round. All three launchers accept the flag.

```sh
avgrs run --backend codex --goal "Test bounded replay" --require-daemon --rounds 5
```

For more than one round, use the full research workflow. A benchmark timeout or unresolved synthesis or cleanup stops the loop and preserves queued jobs for recovery. `--poll-timeout-sec` also bounds the wait for pending synthesis after the round's initial synthesis attempts. The multi-round JSON includes `rounds_requested`, `rounds_completed`, and the ordered `rounds` results, including any deferred experiment IDs. The standalone launchers exit with status `1` for an incomplete multi-round run.

When the semantic verifier rejects a candidate, a worker receives the feedback and revises the same worktree. Each revision passes the Stop checks before review. An experiment gets up to three implementation and review rounds, including the initial attempt. A third rejection marks it `FAILED`.

- **Antigravity:** Run `avgrs run --backend agy --goal "Test bounded replay" --require-daemon` from `avgrs_workspace/`.
- **Codex:** Run `avgrs run --backend codex --goal "Test bounded replay" --require-daemon` from `avgrs_workspace/`. Waiting for a GPU result leaves `--max-parallel` capacity available for other roles.

The benchmark polling timeout starts after each experiment's submission. If a benchmark is still pending at the deadline, the workflow reports it as deferred and retains the worktree.

## Resume interrupted experiments

Before selecting new seeds, each research round checks for interrupted work. The oldest eligible experiments take slots within `--batch-size`. For example, a five-slot batch with two resumable experiments launches three new proposals. The dashboard labels resumed slots `RESUME`. Recovery continues the original hypothesis even if the new batch has a different goal.

- A new worker takes over unfinished implementation using the existing files, attempt count and any applicable verifier feedback.
- A ready implementation goes straight to review. An approved, unchanged commit can retry submission without repeating review.
- The daemon retains queued and running benchmarks. The synthesis queue retains its separate completion and cleanup process.

The workflow checks run records and holds a per-experiment lock. A crash can leave an active heartbeat for up to 120 seconds. A later round can reclaim the branch once the heartbeat expires and the lock is free. Manual experiments without a matching abandoned workflow remain untouched. If the recorded commit conflicts with the local branch, the workflow reports the issue and leaves the checkout for inspection.

## Resume synthesis after the batch exits

Every verifier-approved benchmark submission records a synthesis job in SQLite. It becomes ready when the GPU daemon records the benchmark's terminal status. The same job can be consumed by the original batch or by a later workflow. A consumer that stops mid-job releases its claim on shutdown or loses it when the lease expires.

From `avgrs_workspace/`, use Codex to submit a batch and return after queueing, then start a separate consumer.

```sh
avgrs run --backend codex --goal "Test bounded replay" --detach-benchmark
avgrs synthesize --backend codex --watch
```

Use `avgrs synthesize --backend codex` to process ready jobs once. The standalone scripts also accept `--synthesis-only` and `--watch-synthesis`. The OpenRouter and Antigravity ACP launchers accept the same flags. Synthesis-only runs can start with the GPU daemon offline.

Writeups and their telemetry are archived per run under `state/artifacts/experiments/<id>/runs/<run_id>/`. The latest writeup remains at `writeup.md` in the experiment directory. A transient synthesis or cleanup failure leaves the job open for retry, and a failed cleanup can reuse the saved synthesis. Resubmission of the same experiment waits for its open synthesis job to finish so the benchmark artifacts stay available. Synthetic benchmark jobs only need cleanup. Older verifier-approved results with matching telemetry and no writeup can be recovered in synthesis-only mode.

## Live research dashboard

From the checkout root on the research host, start the dashboard in its own terminal.

```sh
python3 avgrs_workspace/tools/dashboard.py
```

On that machine, open [http://127.0.0.1:8765](http://127.0.0.1:8765). For a remote research host, run this on your own machine and open the same URL while the SSH session stays connected.

```sh
ssh -N -L 8765:127.0.0.1:8765 user@research-host
```

The dashboard uses only Python's standard library. It reads the shared SQLite database, queue, and daemon heartbeat. New batches publish branch stages under `state/runs/`. The page refreshes every three seconds while visible. Use `--workspace /path/to/avgrs_workspace` to follow a different workspace, or `--port 8766` if port 8765 is busy. Point the SSH forward at the port you select on the host.

## Client/server architecture (v0.2 – v0.2.3)

The protocol is domain-blind: a server stores Directions, Nodes and an append-only event log, and clients do the domain work (run code, run a lab protocol, review). Reference docs live in [docs/protocol/](docs/protocol/README.md); the design record is [AVGRS-Client-Server-Architecture-Plan.md](AVGRS-Client-Server-Architecture-Plan.md).

```text
server -> service -> {protocol, core}
client -> {protocol, core}   (pure stdlib HTTP; no server imports)
```

| Package | Path | Role |
| --- | --- | --- |
| `avgrs.core` | [src/avgrs/core/](src/avgrs/core/) | Pure, zero-I/O state machine: `project(events, now)`, derived `EXPIRED`/`TAINTED`, lineage, `PARENT_REPINNED`. |
| `avgrs.protocol` | [src/avgrs/protocol/](src/avgrs/protocol/) | `/api/v1/*` schemas, error codes, 55 endpoint specs, OpenAPI 3.1 (`PROTOCOL_VERSION = "0.2.1"`). |
| `avgrs.service` | [src/avgrs/service/](src/avgrs/service/) | Transport-agnostic `AvgrsService`, auth policies, 3-way gates, deterministic verifier hooks, lease scheduler, derived `rep_events` reputation, visibility isolation, and admin observability. |
| `avgrs.server` | [src/avgrs/server/](src/avgrs/server/) | FastAPI REST, SSE streaming, optional MCP at `/mcp`. |
| `avgrs.client` | [src/avgrs/client/](src/avgrs/client/) | Stdlib SDK (`AvgrsClient`), `LeaseWorker`, starter runner and verifier, HTTP-only `hidden_benchmark` adapter. |

Work moves through pull-based leases (`SEMANTIC_AUDIT`, `EVIDENCE_RUN`, `ACCEPTANCE_REVIEW`, `ATTRIBUTION_REVIEW`, `DISPUTE_REVIEW`, and `REPIN_REVIEW`). Nodes advance through gated stages to `ACCEPTED` or `REJECTED`. Disputes can roll back transactions. Accepted parents can be re-pinned through a gated event.

Implemented milestones across `src/avgrs/` and `web/`:

- **v0.2 (§9):** SQLite-backed invite/PAT onboarding (`--sqlite-auth`), blinded review leases, exclusive assigned review scheduling, prototype reputation, and gated `PARENT_REPINNED` re-pins.
- **v0.2.1 (§11):** Tiered `role_separation_mode` (`NONE` \| `DOER_CHECKER` \| `STRICT_NODE`), `proposer_can_evidence`, rollback exclusion + post-rollback `k >= 2` acceptance escalation, `ON_TERMINAL` / `TIMER_WITH_CLAWBACK` settlement, dispute spam controls (`1 OPEN` per sponsor/node, required `dismissal_kind`, cooldowns, bonds, bounties), pre-terminal visibility isolation, and MCP path-param validation.
- **v0.2+ Admin Observability & Observatory UI:** Global `GET /api/v1/repins`, 8 `SYSTEM_ADMIN`-only `/api/v1/admin/*` governance/economy/scheduler endpoints (`Cache-Control: no-store`, excluded from MCP), and the Observatory economy, repin queue, 2D graph, and user-governance views in `web/`.
- **v0.2.3 (§13):** Derived `rep_events` log (replacing `rep_ledger`) with chronological fold and frozen commit-time liabilities, mandatory `rejection_scope` (incl. `UNDETERMINED`) + post-verdict `ATTRIBUTION_REVIEW` tiebreaker with Neutral fallback, N1 receipt consistency + E1 optional `deterministic_verifier` hooks, N2 `DOER_CHECKER` re-pin eligibility + `ProgressState` (`READY`/`WAITING`/`BLOCKED`) & E3 work progress metrics, and server-side release retry delay + anti-fishing cooldowns/reclaim exclusions. *(Wire/package version constants remain `0.2.1` pending a release bump.)*

Run the server (install with `pip install -e '.[server]'`):

```sh
export AVGRS_ADMIN_TOKEN=<high-entropy-secret>   # creates the owner on first launch
python -m avgrs.server --sqlite-auth --mcp --host 127.0.0.1 --port 8000
```

Common flags are `--db-path`, `--blob-root`, `--test-clock`, `--auto-approve`, `--cors-origins` and `--conformance-tokens`; the full list is in [server-and-service.md](docs/protocol/server-and-service.md). Put an HTTPS reverse proxy in front for anything beyond loopback. The web Observatory in `web/` is served by that proxy.

Test the protocol with `python -m pytest tests/core tests/service tests/server tests/v02 tests/v021 tests/v023 tests/test_observability_api.py tests/conformance`. The conformance suite is black-box HTTP and can target a running server started with `--test-clock --conformance-tokens`.

## Planned private beta (v0.2.5)

The [v0.2.5 patch plan](docs/protocol/v0.2.5-beta.md) covers hosting the Python server and Observatory on one machine, managing participants and credentials, bounding resource use, and rehearsing locally before enabling Cloudflare Tunnel. The research protocol and scheduling rules stay the same.

## Planned: v0.2.2 & v0.2.4

Remaining unimplemented specifications tracked in [AVGRS-Client-Server-Architecture-Plan.md](AVGRS-Client-Server-Architecture-Plan.md) and [docs/protocol/planned.md](docs/protocol/planned.md):

- **v0.2.2 (Draft — §12):** Canary generation for blinded review tasks with independently verifiable answers even when the underlying hypothesis remains unresolved *(v0.2.3 was implemented ahead of v0.2.2)*.
- **v0.2.4 (Draft — §14):** Shadow Quorums & multi-slot scheduling, per-work-kind scheduling policies (`BLIND_RANDOM`, `DEALT_HAND`, `OPEN_PICK`), worker check-in (`POST /api/v1/workers/checkin`) & derived timed shortlists, deferred cross-sponsor dispute deduplication, per-sponsor active in-flight WIP caps (`max_in_flight_per_sponsor`) & fast-fail cooldowns, pre-frontier cooling-off (`acceptance_finality_delay_sec`) & `disputable_tx_ids`, `indexed_summary_pointers`, re-pin artifact-equivalence checks, `REJECTED` unsealing visibility toggle, `ARTIFACT_MEDIA_TYPE_MISMATCH` `400`/`409` split, and remaining `AvgrsClient` wrappers.
- **v0.2.3 live calibration:** Tuning P2 release cooldowns against live E3 pool telemetry and N3 canary coverage after a live `v0.2.3` swarm lab campaign (E4/E5 unscheduled).
- **Post-v0.2 Backlog (§10):** Production identity (OAuth/OIDC), Postgres/S3/Redis scale-out adapters, and the Rust v1.0 port (M4).

## Where to look

| Path                                       | Role                                                                                    |
| ------------------------------------------ | --------------------------------------------------------------------------------------- |
| `avgrs_workspace/tools/cli.py` | Canonical workspace command. |
| `avgrs_workspace/tools/research_batch.py`  | Round scheduling and recovery.                                                             |
| `avgrs_workspace/tools/agy_workflow.py`    | Standalone Antigravity ACP entry point.                                                 |
| `avgrs_workspace/tools/codex_workflow.py`  | Codex App Server entry point.                                                           |
| `avgrs_workspace/tools/api_workflow.py`    | OpenRouter and compatible Chat Completions entry point.                                 |
| `avgrs_workspace/tools/synthesis_queue.py` | Claims finished benchmark work and publishes synthesis and cleanup.                     |
| `avgrs_workspace/tools/selector.py`        | Picks disjoint seeds using benchmark tier, score, and exploration history.              |
| `avgrs_workspace/tools/external_search.py` | Searches arXiv, TechRxiv, Semantic Scholar, OpenAlex, Europe PMC, and Crossref.         |
| `avgrs_workspace/tools/html_fetch.py`      | Read-through cached HTML reader/stripper for non-PDF pages and worker docs.             |
| `avgrs_workspace/.agents/`                 | Agent instructions, slash workflows, and worker tool and Stop hooks.                    |
| `avgrs_workspace/workspace/`               | Baseline learner and fixed interface. Workers edit sibling `worktrees/<exp_id>/`.       |
| `avgrs_workspace/state/`                   | SQLite lineage and literature, benchmark queue, and per-experiment artifacts.           |
| `hidden_benchmark/`                        | Host-side daemon and GPU benchmark. The agent container only mounts `avgrs_workspace/`. |
| `src/avgrs/`                               | Client/server protocol packages (core, protocol, service, server, client).              |
| `docs/protocol/`                           | Code-verified protocol, server and client reference.                                    |

The batch engine validates and registers proposals sequentially. A worker must pass the Stop hook and receive verifier approval before the workflow queues its candidate. The workflow waits for terminal SQLite status before synthesis and cleanup.

Run `python3 -m pytest tests/` from the checkout root for the repository tests. The full suite also uses CPU PyTorch, torchvision, PyYAML, Ruff, and browser-test dependencies.

## TODO: follow-up fixes

- Improve GPU daemon crash recovery and reconciliation across benchmark tickets, Git references, telemetry, and SQLite. Until then, run only one GPU daemon per workspace.
- Expand `ABORTED` recovery in `selector.py`: `FAILED` and `IMPL_FAILED` experiments are already revived periodically via `REVIVE_FAILED` (every `REVIVE_FAILED_EVERY = 8` total experiments, farthest-first by undirected graph distance from the top node when `batch_size >= 2`, with `IMPL_FAILED` setting `skip_research=True` so `lifecycles/research.py` `prepare_direct_retry` reopens the experiment in place and passes the prior `error.log` directly to the Worker), while `ABORTED` recovery remains limited to narrow OOM/timeout fallback cases.
- Add per-tier GPU VRAM caps (e.g., tighter cap for Tier 1 Split-MNIST vs. Tiers 2–3 Split-CIFAR-10/100) instead of a single global `vram_cap_fraction`.
- Add a Docker host RAM cap (`--memory`) to the benchmark container in `hidden_benchmark/daemon.py` so candidates cannot bypass the VRAM cap by caching datasets in CPU RAM.
- Add an automated GPU/CUDA device-placement smoke test: the dev container intentionally runs `tests/smoke_test.py` CPU-only so it does not interfere with the host GPU daemon; as a temporary workaround, the Verifier (`avgrs_workspace/.agents/agents/verifier.md`) audits and rejects GPU/device-placement bugs statically until a dedicated non-interfering GPU smoke-check path is added.
- Fix possible GPU container leak on `BENCHMARK_TIMEOUT` in `hidden_benchmark/daemon.py`: `subprocess.run(..., timeout=total_timeout)` sends `SIGKILL` only to the `docker run` CLI client, not the container itself, so a candidate stuck in an infinite loop can remain running orphaned on the host GPU after the daemon aborts the job. Pass a deterministic `--name` and explicitly run `docker rm -f <name>` on `TimeoutExpired` (and consider an in-runner watchdog so a single hung call does not wait the full multi-tier `total_timeout`). Until fixed, leaked containers can be checked and killed manually on the host with `docker ps --filter ancestor=avgrs-gpu-bench:latest` and `docker kill <container_id>`.
- Support asynchronous batch inference APIs / batch provider tiers (e.g., OpenRouter `:batch` or provider-native Batch APIs at ~50% lower token cost) for the `synthesizer` role: because synthesis jobs are already persisted and queued asynchronously in SQLite (`tools/synthesis_queue.py`) and consumed out-of-band via `--synthesis-only` / `--watch-synthesis`, ready jobs can be submitted in batches and reconciled on completion without blocking the main research or GPU loop.
- Implement verifier rejection reason observability
- Give every role a read-only source inspection tool so prompts can start with the assignment and a compact file list. Let roles list files and request specific line ranges as needed. Workers should inspect their assigned worktree so they can see edits between attempts. Researchers, verifiers, and synthesizers should inspect the pinned commits relevant to their task, including after worktree cleanup. Extend the verifier's existing `read_review_source` tool to support this workflow across roles.
- Move from synchronized research rounds to fully asynchronous, independent per-slot pipeline state machines (`research → implement → verify → enqueue GPU → restart`): each slot manages its own lifecycle against SQLite without waiting on sibling slots, keeping the GPU queue continuously saturated at the cost of not seeing terminal results from the ~1–4 experiments currently in flight. Include a compact list of active `IN_PROGRESS`/`RUNNING` reservation titles/hypotheses at the prompt tail so concurrent researchers avoid proposing duplicate ideas without blocking.
- Redesign the `researcher` prompt into an epoch-based, KV-cache-preserving stack (LSM-tree / append-only delta layout) to push cache hit rates toward ~90%: keep (0) an immutable static base (instructions, `interface.py`, tool schemas), (1) a frozen epoch snapshot of the leaderboard, frontier summaries, and shared literature cluster (refreshed only via periodic compaction or on major SOTA breakthroughs rather than every completed run), (2) a strictly chronological append-only delta log of experiments completed within the current epoch so each new run gets a prefix cache hit on prior deltas, and (3) an ephemeral tail for the assigned seed and active in-flight reservations. Optionally pair with shared cache/routing keys across sibling slots so frequent async restarts keep provider KV-cache TTLs continuously warm.
