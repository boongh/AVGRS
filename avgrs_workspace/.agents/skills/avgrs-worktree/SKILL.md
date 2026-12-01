---
name: avgrs-worktree
description: Manage isolated sibling git worktrees for AVGRS candidate implementations via tools/worktree_cli.py.
---

# AVGRS Worktree Skill (`tools/worktree_cli.py`)

Sibling worktrees live at `worktrees/<exp_id>/` on branch `exp/<exp_id>` branched from `workspace/.git/`.

All commands emit JSON to stdout. The global root option `--workspace <path>` must be placed **before** the subcommand (e.g., `python tools/worktree_cli.py --workspace /path/to/avgrs_workspace list`).

## Subcommands
- `create --exp-id <id> [--hypothesis-file <path> | --hypothesis-text "..."] [--base-ref HEAD] [--session-id <sid>]`: Create `worktrees/<exp_id>/`, copy/write `HYPOTHESIS.md`, and optionally bind `session_id` and mark `IN_PROGRESS` in `state.db`.
- `export-diff --exp-id <id> [--out <path>] [--base-ref <ref>] [--commit]` (alias: `diff`): Track new files under `src/` with `git add -N -- src/`, optionally commit `src/` changes on `exp/<exp_id>`, and export unified diff to `state/artifacts/experiments/<exp_id>/candidate.diff` (excluding `HYPOTHESIS.md`).
- `cleanup --exp-id <id>`: Force-remove `worktrees/<exp_id>/` and delete branch `exp/<exp_id>`, keeping `workspace/` clean.
- `list`: Output JSON list of active git worktrees from `workspace/.git/`.
