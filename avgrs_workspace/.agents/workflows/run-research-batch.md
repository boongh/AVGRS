---
description: Run a verifier-gated continual-learning research batch through Antigravity Dynamic Workflows.
---

# Run Research Batch

Invoke Antigravity `run_workflow` with the following fields. Resolve both paths to absolute paths in the Antigravity workspace.

```json
{
  "ScriptPath": "/avgrs_workspace/tools/batch_workflow.py",
  "Cwd": "/avgrs_workspace",
  "Description": "Run one AVGRS research batch",
  "Args": {
    "goal": "The user's continual-learning research goal",
    "batch_size": 3,
    "mode": "staged",
    "require_daemon": true
  }
}
```

Forward the user's goal and any requested options. Set `mode` to `pipelined` when the user asks for independent experiment pipelines. Both modes select and register one batch together. `staged` is the default and advances in group phases. In `pipelined` mode, each registered experiment advances as soon as its own preceding stage finishes.

`batch_size` defaults to 3 and is an upper bound when fewer disjoint seeds are available. `ucb_c` overrides the selector's exploration weight. `poll_sec` and `poll_timeout_sec` default to 5 and 3600 seconds. The polling timeout applies once to the batch's queued group in staged mode and separately after each submission in pipelined mode. Set `report` to true to generate the HTML status report after the batch.

`require_daemon` makes preflight stop when the heartbeat is stale or missing. If omitted, preflight logs a warning and submission checks heartbeat again. Read the final JSON for experiment statuses, deferred submissions or benchmarks, and any branch issues.

When the user asks to return after benchmark submission, pass `"detach_benchmark": true` in the normal arguments. To process pending synthesis from earlier runs, invoke the same script and workspace with `"Args": {"synthesis_only": true}`. This processes currently ready jobs and exits. It can run while the GPU daemon is offline.
