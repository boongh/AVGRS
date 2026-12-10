# AVGRS Write-Up Context Handoff

**Purpose:** Self-contained technical, empirical, and narrative context for drafting a blog post and Twitter/X thread about **AVGRS (Autonomous Verifier-Gated Research Swarm)** in a separate workspace where this codebase is not mounted.

**Snapshot note:** Metrics from `state.db` and `token_stats.db` below were captured on **2026-12-10 ~02:04 (+07:00)** while a live batch was running (`5 IN_PROGRESS` experiments). If final numbers are needed after the run finishes, re-query `avgrs_workspace/state/state.db` and `avgrs_workspace/state/token_stats.db`.

---

## 1. Audience, Goal, and Tone Guidelines

* **Formats:**
  1. Full engineering/research blog post (credible, systems-first, empirically grounded).
  2. Concise Twitter/X thread summary with visuals/receipts.
* **Timing:** December 2026 — Google Cloud AI Research showcased **ScientistOne / ScientistTwo** live at NeurIPS 2026 (Sydney, Dec 6–12), and NeurIPS 2026 features major "autoresearch" activity (*AutoMLR* workshop, *AI for Science: Verification in the Age of AI Scientists* workshop, *Autonomous Research Track* proposals).
* **Core Tone Rule:** Avoid "AI Scientist discovers SOTA!" hype. Skeptical ML engineers dismiss posts that look like cherry-picked LLM wrappers. Lead with **cost, context isolation, deterministic anti-gaming layers, real failure receipts, and honest caveats**.

---

## 2. Fact-Checked 2026 Landscape (Do Not Strawman Competitors)

When positioning AVGRS against contemporary work, keep these verified facts accurate:

* **Google Cloud AI Research & Univ. of Waterloo — `ScientistTwo` (`arXiv:2609.19644`, Sept 2026; demoed at NeurIPS 2026 Dec 2026):**
  * *What it is:* End-to-end autonomous multi-agent pipeline (baseline bottleneck finding, hypothesis generation, coding, automated ablations, internal code-to-text integrity audits, and a simulated peer-review/rebuttal loop via *ScholarPeer*). Tested on 107 ML problems from NeurIPS/ICML/ICLR (outperforming baselines on 86/107, 80.4%, +25.2% average relative gain). Uses heavy orchestration (e.g., Gemini + Claude Code / Opus).
  * *Fair contrast:* `ScientistTwo` *does* iterate and *does* build recursively on prior baselines—do **not** claim it is single-shot. The real distinction is **objective and overhead**: `ScientistTwo` optimizes for full conference-paper generation and simulated peer review (which sparked debate over Goodharting on an in-distribution AI reviewer), whereas AVGRS avoids paper-writing/simulated review altogether and focuses on low-cost, context-isolated empirical iteration against a hidden host benchmark.
* **Andrej Karpathy — `autoresearch` (March 2026):**
  * Already popularized the incremental single-GPU loop (`program.md` + `train.py` + fixed 5-minute runs, `git commit` gains, `git revert` losses). Do **not** claim AVGRS invented "small incremental iterations instead of one-shotting a paper."
* **Sakana AI — `AI Scientist` / `AI Scientist-v2`:**
  * Uses iterative agentic tree search plus full LaTeX paper drafting and automated review.
* **NVIDIA et al. — `Agora: Git as Shared Memory for Collective AutoResearch` (NeurIPS 2026 AutoMLR Oral, `arXiv:2609.18094`):**
  * Uses an append-only Git DAG as shared persistent memory across concurrent workers with peer verification and diversity-aware branch recommendations.
* **Continual AutoResearch (`arXiv:2611.05108`, NeurIPS 2026):**
  * Evaluates persistent state across multi-task streams; finds carried-over state accelerates early discovery, while stale/misleading history can degrade final quality.

### Accurate Positioning Statement for AVGRS
> In 2026, autonomous ML research split roughly into minimalist single-agent code ratchets (Karpathy's `autoresearch`), collective shared-memory DAGs (`Agora`), and heavyweight end-to-end paper generators (`AI Scientist-v2`, `ScientistTwo`).
>
> **AVGRS** explores a specific **systems, cost, and trust** thesis inside the persistent-lab paradigm: *what happens when you strictly isolate context across four roles so cheap models can implement without inventing theory, and surround the loop with two deterministic (non-LLM) guardrails—a pre-exit code/AST/smoke gate and a network-isolated hidden benchmark?*

---

## 3. Core Architecture: 4 Context-Isolated Roles

AVGRS orchestrates continual-learning experiments via a shared batch state machine (`avgrs_workspace/tools/research_batch.py`) supporting three backends: **Antigravity ACP** (`agy_workflow.py`), **Codex App Server** (`codex_workflow.py`), and **OpenRouter / OpenAI-compatible Chat Completions** (`api_workflow.py`). Execution supports both `staged` and `pipelined` modes, plus multi-round loops (`--rounds N`) and decoupled async synthesis (`--detach-benchmark`, `--watch-synthesis`, `--synthesis-only`).

| Role | What It Sees (Context Boundary) | What It Does *Not* See | Responsibility |
|---|---|---|---|
| **1. Researcher** | Goal, assigned parent seed + 2-hop graph context, recent dead ends, baseline/parent diffs, local SQLite FTS (`search_experiments`), external literature aggregators (arXiv, TechRxiv, Semantic Scholar, OpenAlex, Europe PMC, Crossref), cached HTML pages | Live benchmark implementation, GPU host | Proposes one falsifiable hypothesis + structured experiment spec (`HYPOTHESIS.md`) |
| **2. Worker** | Isolated Git worktree (`worktrees/<exp_id>/`), `HYPOTHESIS.md`, scoped `src/` + `smoke_test.py`, read-through cached non-PDF HTML docs | Experiment graph, other branches, literature search, hidden benchmark | Implements the hypothesis under `src/` without needing to invent novel theory |
| **3. Verifier** | `HYPOTHESIS.md` + committed Git diff (`candidate.diff` from pinned SHA) | Benchmark datasets/code, worker's intermediate debug chatter | Adversarial alignment check: verifies diff faithfully implements hypothesis, rejects no-ops, shortcuts, silent fallbacks, or device bugs |
| **4. Synthesizer** | Terminal artifacts (`HYPOTHESIS.md`, `candidate.diff`, `telemetry.json`, `error.log`) | Hidden benchmark code, future runs | Writes citation-backed lab report (`writeup.md`), flags uncontrolled confounds, extracts findings to SQLite, triggers worktree cleanup |

**Why this cuts cost & bias:**
1. **Asymmetric model routing (`tools/config.yaml`):** High-reasoning models handle proposal/verification/synthesis, while fast/cheap worker models handle implementation (`gpt-6.1-terra` in Codex; `deepseek/deepseek-v4.1-flash-1017` in OpenRouter API config, vs. `gpt-6.2-sol` for researcher/verifier/synthesizer).
2. **Prompt-prefix caching:** Shared review/synthesis/worker context is ordered first in prompts (commits `3b61c84`, `0b2438c`), and OpenRouter provider routing (`api_provider_order`, `api_provider_ignore`, `allow_fallbacks: false`) avoids poor-caching or FP4-quantized hosts in favor of native-precision, cache-friendly/flex tiers.
3. **No shared confirmation bias:** The Verifier never inherits the Worker's rationalizations—it judges only the hypothesis vs. the immutable diff.

---

## 4. The Two Programmatic Guardrail Layers

Prompting alone does not stop agents from leaving broken code or gaming metrics. AVGRS enforces two non-LLM boundaries:

### Layer 1: Pre-Exit Implementation Gate (`pre_tool_guard.py` + `stop_hook.py`)
Workers cannot finish or exit with malformed or interface-breaking code:
1. **Path confinement (`pre_tool_guard.py`):** Binds a worker session to one `IN_PROGRESS` experiment in SQLite and blocks writes outside its worktree `src/` (and blocks edits to `interface.py` and `smoke_test.py`).
2. **Byte-for-byte contract lock (`stop_hook.py`):** Verifies `src/interface.py` and `tests/smoke_test.py` match the baseline byte-for-byte.
3. **AST policy + Ruff + CPU smoke test:** Parses worktree Python AST to reject escaping relative imports, forbidden ML I/O, or missing `BaseLearner` subclass; runs `ruff check` (30s timeout); runs CPU-only `pytest` smoke test (2 tasks of `1x28x28` tensors, checking finite float loss and finite `8x10` logits for both task-aware and `task_id=None`).
4. **Targeted retry loop:** Gate failures are returned directly to the same worker thread (up to `max_worker_attempts: 5`) before the Verifier ever spends tokens reviewing it.

### Layer 2: Host-Side Hidden Benchmark (`hidden_benchmark/`)
Agents run inside `avgrs_workspace/` with no mount to `hidden_benchmark/`, host datasets, or the GPU:
1. **Commit-pinned immutable staging:** Only Verifier-approved experiments enter `state/queue/pending/` with a pinned Git commit SHA; the host daemon checks out that committed `src/` tree (preventing post-review worktree tampering).
2. **Isolated disposable Docker container:** Runs with `--network=none`, `--gpus all`, read-only `/bench`, read-only `/data` (host torchvision datasets), `vram_cap_fraction: 0.25`, step-throughput guardrail (`min_steps_per_sec: 1.0` after 50 warmup steps), and per-tier timeouts (`120s` / `300s` / `600s`; `1,050s` total default subprocess cap).
3. **3-Tier Continual Learning Ladder:**
   * **Tier 1:** Split-MNIST (task-aware evaluation, pass threshold `0.55`).
   * **Tier 2:** Split-CIFAR-10 (task-aware evaluation, pass threshold `0.45`).
   * **Tier 3:** Hard CL — Split-CIFAR-100 (task-agnostic evaluation, pass threshold `0.35`).
   * Leaderboard `primary_score` combines final average accuracy and forgetting penalty; `telemetry.json` records `benchmark_mode` (`real` vs `synthetic`), `data_source`, accuracy matrix, forgetting, backward transfer, plasticity drops, wall-clock time, and peak VRAM. Synthetic smoke runs are tagged `SYNTHETIC` and excluded from research scores and seed selection.

---

## 5. Persistent Lab Memory & Selector

* **SQLite Experiment Graph (`state/state.db`):** Stores experiments, parent-child edges (`EXTENDS`, `PIVOTS_FROM`, `COMBINES`), Researcher-reviewed external literature (`new_literature`) and typed `literature_links` (`literature` / `literature_edges`), indexed HTML page reads (`html_cache` via `tools/html_fetch.py`), FTS5 search indexes (`experiments_fts`, `literature_fts`), and synthesis queues (`synthesis_jobs`).
* **Tier-Aware Seed Selection (`tools/selector.py`):** Chooses disjoint parent seeds per batch balancing tier-adjusted score, under-explored branches, prior art, combinations, periodic `REVIVE_FAILED` revival (every `REVIVE_FAILED_EVERY = 8` total experiments, farthest-first by undirected graph distance from the top node when `batch_size >= 2`; for `IMPL_FAILED`, `skip_research=True` routes through `prepare_direct_retry` to reopen the experiment in place and pass the prior `error.log` directly to the Worker), and limited OOM/timeout recovery—while exposing dead ends so batches don't repeat failed heuristics.
* **Live Observability (`tools/dashboard.py`):** Zero-dependency Python stdlib web dashboard (`http://127.0.0.1:8765`, 3s refresh) tracking daemon heartbeat, queue, experiment graph, and token/cache stats.

---

## 6. Empirical Snapshot (`state.db` & `token_stats.db`)

*Note: Snapshot taken 2026-12-10 ~02:04 (+07:00) during an active run.*

### Experiment Funnel (`114` total experiments in `state.db`)
* **`COMPLETED`: 76**
  * Stopped at Tier 1 (Split-MNIST): **8**
  * Reached Tier 2 (Split-CIFAR-10): **33**
  * Reached Tier 3 (Split-CIFAR-100): **35**
* **`FAILED` (verifier rejections, empty diffs, etc.): 25**
* **`IMPL_FAILED` (exhausted gate attempts / provider errors): 8**
* **`IN_PROGRESS` (active at snapshot): 5**
* **Knowledge Graph:** **100** lineage edges (`26 EXTENDS`, `46 PIVOTS_FROM`, `28 COMBINES`) + **224** stored literature entries.

### Baseline vs. Autonomous Progression
* **Starting Baseline (`avgrs_workspace/workspace/src/candidate.py`):** A 53-line, 2-hidden-layer (`hidden_dim=128`) SGD MLP with `CrossEntropyLoss`.
* **Early Runs:**
  * `exp_0001`, `exp_0002`: `FAILED` (empty diffs due to early diff/worktree plumbing bugs).
  * `exp_0003`: `COMPLETED` Tier 1 only (`primary_score = 0.0968`).
  * `exp_0004`–`exp_0006`: Cleared Tier 1 and reached Tier 2 (`0.2592` → `0.3330`).
* **Multi-Step Autonomous Lineage to Tier 3 (`exp_0066` → `exp_0096`):**
  * `exp_0066` → `PIVOTS_FROM` → `exp_0073` (*Blockwise Spatial Ridge with Local Texture Co-activation*, Tier 3, `0.2453`)
  * → `exp_0076` (*Blockwise Discriminant Analysis with an Adaptive Class Subspace*, Tier 3, `0.2845`)
  * → `exp_0081` (*Spatial Latent Replay with a Bounded Residual on the Gaussian Readout*, Tier 3, `0.2945`)
  * → `exp_0086` (*Frozen Spatial Specialists for Newly Acquired Classes*, Tier 3, `0.2959`)
  * → `exp_0091` (*Locally Trained Spatial Specialists with Replay-Calibrated Routing*, Tier 3, `0.2947`)
  * → `exp_0096` (*Single-Donor Lateral Transfer for Frozen Spatial Specialists*, Tier 3, **`0.2991`** — 96.37% Split-MNIST, 56.31% Split-CIFAR-10, 32.20% Split-CIFAR-100, 172.2s wall clock, 95.0 MB peak VRAM).
* **Other Notable Peaks:**
  * Highest Tier 2 overall score: `exp_0078` (*Class-balanced Gaussian replay in fixed spatial features with sketched covariance*, Tier 2, `0.3743`).
  * Highest Tier 1 overall score: `exp_0084` (`0.4159`, stopped at Tier 1).

### Real Synthesizer Output Example (`exp_0096/writeup.md`)
Demonstrates why Synthesizer isolation produces honest, unhyped lab notes rather than sales copy:
* It verified `exp_0096` finished Tier 3 (`0.3220` vs `0.35` pass threshold) in `172.18s` / `95.004 MB` VRAM on real data.
* **It caught a subtle experimental bug in the candidate's own code:** `self_donor_control` only activated if an earlier branch first qualified as a donor (which could leave the control native-only after warm-up), and noted `_fit_router` could silently retain zero correction coefficients on `RuntimeError`/nonfinite fits without logging the fallback.
* **It explicitly marked the hypothesis unresolved** (single seed, missing paired `exp_0091` and self-donor arms, missing oracle-group vs routing breakdown) and specified the exact controlled 3-arm paired rerun needed next.

### Token & Prompt-Cache Telemetry (`token_stats.db`, non-synthetic calls excluding preflight)
Across **978** logged non-synthetic API/Codex calls: **32,849,685 input tokens**, of which **20,038,627 (~61.0%) were prompt-cache hits**, plus **1,716,391 output tokens**.

| Harness | Role | Model | Calls | Input Tokens | Cached Input | Cache % | Output Tokens |
|---|---|---|---:|---:|---:|---:|---:|
| `codex` | `worker` | `gpt-6.1-terra` | 247 | 5,831,547 | 4,908,032 | **84.2%** | 826,844 |
| `codex` | `researcher` | `gpt-6.2-sol` | 297 | 15,423,175 | 10,197,376 | **66.1%** | 297,019 |
| `codex` | `verifier` | `gpt-6.2-sol` | 173 | 5,552,698 | 2,636,544 | **47.5%** | 45,787 |
| `codex` | `synthesizer` | `gpt-6.2-sol` | 89 | 1,929,885 | 107,008 | 5.5% | 132,033 |
| `api` | `researcher` | `google/gemini-4-neon` | 48 | 2,376,810 | 1,481,041 | **62.3%** | 100,756 |
| `api` | `researcher` | `openai/gpt-6.2-sol` | 27 | 562,518 | 260,576 | **46.3%** | 22,946 |
| `api` | `researcher` | `amazon/ergo-1.0` | 18 | 645,609 | 226,226 | 35.0% | 44,406 |
| `api` | `worker` | `deepseek/deepseek-v4.1-flash-1017` | 29 | 410,031 | 221,696 | **54.1%** | 213,649 |
| `api` | `verifier` | `google/gemini-4-hydrogen` / `gpt-6.2-sol` | 6 | 48,600 | 0 | 0.0% | 6,428 |
| `api` | `synthesizer` | `google/gemini-4-neon` / `gpt-6.2-sol` | 9 | 60,425 | 0 | 0.0% | 23,939 |

*(Note: Codex runs under managed ChatGPT OAuth subscription; OpenRouter `api` runs pay per token, where cache hits + cheaper worker models like `deepseek-v4.1-flash-1017` keep marginal run cost low. User can plug exact OpenRouter billing/tier prices into the table above when publishing.)*

---

## 7. Real Failure Modes & Engineering Obstacles (With Receipts)

### Agent Failure Modes Caught by Verifier / Gates
* **Silent fallback / fake hypothesis compliance:**
  * `exp_0012` (`FAILED`): Verifier caught `CandidateLearner._refresh_head` catching a `RuntimeError` from the ridge solver and silently falling back.
  * `exp_0097` (`FAILED`): Verifier rejected after 3/3 rounds because `evaluate_held_out_shortfall` computed metrics in `src/held_out_evaluator.py` with no benchmark call site.
  * `exp_0093` (`FAILED`): Rejected 3/3 because `_fit_boundary_head` lacked the hypothesis's required monotonic timing and CUDA synchronization at both endpoints.
  * `exp_0079` (`FAILED`): Rejected 3/3 because `_sample` lacked the separate peak sampling-scratch measurement required by the hypothesis.
* **Implementation & harness errors:**
  * `exp_0074`: `ast_interface_check` failed on missing `BaseLearner` subclass, then `ruff_check` caught `RUF059` unpacked-variable error.
  * `exp_0094`: Failed `smoke_test` on attempt 1.
  * `exp_0010` (`IMPL_FAILED`): Hit incomplete chat completion / token limit before `api_max_tokens` was raised (`4bb15bb`).
  * `exp_0001`, `exp_0002` (`FAILED`): Empty candidate diffs before worktree diff/SHA handling was fixed (`a6bb923`, `d0fba54`).

### Infrastructure & Benchmark Integrity Obstacles You Built Through (Git History + Engineering Audit)
1. **Commit-vs-Worktree Drift (Fixed):** Originally the verifier reviewed a Git commit diff while the daemon mounted the live directory—meaning an edit after review could benchmark unreviewed code. Fixed by pinning the verified commit SHA in the ticket and having the host daemon stage that exact commit tree.
2. **Synthetic Data Provenance Leak (Fixed):** Early default daemon runs could run synthetic tensors against real-data thresholds. Fixed by requiring `--data-dir` (real) or `--synthetic` (smoke-only, excluded from research scores/selector) and recording provenance in `telemetry.json`.
3. **Python 3.14 vs 3.12 Syntax Mismatch (Fixed, `a5716b7`):** Host vs container Python version drift broke candidate syntax until aligned.
4. **Prompt Cache & Concurrency Engineering (`3b61c84`, `0b2438c`, `73ff7e4`):** Reordered prompts so shared context comes first, and staggered concurrent slots behind the first model response so parallel agents actually hit the warm prompt prefix cache instead of missing simultaneously.

### Open Limitations to Disclose Candidly (Pre-empts Skeptics)
From `README.md` (`TODO: follow-up fixes`) and `AVGRS-Engineering-Review.md`:
1. **Search-loop overfitting risk:** Tiers currently score on fixed dataset splits during search; top finalists still need untouched held-out multi-seed evaluation to prove generalization.
2. **CPU-only smoke test vs. GPU runtime:** Keeping the agent container CPU-only avoids GPU contention, meaning CUDA device-placement bugs aren't caught by `pytest` and currently rely on static Verifier auditing.
3. **Host RAM & container timeout cleanup:** Docker caps GPU VRAM (`0.25`) but lacks a `--memory` host RAM cap (theoretically allowing CPU RAM caching), and `subprocess.run(..., timeout=...)` on `BENCHMARK_TIMEOUT` can leave an orphaned container unless explicitly killed via deterministic `--name` + `docker rm -f`.
4. **Single-daemon assumption & recovery:** Multiple GPU daemons lack exclusive ticket claims and full crash reconciliation (`FAILED` / `IMPL_FAILED` branches *are* periodically revived via `REVIVE_FAILED`, though `ABORTED` recovery remains limited to narrow OOM/timeout fallback cases).

---

## 8. Existing Visual Assets in `/home/Boon/Projects/AVGRS`

If the user wants to embed media or convert clips into GIFs/screenshots for the blog or Twitter thread, these already exist in `/home/Boon/Projects/AVGRS/visuals/`:
* **Videos:** `avgrs-research-loop.mp4`, `elevator-to-consensus.mp4`, `regret-press.mp4`
* **Interactive HTML Explainers:** `explainer_isolation_architecture.html`, `explainer_research_loop.html`, `animated_avgrs_handoffs.html` (+ `astra_1/2/3` and `scifi` variants)
* **Live Dashboard:** `python3 avgrs_workspace/tools/dashboard.py` (renders live experiment graph + Token Stats tab)

---

## 9. Suggested Blog Post & Twitter Thread Outline

### Blog Post (8 Sections)
1. **The Thesis & Origin Story:** Why monoliths bloat context and cheat, and why I built a persistent, cheap, incremental lab instead (situated cleanly beside `autoresearch`, `Agora`, `AI Scientist-v2`, and `ScientistTwo`).
2. **4-Role Context Handoff Architecture:** What each role sees/doesn't see, and how decoupling ideation from implementation unlocks small worker models + heavy prompt caching.
3. **Two Deterministic Guardrail Layers:** Pre-exit AST/interface/Ruff/CPU smoke gates + host-side `--network=none` hidden benchmark with commit-SHA pinning.
4. **Persistent Lab Memory:** SQLite lineage graph (`EXTENDS` / `PIVOTS_FROM` / `COMBINES`), FTS literature/experiment search, and why dead ends matter.
5. **Findings Across 100+ Runs:** Baseline 53-line MLP → `exp_0066`–`exp_0096` chain reaching Tier 3 Split-CIFAR-100; token & cache efficiency stats; verbatim Synthesizer critique of `exp_0096`.
6. **Failure Modes (With Receipts):** Verifier catches (`exp_0012` silent fallback, `exp_0097` unused diagnostic, `exp_0093` missing sync), early empty diffs, and commit-drift / provenance fixes.
7. **Obstacles & Honest Limitations:** Search-loop split overfitting, CPU-vs-GPU smoke gap, host RAM / container-kill edge cases.
8. **What's Next:** Async `:batch` synthesis (`~50%` cheaper via `synthesis_queue.py`), multi-seed held-out confirmation for finalists, and repo link.

### Twitter/X Thread (6–7 Posts)
1. **Hook + Visual:** Framing (4 isolated roles + 2 deterministic gates + persistent SQLite lab across 100+ runs) + clip from `avgrs-research-loop.mp4`.
2. **Cost & Context Isolation:** Diagram of `Researcher → Worker → Verifier → Synthesizer` + ~61% overall / 84% worker prompt-cache hit rate.
3. **Anti-Gaming Layers:** Worktree byte-lock + AST/smoke gate, plus host-side `--network=none` commit-pinned GPU runner.
4. **Failure Receipts:** Screenshot/quote of real Verifier rejections (`exp_0012` silent `RuntimeError` fallback, `exp_0097` dead diagnostic).
5. **Progression & Honest Self-Critique:** Baseline 53-line SGD MLP → Tier 3 spatial specialists (`exp_0096`), plus Synthesizer catching a subtle control bug in its own top run.
6. **Fair Landscape + Link:** How it complements Karpathy's `autoresearch` / NeurIPS `AutoMLR` / `ScientistTwo` + link to full blog post & GitHub.
