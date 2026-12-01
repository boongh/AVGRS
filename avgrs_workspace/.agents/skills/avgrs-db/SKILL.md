---
name: avgrs-db
description: Operate the AVGRS SQLite + FTS5 experiment lineage and literature database via tools/db_cli.py.
---

# AVGRS Database Skill (`tools/db_cli.py`)

All commands emit JSON to stdout. `--workspace <path>` and `--db <path>` are global root options and must be placed **before** the subcommand (e.g., `python tools/db_cli.py --db state/state.db list` or `python tools/db_cli.py --workspace /path/to/avgrs_workspace --db state/state.db list`).

## Subcommands
- `init`: Initialize `state/state.db` schema, FTS5 virtual tables (`experiments_fts`, `literature_fts`), and sync triggers.
- `propose --title "..." --hypothesis "..." [--exp-id <id>] [--hypothesis-path <path>] [--parent <exp_id>] [--relation EXTENDS|PIVOTS_FROM|CONTRADICTS|COMBINES] [--rationale "..."] [--lit-ids lit_1,lit_2]`: Create a `PROPOSED` experiment with optional parent edge and literature links.
- `add-lit --title "..." --category KNOWN_BASELINE|KNOWN_DEAD_END|RELATED_PRIOR_ART --summary "..." [--lit-id <id>] [--source-ref "..."] [--artifact-path <path>]`: Register a literature or dead-end record.
- `link-lit --exp-id <id> --lit-id <id>`: Link an experiment to a literature record (supports comma-separated or repeated `--lit-id`).
- `add-edge --src <exp_id> --dst <exp_id> --relation EXTENDS|PIVOTS_FROM|CONTRADICTS|COMBINES [--rationale "..."]`: Add a lineage edge between experiments.
- `finalize --exp-id <id> --status COMPLETED|ABORTED|FAILED [--tier-reached <int>] [--primary-score <float>] [--wall-clock-sec <float>] [--peak-vram-mb <float>] [--commit-hash <str>] [--diff-path <path>] [--telemetry-path <path>] [--error-log-path <path>]`: Record final benchmark results.
- `search --query "..." [--scope all|experiments|literature] [--limit 20]`: Run FTS5 full-text search across experiments and literature.
- `context --exp-id <id> [--hops 2]`: Retrieve up to N-hop bidirectional lineage neighborhood via recursive CTE plus linked literature.
- `get --exp-id <id>`: Fetch single experiment, direct edges, and linked literature.
- `list [--status <status>] [--limit 100]`: List experiments ordered by recency.
- `bind-session --exp-id <id> --session-id <sid>`: Bind `worker_session_id` to an experiment for `PreToolUse` / `Stop` enforcement.
- `inc-attempt --exp-id <id>`: Increment `worker_attempts` for an experiment.
- `set-status --exp-id <id> --status <status> [--error-log-path <path>] [--diff-path <path>] [--commit-hash <str>] [--telemetry-path <path>]`: Update experiment status and artifact paths.
