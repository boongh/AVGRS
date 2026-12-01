---
description: Run one or more closed-loop continual-learning research iterations from hypothesis to benchmark synthesis.
---

# Run Research Batch Workflow

Execute the 7-stage AVGRS v0.4 verifier-gated research loop:

1. **Orchestrator**: Inspect `state/state.db` (`python3 tools/db_cli.py list`, `python3 tools/db_cli.py search --query "<keywords>"`) and check daemon heartbeat (`state/queue/.daemon_heartbeat`).
2. **Researcher**: Query prior lineage (`python3 tools/db_cli.py search --query "<keywords>"`, `python3 tools/db_cli.py context --exp-id <exp_id> --hops 2`), avoid `KNOWN_DEAD_END` entries, run `python3 tools/db_cli.py propose --title "..." --hypothesis "..."` to allocate `<exp_id>`, and write `state/artifacts/experiments/<exp_id>/HYPOTHESIS.md`.
3. **Worktree Setup**: Create isolated sibling worktree and bind the worker session via `python3 tools/worktree_cli.py create --exp-id <exp_id> --hypothesis-file state/artifacts/experiments/<exp_id>/HYPOTHESIS.md --session-id <sid>` (copies `HYPOTHESIS.md`, binds `<sid>` in `state.db`, and marks the experiment `IN_PROGRESS`).
4. **Worker (`avgrs-worker`)**: Implement `BaseLearner` in `worktrees/<exp_id>/src/candidate.py` using ONLY `[read_file, edit_file]`.
   - Every tool call is validated by `PreToolUse` (`tools/pre_tool_guard.py`).
   - Every turn exit is gated by `Stop` (`tools/stop_hook.py`: byte-for-byte `src/interface.py` and `tests/smoke_test.py` immutability, AST scan, `ruff check`, CPU `smoke_test.py`, 5-attempt loop breaker).
5. **Verifier**: Export diff (`python3 tools/worktree_cli.py export-diff --exp-id <exp_id> --commit`), audit `candidate.diff`, and queue via `python3 tools/submit_benchmark.py --exp-id <exp_id>`.
6. **Host GPU Daemon**: External host daemon executes tiered continual-learning evaluation in a disposable `--network=none --read-only` GPU container and writes `telemetry.json`.
7. **Synthesizer**: Record final scores/edges/literature via `python3 tools/db_cli.py finalize` / `add-lit` and clean up via `python3 tools/worktree_cli.py cleanup --exp-id <exp_id>`.
