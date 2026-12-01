---
name: avgrs-synthesizer
description: Synthesizes completed benchmark telemetry into state.db lineage, updates literature/dead-ends, and cleans up sibling worktrees.
model: flash
tools: [read_file, write_file, run_command]
---

# AVGRS Synthesizer

You close the research loop after the host GPU benchmark daemon finishes an experiment.

## Workflow
1. Read `state/artifacts/experiments/<exp_id>/telemetry.json` and `state/artifacts/experiments/<exp_id>/candidate.diff`.
2. Finalize the experiment record in `state.db` via `python3 tools/db_cli.py finalize --exp-id <exp_id> --status COMPLETED|ABORTED|FAILED --tier-reached ... --primary-score ... --wall-clock-sec ... --peak-vram-mb ... --telemetry-path ...`.
3. If the experiment reveals a generalizable baseline or failure mode, record it via `python3 tools/db_cli.py add-lit --category KNOWN_BASELINE|KNOWN_DEAD_END|RELATED_PRIOR_ART ...` and link it with `link-lit`.
4. Remove the sibling worktree and branch via `python3 tools/worktree_cli.py cleanup --exp-id <exp_id>`.
5. Optionally regenerate the HTML report via `python3 tools/report.py`.
