# AVGRS: Autonomous Verifier-Gated Research Swarm

**Version:** 0.4.1 (Benchmark Provenance Amendment)

**Target Builder & Runtime:** Google Antigravity inside Docker Dev Container (`.agents/` Subagents, Workflows, Rules & Lifecycle Hooks) + Air-Gapped Host GPU Benchmark Daemon

**Target Hardware:** Single NVIDIA RTX 3080 (10GB/12GB VRAM)

**Initial Research Domain:** Continual Learning (Expandable to general ML research)

This revision specifies the host benchmark contract shared by the Antigravity and Codex entry points. The [research-loop audit](AVGRS-Research-Loop-Audit.md) describes the current orchestration implementation and its differences from this scaffolding design.

## 1. Executive Summary

AVGRS is an autonomous, closed-loop machine learning research system built **natively inside Google Antigravity**. Given a single high-level research question from the user, an Antigravity **Orchestrator** agent proposes batches of experimental hypotheses, delegates prior-art filtering to a **Researcher** subagent (checking both **internal past experiments** and **external literature**), dispatches **shell-less Worker** subagents jailed to self-contained sibling git worktrees, gates edits automatically via Antigravity's native **`Stop` Hook** (AST/Ruff/CPU Smoke checks) and a **Verifier** subagent, dispatches verified candidates over a file queue to an **air-gapped Host GPU Benchmark Daemon** running on the RTX 3080, and synthesizes results back into a file-backed **Experiment Graph**.

### Core Design Principles

* **ToS-Safe, Antigravity-Native Orchestration:** No external Python script ever invokes `agy`, wraps OAuth credentials, or drives Antigravity from outside. All multi-agent delegation happens natively through `.agents/agents/*.md`, `.agents/workflows/*.md`, `.agents/rules/*.md`, and Antigravity's lifecycle hooks. Local Python scripts in `tools/` are strictly **passive CLI utilities**.
* **Defense-in-Depth Isolation (OS, Docker & Deterministic Hooks — Not Prompts):**
  1. **Outer Perimeter (Dev Container):** Antigravity and all agents execute inside a Docker Dev Container mounting *only* `avgrs_workspace/`. Your host OS, personal files, `/var/run/docker.sock`, and `hidden_benchmark/` **do not exist** inside the container.
  2. **Inner Perimeter (Shell-Less, Jailed Workers):** Worker subagents have **no terminal/shell tool** (`run_command` omitted) and are restricted by a deterministic `PreToolUse` Python path allowlist to read/edit only the files inside their own assigned `worktrees/<exp_id>/` directory.
  3. **Air-Gapped GPU Execution (Host Benchmark Daemon):** `hidden_benchmark/` lives exclusively on the host outside the Dev Container. A lightweight host daemon polls `state/queue/`, runs each verified candidate inside a disposable `--gpus all --network=none` Docker container on the RTX 3080, and writes only `telemetry.json` back into `state/`.
* **Clean Future API Escape Hatch:** Because all state, git worktree management, verification checks, and benchmark queuing live in standalone `tools/` CLIs, you can optionally add a headless, paid-API-key runner (e.g., Gemini API + DeepSeek API) later without modifying the workspace, DB, or benchmark.
* **High-Throughput Exploration:** Within strict per-run RTX 3080 guardrails, the Orchestrator should not be overly conservative; it should test bold, parallel hypotheses.
* **File-Backed Artifacts, Lightweight DB:** All rich outputs (hypotheses, literature reviews, writeups, telemetry JSONs, logs) live as structured folders and `.md`/`.json` files on disk. SQLite stores only 1–2 sentence summaries, numeric scores, graph edges, FTS5 search indexes, and relative file paths.
* **Graceful Branch Failure:** A single Worker failing to compile, pass verification, or fit within RTX 3080 limits never halts the swarm. Failed branches are pruned, logged, and fed back as negative knowledge.

## 2. System Control Loop & Security Boundary

```
==================== DEV CONTAINER (avgrs_workspace/ ONLY) ====================
  [No Host OS Access | No docker.sock | No hidden_benchmark/ | CPU-Only]

       User triggers native workflow in Antigravity:  /run-research-batch
                                   |
                                   v
                   +-------------------------------+
                   |  Experiment & Literature DB   | <--- On-Demand Workflow/CLI
                   |  (SQLite + FTS5 + File Links) | ---> tools/report.py
                   +---------------+---------------+      (Generates HTML Report)
                                   ^
                                   | (via tools/db_cli.py)
                                   v
                       +-----------------------+
                       | 1. Orchestrator Agent | <--- User Research Topic
                       | (.agents/agents/      |
                       |   orchestrator.md)    |
                       +-----------+-----------+
                                   | Delegates N hypotheses
                                   v
                       +-----------------------+
                       | 2. Researcher Subagent| <--> tools/db_cli.py search-fts
                       | (.agents/agents/      |      (cached lit + past failures)
                       |   researcher.md)      | <--> Native Web/arXiv Search
                       +-----------+-----------+
                                   | Novelty verdict + cached/new lit paths
                                   v
                       +-----------------------+
                       |   Orchestrator Gate   | (Drop duplicates / adopt baselines)
                       +-----------+-----------+
                                   | tools/worktree_cli.py create (sibling folder
                                   | + copies HYPOTHESIS.md into worktree)
               +-------------------+-------------------+
               | (Sibling Worktrees: worktrees/exp_*)  |
               v                                       v
     +-------------------+                   +-------------------+
     | 3. Worker Subagent|                   | 3. Worker Subagent|
     | (NO SHELL TOOL;   |                   | (NO SHELL TOOL;   |
     |  PreToolUse jail) |                   |  PreToolUse jail) |
     +---------+---------+                   +---------+---------+
               | (Automatic on agent Stop)             |
               v                                       v
     +-------------------+                   +-------------------+
     | 4. Native Stop    | --[Fail & <5]---->| (Inject stderr &  |
     |    Hook (AST/Ruff |                   |  retry in loop)   |
     |    /CPU Smoke)    | --[Attempts==5]-->| Mark IMPL_FAILED  |
     +---------+---------+                   +-------------------+
               | [Pass]
               v
     +-------------------+
     | 5. Verifier       | --[Fail & <3]----> (Retry w/ semantic critique)
     |    Subagent       | --[Attempts==3]--> Mark VERIFIER_REJECTED
     +---------+---------+
               | [Pass] -> tools/submit_benchmark.py writes ticket to state/queue/
===============|===============================================================
               |  (Shared Mount: state/queue/ & state/artifacts/ ONLY)
===============v===============================================================
==================== HOST MACHINE (AIR-GAPPED BENCHMARK) ======================
     +-----------------------------------------------------------+
     | 6. Host GPU Benchmark Daemon (RTX 3080, Sequential)       |
     |    Spins up disposable: docker run --gpus all             |
     |                         --network=none --read-only        |
     |    VRAM Cap (80%) | Step Watchdog | Hard Tier Timeout     |
     |    Tier 1 (Easy) --[> Threshold]--> Tier 2 --> Tier 3     |
     +-----------------------------+-----------------------------+
               | Writes ONLY telemetry.json to state/artifacts/experiments/<id>/
===============|===============================================================
               v (Back inside Dev Container)
                       +-----------------------+
                       | 7. Synthesizer        |
                       |    Subagent           | (Writes writeup.md + updates DB)
                       +-----------+-----------+
                                   |
                                   +---> Loops back to Step 1 (up to K rounds)
```

### Component Access Matrix (Enforced by Docker / OS / Python Hooks)

| Component | Host PC & Docker Socket | `hidden_benchmark/` | `state.db` & `tools/` | `worktrees/<exp_id>/` | Internet |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Orchestrator / Researcher** | None (Containerized) | **Invisible** (Not mounted) | Read / CLI | Create / Cleanup | Yes (Bridge) |
| **Verifier / Synthesizer** | None (Containerized) | **Invisible** (Not mounted) | Read / Write artifacts | Read diff only | No |
| **Worker (`avgrs-worker`)** | None (Containerized) | **Invisible** (Not mounted) | **Blocked** (`PreToolUse`) | **Scoped to own `exp_id` only** | **No (No shell tool)** |
| **Host Benchmark Daemon** | Host (Launcher only) | Mounted `:ro` in GPU container | `state/queue/` + `telemetry.json` | `candidate.py` mounted `:ro` | **No (`--network=none`)** |

## 3. Directory & Isolation Layout

The project is split at the host level into two sibling roots: `avgrs_workspace/` (the *only* folder mounted into the Antigravity Dev Container) and `hidden_benchmark/` (kept strictly on the host, invisible to all agents). Inside `avgrs_workspace/`, `worktrees/` sits **alongside** `workspace/`—never nested inside it—to prevent `ruff`, `pytest`, AST walkers, and git indexers from bleeding across parallel experiments.

```
avgrs_host_root/
│
├── avgrs_workspace/                  # <--- ONLY THIS FOLDER IS MOUNTED IN DEV CONTAINER
│   ├── .devcontainer/
│   │   ├── devcontainer.json         # Mounts avgrs_workspace/ only; NO docker.sock, NO GPU
│   │   └── Dockerfile                # Python 3.11, CPU PyTorch, ruff, pytest, git
│   │
│   ├── .agents/                      # Native Antigravity customizations (ToS-safe)
│   │   ├── agents/                   # Subagent definitions (YAML frontmatter + prompt)
│   │   │   ├── orchestrator.md       # Frontier model: reads graph, proposes batches
│   │   │   ├── researcher.md         # Prior Art Gate: FTS5 DB + web/arXiv search
│   │   │   ├── worker.md             # Fast/cheap model: NO shell tool; edits candidate.py
│   │   │   ├── verifier.md           # Semantic auditor: checks diff vs hypothesis
│   │   │   └── synthesizer.md        # Writes writeup.md & updates DB summaries
│   │   ├── workflows/                # User-invoked slash workflows
│   │   │   ├── run-research-batch.md # /run-research-batch — executes 1..K loop rounds
│   │   │   └── status-report.md      # /status-report — runs tools/report.py
│   │   ├── rules/                    # Belt-and-suspenders guardrails (always_on)
│   │   │   └── interface-lock.md     # Reinforces read-only interface.py & smoke_test.py
│   │   ├── skills/                   # On-demand procedural knowledge (SKILL.md)
│   │   │   ├── avgrs-db/SKILL.md     # How agents query/update tools/db_cli.py
│   │   │   └── avgrs-worktree/SKILL.md # How agents create/verify/clean sibling worktrees
│   │   └── hooks.json                # Native PreToolUse (Worker jail) & Stop (AST/smoke)
│   │
│   ├── workspace/                    # Base Git repo (main branch stays clean)
│   │   ├── src/
│   │   │   ├── interface.py          # READ-ONLY: Fixed BaseLearner ABC & TaskSpec
│   │   │   └── candidate.py          # MUTABLE in worktrees: baseline SGD MLP on main
│   │   ├── tests/
│   │   │   └── smoke_test.py         # READ-ONLY: CPU synthetic tensor shape & step checks
│   │   └── .git/
│   │
│   ├── worktrees/                    # SIBLING git worktrees (isolated from workspace/)
│   │   └── exp_0042/                 # Created via: git -C workspace worktree add ../worktrees/exp_0042
│   │       ├── HYPOTHESIS.md         # Copied by worktree_cli.py so Worker needs no state/ read
│   │       ├── src/interface.py      # Read-only via PreToolUse hook
│   │       ├── src/candidate.py      # ONLY file Worker is allowed to modify
│   │       └── tests/smoke_test.py   # Read-only via PreToolUse hook
│   │
│   ├── tools/                        # PASSIVE Python CLI utilities (NEVER calls agy)
│   │   ├── db_cli.py                 # SQLite Graph + FTS5 CRUD & 2-hop CTE queries
│   │   ├── worktree_cli.py           # Sibling worktree create (+HYPOTHESIS copy), diff, cleanup
│   │   ├── pre_tool_guard.py         # PreToolUse hook: realpath Worker jail & session binding
│   │   ├── stop_hook.py              # Stop hook: role check, loop breaker, AST + ruff + CPU smoke
│   │   ├── submit_benchmark.py       # Drops ticket in state/queue/ and waits for telemetry.json
│   │   ├── report.py                 # ON-DEMAND CLI: renders state to self-contained HTML
│   │   └── config.yaml               # Budgets, RTX 3080 caps, thresholds
│   │
│   └── state/
│       ├── state.db                  # SQLite metadata, summaries, scores, edges, FTS5
│       ├── queue/                    # File-based IPC channel to Host Benchmark Daemon
│       │   ├── pending/              # submit_benchmark.py writes exp_0042.json here
│       │   └── done/                 # Host Daemon moves completed tickets here
│       ├── artifacts/
│       │   ├── experiments/
│       │   │   └── exp_0042/
│       │   │       ├── hypothesis.md # Full Orchestrator spec & rationale
│       │   │       ├── candidate.diff# Git diff of verified implementation
│       │   │       ├── telemetry.json# Raw benchmark metrics written by Host Daemon
│       │   │       ├── writeup.md    # Synthesizer post-mortem analysis
│       │   │       └── error.log     # Traceback / verifier critique (if failed)
│       │   └── literature/
│       │       └── lit_0015.md       # Reusable literature review & citations
│       └── reports/
│           └── avgrs_report_<ts>.html# On-demand generated HTML status reports
│
└── hidden_benchmark/                 # <--- STRICTLY HOST-ONLY (NEVER MOUNTED IN DEV CONTAINER)
    ├── Dockerfile.gpu                # CUDA PyTorch image for disposable benchmark runs
    ├── daemon.py                     # Host watcher: polls state/queue/pending/, launches GPU container
    ├── runner.py                     # Runs inside disposable --gpus all --network=none container
    ├── guardrails.py                 # VRAM cap (80%), step-rate watchdog, hard tier timeouts
    ├── tiers/
    │   ├── tier1_split_mnist.py
    │   ├── tier2_split_cifar10.py
    │   └── tier3_hard_cl.py
    └── metrics.py                    # Loss, accuracy, forgetting, BWT, plasticity
```

## 4. Core Contracts & Interfaces

### 4.1 Native Agent Frontmatter Convention (`.agents/agents/worker.md`)

Notice that `avgrs-worker` has **no `run_command` tool**. Validation happens automatically when the Worker attempts to finish its turn via the native `Stop` hook, and every file access is checked against an allowlist by `PreToolUse`.

```markdown
---
name: avgrs-worker
description: Implements a single continual learning hypothesis inside an isolated sibling git worktree against BaseLearner.
model: flash
tools: [read_file, edit_file]
---
You are an AVGRS Worker assigned strictly to `worktrees/<exp_id>/`.
1. Read `worktrees/<exp_id>/HYPOTHESIS.md`, `worktrees/<exp_id>/src/interface.py`, and `worktrees/<exp_id>/tests/smoke_test.py`.
2. Implement the requested mechanism in `worktrees/<exp_id>/src/candidate.py` subclassing `BaseLearner`.
3. Do NOT attempt to read or edit files outside `worktrees/<exp_id>/` or modify `interface.py` / `smoke_test.py`.
4. When your implementation is ready, finish your response. The automated verification hook will run AST checks, `ruff`, and `smoke_test.py` and return any errors for you to fix (up to 5 attempts).
```

*(Model tiers map to Antigravity's native frontmatter tiers—e.g., `pro` for Orchestrator/Verifier and `flash` for Workers/Synthesizer.)*

### 4.2 The Fixed `Learner` Interface (`workspace/src/interface.py`)

Continual learning algorithms often modify the training loop (replay buffers, EWC regularization, gradient projection, synaptic consolidation), not just the forward pass. Workers must subclass `BaseLearner`.

```python
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Tuple
import torch

@dataclass(frozen=True)
class TaskSpec:
    input_shape: Tuple[int, ...]   # e.g., (1, 28, 28) or (3, 32, 32)
    num_classes: int               # Total classes across all tasks
    num_tasks: int                 # Number of sequential tasks
    device: str                    # "cuda" or "cpu"

class BaseLearner(ABC):
    """Fixed contract every Worker implementation must satisfy."""

    def __init__(self, spec: TaskSpec, hparams: Dict[str, Any]):
        self.spec = spec
        self.hparams = hparams

    @abstractmethod
    def on_task_start(self, task_id: int) -> None:
        """Called once before training begins on a new task."""
        pass

    @abstractmethod
    def train_step(
        self, x: torch.Tensor, y: torch.Tensor, task_id: int
    ) -> float:
        """
        Executes a single optimization step on a mini-batch.
        x: Tensor of shape (B, *spec.input_shape)
        y: LongTensor of shape (B,)
        Returns: scalar float training loss for telemetry logging.
        """
        pass

    @abstractmethod
    @torch.no_grad()
    def predict(self, x: torch.Tensor, task_id: int | None = None) -> torch.Tensor:
        """
        Returns raw logits of shape (B, spec.num_classes).
        Note: task_id may be None in class-incremental (task-agnostic) tiers.
        """
        pass

    @abstractmethod
    def on_task_end(self, task_id: int) -> None:
        """Called once after finishing a task (e.g., update Fisher matrix / replay)."""
        pass
```

### 4.3 SQLite Schema: Graph, Literature Cache & FTS5 (`state/state.db`)

SQLite holds concise metadata, 1–2 sentence summaries, numeric scores, worker attempt counters, and relative paths to the full Markdown/JSON artifacts on disk. FTS5 virtual tables enable fast keyword search over both past experiments and cached literature reviews without a separate vector database.

```sql
CREATE TABLE experiments (
    id TEXT PRIMARY KEY,              -- e.g., exp_0042
    parent_id TEXT,                   -- Primary lineage parent (nullable for roots)
    commit_hash TEXT,                 -- Git commit hash of verified candidate.py
    title TEXT NOT NULL,              -- Short descriptive name
    tags TEXT,                        -- Comma-separated keywords (e.g., "ewc,replay,lora")
    hypothesis_summary TEXT NOT NULL, -- 1-2 sentence summary for fast SQL scanning
    writeup_summary TEXT,             -- 1-2 sentence Synthesizer takeaway
    status TEXT NOT NULL,             -- PROPOSED | IN_PROGRESS | IMPL_READY | IMPL_FAILED |
                                      -- QUEUED | RUNNING | COMPLETED | SYNTHETIC | ABORTED | FAILED
    worker_attempts INTEGER DEFAULT 0,-- Tracked by Stop hook to break infinite loops
    worker_session_id TEXT,           -- Binds a parallel Worker session to this exp_id
    tier_reached INTEGER DEFAULT 0,   -- Highest real tier evaluated (0, 1, 2, 3)
    primary_score REAL,               -- Composite ranking metric, NULL for synthetic runs
    wall_clock_sec REAL,              -- Total benchmark runtime
    peak_vram_mb REAL,                -- Peak GPU memory observed
    hypothesis_path TEXT NOT NULL,    -- e.g., state/artifacts/experiments/exp_0042/hypothesis.md
    telemetry_path TEXT,              -- e.g., state/artifacts/experiments/exp_0042/telemetry.json
    writeup_path TEXT,                -- e.g., state/artifacts/experiments/exp_0042/writeup.md
    error_log_path TEXT,              -- e.g., state/artifacts/experiments/exp_0042/error.log
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE edges (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relation TEXT NOT NULL,           -- EXTENDS | PIVOTS_FROM | CONTRADICTS | COMBINES
    rationale TEXT,
    PRIMARY KEY (source_id, target_id, relation),
    FOREIGN KEY (source_id) REFERENCES experiments(id),
    FOREIGN KEY (target_id) REFERENCES experiments(id)
);

CREATE TABLE literature (
    id TEXT PRIMARY KEY,              -- e.g., lit_0015
    title TEXT NOT NULL,              -- Paper/topic title
    tags TEXT,                        -- Comma-separated method keywords
    novelty_verdict TEXT NOT NULL,    -- KNOWN_BASELINE | KNOWN_DEAD_END | RELATED_PRIOR_ART
    summary TEXT NOT NULL,            -- 2-3 sentence reusable takeaway
    file_path TEXT NOT NULL,          -- e.g., state/artifacts/literature/lit_0015.md
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE experiment_literature (
    experiment_id TEXT NOT NULL,
    literature_id TEXT NOT NULL,
    PRIMARY KEY (experiment_id, literature_id),
    FOREIGN KEY (experiment_id) REFERENCES experiments(id),
    FOREIGN KEY (literature_id) REFERENCES literature(id)
);

-- Full-Text Search (FTS5) indexes for instant Prior Art & Dead-End lookup
CREATE VIRTUAL TABLE experiments_fts USING fts5(
    id UNINDEXED, title, tags, hypothesis_summary, writeup_summary
);

CREATE VIRTUAL TABLE literature_fts USING fts5(
    id UNINDEXED, title, tags, summary
);
```

### 4.4 Telemetry JSON Schema (`telemetry.json`)

Written by the benchmark runner, or by the host daemon when the runner cannot produce valid telemetry, to `state/artifacts/experiments/<exp_id>/telemetry.json`. `benchmark_mode` is `real` or `synthetic`. Each evaluated tier records the loaded `data_source`, numeric `pass_threshold`, and `epochs_per_task`. A tier that fails to load produces a failure reason without metrics for that tier. Historical artifacts without `benchmark_mode` have unknown provenance.

```json
{
  "experiment_id": "exp_0042",
  "commit_hash": "a1b2c3d",
  "status": "COMPLETED",
  "benchmark_mode": "real",
  "abort_reason": null,
  "tier_reached": 2,
  "primary_score": 0.34814,
  "wall_clock_sec": 48.2,
  "peak_vram_mb": 1420.5,
  "tiers": {
    "tier1": {
      "name": "tier_1_split_mnist",
      "data_source": "mnist",
      "pass_threshold": 0.55,
      "epochs_per_task": 2,
      "passed_threshold": true,
      "avg_accuracy": 0.914,
      "forgetting_rate": 0.042,
      "primary_score": 0.894806,
      "backward_transfer": -0.031,
      "plasticity_drop_task": null,
      "avg_step_ms": 4.2,
      "train_loss_curve": [1.82, 0.45, 0.19, 0.11],
      "eval_loss_curve": [0.51, 0.28, 0.24, 0.22],
      "task_accuracy_matrix": [
        [0.98, 0.00, 0.00],
        [0.95, 0.97, 0.00],
        [0.92, 0.94, 0.96]
      ]
    },
    "tier2": {
      "name": "tier_2_split_cifar10",
      "data_source": "cifar10",
      "pass_threshold": 0.45,
      "epochs_per_task": 3,
      "passed_threshold": false,
      "avg_accuracy": 0.412,
      "forgetting_rate": 0.310,
      "primary_score": 0.34814,
      "backward_transfer": -0.285,
      "plasticity_drop_task": 4,
      "avg_step_ms": 18.7,
      "train_loss_curve": [2.10, 1.40, 1.35, 1.98],
      "eval_loss_curve": [1.85, 1.72, 1.90, 2.31]
    }
  }
}
```

## 5. Component Specifications

### 5.1 Orchestrator (`.agents/agents/orchestrator.md`)

* **Inputs.** The workflow passes the research goal and seed assignments to researchers. The selector uses completed experiments with verified real-data scores for scored parent selection. Its exploitation slot favors the highest eligible tier and score. Researchers receive two-hop lineage context for their assigned seeds and relevant cached literature.
  * *Selective Deep Read:* May open specific `writeup.md` or `lit_<id>.md` files when it needs deeper mathematical detail before designing the next batch.
* **Outputs:** Persists $N$ proposed hypotheses via `tools/db_cli.py propose` (creating `state/artifacts/experiments/<id>/hypothesis.md` and storing the 1–2 sentence `hypothesis_summary` in SQLite).
* **Behavior:** Biased toward exploration. Proposes incremental refinements (`EXTENDS`), hybrids (`COMBINES`), or high-variance departures (`PIVOTS_FROM`).

### 5.2 Researcher Subagent (`.agents/agents/researcher.md` — Unified Prior Art Gate)

Acts as a pre-worker filter combining **internal memory** and **external literature**:

1. **Internal DB Lookup First:**
   * Runs `python tools/db_cli.py search-fts --query "<keywords>"` against `literature_fts` (reusing cached `lit_<id>.md` without redundant web searches) and `experiments_fts` (catching similar past failed/dead-end experiments even $>2$ hops away).
2. **External Web/arXiv Search (Only for Uncovered Angles):**
   * Uses Antigravity's native web search (outbound internet works normally through Docker's bridge network) for genuinely new or unindexed ideas.
   * Saves new findings to `state/artifacts/literature/lit_<id>.md` and registers them via `tools/db_cli.py add-lit`.
3. **Verdict Returned to Orchestrator:**
   * `NOVEL` | `KNOWN_BASELINE` | `KNOWN_DEAD_END` | `PREVIOUSLY_FAILED_INTERNALLY` plus linked `literature_id`s and internal `experiment_id`s.

### 5.3 Shell-Less Worker Subagent & `PreToolUse` Jail (`worker.md` + `tools/pre_tool_guard.py`)

* **Self-Contained Sibling Worktree:** Before dispatching a Worker, the Orchestrator runs `python tools/worktree_cli.py create --exp-id <id>`, which executes `git -C workspace worktree add ../worktrees/<id>` and copies `state/artifacts/experiments/<id>/hypothesis.md` into `worktrees/<id>/HYPOTHESIS.md`.
* **No Shell Tool:** `worker.md` strictly declares `tools: [read_file, edit_file]`. Workers cannot execute bash commands, Python one-liners, or network calls.
* **Deterministic `PreToolUse` Path Allowlist (`tools/pre_tool_guard.py`):**
  * Intercepts every tool call made by `avgrs-worker` before execution and resolves `os.path.realpath()` (defeating `../` traversal and symlinks).
  * Pins each Worker's `session_id` to its assigned `exp_id` in `state.db` so parallel Workers cannot read or write each other's worktrees.
  * **Read allowlist:** Strictly `worktrees/<exp_id>/HYPOTHESIS.md`, `worktrees/<exp_id>/src/interface.py`, `worktrees/<exp_id>/src/candidate.py`, `worktrees/<exp_id>/tests/smoke_test.py`, and helper files in `worktrees/<exp_id>/src/`.
  * **Write allowlist:** Strictly `worktrees/<exp_id>/src/candidate.py` (and helper modules in `worktrees/<exp_id>/src/`).
  * **Everything else** (`state/`, `tools/`, `.agents/`, `workspace/`, other worktrees): Hard `deny`.

### 5.4 Automatic Native `Stop` Hook (`tools/stop_hook.py` + `.agents/hooks.json`)

Triggered automatically whenever an agent attempts to end its turn—Workers never need to remember to run tests:

1. **Role Check:** Inspects the hook payload (`agent_name` / `session_id`). Immediately returns `{ "decision": "allow" }` for non-Worker roles (`orchestrator`, `researcher`, `verifier`, `synthesizer`).
2. **AST Safety & Contract Check (Runs *Before* Any Code Import):**
   * Parses `worktrees/<exp_id>/src/candidate.py` via Python `ast`.
   * Verifies `BaseLearner` is subclassed and all abstract methods exist.
   * Blocks forbidden imports and calls (`os`, `sys`, `subprocess`, `socket`, `shutil`, `pathlib`, `importlib`, `open`, `eval`, `exec`, `__import__`, monkey-patching `torch` globals).
3. **Static Analysis:** Runs `ruff check` scoped strictly to `worktrees/<exp_id>/src/`.
4. **CPU Smoke Run (`pytest worktrees/<exp_id>/tests/smoke_test.py`):**
   * Runs inside a stripped CPU subprocess inside the Dev Container (zero GPU contention with the RTX 3080 benchmark daemon).
   * Instantiates `CandidateLearner` with synthetic random tensors, runs 2 synthetic tasks $\times$ 3 `train_step` calls + `on_task_end` + `predict` (with both `task_id=0` and `task_id=None`), and asserts exact logit shape `(B, num_classes)`, finite loss (no `NaN`/`Inf`), and non-zero parameter updates.
5. **Loop Breaker:**
   * If any check fails and `worker_attempts < 5`: increments `worker_attempts` in `state.db` and returns `{ "decision": "block", "reason": "<exact AST/ruff/pytest stderr>" }`, forcing the Worker to fix the issue.
   * If `worker_attempts >= 5`: writes the final traceback to `state/artifacts/experiments/<exp_id>/error.log`, marks `IMPL_FAILED` in `state.db`, and returns `{ "decision": "allow" }` so the Worker exits cleanly without hanging the batch.

### 5.5 Verifier Subagent (`.agents/agents/verifier.md`)

* **Inputs:** The experiment hypothesis and a diff generated against the candidate's committed revision. The workflow records the verifier's decision and the reviewed commit in `verification.json`.
* **Checklist:**
  1. Does the code faithfully implement the requested mathematical/algorithmic mechanism?
  2. Are there shortcuts, hardcoded dummy outputs, silent no-ops, or reward-hacking attempts?
  3. Are memory footprints reasonable for a single RTX 3080 (e.g., not retaining computation graphs in a replay buffer or caching the entire dataset in VRAM)?
* **Failure Handling:** Returns structured critique to the Worker (up to `max_verifier_rounds = 3`). If exhausted, marks `VERIFIER_REJECTED` and saves critique to `error.log`.

### 5.6 Air-Gapped Host GPU Benchmark Daemon (`hidden_benchmark/`)

Runs on the **host machine** outside the Dev Container and launches disposable GPU benchmark containers. Build the GPU image before the run. The runtime image installs torchvision 0.19.0 for its PyTorch 2.4.0 and CUDA 12.1 base. [PyTorch release matrix](https://pytorch.org/get-started/previous-versions/#v240)

* **Dataset provisioning.** Stage local torchvision data outside `avgrs_workspace/`. Use a common dataset root with `MNIST/raw/`, `cifar-10-batches-py/`, and `cifar-100-python/` for all three tiers. Start the host daemon with `python3 -m hidden_benchmark.daemon --workspace avgrs_workspace --data-dir /path/to/datasets`. The daemon checks the path before publishing a heartbeat. It mounts the root read-only at `/data` and passes `--data-dir /data` to the runner. Each reached tier requires its own dataset and loads it with `download=False`.
* **Infrastructure smoke mode.** Use `--synthetic` in place of `--data-dir`. The daemon launches without a dataset mount, and the runner emits per-tier diagnostics with a null top-level `primary_score`. Successful and guardrail-aborted smoke runs get the terminal SQLite status `SYNTHETIC`, zero research tiers, and a null research score. Smoke errors get `FAILED`. Both workflows finish polling and clean up these worktrees without research synthesis. The selector excludes smoke runs from benchmark-based lineage.
* **Data visibility.** The staged dataset stays outside the agent workspace. Inside the GPU container, the runner and candidate share the same process and mount view. The mount provides write protection.

* **IPC Queue (`tools/submit_benchmark.py` $\leftrightarrow$ `hidden_benchmark/daemon.py`):**
  * The workflow commits the candidate before review. After approval, `submit_benchmark.py` pins the reviewed Git revision and queues a version 2 ticket with its commit hash, entry point, and approval mode. The daemon stages the committed source tree in a temporary directory on the host and checks the identity in the returned telemetry. The workflow polls SQLite for terminal status.
  * `hidden_benchmark/daemon.py` processes tickets **sequentially** (one GPU run at a time) by launching a fresh, disposable container:
    ```bash
    docker run --rm --gpus all --network=none --read-only \
      --tmpfs /tmp:size=2g \
      -v /host/hidden_benchmark:/bench:ro \
      -v /host/staged-source/exp_0042/src:/candidate:ro \
      -v /host/avgrs_workspace/state/artifacts/experiments/exp_0042:/out:rw \
      --mount type=bind,source=/path/to/datasets,target=/data,readonly \
      avgrs-gpu-bench:latest --exp-id exp_0042 --commit a1b2c3d --data-dir /data
    ```
* **Strict RTX 3080 Resource Guardrails (`hidden_benchmark/guardrails.py`):**
  1. **Hard VRAM Cap:** Calls `torch.cuda.set_per_process_memory_fraction(0.80)` at startup ($\approx 8\text{ GB}$ usable on a 10GB RTX 3080, leaving headroom for OS/display). Catches `torch.cuda.OutOfMemoryError` cleanly $\rightarrow$ logs `BENCHMARK_OOM`.
  2. **Step-Rate Watchdog:** Monitors wall-clock latency across the first 50 `train_step` calls of each tier. If average step latency exceeds the tier's throughput ceiling (e.g., $>100\text{ ms/step}$ on Tier 1), aborts immediately as `BENCHMARK_TOO_SLOW`.
  3. **Hard Wall-Clock Timeout:** Enforces per-tier timeouts in `daemon.py` (killing the Docker container if exceeded) $\rightarrow$ logs `BENCHMARK_TIMEOUT`.
* **Tiered Progression:**
  * Runs advance when the preceding tier's `avg_accuracy` meets its `pass_threshold`, up to the ticket's tier cap.

  | Tier | Real data source | Real threshold | Real epochs per task | Synthetic threshold | Synthetic epochs per task |
  | :-- | :-- | --: | --: | --: | --: |
  | 1 | `mnist` | 0.55 | 2 | 0.20 | 1 |
  | 2 | `cifar10` | 0.45 | 3 | 0.15 | 1 |
  | 3 | `cifar100` with `task_id=None` at inference | 0.35 | 4 | 0.10 | 1 |

* **Metrics Logged:** Average accuracy, forgetting rate, backward transfer ($\text{BWT}$), plasticity drop detection, average step latency, wall-clock time, and peak VRAM.

### 5.7 Synthesizer Subagent (`.agents/agents/synthesizer.md`)

* **Inputs:** `hypothesis.md`, Verifier notes, `telemetry.json`, and `candidate.diff`.
* **Outputs:**
  1. Full Markdown analysis saved to `state/artifacts/experiments/<exp_id>/writeup.md` (what happened vs. hypothesized, failure mode diagnosis, next lead).
  2. A crisp 1–2 sentence `writeup_summary` stored in SQLite via `tools/db_cli.py finalize`.
* **Action:** Records verified commit hash and artifact paths in `state.db`, then calls `tools/worktree_cli.py cleanup` to remove the sibling worktree.

### 5.8 On-Demand HTML Status Reporter (`tools/report.py` / `/status-report`)

A deterministic, zero-token CLI utility run **only when the user asks for a progress snapshot** (either via `/status-report` in Antigravity or directly via `python tools/report.py`). Renders a self-contained HTML report to `state/reports/avgrs_report_<timestamp>.html`.

**Report Sections:**

* **Executive Snapshot:** Total experiments run, status breakdown (including `SYNTHETIC` smoke runs), current best score, and highest tier reached.
* **Currently Active:** Snapshot of any in-flight experiments (`CODING`, `VERIFYING`, `BENCHMARKING`) and their active hypothesis summaries.
* **Leaderboard and progress over time.** Each tier has its own ranking of completed real-data runs with matching telemetry, using scores from that tier. The report retains unverified runs as unranked history. Research seed selection uses the same eligibility rule and retains its tier-aware strategy.
* **Hypothesis Lineage Graph:** Interactive Mermaid.js DAG rendered in HTML showing how top contenders evolved (`EXTENDS`, `PIVOTS_FROM`, `COMBINES`) and where dead-end branches were pruned.
* **Literature Cache & Recent Dead Ends:** Summary of cached prior-art findings (`literature` table) and recent failures with root causes.

## 6. Failure Modes & Safeguards

| Failure Scenario | System Response |
| :--- | :--- |
| Single Worker hits `max_worker_iterations` (`5`) | `stop_hook.py` loop breaker logs `error.log`, marks `IMPL_FAILED` in `state.db`, and returns `allow` so the Worker exits cleanly. Other workers continue unaffected. |
| **Entire batch** fails Stop Hook consecutively | **Circuit Breaker:** Workflow pauses and alerts user (indicates broken harness, environment, or container issue). |
| Worker attempts to read `state.db`, another worktree, or run bash | Worker has no `run_command` tool; `pre_tool_guard.py` (`PreToolUse`) resolves `realpath()` and hard-denies any path outside the Worker's assigned `worktrees/<exp_id>/` allowlist. |
| Any agent attempts to read `hidden_benchmark/` or escape to host OS | Physically impossible: neither host OS paths, `/var/run/docker.sock`, nor `hidden_benchmark/` are mounted inside the Dev Container. |
| Malicious/buggy `candidate.py` tries network/FS access during benchmark | Blocked statically by AST hook *before* smoke run, and blocked dynamically at runtime by `--network=none --read-only` on the disposable GPU container. |
| Candidate exceeds RTX 3080 VRAM (80% cap) | Catch `OutOfMemoryError`, clear CUDA cache, mark `BENCHMARK_OOM`, log peak memory & traceback. |
| Candidate crawls or hangs in Benchmark | Step-rate watchdog triggers `BENCHMARK_TOO_SLOW`; `daemon.py` kills container on timeout and logs `BENCHMARK_TIMEOUT`. |
| Required benchmark dataset is unavailable | Real mode rejects a missing root at launch. A missing or unreadable dataset at a reached tier fails that run with an explicit cause. |
| Host Benchmark Daemon is not running when batch starts | `submit_benchmark.py` checks a daemon heartbeat file in `state/queue/.daemon_heartbeat` before queuing and warns the user immediately instead of hanging. |
| Orchestrator repeats an old dead end | Researcher's FTS5 check over `experiments` catches similar past failures beyond the 2-hop window before Workers spawn. |
| Orchestrator gets stuck in local optimum | Enforce an exploration quota (at least 1 of every $N$ hypotheses must be a `PIVOTS_FROM` high-variance bet). |

## 7. Phased Scaffolding Plan for Antigravity

Hand this plan to Antigravity to build and verify incrementally:

* **Phase 1: Containerization, Contracts & Passive DB CLI**
  * Create the two-root layout (`avgrs_workspace/` and `hidden_benchmark/`) plus `.devcontainer/devcontainer.json` and `Dockerfile` (CPU PyTorch, `ruff`, `pytest`, git; verify no `docker.sock` or `hidden_benchmark/` mount).
  * Initialize `avgrs_workspace/workspace/` git repo, `worktrees/`, `tools/`, `state/queue/{pending,done}/`, `state/artifacts/{experiments,literature}/`, and `state/reports/`.
  * Implement `workspace/src/interface.py`, a dummy baseline `src/candidate.py` (standard SGD MLP), and CPU `tests/smoke_test.py`.
  * Implement `tools/db_cli.py` (SQLite schema including `worker_attempts`, `worker_session_id`, `literature`, `experiment_literature`, FTS5 virtual tables, and 2-hop recursive CTE helper) + unit tests.
* **Phase 2: Sibling Worktrees, `PreToolUse` Worker Jail & Automatic `Stop` Hook**
  * Build `tools/worktree_cli.py` (creates sibling `worktrees/<exp_id>/`, copies `HYPOTHESIS.md`, exports diffs, cleans up cleanly).
  * Build `tools/pre_tool_guard.py` (`realpath()` allowlist + session-to-`exp_id` binding) and `tools/stop_hook.py` (role check, 5-attempt loop breaker, AST import/call blocker, `ruff`, and CPU `pytest smoke_test.py`).
  * Wire `.agents/hooks.json` (`PreToolUse` + `Stop`) and `.agents/rules/interface-lock.md`.
  * Write unit tests proving the hooks block path traversal (`../`), cross-worktree reads, forbidden AST imports, broken shapes, and `NaN` losses, and exit cleanly at attempt 5.
* **Phase 3: Air-Gapped Host GPU Benchmark Daemon (RTX 3080)**
  * Build `hidden_benchmark/Dockerfile.gpu`, `guardrails.py` (80% VRAM cap, step-rate watchdog, hard tier timeouts), `runner.py` (Tier 1 Split-MNIST + Tier 2 Split-CIFAR-10), and `daemon.py` (polls `state/queue/pending/`, writes `.daemon_heartbeat`, launches disposable `--gpus all --network=none --read-only` containers).
  * Build `tools/submit_benchmark.py` inside `avgrs_workspace/tools/`.
  * Start the daemon with `--synthetic` for a queue round-trip and verify the smoke run contributes no research score. Repeat with `--data-dir` and the dummy SGD baseline, then verify dataset provenance, thresholds, VRAM, and latency on the RTX 3080.
* **Phase 4: Native `.agents/` Subagents, Workflows & On-Demand HTML Reporter**
  * Author `.agents/agents/{orchestrator,researcher,worker,verifier,synthesizer}.md` (confirming `worker.md` has `tools: [read_file, edit_file]` only) and `.agents/skills/` for `db_cli.py` and `worktree_cli.py`.
  * Author `.agents/workflows/run-research-batch.md` and `.agents/workflows/status-report.md`.
  * Implement `tools/report.py` to generate the self-contained HTML status dashboard on demand.
  * Run a 2-generation dry run via `/run-research-batch` with $N=2$ workers.

## 8. Locked Decisions & Remaining TBDs

### Locked In

* [x] **Runtime & ToS Compliance:** 100% Antigravity-native via `.agents/` subagents, workflows, rules, and lifecycle hooks; passive `tools/` CLIs never invoke `agy`.
* [x] **Three-Layer Isolation:** Dev Container for Antigravity (`avgrs_workspace/` only, no `docker.sock`) + shell-less `PreToolUse`-jailed Workers in sibling `worktrees/` + air-gapped Host GPU Benchmark Daemon (`--gpus all --network=none --read-only`).
* [x] **Automated Worker Gate:** `tools/stop_hook.py` bound directly to the native `Stop` event with role check and 5-attempt loop breaker.
* [x] **Benchmark Provenance:** Explicit selection of staged real data or synthetic smoke mode, read-only dataset mount for real runs, provenance in telemetry, and no research score or synthesis for smoke runs.
* [x] **Hardware Target:** Single NVIDIA RTX 3080 (10GB/12GB VRAM) with 80% VRAM cap, step-rate watchdog, and hard per-tier timeouts.
* [x] **Batch Size & Budgets:** $N=4$ parallel workers per round, `max_worker_iterations = 5`, `max_verifier_rounds = 3`.
* [x] **Storage & Reporting:** File-backed `.md`/`.json` artifacts with SQLite summaries + FTS5 indexes; on-demand HTML report via `tools/report.py` / `/status-report`.

### Decide Before First Autonomous Run

* [ ] **Initial Research Prompt:** Exact continual learning research question to seed Run 1.
* [ ] **Tier Calibration:** Validate the §5.6 accuracy thresholds and the resource ceilings against a real-data SGD baseline on the RTX 3080.
